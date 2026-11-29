"""Every model call engram makes goes through here: `ask` (no tools, a fresh empty folder) and `agent` (a question set's
run with tools). Each call has a timeout, fails as a kind its caller can act on, and writes its row in the spend ledger
as it ends, whatever happened (docs/technical.md, "Model calls")."""
import contextlib
import contextvars
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import tempfile
import time
import uuid
from datetime import datetime
from pathlib import Path

from engram import claude_env
from engram.paths import data_path

SYSTEM = "You turn records into strict JSON. Reply with JSON only."
TIMEOUT = 600  # seconds: the longest call measured, a session's read, took under 6 (docs/technical.md, "Model calls")
CAP = 5.0  # dollars one call may spend (`--max-budget-usd`), and what one that ends with no cost reported is counted at


class Failure(RuntimeError):
    """A call that failed instead of answering."""


class Outage(Failure):
    """No call can answer until the owner signs in again or the limit resets: a run stops for every area."""


class LoggedOut(Outage):
    """The CLI isn't signed in, or its sign-in was refused."""


class UsageLimit(Outage):
    """The plan's usage limit, or a rate limit, refused the call."""


class TimedOut(Failure):
    """No answer within the call's timeout; everything it started was stopped."""


class Unreadable(Failure):
    """It answered, but not with the JSON object it was asked for."""


class Failed(Failure):
    """Any other failure: an error the CLI or the API reported, or output that isn't the CLI's."""


LOGGED_OUT = re.compile(r"/login|not logged in|invalid api key|authenticat|oauth token|\b40[13]\b", re.I)
LIMIT = re.compile(r"usage limit|hit your (\w+ )*limit|(5-hour|weekly|session|daily|monthly) limit|spend limit|"
                   r"out of (usage )?credits|credit balance|rate.?limit|\b429\b", re.I)


# --- where a call is made from -------------------------------------------------------------------------------------

_AT = contextvars.ContextVar("engram_call_at", default={"job": "", "run": "", "area": "", "stage": ""})


@contextlib.contextmanager
def on(**where: str):
    """The calls made inside are this job's, area's and stage's in the ledger; naming a job starts a run of it, under a
    fresh id unless `run` names one. Yields what's in effect."""
    now = {**_AT.get(), **where}
    if "job" in where and "run" not in where:
        now["run"] = uuid.uuid4().hex[:12]
    token = _AT.set(now)
    try:
        yield now
    finally:
        _AT.reset(token)


def where() -> dict:
    """The job, run, area and stage the calls made now are recorded under."""
    return dict(_AT.get())


def carried(fn):
    """`fn` for a worker thread: run there, its calls are the job's, area's and stage's in effect here."""
    here = contextvars.copy_context()
    return lambda *a: here.copy().run(fn, *a)


# --- the spend ledger ------------------------------------------------------------------------------------------------

LEDGER = """CREATE TABLE IF NOT EXISTS call (
  at TEXT NOT NULL, job TEXT NOT NULL, run TEXT NOT NULL, area TEXT NOT NULL, stage TEXT NOT NULL, model TEXT NOT NULL,
  tokens_in INTEGER, tokens_out INTEGER, cache_read INTEGER, cache_write INTEGER, usd REAL NOT NULL, ok INTEGER,
  seconds REAL)"""


def _ledger() -> sqlite3.Connection:
    """The box's one spend ledger; under a weekly pass's fence `ENGRAM_SPEND` names the real one, since its money is."""
    c = sqlite3.connect(os.environ.get("ENGRAM_SPEND") or data_path("spend.sqlite"), timeout=30)
    with contextlib.suppress(sqlite3.OperationalError):  # a fresh ledger's first opens race to switch it, without the
        c.execute("PRAGMA journal_mode=WAL")  # timeout: one does, and the rest write through it, waiting their turn
    c.execute(LEDGER)
    return c


def reserve(usd: float, *, model: str, **where: str) -> int:
    """A row holding `usd` for a call that runs on its own (a weekly pass) until `record(..., row=)` settles it: one
    never settled, as when its process dies, keeps holding it. Its row id."""
    w = {**_AT.get(), **where}
    with contextlib.closing(_ledger()) as c, c:
        return c.execute("INSERT INTO call (at, job, run, area, stage, model, usd) VALUES (?, ?, ?, ?, ?, ?, ?)",
                         (_stamp(time.time()), w["job"], w["run"], w["area"], w["stage"], model, usd)).lastrowid


def record(result: dict | None, *, model: str, ok: bool, began: float, unknown: float = 0.0, row: int | None = None,
           **where: str) -> float:
    """One call's row, from the CLI's result: its dollars and tokens where it reported them, else `unknown` dollars;
    for the job, run, area and stage in effect unless `where` names others. `row` settles a reserved one. The dollars."""
    u = (result or {}).get("usage") or {}
    cost = (result or {}).get("total_cost_usd")
    usd = float(cost) if isinstance(cost, (int, float)) and not isinstance(cost, bool) else unknown
    w = {**_AT.get(), **where}
    tokens = [u.get(k) for k in ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")]
    seconds = round(time.time() - began, 1)
    with contextlib.closing(_ledger()) as c, c:
        if row is None:
            c.execute("INSERT INTO call VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                      (_stamp(began), w["job"], w["run"], w["area"], w["stage"], model, *tokens, usd, int(ok), seconds))
        else:
            c.execute("UPDATE call SET tokens_in = ?, tokens_out = ?, cache_read = ?, cache_write = ?, usd = ?, ok = ?, "
                      "seconds = ? WHERE rowid = ?", (*tokens, usd, int(ok), seconds, row))
    return usd


def calls(**where: str) -> list[dict]:
    """The ledger's rows whose fields match every one given (job, run, area, stage), oldest first."""
    sql = " AND ".join(f"{k} = ?" for k in where) or "1"
    with contextlib.closing(_ledger()) as c:
        c.row_factory = sqlite3.Row
        return [dict(r) for r in c.execute(f"SELECT * FROM call WHERE {sql} ORDER BY rowid", tuple(where.values()))]


def spent(**where: str) -> float:
    """Dollars in the rows matching `where`; a reserved row counts at what it holds until it's settled."""
    return round(sum(r["usd"] for r in calls(**where)), 4)


def _stamp(t: float) -> str:
    return datetime.fromtimestamp(t).astimezone().isoformat(timespec="seconds")


# --- one call --------------------------------------------------------------------------------------------------------

def _spawn(cmd: list[str], stdin: str | None, cwd: str, env: dict, timeout: float) -> tuple[int, str, str]:
    """Run `cmd` as `subprocess.run` does: past `timeout` it's killed, and the call times out. Its exit code, stdout and
    stderr."""
    try:
        r = subprocess.run(cmd, input=stdin, cwd=cwd, env=env, capture_output=True, text=True, errors="replace",
                           timeout=timeout)
    except subprocess.TimeoutExpired:
        raise TimedOut(f"timed out after {timeout:g} seconds") from None
    return r.returncode, r.stdout, r.stderr


def _kind(said: str, status) -> type[Failure]:
    if status in (401, 403) or LOGGED_OUT.search(said):
        return LoggedOut
    if status == 429 or LIMIT.search(said):
        return UsageLimit
    return Failed


def _call(cmd: list[str], stdin: str | None, *, model: str, timeout: float, cwd: str | None = None,
          env: dict | None = None, stream: bool = False) -> tuple[str, float, list[dict]]:
    """Run one `claude -p` and write its ledger row: its reply, its dollars and, for a stream, every event; a typed
    Failure when it didn't answer."""
    began, events, result = time.time(), [], None
    try:
        with tempfile.TemporaryDirectory(prefix="engram-llm-") as tmp:
            code, out, err = _spawn(cmd, stdin, cwd or tmp, claude_env.clean() if env is None else env, timeout)
    except OSError as e:  # it never started: nothing spent
        record(None, model=model, ok=False, began=began)
        raise Failed(f"didn't start: {e}") from None
    except BaseException:  # timed out or interrupted, its cost unknown: counted at its cap
        record(None, model=model, ok=False, began=began, unknown=CAP)
        raise
    if stream:
        for line in out.splitlines():
            with contextlib.suppress(json.JSONDecodeError):
                events.append(json.loads(line))
        events = [e for e in events if isinstance(e, dict)]
        result = next((e for e in reversed(events) if e.get("type") == "result"), None)
    else:
        with contextlib.suppress(json.JSONDecodeError):
            result = json.loads(out)
    result = result if isinstance(result, dict) else None
    failure = None
    if result is None:
        said = (err or out).strip()[:300] or f"exit {code}"
        failure = _kind(said, None)(said)
    elif code or result.get("is_error"):
        said = str(result.get("result") or result.get("subtype") or f"exit {code}")[:300]
        failure = _kind(said, result.get("api_error_status"))(said)
    usd = record(result, model=model or next(iter((result or {}).get("modelUsage") or {}), ""), ok=failure is None,
                 began=began, unknown=CAP)
    if failure:
        raise failure
    return result.get("result") or "", usd, events


def ask(prompt: str, system: str | None = None, *, model: str, effort: str, timeout: float = TIMEOUT) -> tuple[str, float]:
    """One call from a fresh empty folder, with no tools and the caller's environment less a session's own: the reply's
    text and its dollars. A system prompt that is given is passed, even an empty one."""
    cmd = ["claude", "-p", "--model", model, "--effort", effort, "--output-format", "json", "--setting-sources", "project",
           "--strict-mcp-config", "--no-session-persistence", "--max-budget-usd", f"{CAP:.2f}", "--tools", ""]
    if system is not None:
        cmd += ["--system-prompt", system]
    text, usd, _ = _call(cmd, prompt, model=model, timeout=timeout)
    return text, usd


def agent(prompt: str, *, tools: list[str], model: str | None, effort: str, env: dict, cwd: Path | None = None,
          timeout: float) -> tuple[str, list[dict]]:
    """A question set's run: Claude with these tools, in `cwd` (a fresh empty folder by default); its reply, and every
    event of its stream (the tools it used, the context each turn read)."""
    cmd = ["claude", "-p", prompt, "--output-format", "stream-json", "--verbose", "--setting-sources", "project",
           "--strict-mcp-config", "--no-session-persistence", "--permission-mode", "dontAsk", "--effort", effort,
           "--max-budget-usd", f"{CAP:.2f}"]
    cmd += ["--allowedTools", *tools] if tools else []
    cmd += ["--model", model] if model else []
    text, _, events = _call(cmd, None, model=model or "", timeout=timeout, cwd=str(cwd) if cwd else None, env=env,
                            stream=True)
    return text, events


# --- what it answered ------------------------------------------------------------------------------------------------

def parse(reply: str) -> dict:
    """The reply's first JSON object, from its first `{` to where that object ends, whatever follows; Unreadable when
    there's none or it doesn't parse, never an empty answer."""
    start = (reply or "").find("{")
    if start < 0:
        raise Unreadable(f"the reply held no JSON: {' '.join(str(reply).split())[:120]!r}")
    try:
        return json.JSONDecoder().raw_decode(reply, start)[0]
    except json.JSONDecodeError as e:
        raise Unreadable(f"the reply's JSON didn't parse ({e})") from None


def ask_json(prompt: str, model: str = "claude-opus-5-5", effort: str = "low", cache: Path | None = None) -> tuple[dict, float]:
    """`ask` with the strict-JSON system prompt, its reply parsed and, given a `cache`, kept by its input."""
    key = hashlib.sha256(f"{model}|{effort}|{prompt}".encode()).hexdigest()[:20]
    hit = cache / f"{key}.json" if cache else None
    if hit and hit.exists():
        return json.loads(hit.read_text())["out"], 0.0
    text, usd = ask(prompt, SYSTEM, model=model, effort=effort)
    out = parse(text)
    if hit:
        hit.parent.mkdir(parents=True, exist_ok=True)
        hit.write_text(json.dumps({"out": out}, ensure_ascii=False))
    return out, usd
