"""Concrete session readers for Claude Code and Gemini/Antigravity.

Reads sessions strictly read-only from:
1. Claude Code (`~/.claude/projects/*/*.jsonl`, plus configured roots).
2. Gemini / Antigravity (`conversation_summaries.db` + `brain/<id>/.system_generated/logs/transcript.jsonl`).

Normalizes both into `Session(id, provider, domain, workspace, turns, updated_at)`.
"""

from __future__ import annotations

import json
import re
import sqlite3
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal
from urllib.parse import unquote, urlparse

from engram.config import DomainConfig, HostConfig

AGENT_OPENER_RE = re.compile(
    r"^(?:Act as the [a-z0-9 _-]+ sub-?agent for this task\.|"
    r"You are (?:the lead of|executor |an autonomous )|"
    r"\[T3 Code: the agent in T3 thread )",
    re.I,
)
WRAPPER_USER_REQ_RE = re.compile(r"<user_request>\s*(.*?)\s*</user_request>", re.S)
WRAPPER_STRIP_RE = re.compile(r"<t3_code_instructions>.*?</t3_code_instructions>|<runtime_info>.*?</runtime_info>", re.S)
HANDOFF_PREFIX_RE = re.compile(
    r"^(?:Context handoff \([^)]+\):|You are in a side chat beside the main thread\.).*\r?\n\r?\nUser message:\r?\n",
    re.S,
)


@dataclass(frozen=True)
class Turn:
    index: int
    speaker: Literal["owner", "assistant"]
    text: str
    timestamp: datetime
    answering: str = ""

    @property
    def day(self) -> str:
        return self.timestamp.astimezone().date().isoformat()


@dataclass(frozen=True)
class Session:
    id: str
    provider: Literal["claude", "gemini"]
    domain: str
    workspace: Path
    source_path: Path
    turns: tuple[Turn, ...]
    updated_at: datetime
    size_bytes: int

    @property
    def last_turn_at(self) -> datetime:
        return self.turns[-1].timestamp if self.turns else self.updated_at

    def split_by_pause(self, pause_minutes: int) -> list[list[Turn]]:
        """Split a conversation into distinct sessions at silences >= `pause_minutes`."""
        if not self.turns:
            return []
        groups: list[list[Turn]] = [[self.turns[0]]]
        for prev, cur in zip(self.turns, self.turns[1:]):
            gap_min = (cur.timestamp - prev.timestamp).total_seconds() / 60.0
            if gap_min >= pause_minutes:
                groups.append([cur])
            else:
                groups[-1].append(cur)
        return groups


def _parse_ts(raw: Any, *, fallback: datetime | None = None) -> datetime:
    default = fallback or datetime.now(timezone.utc).astimezone()
    if not raw:
        return default
    s = str(raw).strip()
    if s.startswith("0001-01-01"):
        return default
    # Handle trailing Z or nanoseconds from Go/Antigravity timestamps
    s = s.replace("Z", "+00:00").replace(" ", "T")
    m = re.match(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(\.\d+)?([+-]\d{2}:\d{2})?$", s)
    if m:
        frac = (m.group(2) or "")[:7]  # trim nanoseconds to microseconds
        tz = m.group(3) or "+00:00"
        s = f"{m.group(1)}{frac}{tz}"
    try:
        dt = datetime.fromisoformat(s)
        return dt.astimezone() if dt.tzinfo else dt.replace(tzinfo=timezone.utc).astimezone()
    except (ValueError, OverflowError):
        return default


def _clean_user_text(raw: str) -> str:
    text = raw.strip()
    m = WRAPPER_USER_REQ_RE.search(text)
    if m:
        text = m.group(1).strip()
    text = WRAPPER_STRIP_RE.sub("", text).strip()
    text = HANDOFF_PREFIX_RE.sub("", text, count=1).strip()
    return text


def _is_agent_session(first_user_text: str) -> bool:
    return bool(AGENT_OPENER_RE.match(first_user_text.strip()))


from functools import lru_cache


@lru_cache(maxsize=512)
def _resolve_worktree_root(ws: Path) -> Path:
    if not ws.exists():
        return ws
    git_file = ws / ".git"
    if git_file.is_file():
        try:
            res = subprocess.run(
                ["git", "-C", str(ws), "rev-parse", "--git-common-dir"],
                capture_output=True,
                text=True,
                timeout=2,
            )
            if res.returncode == 0:
                common = Path(res.stdout.strip())
                if not common.is_absolute():
                    common = (ws / common).resolve()
                return common.parent if common.name == ".git" else common
        except (OSError, subprocess.SubprocessError):
            pass
    return ws


def classify_workspace(workspace: Path, host_cfg: HostConfig) -> str:
    """Assign a workspace path to the strictest matching configured domain, or 'general'."""
    ws = _resolve_worktree_root(workspace.expanduser().resolve())
    ws_str = str(ws)
    best: tuple[int, str] | None = None
    for name, entry in host_cfg.domains.items():
        if not entry.enabled:
            continue
        rp = entry.resolved_path
        if ws == rp or rp in ws.parents:
            depth = len(rp.parts)
            if best is None or depth > best[0]:
                best = (depth, name)
            continue
        for pat in entry.sessions_from:
            if pat and pat in ws_str:
                return name
    return best[1] if best else "general"


# ---------------------------------------------------------------------------
# Claude Code Reader (~/.claude/projects/*/*.jsonl)
# ---------------------------------------------------------------------------


def default_claude_roots() -> list[Path]:
    p = Path.home() / ".claude" / "projects"
    return [p] if p.is_dir() else []


def parse_claude_session_file(path: Path, host_cfg: HostConfig, *, target_domain: str | None = None) -> Session | None:
    """Parse one Claude Code JSONL transcript, pruning rewound branches and extracting AskUserQuestion answers."""
    try:
        stat = path.stat()
        if target_domain is not None:
            # Fast-path: peek at first cwd line before parsing multi-MB transcripts for other domains
            peek_cwd: Path | None = None
            with path.open("r", encoding="utf-8", errors="replace") as fh:
                for _ in range(30):
                    raw_ln = fh.readline()
                    if not raw_ln:
                        break
                    if '"cwd"' not in raw_ln:
                        continue
                    try:
                        obj = json.loads(raw_ln)
                        if isinstance(obj, dict) and obj.get("cwd"):
                            peek_cwd = Path(str(obj["cwd"]))
                            break
                    except json.JSONDecodeError:
                        continue
            if peek_cwd is None or classify_workspace(peek_cwd, host_cfg) != target_domain:
                return None
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None

    events: list[dict[str, Any]] = []
    cwd: Path | None = None
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        if obj.get("isSidechain") or obj.get("type") == "summary":
            continue
        if cwd is None and obj.get("cwd"):
            cwd = Path(str(obj["cwd"]))
        events.append(obj)

    if not events or cwd is None:
        return None

    # Prune rewound branches: follow parentUuid chain from the final message back to root if present
    by_uuid = {str(e["uuid"]): e for e in events if e.get("uuid")}
    if by_uuid:
        leaf = next((e for e in reversed(events) if e.get("uuid") and e.get("type") in ("user", "assistant")), None)
        if leaf is not None:
            on_branch: set[str] = set()
            cur: dict[str, Any] | None = leaf
            while cur and cur.get("uuid") and str(cur["uuid"]) not in on_branch:
                uid = str(cur["uuid"])
                on_branch.add(uid)
                parent_id = cur.get("parentUuid")
                cur = by_uuid.get(str(parent_id)) if parent_id else None
            events = [e for e in events if not e.get("uuid") or str(e["uuid"]) in on_branch]

    turns: list[Turn] = []
    last_assistant = ""
    pending_questions: dict[str, str] = {}  # tool_use_id -> question text
    last_owner_text: str | None = None

    for idx, ev in enumerate(events):
        etype = ev.get("type")
        msg = ev.get("message") if isinstance(ev.get("message"), dict) else {}
        content = msg.get("content")
        ts = _parse_ts(ev.get("timestamp"))

        if etype == "assistant":
            texts: list[str] = []
            if isinstance(content, str):
                texts.append(content)
            elif isinstance(content, list):
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    if block.get("type") == "text" and block.get("text"):
                        texts.append(str(block["text"]))
                    elif block.get("type") == "tool_use" and block.get("name") == "AskUserQuestion":
                        tid = str(block.get("id") or "")
                        qs = block.get("input", {}).get("questions") or []
                        q_text = "\n".join(str(q.get("question") or "") for q in qs if isinstance(q, dict))
                        if tid and q_text:
                            pending_questions[tid] = q_text
            joined = "\n".join(t.strip() for t in texts if t.strip()).strip()
            if joined:
                turns.append(Turn(index=idx, speaker="assistant", text=joined, timestamp=ts))
                last_assistant = joined
                last_owner_text = None

        elif etype == "user":
            if ev.get("isMeta"):
                continue
            user_texts: list[str] = []
            answering_override = ""
            if isinstance(content, str):
                user_texts.append(content)
            elif isinstance(content, list):
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    if block.get("type") == "text" and block.get("text"):
                        user_texts.append(str(block["text"]))
                    elif block.get("type") == "tool_result":
                        tid = str(block.get("tool_use_id") or "")
                        if tid in pending_questions:
                            ans = ev.get("toolUseResult", {})
                            if isinstance(ans, dict) and isinstance(ans.get("answers"), dict):
                                vals = [str(v) for v in ans["answers"].values() if str(v).strip()]
                                if vals:
                                    user_texts.append("; ".join(vals))
                                    answering_override = pending_questions[tid]
            cleaned = _clean_user_text("\n".join(user_texts))
            if not cleaned:
                continue
            # Drop true back-to-back retry (identical message with no assistant reply in between)
            if last_owner_text is not None and cleaned == last_owner_text:
                if turns and turns[-1].speaker == "owner":
                    turns[-1] = Turn(index=idx, speaker="owner", text=cleaned, timestamp=ts, answering=answering_override or last_assistant)
                continue
            turns.append(Turn(index=idx, speaker="owner", text=cleaned, timestamp=ts, answering=answering_override or last_assistant))
            last_owner_text = cleaned

    owner_turns = [t for t in turns if t.speaker == "owner"]
    if not owner_turns or _is_agent_session(owner_turns[0].text):
        return None

    domain = classify_workspace(cwd, host_cfg)
    updated_at = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).astimezone()
    return Session(
        id=path.stem,
        provider="claude",
        domain=domain,
        workspace=cwd,
        source_path=path,
        turns=tuple(turns),
        updated_at=updated_at,
        size_bytes=stat.st_size,
    )


def read_claude_sessions(host_cfg: HostConfig, *, target_domain: str | None = None) -> list[Session]:
    roots = [Path(r).expanduser().resolve() for r in host_cfg.sessions.claude_roots] or default_claude_roots()
    out: list[Session] = []
    for root in roots:
        if not root.is_dir():
            continue
        for jf in sorted(root.rglob("*.jsonl")):
            if "subagents" in jf.parts:
                continue
            sess = parse_claude_session_file(jf, host_cfg, target_domain=target_domain)
            if sess:
                out.append(sess)
    return out


# ---------------------------------------------------------------------------
# Gemini / Antigravity Reader
# ---------------------------------------------------------------------------


def default_gemini_roots() -> list[Path]:
    roots: list[Path] = []
    cli_root = Path.home() / ".gemini" / "antigravity-cli"
    if cli_root.is_dir():
        roots.append(cli_root)
    t3_ag = Path.home() / ".t3" / "userdata" / "providers" / "antigravity"
    if t3_ag.is_dir():
        for db in sorted(t3_ag.glob("*/antigravity-acp/conversation_summaries.db")):
            roots.append(db.parent)
    return roots


def _uri_to_path(uri: str) -> Path | None:
    if not uri:
        return None
    if uri.startswith("file://"):
        parsed = urlparse(uri)
        return Path(unquote(parsed.path))
    return Path(uri).expanduser()


def _load_antigravity_transcript(transcript_path: Path) -> list[dict[str, Any]]:
    full_path = transcript_path.with_name("transcript_full.jsonl")
    full_lines: list[str] | None = None
    rows: list[dict[str, Any]] = []
    for lineno, line in enumerate(transcript_path.read_text(encoding="utf-8", errors="replace").splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and obj.get("truncated_fields") and full_path.is_file():
            if full_lines is None:
                full_lines = full_path.read_text(encoding="utf-8", errors="replace").splitlines()
            if lineno < len(full_lines):
                try:
                    obj = json.loads(full_lines[lineno])
                except json.JSONDecodeError:
                    pass
        if isinstance(obj, dict):
            rows.append(obj)
    return rows


def read_gemini_sessions(host_cfg: HostConfig, *, target_domain: str | None = None) -> list[Session]:
    """Read top-level Gemini / Antigravity sessions via conversation_summaries.db + transcript.jsonl."""
    roots = [Path(r).expanduser().resolve() for r in host_cfg.sessions.gemini_roots] or default_gemini_roots()
    out: list[Session] = []
    seen_ids: set[str] = set()

    for root in roots:
        db_path = root / "conversation_summaries.db"
        if not db_path.is_file():
            continue
        try:
            con = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
            con.row_factory = sqlite3.Row
            rows = con.execute(
                """SELECT conversation_id, workspace_uris, nesting_depth, parent_conversation_id, last_modified_time
                   FROM conversation_summaries
                   WHERE nesting_depth = 0 AND (parent_conversation_id IS NULL OR parent_conversation_id = '')"""
            ).fetchall()
            con.close()
        except sqlite3.Error:
            continue

        for meta in rows:
            cid = str(meta["conversation_id"])
            if cid in seen_ids:
                continue
            try:
                ws_list = json.loads(meta["workspace_uris"] or "[]")
            except json.JSONDecodeError:
                ws_list = []
            ws = _uri_to_path(ws_list[0]) if ws_list else None
            if ws is None:
                continue
            domain = classify_workspace(ws, host_cfg)
            if target_domain is not None and domain != target_domain:
                continue
            transcript = root / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
            if not transcript.is_file():
                continue

            events = _load_antigravity_transcript(transcript)
            turns: list[Turn] = []
            last_assistant = ""
            last_owner_text: str | None = None

            for ev in events:
                etype = ev.get("type")
                content = ev.get("content")
                if not isinstance(content, str) or not content.strip():
                    continue
                idx = int(ev.get("step_index") or len(turns))
                ts = _parse_ts(ev.get("created_at"))
                if etype == "USER_INPUT":
                    cleaned = _clean_user_text(content)
                    if not cleaned:
                        continue
                    if last_owner_text is not None and cleaned == last_owner_text:
                        if turns and turns[-1].speaker == "owner":
                            turns[-1] = Turn(index=idx, speaker="owner", text=cleaned, timestamp=ts, answering=last_assistant)
                        continue
                    turns.append(Turn(index=idx, speaker="owner", text=cleaned, timestamp=ts, answering=last_assistant))
                    last_owner_text = cleaned
                elif etype == "PLANNER_RESPONSE":
                    text = content.strip()
                    turns.append(Turn(index=idx, speaker="assistant", text=text, timestamp=ts))
                    last_assistant = text
                    last_owner_text = None

            owner_turns = [t for t in turns if t.speaker == "owner"]
            if not owner_turns or _is_agent_session(owner_turns[0].text):
                continue

            stat = transcript.stat()
            mtime = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).astimezone()
            seen_ids.add(cid)
            out.append(
                Session(
                    id=cid,
                    provider="gemini",
                    domain=classify_workspace(ws, host_cfg),
                    workspace=ws,
                    source_path=transcript,
                    turns=tuple(turns),
                    updated_at=_parse_ts(meta["last_modified_time"], fallback=mtime),
                    size_bytes=stat.st_size,
                )
            )
    return out


def read_all_sessions(host_cfg: HostConfig, *, domain: str | None = None, domain_cfg: DomainConfig | None = None) -> list[Session]:
    """Read all sessions across enabled providers (Claude and Gemini), applying domain start/exclude rules."""
    sessions: list[Session] = []
    if "claude" in host_cfg.sessions.enabled:
        sessions.extend(read_claude_sessions(host_cfg, target_domain=domain))
    if "gemini" in host_cfg.sessions.enabled:
        sessions.extend(read_gemini_sessions(host_cfg, target_domain=domain))

    if domain is not None:
        sessions = [s for s in sessions if s.domain == domain]

    if domain_cfg is not None:
        excluded = set(domain_cfg.filing.sessions_exclude)
        start_day = domain_cfg.filing.sessions_start
        filtered: list[Session] = []
        for s in sessions:
            if s.id in excluded:
                continue
            if start_day:
                kept_turns = tuple(t for t in s.turns if t.day >= start_day)
                if not any(t.speaker == "owner" for t in kept_turns):
                    continue
                s = Session(
                    id=s.id,
                    provider=s.provider,
                    domain=s.domain,
                    workspace=s.workspace,
                    source_path=s.source_path,
                    turns=kept_turns,
                    updated_at=s.updated_at,
                    size_bytes=s.size_bytes,
                )
            filtered.append(s)
        sessions = filtered

    sessions.sort(key=lambda s: s.updated_at)
    return sessions
