"""Tests for frontier LLM gateway, provenance guards, background ingest, notes, suggestions, and compiled wiki."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from engram.config import (
    BeliefsConfig,
    DomainConfig,
    EmbeddingsConfig,
    FilingConfig,
    HostConfig,
    HostDomainEntry,
    LLMConfig,
    NotesConfig,
    NoteSectionConfig,
    SessionsConfig,
    StoreConfig,
    TheoryConfig,
    TheoryKindConfig,
    ThreadsConfig,
    WikiConfig,
)
from engram.index import HybridIndex
from engram.ingest import run_capture_all
from engram.llm import (
    LLMError,
    LLMGateway,
    LoggedOutError,
    RawLLMResult,
    StateDB,
    UnreadableError,
    UsageLimitError,
    _classify_cli_error,
    _default_cli_runner,
    _extract_json_payload,
)
from engram.store import RecordStore
from engram.wiki import add_source, compile_source_entry


def _init_git(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo), "init", "-q", "-b", "main"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)


@pytest.mark.fast
def test_llm_gateway_fallback_spend_and_parking(tmp_path: Path) -> None:
    calls: list[str] = []

    def fake_runner(provider, model, effort, schema, prompt, cap, timeout):
        calls.append(provider)
        if provider == "claude":
            raise UsageLimitError("rate limited")
        return RawLLMResult(data={"confirmed": True, "reason": "ok"}, tokens_in=100, tokens_out=20, usd=0.05, provider=provider, model=model)

    from engram.ingest import SweepConfirmOutput

    with StateDB(tmp_path) as state:
        gw = LLMGateway(
            LLMConfig(provider="claude", model="opus", fallback_provider="gemini", fallback_model="gemini-pro"),
            state,
            runner=fake_runner,
        )
        res = gw.ask_structured("check", SweepConfirmOutput, domain="demo", stage="sweep_confirm")
        assert res.confirmed is True
        assert calls == ["claude", "gemini"]
        assert state.weekly_spend() == pytest.approx(0.05)

        # Two-strike parking
        assert not state.is_parked("demo", "session", "s1", "h1")
        state.record_failure("demo", "session", "s1", "h1", "err1")
        assert not state.is_parked("demo", "session", "s1", "h1")
        state.record_failure("demo", "session", "s1", "h1", "err2")
        assert state.is_parked("demo", "session", "s1", "h1")
        # Changing input hash automatically unparks
        assert not state.is_parked("demo", "session", "s1", "h2")


@pytest.mark.fast
def test_cli_error_extraction_and_agy_stream_json_runner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # 1. Claude auth expiry JSON envelope -> LoggedOutError with clean message (not raw JSON)
    claude_auth_json = json.dumps(
        {
            "duration_api_ms": 0,
            "stop_reason": "stop_sequence",
            "total_cost_usd": 0,
            "usage": {"input_tokens": 0, "output_tokens": 0},
            "is_error": True,
            "type": "result",
            "result": (
                "Failed to authenticate: this login reached its time limit and cannot be renewed. "
                "Run `claude auth login` to sign in again, or use `claude setup-token`."
            ),
        }
    )
    err = _classify_cli_error("", claude_auth_json, 1)
    assert isinstance(err, LoggedOutError)
    assert str(err).startswith("Failed to authenticate:")
    assert "duration_api_ms" not in str(err)

    # 2. agy stream-json NDJSON error envelope -> clean error classification
    agy_err_ndjson = "\n".join(
        [
            json.dumps({"event": "init", "conversation_id": "c1"}),
            json.dumps(
                {
                    "event": "result",
                    "result": {"status": "ERROR", "error": "RESOURCE_EXHAUSTED: quota exceeded"},
                }
            ),
        ]
    )
    err2 = _classify_cli_error("error: RESOURCE_EXHAUSTED: quota exceeded", agy_err_ndjson, 1)
    assert isinstance(err2, UsageLimitError)
    assert "quota exceeded" in str(err2)

    # Exit-0 error envelope is still classified, not treated as UnreadableError
    with pytest.raises(LoggedOutError):
        _extract_json_payload(claude_auth_json)

    # 3. agy stream-json success envelope extracts structured_output and cache_read_tokens
    agy_ok_ndjson = "\n".join(
        [
            json.dumps({"event": "init", "conversation_id": "c2"}),
            json.dumps({"event": "step_update", "step_update": {"step_type": "agent_response"}}),
            json.dumps(
                {
                    "event": "result",
                    "result": {
                        "status": "SUCCESS",
                        "response": '{"confirmed":true,"reason":"ok"}\n',
                        "structured_output": {"confirmed": True, "reason": "ok"},
                        "usage": {"input_tokens": 120, "output_tokens": 15, "cache_read_tokens": 80},
                    },
                }
            ),
        ]
    )
    data, meta = _extract_json_payload(agy_ok_ndjson)
    assert data == {"confirmed": True, "reason": "ok"}
    assert meta["usage"]["cache_read_tokens"] == 80

    # 4. End-to-end _default_cli_runner fallback: claude auth expiry -> agy stream-json (no --model opus)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    capture_file = tmp_path / "agy_invoked.json"
    fake_claude = bin_dir / "claude"
    fake_claude.write_text(
        f"#!/bin/sh\nprintf '%s\\n' {shlex.quote(claude_auth_json)}\nexit 1\n",
        encoding="utf-8",
    )
    fake_claude.chmod(0o755)
    fake_agy = bin_dir / "agy"
    fake_agy.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        f"open({str(capture_file)!r}, 'w').write(json.dumps({{'argv': sys.argv[1:], 'stdin': sys.stdin.read()}}))\n"
        f"print({agy_ok_ndjson!r})\n",
        encoding="utf-8",
    )
    fake_agy.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ.get('PATH', '')}")

    from engram.ingest import SweepConfirmOutput

    with StateDB(tmp_path / "state") as state:
        gw = LLMGateway(
            LLMConfig(provider="claude", model="opus", fallback_provider="gemini"),
            state,
            runner=_default_cli_runner,
        )
        res = gw.ask_structured("check prompt", SweepConfirmOutput, domain="demo", stage="sweep_confirm")
        assert res.confirmed is True
        recorded = json.loads(capture_file.read_text(encoding="utf-8"))
        assert "--input-format" in recorded["argv"]
        assert "stream-json" in recorded["argv"]
        assert "--model" not in recorded["argv"]
        assert "-p" not in recorded["argv"]
        assert json.loads(recorded["stdin"]) == {"event": "user", "message": {"content": "check prompt"}}


@pytest.mark.fast
def test_capture_provenance_guards_notes_and_suggestions(tmp_path: Path) -> None:
    repo = tmp_path / "inner"
    _init_git(repo)
    (repo / ".engram").mkdir()
    (repo / ".engram" / "domain.toml").write_text(
        """
name = "inner"
[store]
mode = "managed"
commit = true
push = false

[filing]
enabled = true
kinds = ["observation", "stated-belief"]
session_pause_min = 30
summaries = true

[threads]
create = ["theme"]

[theory]
enabled = true
suggestions_enabled = true
[theory.kinds.belief]
folder = "theory/beliefs"
[theory.kinds.part]
folder = "theory/parts"

[notes]
folder = "notes"
stopped = "where it was left"
[[notes.sections]]
name = "what brought"
by = ["owner"]
[[notes.sections]]
name = "where it was left"
by = ["owner", "guide_unanswered"]

[beliefs]
kind = "stated-belief"
belief_kind = "belief"
rel = "showed-up"
under_rel = "under"
""",
        encoding="utf-8",
    )

    # Create an idle Claude session (2 hours ago)
    croot = tmp_path / "claude" / "-tmp-inner"
    croot.mkdir(parents=True)
    t0 = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    t1 = (datetime.now(timezone.utc) - timedelta(hours=2) + timedelta(minutes=1)).isoformat()
    t2 = (datetime.now(timezone.utc) - timedelta(hours=2) + timedelta(minutes=2)).isoformat()
    t3 = (datetime.now(timezone.utc) - timedelta(hours=2) + timedelta(minutes=3)).isoformat()
    sess_lines = [
        {"uuid": "u1", "parentUuid": None, "type": "user", "cwd": str(repo), "timestamp": t0, "message": {"content": "Picked about 3 kg of apples and I go quiet around my dad."}},
        {"uuid": "a1", "parentUuid": "u1", "type": "assistant", "cwd": str(repo), "timestamp": t1, "message": {"content": [{"type": "text", "text": "A hunch: there is a scorekeeper part watching you. Is that shame?"}]}},
        {"uuid": "u2", "parentUuid": "a1", "type": "user", "cwd": str(repo), "timestamp": t2, "message": {"content": "yeah"}},
        {"uuid": "a2", "parentUuid": "u2", "type": "assistant", "cwd": str(repo), "timestamp": t3, "message": {"content": [{"type": "text", "text": "We can pick up that thread next time."}]}},
    ]
    (croot / "sess-inner.jsonl").write_text("\n".join(json.dumps(x) for x in sess_lines) + "\n", encoding="utf-8")

    def fake_runner(provider, model, effort, schema, prompt, cap, timeout):
        if "Extract only durable facts" in prompt:
            return RawLLMResult(
                data={
                    "working_session": True,
                    "facts": [
                        # Valid fact (grounded quote + number 3) + valid theme creation
                        {
                            "turn_index": 0,
                            "kind": "observation",
                            "title": "Picked 3 kg of apples",
                            "quote": "Picked about 3 kg of apples",
                            "date": datetime.now().date().isoformat(),
                            "create_thread_kind": "theme",
                            "create_thread_name": "quiet around my dad",
                        },
                        # Fabricated number (5 not in owner turn) -> MUST BE DROPPED
                        {
                            "turn_index": 0,
                            "kind": "observation",
                            "title": "Picked 5 kg of apples",
                            "quote": "Picked about 3 kg of apples",
                        },
                        # Fabricated quote -> MUST BE DROPPED
                        {
                            "turn_index": 0,
                            "kind": "observation",
                            "title": "Went skiing",
                            "quote": "went skiing yesterday",
                        },
                        # Short reply "yeah" proposed as stated-belief -> MUST downgrade & pair with question!
                        {
                            "turn_index": 2,
                            "kind": "stated-belief",
                            "title": "Feels shame",
                            "quote": "yeah",
                        },
                    ],
                    "note": {
                        "title": "Session on dad pattern",
                        "about": ["theme/quiet-around-my-dad"],
                        "sections": {
                            "what brought": [{"turn_index": 0, "speaker": "owner", "quote": "I go quiet around my dad"}],
                            "where it was left": [{"turn_index": 3, "speaker": "guide", "quote": "We can pick up that thread next time."}],
                        },
                    },
                    "suggestions": [
                        {
                            "turn_index": 1,
                            "kind": "part",
                            "id": "scorekeeper",
                            "title": "Scorekeeper part",
                            "quote": "there is a scorekeeper part watching you",
                        }
                    ],
                },
                usd=0.10,
            )
        return RawLLMResult(data={"verdicts": []}, usd=0.01)

    host = HostConfig(
        owner="Sam",
        data_dir=str(tmp_path / "data"),
        embeddings=EmbeddingsConfig(mode="off"),
        sessions=SessionsConfig(enabled=["claude"], claude_roots=[str(tmp_path / "claude")]),
        domains={"inner": HostDomainEntry(path=str(repo))},
    )
    res = run_capture_all(host, llm_runner=fake_runner)
    assert res["ok"] is True
    assert res["filed"] == 2  # valid apple fact + short-reply paired fact (fabricated 5kg and skiing dropped!)
    assert res["dropped"] == 2

    # Verify note written, suggestion labelled assistant-suggestion, short reply NOT a stated-belief
    assert list((repo / "notes").rglob("*.md"))
    sug_file = repo / "theory" / "parts" / "scorekeeper.md"
    assert sug_file.is_file()
    assert "by: assistant-suggestion" in sug_file.read_text(encoding="utf-8")

    entries, _ = RecordStore(repo, DomainConfig(name="inner")).read_entries()
    assert not any(e.kind == "stated-belief" for e in entries)
    short_entry = next(e for e in entries if "yeah" in e.body)
    assert "Is that shame?" in short_entry.title


@pytest.mark.fast
def test_compiled_wiki_intake_and_verbatim_guard(tmp_path: Path) -> None:
    repo = tmp_path / "blog"
    _init_git(repo)
    cfg = DomainConfig(
        name="blog",
        store=StoreConfig(mode="managed", commit=True, push=False),
        wiki=WikiConfig(pillars=["agency"], plain=["drafts/"]),
    )
    store = RecordStore(repo, cfg)
    entry = add_source(
        store,
        title="Agency Essay",
        text="True agency grows when feedback loops stay short and honest.",
        by="other:Author",
    )

    def fake_runner(provider, model, effort, schema, prompt, cap, timeout):
        return RawLLMResult(
            data={
                "source_summary": "Short feedback loops build agency.",
                "key_quotes": ["feedback loops stay short and honest", "fabricated quote not in text"],
                "concepts": [
                    {
                        "concept": "Feedback Loops",
                        "pillar": "agency",
                        "summary": "Short loops sharpen judgment.",
                        "quote": "feedback loops stay short and honest",
                        "position": "Short loops drive agency.",
                        "steelman": "Too-fast loops can cause overreaction.",
                    },
                    {
                        "concept": "Bad Concept",
                        "pillar": "agency",
                        "summary": "Should be dropped.",
                        "quote": "words that never appeared",
                    },
                ],
            },
            usd=0.04,
        )

    with StateDB(tmp_path / "data") as state:
        gw = LLMGateway(LLMConfig(), state, runner=fake_runner)
        out = compile_source_entry(entry, store, cfg, gw)
        assert out["concepts"] == ["Feedback Loops"]
        assert out["rejected_quotes"] == ["words that never appeared"]
        assert (repo / "wiki" / "concepts" / "Feedback Loops.md").is_file()
        assert not (repo / "wiki" / "concepts" / "Bad Concept.md").exists()
        assert "[[Feedback Loops]]" in (repo / "wiki" / "index.md").read_text(encoding="utf-8")
        assert "Unanswered steelman" in (repo / "wiki" / "open.md").read_text(encoding="utf-8")


@pytest.mark.fast
def test_same_run_repeat_sync_sweep_gating_and_budget_pause(tmp_path: Path) -> None:
    repo = tmp_path / "notes"
    _init_git(repo)
    (repo / ".engram").mkdir()
    (repo / ".engram" / "domain.toml").write_text(
        """
name = "notes"
[store]
mode = "managed"
commit = true
push = false

[filing]
enabled = true
kinds = ["observation"]
session_pause_min = 30
summaries = false

[theory]
enabled = true
sweep_schedule = "hourly"
[theory.kinds.hypothesis]
folder = "theory/hypotheses"
""",
        encoding="utf-8",
    )
    (repo / "theory" / "hypotheses").mkdir(parents=True)
    (repo / "theory" / "hypotheses" / "sleep.md").write_text(
        "---\nid: hypothesis/sleep\nkind: hypothesis\nshort: Late caffeine hurts sleep\nstatus: provisional\n---\nBody.\n",
        encoding="utf-8",
    )

    croot = tmp_path / "claude" / "-tmp-notes"
    croot.mkdir(parents=True)
    t0 = (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat()
    t1 = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    # Session 1 (older)
    (croot / "sess-1.jsonl").write_text(
        json.dumps({"uuid": "u1", "parentUuid": None, "type": "user", "cwd": str(repo), "timestamp": t0, "message": {"content": "Had espresso at 4pm and slept poorly."}}) + "\n",
        encoding="utf-8",
    )
    # Session 2 (newer, with a T3 context handoff + repeated fact)
    handoff_msg = (
        "Context handoff (full_thread_summary):\n"
        "[Historical assistant; ...]\nTake 500mg magnesium.\n\n"
        "User message:\n"
        "Had espresso at 4pm and slept poorly."
    )
    (croot / "sess-2.jsonl").write_text(
        json.dumps({"uuid": "u2", "parentUuid": None, "type": "user", "cwd": str(repo), "timestamp": t1, "message": {"content": handoff_msg}}) + "\n",
        encoding="utf-8",
    )

    seen_file_prompts: list[str] = []
    verify_prompts: list[str] = []
    sweep_calls = 0

    def fake_runner(provider, model, effort, schema, prompt, cap, timeout):
        nonlocal sweep_calls
        if "Extract only durable facts" in prompt:
            seen_file_prompts.append(prompt)
            return RawLLMResult(
                data={
                    "facts": [
                        {
                            "turn_index": 0,
                            "kind": "observation",
                            "title": "Espresso at 4pm hurt sleep",
                            "quote": "Had espresso at 4pm and slept poorly.",
                            "date": datetime.now().date().isoformat(),
                        }
                    ]
                },
                usd=0.05,
            )
        if "Mark is_repeat=true" in prompt:
            verify_prompts.append(prompt)
            # Extract first shown ref `[...]` so verdict matches a valid hit
            import re

            m = re.search(r"\[([^\]]+)\]", prompt)
            assert m is not None
            return RawLLMResult(
                data={"verdicts": [{"candidate_index": 0, "is_repeat": True, "existing_ref": m.group(1)}]},
                usd=0.01,
            )
        if "Propose links from records to theory targets" in prompt:
            sweep_calls += 1
            return RawLLMResult(data={"links": []}, usd=0.05)
        raise AssertionError(f"unexpected prompt: {prompt[:80]}")

    host = HostConfig(
        owner="Sam",
        data_dir=str(tmp_path / "data"),
        embeddings=EmbeddingsConfig(mode="off"),
        llm=LLMConfig(weekly_cap_usd=10.0),
        sessions=SessionsConfig(enabled=["claude"], claude_roots=[str(tmp_path / "claude")]),
        domains={"notes": HostDomainEntry(path=str(repo))},
    )

    res1 = run_capture_all(host, llm_runner=fake_runner)
    assert res1["ok"] is True
    assert res1["filed"] == 1  # sess-1 filed, sess-2 dropped as repeat using freshly synced index!
    assert res1["dropped"] == 1
    assert len(verify_prompts) == 1  # sess-2 saw sess-1's entry in the same run
    assert all("500mg magnesium" not in p for p in seen_file_prompts)  # handoff stripped
    assert sweep_calls == 1

    # Second run with no new records must NOT re-run the hourly sweep
    res2 = run_capture_all(host, llm_runner=fake_runner)
    assert res2["ok"] is True
    assert sweep_calls == 1

    # Exceeding weekly cap must pause as an outage without parking healthy sessions
    t2 = (datetime.now(timezone.utc) - timedelta(hours=1, minutes=30)).isoformat()
    (croot / "sess-3.jsonl").write_text(
        json.dumps({"uuid": "u3", "parentUuid": None, "type": "user", "cwd": str(repo), "timestamp": t2, "message": {"content": "Slept 8 hours tonight."}}) + "\n",
        encoding="utf-8",
    )
    tight_host = host.model_copy(update={"llm": LLMConfig(weekly_cap_usd=0.05)})
    for _ in range(3):
        res_cap = run_capture_all(tight_host, llm_runner=fake_runner)
        assert res_cap["ok"] is False
        assert any("weekly spend cap" in e for e in res_cap["errors"])
    with StateDB(tmp_path / "data") as st:
        assert st.list_parked("notes") == []
