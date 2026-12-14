"""Tests for Claude Code and Gemini/Antigravity session readers."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from engram.config import DomainConfig, FilingConfig, HostConfig, HostDomainEntry, SessionsConfig
from engram.sessions import read_all_sessions


@pytest.mark.fast
def test_claude_session_reader_rewind_dedup_and_ask_question(tmp_path: Path) -> None:
    repo = tmp_path / "notes"
    repo.mkdir()
    croot = tmp_path / "claude_projects" / "-tmp-notes"
    croot.mkdir(parents=True)

    # Includes a rewound branch (u2a abandoned, u2b kept), repeated "yeah" with assistant between,
    # and an AskUserQuestion answer.
    lines = [
        {"uuid": "u1", "parentUuid": None, "type": "user", "cwd": str(repo), "timestamp": "2026-11-11T10:00:00Z", "message": {"content": "yeah"}},
        {"uuid": "a1", "parentUuid": "u1", "type": "assistant", "cwd": str(repo), "timestamp": "2026-11-11T10:01:00Z", "message": {"content": [{"type": "text", "text": "Did you start it?"}]}},
        # Rewound branch (should be dropped)
        {"uuid": "u2a", "parentUuid": "a1", "type": "user", "cwd": str(repo), "timestamp": "2026-11-11T10:02:00Z", "message": {"content": "wrong retracted answer"}},
        # Surviving branch
        {"uuid": "u2b", "parentUuid": "a1", "type": "user", "cwd": str(repo), "timestamp": "2026-11-11T10:03:00Z", "message": {"content": "yeah"}},
        {"uuid": "a2", "parentUuid": "u2b", "type": "assistant", "cwd": str(repo), "timestamp": "2026-11-11T10:04:00Z", "message": {"content": [{"type": "tool_use", "id": "q1", "name": "AskUserQuestion", "input": {"questions": [{"question": "Which option?"}]}}]}},
        {"uuid": "u3", "parentUuid": "a2", "type": "user", "cwd": str(repo), "timestamp": "2026-11-11T10:05:00Z", "message": {"content": [{"type": "tool_result", "tool_use_id": "q1", "content": "ok"}]}, "toolUseResult": {"answers": {"0": "Option B"}}},
    ]
    (croot / "sess-1.jsonl").write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")

    host = HostConfig(
        owner="Sam",
        sessions=SessionsConfig(enabled=["claude"], claude_roots=[str(tmp_path / "claude_projects")]),
        domains={"notes": HostDomainEntry(path=str(repo))},
    )
    sessions = read_all_sessions(host, domain="notes")
    assert len(sessions) == 1
    owner_turns = [t for t in sessions[0].turns if t.speaker == "owner"]
    assert [t.text for t in owner_turns] == ["yeah", "yeah", "Option B"]
    assert owner_turns[2].answering == "Which option?"
    assert all("retracted" not in t.text for t in sessions[0].turns)


@pytest.mark.fast
def test_gemini_antigravity_session_reader_and_filtering(tmp_path: Path) -> None:
    repo = tmp_path / "inner"
    repo.mkdir()
    ag_root = tmp_path / "ag"
    ag_root.mkdir()

    db = ag_root / "conversation_summaries.db"
    con = sqlite3.connect(db)
    con.execute(
        """CREATE TABLE conversation_summaries (
            conversation_id TEXT PRIMARY KEY,
            workspace_uris TEXT NOT NULL,
            nesting_depth INTEGER NOT NULL DEFAULT 0,
            parent_conversation_id TEXT NOT NULL DEFAULT '',
            last_modified_time TEXT NOT NULL
        )"""
    )
    con.execute(
        "INSERT INTO conversation_summaries VALUES (?, ?, 0, '', ?)",
        ("conv-top", json.dumps([repo.as_uri()]), "2026-12-06 18:00:00+00:00"),
    )
    con.execute(
        "INSERT INTO conversation_summaries VALUES (?, ?, 1, 'conv-top', ?)",
        ("conv-sub", json.dumps([repo.as_uri()]), "2026-12-06 18:05:00+00:00"),
    )
    con.commit()
    con.close()

    for cid, user_msg in [
        ("conv-top", "<t3_code_instructions>ignored</t3_code_instructions>\n<user_request>I felt much calmer today.</user_request>"),
        ("conv-sub", "subagent message that must be ignored"),
    ]:
        tdir = ag_root / "brain" / cid / ".system_generated" / "logs"
        tdir.mkdir(parents=True)
        rows = [
            {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-06T17:00:00Z", "content": user_msg},
            {"step_index": 1, "type": "SYSTEM_MESSAGE", "created_at": "2026-12-06T17:00:01Z", "content": "sys"},
            {"step_index": 2, "type": "PLANNER_RESPONSE", "created_at": "2026-12-06T17:00:05Z", "content": "What helped you feel calmer?"},
            {"step_index": 3, "type": "USER_INPUT", "created_at": "2026-12-06T21:00:00Z", "content": "Taking a walk after lunch."},
        ]
        (tdir / "transcript.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    host = HostConfig(
        owner="Sam",
        sessions=SessionsConfig(enabled=["gemini"], gemini_roots=[str(ag_root)]),
        domains={"inner": HostDomainEntry(path=str(repo))},
    )
    sessions = read_all_sessions(host, domain="inner")
    assert len(sessions) == 1
    s = sessions[0]
    assert s.id == "conv-top"
    assert s.provider == "gemini"
    owner_turns = [t for t in s.turns if t.speaker == "owner"]
    assert [t.text for t in owner_turns] == ["I felt much calmer today.", "Taking a walk after lunch."]
    assert owner_turns[1].answering == "What helped you feel calmer?"

    # Split by 180-min pause yields 2 distinct sessions (4 hours apart)
    groups = s.split_by_pause(180)
    assert len(groups) == 2

    # Start date & exclude filtering
    dcfg = DomainConfig(name="inner", filing=FilingConfig(sessions_exclude=["conv-top"]))
    assert read_all_sessions(host, domain="inner", domain_cfg=dcfg) == []

    # Go zero-value timestamp never raises OverflowError in negative UTC offsets
    from engram.sessions import _parse_ts

    assert _parse_ts("0001-01-01 00:00:00+00:00").year >= 2020


@pytest.mark.fast
def test_clean_user_text_strips_t3_context_handoff_and_side_chat() -> None:
    from engram.sessions import _clean_user_text

    ag_handoff = (
        "<USER_REQUEST>\n"
        "<t3_code_instructions>rules</t3_code_instructions>\n"
        "<user_request>\n"
        "Context handoff (full_thread_summary):\n"
        "Provider context handoff. Thread: abc. Covered app runs: 1-3.\n\n"
        "[Historical user; ...]\nI tried 20mg yesterday.\n\n"
        "[Historical assistant; ...]\nConsider raising to 40mg next week.\n\n"
        "User message:\n"
        "What about side effects?\n"
        "</user_request><runtime_info>info</runtime_info>\n"
        "</USER_REQUEST>"
    )
    assert _clean_user_text(ag_handoff) == "What about side effects?"

    claude_handoff = (
        "Context handoff (full_thread_summary):\n"
        "Provider context handoff. Thread: def.\n\n"
        "[Historical assistant; ...]\nEarlier reply.\n\n"
        "User message:\n"
        "Continue from here"
    )
    assert _clean_user_text(claude_handoff) == "Continue from here"

    side_chat = (
        "You are in a side chat beside the main thread. The main thread may still be running.\n\n"
        "User message:\n"
        "Quick question about this."
    )
    assert _clean_user_text(side_chat) == "Quick question about this."

    normal = "Plain message with\n\nUser message:\nquoted inside."
    assert _clean_user_text(normal) == normal
