"""The daily copy to a second box (docs/operations.md, "The daily copy"): `engram daily run` refreshes the session
index, copies what can't be fetched again to `[daily] box` (the session files, usage logs, summaries, where moved
records lived, the instance notes and each `[daily] copy` folder), has that box archive its mirror with the release it
runs, and pulls the archive's backups back. It never deletes there; `engram health` reads how its last run went. Then
the two boxes trade their word on what still fails in their background jobs (`relay`), which each box's session
starts say."""
import json
import shlex
import socket
import subprocess
from datetime import datetime, timedelta
from pathlib import Path

from engram import config, jobs, refine
from engram.paths import data_dir, data_path

LABEL = "engram.daily"
REMOTE = ".local/share/engram/"  # the data folder on the second box, under its home
SESSIONS = REMOTE + "mirror/claude-projects/"  # where the session files land there, for summaries of cleaned-up ones
KEEP = 7  # backups kept here
STALE = timedelta(days=2)  # this long with no run at all since its last one or its job's write is a stopped copy
FAILS = 2  # runs in a row that failed: the first one's retry, the next day's run, failed too
WAKE = timedelta(minutes=10)  # what launchd or systemd takes to start the run missed asleep, once the box is up
AT = [{"Hour": 4, "Minute": 0}]  # when its timed job runs
STEP_TIMEOUT = 4 * 3600  # seconds a step may take, the first full mirror included, before it's stopped as failed
# How every step and the mirror read reach the box: never a prompt, and a link that drops gives up in a couple of minutes.
SSH = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=30", "-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=4"]
WORD = 300  # seconds the trade of words may take, the box's own repairs included, before it's given up
ON_BOX = "export PATH=$HOME/.local/bin:$PATH; engram"  # the box's own release, never this box's checkout


def box() -> str:
    """The second box (`[daily] box`): the ssh host that keeps the mirror and archive; empty, there's none."""
    return config.get().daily.box


def _stamp() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def steps() -> list[tuple[str, list[str]]]:
    """Each step's name and command, in order."""
    from engram import setup
    s, data = config.get().daily, data_dir()
    host = s.box
    rsync = ["rsync", "-a", "-e", shlex.join(SSH), "--exclude", "*.lock", "--exclude", "*.log"]
    out = [("index sessions", [*setup.engram_cmd(), "ingest", "--source", "sessions"])]
    out += [(f"copy {src}", [*rsync, str(Path(src).expanduser()), f"{host}:{REMOTE}{dest}"]) for src, dest in s.copy]
    copy = rsync[:4]  # what isn't the box's own output keeps its logs
    out += [("mirror sessions", [*copy, f"{Path.home()}/.claude/projects/", f"{host}:{SESSIONS}"]),
            ("copy usage logs", [*copy, *map(str, sorted(data.glob("usage-*.sqlite"))), f"{host}:{REMOTE}usage-copies/"])]
    out += [(f"copy {what}", [*copy, str(data_path(d)), f"{host}:{REMOTE}"])
            for d, what in (("summaries", "summaries"), ("moved", "moved records")) if data_path(d).is_dir()]
    if (own := refine.own()) and (own / "local").is_dir():
        out.append(("copy instance notes", [*copy, f"{own / 'local'}/", f"{host}:{REMOTE}local-copy/"]))
    out += [("archive on the box", [*SSH, host, f"{ON_BOX} archive ingest --backup"]),
            ("pull backups", [*copy, f"{host}:{REMOTE}backups/", f"{data_path('backups')}/"]),
            ("show the box's weekly page", [*setup.engram_cmd(), "daily", "page"])]
    return out


def show_page() -> bool:
    """`engram daily page`: the box's weekly page that waits there (a box with no browser keeps it), brought here into
    `refine/pages/<box>/`, opened as this box opens its own, and marked shown on the box. False when the box doesn't
    answer or the page doesn't open, so it waits for the next run."""
    r = subprocess.run([*SSH, box(), f"{ON_BOX} refine waiting"], capture_output=True, text=True, timeout=WORD)
    if r.returncode:
        print(f"the box's page: no answer: exit {r.returncode} {r.stderr.strip()[-300:]}", flush=True)
        return False
    if not (w := _word(r.stdout)):
        print("no page waits on the box", flush=True)
        return True
    at = data_path("refine") / "pages" / box() / f"{w['week']}.html"
    at.parent.mkdir(parents=True, exist_ok=True)
    at.write_text(w["text"])
    if not refine.opens(at):
        print(f"the box's page didn't open; it's at {at}", flush=True)
        return False
    r = subprocess.run([*SSH, box(), f"{ON_BOX} refine shown {w['key']}"], capture_output=True, text=True, timeout=WORD)
    print(f"opened {at}; " + (r.stdout.strip() or f"not marked shown there: {r.stderr.strip()[-300:]}"), flush=True)
    return r.returncode == 0


def run() -> dict:
    """Every step in turn, stopping at the first that fails; the outcome is written whole for `engram health`, with
    `since`, when a run last went right (the first run's start while none has), which a failure keeps."""
    started, before = _stamp(), _last() or {}
    if not box():
        raise SystemExit("engram daily: no second box; set `[daily] box` in engram's config")
    jobs.rotate(data_path("logs") / "daily.log")
    state = {"started": started, "ok": True}
    for name, cmd in steps():
        print(f"== {name}", flush=True)
        try:
            failed = subprocess.run(cmd, timeout=STEP_TIMEOUT).returncode
        except (subprocess.TimeoutExpired, OSError) as e:  # a box that answers but never finishes, or a step that can't start
            print(f"{type(e).__name__}: {e}", flush=True)
            failed = True
        if failed:
            state |= {"ok": False, "failed_step": name}
            break
    if state["ok"]:
        for old in sorted(data_path("backups").glob("archive-*.sqlite"), key=lambda p: p.stat().st_mtime)[:-KEEP]:
            for f in (old, *(Path(f"{old}{side}") for side in ("-shm", "-wal"))):
                f.unlink(missing_ok=True)
    state["finished"] = _stamp()
    state["since"] = state["finished"] if state["ok"] else before.get("since") or started
    state["fails"] = 0 if state["ok"] else (0 if before.get("ok", True) else before.get("fails", 1)) + 1
    _keep("daily.json", state)
    relay()
    return state


def _keep(entry: str, state: dict):
    f = data_path(entry)
    tmp = f.with_name(f".{f.name}.tmp")
    tmp.write_text(json.dumps(state))
    tmp.replace(f)


def word() -> dict:
    """This box's word on its background jobs: what still fails once a session start's repairs have had their go
    (`hourly.failing`), and when it was said. Never the other box's word it holds, which would come back to it."""
    from engram import hourly
    try:
        bad = hourly.failing()
    except config.ConfigError as e:
        bad = [f"engram can't use its config: {e}"]
    except Exception as e:
        bad = [f"its check stopped at {type(e).__name__}: {e}"[:300]]
    return {"box": socket.gethostname(), "at": _stamp(), "bad": bad}


def answer(said: str) -> dict:
    """`engram daily word`, run on the second box by the relay: the word on stdin kept, if it's JSON, and this box's
    given back."""
    if (w := _word(said)) is not None:
        _keep("heard.json", w)
    return word()


def relay():
    """This box's word traded with the second box's over ssh, after the copy, gone right or not: each box keeps the
    other's for its own session starts (`heard`). A box that doesn't answer, or an answer that doesn't read, keeps
    nothing new, so the word held stays as old as it is."""
    print("== trade words with the box", flush=True)
    try:
        r = subprocess.run([*SSH, box(), f"{ON_BOX} daily word"], input=json.dumps(word()), capture_output=True,
                           text=True, timeout=WORD)
        got = _word(r.stdout) if r.returncode == 0 else None
        print(f"its word: {'; '.join(got['bad']) or 'all well'}" if got else
              f"no word back: exit {r.returncode} {r.stderr.strip()[-300:]}", flush=True)
    except (subprocess.TimeoutExpired, OSError) as e:
        got = None
        print(f"no word back: {type(e).__name__}: {e}", flush=True)
    if got:
        _keep("heard.json", got)


def _word(text: str) -> dict | None:
    """A box's word, as `word` writes it, or None when the text isn't JSON."""
    try:
        return json.loads(text)
    except ValueError:
        return None


def heard() -> list[str]:
    """What the other box last said still fails there, with when it said it, as one part of this box's session-start
    line; empty when it said all was well, or never said. Why the time: a word the relay hasn't renewed stays as old
    as it is, so a relay that stopped neither makes a failure nor hides one."""
    return [heard_status()] if (w := _heard()) and w["bad"] else []


def heard_status() -> str | None:
    """The other box's last word, as `engram health` says it; None when none has come."""
    if not (w := _heard()):
        return None
    return f"on {w['box']}, as it said on {datetime.fromisoformat(w['at']).astimezone():%Y-%m-%d %H:%M}: {'; '.join(w['bad']) or 'all well'}"


def _heard() -> dict | None:
    try:
        return _word(data_path("heard.json").read_text())
    except (OSError, ValueError):
        return None


def _last() -> dict | None:
    """How the last run went; None when there's been none, or its file doesn't read (the next run writes it afresh)."""
    try:
        return json.loads(data_path("daily.json").read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return None


def status() -> str | None:
    if not (s := _last()):
        return f"daily copy to {box()}: never run" if box() else None
    return (f"daily copy to {box() or 'the second box'}: last run {s.get('finished')}, "
            + ("ok" if s.get("ok") else f"FAILED at {s.get('failed_step')}"))


def stalled() -> str | None:
    """While a daily copy is configured, what's wrong, or None: its last FAILS runs all failed, or none has run for
    STALE since the latest of its last run and its job file's write, with the box up past WAKE and none going. Why
    runs: a failed run's retry is the next day's run, so one failure on wake isn't a stopped copy. Why the wake is only
    a grace, and that short: a Mac sleeps most days, so two days counted from it would never pass, and the run missed
    asleep starts on wake, after which `jobs.running` holds until it has written its outcome."""
    if not box():
        return None
    s = _last() or {}
    if not s.get("ok", True) and s.get("fails", 1) >= FAILS:
        return f"has failed since {s.get('since') or s['finished']}, last at {s.get('failed_step')} on {s['finished']}"
    from engram import setup
    d, load = setup.jobs_at() or (None, False)
    f = d and jobs.path(d, LABEL)
    marks = [*([datetime.fromisoformat(s["finished"])] if s else []),
             *([datetime.fromtimestamp(f.stat().st_mtime).astimezone()] if f and f.exists() else [])]
    now = datetime.now().astimezone()
    if marks and now - max(marks) <= STALE or now - jobs.up_since() <= WAKE or load and jobs.running(LABEL):
        return None
    return f"hasn't run since {s['finished']}" if s else "has never run"


def install(agents: Path | None = None, load: bool = True) -> Path:
    """The timed job that runs the copy at 04:00 (AT), or on wake if the box slept through it."""
    from engram import setup
    return setup.timed_job(agents, LABEL, load)
