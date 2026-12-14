"""Schema-constrained frontier LLM gateway, spend ledger, and two-strike parking.

Every model call uses a configured frontier model with native JSON Schema enforcement
(`claude -p --json-schema` or `agy --input-format stream-json --json-schema`) so outputs
validate directly against Pydantic models without regex parsing.
"""

from __future__ import annotations

import hashlib
import json
import os
import signal
import sqlite3
import subprocess
import tempfile
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, TypeVar

from pydantic import BaseModel, ValidationError

from engram.config import HostConfig, LLMConfig

T = TypeVar("T", bound=BaseModel)


# ---------------------------------------------------------------------------
# Typed errors
# ---------------------------------------------------------------------------


class LLMError(RuntimeError):
    """Base error for model calls."""


class OutageError(LLMError):
    """Auth, usage-limit, budget-cap, or missing-CLI error that stops the run without moving watermarks."""


class LoggedOutError(OutageError):
    pass


class UsageLimitError(OutageError):
    pass


class NotStartedError(OutageError):
    pass


class TimedOutError(LLMError):
    pass


class UnreadableError(LLMError):
    pass


class BudgetExceededError(OutageError):
    pass


# ---------------------------------------------------------------------------
# Unified operational state DB (<data_dir>/state.sqlite)
# ---------------------------------------------------------------------------

STATE_SCHEMA = """
PRAGMA journal_mode = WAL;

CREATE TABLE IF NOT EXISTS spend (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    job TEXT NOT NULL,
    run_id TEXT NOT NULL,
    domain TEXT NOT NULL,
    stage TEXT NOT NULL,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    tokens_in INTEGER NOT NULL DEFAULT 0,
    tokens_out INTEGER NOT NULL DEFAULT 0,
    cache_read INTEGER NOT NULL DEFAULT 0,
    usd REAL NOT NULL DEFAULT 0.0,
    ok INTEGER NOT NULL DEFAULT 0,
    seconds REAL NOT NULL DEFAULT 0.0
);

CREATE TABLE IF NOT EXISTS parked (
    domain TEXT NOT NULL,
    stage TEXT NOT NULL,
    item_key TEXT NOT NULL,
    input_hash TEXT NOT NULL,
    failures INTEGER NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (domain, stage, item_key)
);

CREATE TABLE IF NOT EXISTS capture_watermark (
    domain TEXT NOT NULL,
    session_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    last_turn_index INTEGER NOT NULL DEFAULT -1,
    size_bytes INTEGER NOT NULL DEFAULT 0,
    filed_at TEXT NOT NULL,
    PRIMARY KEY (domain, session_id)
);

CREATE TABLE IF NOT EXISTS run_log (
    run_id TEXT PRIMARY KEY,
    started_at TEXT NOT NULL,
    ended_at TEXT NOT NULL,
    ok INTEGER NOT NULL,
    sessions_read INTEGER NOT NULL DEFAULT 0,
    filed INTEGER NOT NULL DEFAULT 0,
    dropped INTEGER NOT NULL DEFAULT 0,
    usd REAL NOT NULL DEFAULT 0.0,
    error TEXT NOT NULL DEFAULT ''
);
"""


class StateDB:
    """Single SQLite database for spend, two-strike parking, capture watermarks, and run history."""

    def __init__(self, data_dir: Path) -> None:
        self.path = (data_dir / "state.sqlite").resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.con = sqlite3.connect(str(self.path), check_same_thread=False)
        self.con.row_factory = sqlite3.Row
        self.con.executescript(STATE_SCHEMA)

    def close(self) -> None:
        self.con.close()

    def __enter__(self) -> StateDB:
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()

    # -- Spend ---------------------------------------------------------------

    def record_spend(
        self,
        *,
        job: str,
        run_id: str,
        domain: str,
        stage: str,
        provider: str,
        model: str,
        tokens_in: int = 0,
        tokens_out: int = 0,
        cache_read: int = 0,
        usd: float = 0.0,
        ok: bool = True,
        seconds: float = 0.0,
    ) -> None:
        now_iso = datetime.now().astimezone().isoformat(timespec="seconds")
        with self.con:
            self.con.execute(
                """INSERT INTO spend(at, job, run_id, domain, stage, provider, model,
                                     tokens_in, tokens_out, cache_read, usd, ok, seconds)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (now_iso, job, run_id, domain, stage, provider, model, tokens_in, tokens_out, cache_read, usd, int(ok), seconds),
            )

    def weekly_spend(self) -> float:
        since = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
        row = self.con.execute("SELECT COALESCE(SUM(usd), 0.0) FROM spend WHERE at >= ?", (since,)).fetchone()
        return float(row[0])

    def run_spend(self, run_id: str) -> float:
        row = self.con.execute("SELECT COALESCE(SUM(usd), 0.0) FROM spend WHERE run_id = ?", (run_id,)).fetchone()
        return float(row[0])

    def spend_summary(self, days: int = 30) -> list[dict[str, Any]]:
        since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        rows = self.con.execute(
            """SELECT domain, stage, provider, model, COUNT(*) AS calls,
                      ROUND(SUM(usd), 4) AS usd, SUM(tokens_in) AS tokens_in, SUM(tokens_out) AS tokens_out
               FROM spend WHERE at >= ?
               GROUP BY domain, stage, provider, model ORDER BY usd DESC""",
            (since,),
        ).fetchall()
        return [dict(r) for r in rows]

    # -- Two-strike parking --------------------------------------------------

    def is_parked(self, domain: str, stage: str, item_key: str, input_hash: str) -> bool:
        row = self.con.execute(
            "SELECT input_hash, failures FROM parked WHERE domain = ? AND stage = ? AND item_key = ?",
            (domain, stage, item_key),
        ).fetchone()
        if not row:
            return False
        if row["input_hash"] != input_hash:
            self.clear_parked_item(domain, stage, item_key)
            return False
        return int(row["failures"]) >= 2

    def record_failure(self, domain: str, stage: str, item_key: str, input_hash: str, error: str) -> int:
        now_iso = datetime.now().astimezone().isoformat(timespec="seconds")
        row = self.con.execute(
            "SELECT input_hash, failures FROM parked WHERE domain = ? AND stage = ? AND item_key = ?",
            (domain, stage, item_key),
        ).fetchone()
        failures = (int(row["failures"]) + 1) if (row and row["input_hash"] == input_hash) else 1
        with self.con:
            self.con.execute(
                """INSERT OR REPLACE INTO parked(domain, stage, item_key, input_hash, failures, last_error, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (domain, stage, item_key, input_hash, failures, error[:500], now_iso),
            )
        return failures

    def clear_parked_item(self, domain: str, stage: str, item_key: str) -> None:
        with self.con:
            self.con.execute(
                "DELETE FROM parked WHERE domain = ? AND stage = ? AND item_key = ?",
                (domain, stage, item_key),
            )

    def retry_all_parked(self, domain: str | None = None) -> int:
        with self.con:
            if domain:
                cur = self.con.execute("DELETE FROM parked WHERE domain = ?", (domain,))
            else:
                cur = self.con.execute("DELETE FROM parked")
        return cur.rowcount

    def list_parked(self, domain: str | None = None) -> list[dict[str, Any]]:
        if domain:
            rows = self.con.execute("SELECT * FROM parked WHERE domain = ? AND failures >= 2 ORDER BY updated_at DESC", (domain,)).fetchall()
        else:
            rows = self.con.execute("SELECT * FROM parked WHERE failures >= 2 ORDER BY updated_at DESC").fetchall()
        return [dict(r) for r in rows]

    # -- Watermarks & Run Log ------------------------------------------------

    def get_watermark(self, domain: str, session_id: str) -> dict[str, Any] | None:
        row = self.con.execute(
            "SELECT * FROM capture_watermark WHERE domain = ? AND session_id = ?",
            (domain, session_id),
        ).fetchone()
        return dict(row) if row else None

    def set_watermark(self, domain: str, session_id: str, provider: str, last_turn_index: int, size_bytes: int) -> None:
        now_iso = datetime.now().astimezone().isoformat(timespec="seconds")
        with self.con:
            self.con.execute(
                """INSERT OR REPLACE INTO capture_watermark(domain, session_id, provider, last_turn_index, size_bytes, filed_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (domain, session_id, provider, last_turn_index, size_bytes, now_iso),
            )

    def record_run(
        self,
        *,
        run_id: str,
        started_at: str,
        ok: bool,
        sessions_read: int,
        filed: int,
        dropped: int,
        usd: float,
        error: str = "",
    ) -> None:
        ended_at = datetime.now().astimezone().isoformat(timespec="seconds")
        with self.con:
            self.con.execute(
                """INSERT OR REPLACE INTO run_log(run_id, started_at, ended_at, ok, sessions_read, filed, dropped, usd, error)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (run_id, started_at, ended_at, int(ok), sessions_read, filed, dropped, usd, error[:500]),
            )

    def last_run(self) -> dict[str, Any] | None:
        row = self.con.execute("SELECT * FROM run_log ORDER BY ended_at DESC LIMIT 1").fetchone()
        return dict(row) if row else None


# ---------------------------------------------------------------------------
# CLI runners (`claude -p --json-schema` and `agy --input-format stream-json --json-schema`)
# ---------------------------------------------------------------------------


_AUTH_ERROR_MARKERS = (
    "not logged in",
    "please log in",
    "failed to authenticate",
    "authentication",
    "unauthenticated",
    "unauthorized",
    "invalid api key",
    "auth login",
    "sign in again",
    "login reached its time limit",
    "token expired",
    "oauth",
)
_QUOTA_ERROR_MARKERS = (
    "usage limit",
    "rate limit",
    "quota",
    "429",
    "overloaded",
    "resource_exhausted",
)
_AGY_LOCKDOWN_SETTINGS = json.dumps(
    {
        "agentMode": "",
        "toolPermission": "request-review",
        "allowNonWorkspaceAccess": False,
        "disableSlashCommands": True,
        "permissions": {
            "deny": [
                "command(*)",
                "read_file(*)",
                "write_file(*)",
                "read_url(*)",
                "execute_url(*)",
                "download_url(*)",
            ]
        },
    }
)


@dataclass(frozen=True)
class RawLLMResult:
    data: dict[str, Any]
    tokens_in: int = 0
    tokens_out: int = 0
    cache_read: int = 0
    usd: float = 0.0
    provider: str = ""
    model: str = ""


RunnerFn = Callable[[str, str, str, dict[str, Any], str, float, int], RawLLMResult]


def _parse_cli_envelope(stdout: str) -> dict[str, Any] | None:
    """Parse single-object JSON or NDJSON stream-json CLI output into its final result envelope."""
    text = stdout.strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            if parsed.get("event") == "result" and isinstance(parsed.get("result"), dict):
                return parsed["result"]
            return parsed
        return None
    except json.JSONDecodeError:
        pass

    fallback_obj: dict[str, Any] | None = None
    for line in reversed(text.splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        if obj.get("event") == "result" and isinstance(obj.get("result"), dict):
            return obj["result"]
        if fallback_obj is None:
            fallback_obj = obj
    return fallback_obj


def _extract_cli_error_message(stderr: str, stdout: str, rc: int) -> str:
    env = _parse_cli_envelope(stdout)
    if isinstance(env, dict):
        err = env.get("error")
        if isinstance(err, str) and err.strip():
            return err.strip()
        if env.get("is_error") or env.get("status") == "ERROR" or env.get("type") == "result":
            res = env.get("result")
            if isinstance(res, str) and res.strip():
                return res.strip()
    return stderr.strip() or stdout.strip() or f"model CLI exited {rc}"


def _classify_cli_error(stderr: str, stdout: str, rc: int) -> LLMError:
    detail = _extract_cli_error_message(stderr, stdout, rc)
    combined = f"{detail}\n{stderr}".lower()
    if any(w in combined for w in _AUTH_ERROR_MARKERS):
        return LoggedOutError(detail)
    if any(w in combined for w in _QUOTA_ERROR_MARKERS):
        return UsageLimitError(detail)
    return LLMError(detail)


def _extract_json_payload(stdout: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """Extract structured JSON result + metadata envelope from claude JSON or agy stream-json."""
    text = stdout.strip()
    if not text:
        raise UnreadableError("empty model output")
    envelope = _parse_cli_envelope(text)
    if not isinstance(envelope, dict):
        raise UnreadableError("non-JSON CLI output")

    if envelope.get("is_error") is True or envelope.get("status") == "ERROR":
        raise _classify_cli_error("", stdout, 0)

    # Claude `--output-format json --json-schema` and agy `stream-json --json-schema` put validated data in `structured_output`
    if isinstance(envelope.get("structured_output"), dict):
        return envelope["structured_output"], envelope
    for key in ("result", "response"):
        val = envelope.get(key)
        if isinstance(val, dict):
            return val, envelope
        if isinstance(val, str) and val.strip():
            s = val.strip()
            if s.startswith("```"):
                s = s.split("\n", 1)[1].rsplit("```", 1)[0].strip()
            try:
                parsed = json.loads(s)
                if isinstance(parsed, dict):
                    return parsed, envelope
            except json.JSONDecodeError:
                pass
    # Direct structured object
    if envelope.get("type") != "result" and "status" not in envelope:
        return envelope, {}
    raise UnreadableError("model reply did not contain a JSON object")


def _default_cli_runner(
    provider: str,
    model: str,
    effort: str,
    schema: dict[str, Any],
    prompt: str,
    cap_usd: float,
    timeout_sec: int,
) -> RawLLMResult:
    schema_json = json.dumps(schema)
    if provider == "claude":
        cmd = [
            "claude",
            "-p",
            "--output-format", "json",
            "--json-schema", schema_json,
            "--max-budget-usd", f"{cap_usd:.2f}",
            "--tools", "",
        ]
        if model:
            cmd.extend(["--model", model])
        stdin_payload = prompt
    elif provider == "gemini":
        cmd = [
            "agy",
            "--input-format", "stream-json",
            "--output-format", "stream-json",
            "--json-schema", schema_json,
            "--effort", effort,
            "--disable-slash-commands",
            "--settings", _AGY_LOCKDOWN_SETTINGS,
        ]
        if model:
            cmd.extend(["--model", model])
        stdin_payload = json.dumps({"event": "user", "message": {"content": prompt}}) + "\n"
    else:
        raise NotStartedError(f"unsupported provider: {provider!r}")

    # Run from a clean empty temp directory so no project hooks or CLAUDE.md interfere
    clean_env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDECODE", "ENGRAM_"))}
    with tempfile.TemporaryDirectory(prefix="engram-llm-") as empty_cwd:
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                cwd=empty_cwd,
                env=clean_env,
                start_new_session=True,
            )
        except FileNotFoundError as exc:
            raise NotStartedError(f"{cmd[0]} CLI not found on PATH") from exc
        except OSError as exc:
            raise NotStartedError(f"failed to start {cmd[0]}: {exc}") from exc

        try:
            stdout, stderr = proc.communicate(input=stdin_payload, timeout=timeout_sec)
        except subprocess.TimeoutExpired as exc:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except OSError:
                proc.kill()
            proc.communicate()
            raise TimedOutError(f"{provider} call timed out after {timeout_sec}s") from exc

    if proc.returncode != 0:
        raise _classify_cli_error(stderr, stdout, proc.returncode)

    data, env_meta = _extract_json_payload(stdout)
    usage = env_meta.get("usage") if isinstance(env_meta.get("usage"), dict) else {}
    return RawLLMResult(
        data=data,
        tokens_in=int(usage.get("input_tokens") or 0),
        tokens_out=int(usage.get("output_tokens") or 0),
        cache_read=int(usage.get("cache_read_input_tokens") or usage.get("cache_read_tokens") or 0),
        usd=float(env_meta.get("total_cost_usd") or env_meta.get("cost_usd") or 0.0),
        provider=provider,
        model=model or "default",
    )


# ---------------------------------------------------------------------------
# LLMGateway
# ---------------------------------------------------------------------------


class LLMGateway:
    """Single gateway for all frontier model calls with schema validation, fallback, and spend logging."""

    def __init__(
        self,
        cfg: LLMConfig,
        state: StateDB,
        *,
        runner: RunnerFn | None = None,
        job: str = "capture",
        run_id: str | None = None,
    ) -> None:
        self.cfg = cfg
        self.state = state
        self.runner = runner or _default_cli_runner
        self.job = job
        self.run_id = run_id or uuid.uuid4().hex[:12]

    def ask_structured(
        self,
        prompt: str,
        response_model: type[T],
        *,
        domain: str,
        stage: str,
        effort: str | None = None,
    ) -> T:
        if self.state.weekly_spend() >= self.cfg.weekly_cap_usd:
            raise BudgetExceededError(f"weekly spend cap ${self.cfg.weekly_cap_usd:.2f} reached")

        schema = response_model.model_json_schema()
        providers = [(self.cfg.provider, self.cfg.model)]
        if self.cfg.fallback_provider:
            fb_model = self.cfg.fallback_model or (
                self.cfg.model if self.cfg.fallback_provider == self.cfg.provider else ""
            )
            providers.append((self.cfg.fallback_provider, fb_model))

        last_err: Exception | None = None
        for provider, model in providers:
            recorded_model = model or "default"
            t0 = time.monotonic()
            try:
                raw = self.runner(
                    provider,
                    model,
                    effort or self.cfg.effort,
                    schema,
                    prompt,
                    self.cfg.call_cap_usd,
                    self.cfg.timeout_sec,
                )
                parsed = response_model.model_validate(raw.data)
                self.state.record_spend(
                    job=self.job,
                    run_id=self.run_id,
                    domain=domain,
                    stage=stage,
                    provider=provider,
                    model=raw.model or recorded_model,
                    tokens_in=raw.tokens_in,
                    tokens_out=raw.tokens_out,
                    cache_read=raw.cache_read,
                    usd=raw.usd,
                    ok=True,
                    seconds=round(time.monotonic() - t0, 2),
                )
                return parsed
            except OutageError as exc:
                self.state.record_spend(
                    job=self.job,
                    run_id=self.run_id,
                    domain=domain,
                    stage=stage,
                    provider=provider,
                    model=recorded_model,
                    usd=0.0,
                    ok=False,
                    seconds=round(time.monotonic() - t0, 2),
                )
                last_err = exc
                continue
            except ValidationError as exc:
                self.state.record_spend(
                    job=self.job,
                    run_id=self.run_id,
                    domain=domain,
                    stage=stage,
                    provider=provider,
                    model=recorded_model,
                    usd=self.cfg.call_cap_usd,
                    ok=False,
                    seconds=round(time.monotonic() - t0, 2),
                )
                raise UnreadableError(f"schema validation failed: {exc}") from exc
            except TimedOutError as exc:
                self.state.record_spend(
                    job=self.job,
                    run_id=self.run_id,
                    domain=domain,
                    stage=stage,
                    provider=provider,
                    model=recorded_model,
                    usd=self.cfg.call_cap_usd,
                    ok=False,
                    seconds=round(time.monotonic() - t0, 2),
                )
                raise exc
            except LLMError:
                raise
        assert last_err is not None
        raise last_err


def input_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
