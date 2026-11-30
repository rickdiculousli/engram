import json
from pathlib import Path

import pytest

from conftest import make_repo
from engram import config, search
from engram.index import Doc, open_index
from engram.paths import index_path
from engram.sources import sessions


MED = "/Users/x/repos/health_notes"  # the medical record's folder, by its name: a session started there, gone since


def turn(kind, content, ts="2026-10-18T20:00:00Z", cwd=None):
    return json.dumps({"type": kind, "timestamp": ts, **({"cwd": cwd} if cwd else {}), "message": {"role": kind, "content": content}})


def write_session(root, project, stem, lines):
    p = root / project / f"{stem}.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("\n".join(lines) + "\n")
    return p


def sources_in(domain):
    idx = open_index(index_path(domain), readonly=True)
    if idx is None:
        return set()
    out = {r[0] for r in idx.db.execute("SELECT DISTINCT source FROM doc")}
    idx.close()
    return out


def filed(domain):
    """The sessions filed into a domain (by stem)."""
    st = sessions._state()
    out = {Path(p).stem for (p,) in st.execute("SELECT path FROM file WHERE domain = ?", (domain,))}
    st.close()
    return out


@pytest.fixture
def world(env):
    tmp = env["tmp"]
    med = make_repo(tmp / "repos/health_notes", {
        "state-events.jsonl": json.dumps({"entity": "Fakezine 10mg", "status": "taking"}) + "\n",
        "logs/fakelog.md": "# Fakelog\n",
    })
    inv = make_repo(tmp / "repos/portfolio", {"pins.md": "# Pins\n"})
    env["set_repo"]("medical", med)
    env["set_repo"]("investments", inv, sessions_from=["-T-seat-", "/T/seat-"])
    return {"root": tmp / "projects", "doms": config.load()}


@pytest.mark.fast
def test_a_session_belongs_where_it_was_started(world):
    root, med, inv = world["root"], world["doms"]["medical"].repo, world["doms"]["investments"].repo
    write_session(root, "-Users-x-repos-health-notes", "m1", [turn("user", "how is the ankle?", cwd=str(med)), turn("assistant", [{"type": "text", "text": "Better."}])])
    write_session(root, "-Users-x-scratch-a", "t1", [
        turn("user", "check the ledger"),
        turn("assistant", [{"type": "tool_use", "name": "Read", "input": {"file_path": "/Users/x/repos/health_notes/state.md"}}]),
        turn("user", [{"type": "tool_result", "content": "/Users/x/repos/health_notes/state.md"}]),
    ])
    write_session(root, "-Users-x-scratch-b", "w1", [turn("user", "fakezine made me drowsy after the fakelog visit")])
    write_session(root, "-Users-x-repos-portfolio", "i1", [turn("user", "where does the copper pin stand?", cwd=str(inv))])
    write_session(root, "-Users-x-repos-sideproject", "g1", [turn("user", "fix the build")])
    out = sessions.ingest(world["doms"], root)
    assert out["read"] == 5
    assert filed("medical") == {"m1"}  # touching its files (t1) or naming its words (w1) doesn't count
    assert filed("investments") == {"i1"} and filed("general") == {"g1", "t1", "w1"}
    assert sessions.ingest(world["doms"], root)["read"] == 0


def test_nothing_of_a_session_is_indexed_and_old_raw_rows_go(world, monkeypatch):
    root = world["root"]
    idx = open_index(index_path("medical"))
    idx.sync_source("sessions:old", [Doc(ref="session:old:1", source="sessions:old", cls="session", kind="exchange", title="t", body="raw turn", pointer="x")])
    idx.sync_source("memory:proj", [Doc(ref="memory:proj/a.md#", source="memory:proj", cls="model", kind="memory", title="t", body="note", pointer="x")])
    idx.sync_source("sessions:old:summary", [Doc(ref="summary:old", source="sessions:old:summary", cls="summary", kind="session-summary", title="t", body="checked", pointer="x")])
    idx.close()
    write_session(root, "-Users-x-repos-health-notes", "m1", [turn("user", "how is the ankle?")])
    (root / "-Users-x-repos-health-notes" / "memory").mkdir()
    (root / "-Users-x-repos-health-notes" / "memory" / "a.md").write_text("# note\nClaude's note")
    out = sessions.ingest(world["doms"], root)
    assert out["removed"] == 2
    assert sources_in("medical") == {"sessions:old:summary"}  # only the checked summary stays


@pytest.mark.fast
def test_reading_a_repos_files_from_elsewhere_stays_general(world):
    root = world["root"]
    p = write_session(root, "-Users-x-scratch-c", "c1", [turn("user", "plan the week")])
    sessions.ingest(world["doms"], root)
    with p.open("a") as f:
        f.write(turn("assistant", [{"type": "tool_use", "name": "Read", "input": {"file_path": "/Users/x/repos/health_notes/state.md"}}]) + "\n")
    sessions.ingest(world["doms"], root)
    assert filed("general") == {"c1"} and filed("medical") == set()


@pytest.mark.fast
def test_a_worktree_or_subfolder_of_the_repo_counts_and_a_sibling_named_like_it_doesnt(world):
    root, med = world["root"], world["doms"]["medical"].repo
    from conftest import git
    git(med, "worktree", "add", "-q", str(med.parent.parent / "elsewhere/wt-live"))
    dashed = lambda p: "".join(c if c.isalnum() else "-" for c in str(p))  # Claude Code's name for the folder it started in
    started = lambda stem, cwd: write_session(root, dashed(cwd), stem, [turn("user", "how is the ankle?", cwd=str(cwd))])
    started("live", med.parent.parent / "elsewhere/wt-live/logs")
    started("gone", Path("/Users/x/.t3/worktrees/health_notes/t3code-1a2b"))  # a worktree since removed
    started("checkout-gone", Path("/Users/x/.bmesh/checkouts/health_notes/routine.review.1"))
    started("sub", med / "logs")
    write_session(root, "-Users-x-repos-health-notes", "named", [turn("user", "hm")])  # no working folder: in no repo
    started("gone-named", Path("/Users/x/repos/health_notes"))  # a folder gone, by its own name
    (punct := med.parent / "health-notes").mkdir()  # Claude Code names its project folder as the repo's
    started("punct", punct)
    started("punct-gone", Path("/Users/x/repos/health-notes"))
    (sibling := med.parent / "health_notes-tools").mkdir()
    started("sibling", sibling)
    started("cousin", Path("/Users/x/.t3/worktrees/health_notes-tools/t3code-9z9z"))
    write_session(root, "-Users-x-repos-health-notes-logs", "prefix", [turn("user", "hm")])
    sessions.ingest(world["doms"], root)
    assert filed("medical") == {"live", "gone", "checkout-gone", "sub", "gone-named"}
    assert {"named", "sibling", "cousin", "prefix", "punct", "punct-gone"} <= filed("general")


@pytest.mark.fast
def test_a_rewritten_session_is_read_again(world):
    root = world["root"]
    p = write_session(root, "-Users-x-scratch-d", "d1", [turn("user", "first question"), turn("user", "second question")])
    sessions.ingest(world["doms"], root)
    p.write_text(turn("user", "compacted summary") + "\n")
    out = sessions.ingest(world["doms"], root)
    assert (out["read"], out["rewritten"]) == (1, 1)


@pytest.mark.fast
def test_system_reminders_notifications_and_summaries_are_not_sams_turns(world):
    root = world["root"]
    p = write_session(root, "-Users-x-scratch-e", "e1", [
        turn("user", "<system-reminder>hook text</system-reminder>"),
        turn("user", "<task-notification>done</task-notification>"),
        turn("user", "real question <system-reminder>noise</system-reminder>"),
        turn("user", sessions.SUMMARY + " earlier we tuned the zygomorph setting"),
    ])
    xs = sessions.parse(p, root).exchanges
    assert [(x.line, x.asked, x.summary) for x in xs][:1] == [(3, "real question", False)] and xs[1].summary


@pytest.mark.fast
def test_his_words_in_a_message_that_also_loads_a_skill_are_his_turn_and_a_rewound_one_was_never_said(world):
    root = world["root"]
    line = lambda uuid, parent, content, **more: json.dumps({**json.loads(turn("user", content)), "uuid": uuid, "parentUuid": parent, **more})
    skill = lambda uuid, parent, words: [
        line(f"c{uuid}", parent, f"<command-message>review</command-message>"),
        line(uuid, f"c{uuid}", [{"type": "text", "text": words}, {"type": "text", "text": "Base directory for this skill: /x"}],
             isMeta=True, commandTextBlocks={"own": 1, "all": 2})]
    alone = line("m", "u2", [{"type": "text", "text": "Base directory for this skill: /x"}], isMeta=True)
    p = write_session(root, "-Users-x-scratch-e", "e2", [line("u0", None, "hello"), *skill("u1", "u0", "move the review to Tuesday"),
                                                        *skill("u2", "u0", "move the review to Thursday"), alone])
    assert [(x.asked, x.meta) for x in sessions.parse(p, root).exchanges] == [
        ("hello", False), ("move the review to Thursday", False),  # the message he took back, skill and all, was never said
        ("Base directory for this skill: /x", True)]  # a skill loaded with no words of his stays the harness's
    blocks = lambda *texts: [{"type": "text", "text": t} for t in texts]
    counted = lambda own, every, *texts: sessions._said({"isMeta": True, "commandTextBlocks": {"own": own, "all": every},
                                                         "message": {"content": blocks(*texts)}})
    assert counted(2, 3, "mine", "SKILL A", "SKILL B") == ("mine", False)  # `own` counts the skill's blocks: only the rest are his
    assert counted(1, 3, "mine", "more", "SKILL") == ("mine\nmore", False)
    assert counted(5, 2, "mine", "SKILL") == ("mine\nSKILL", True) and counted(1, 3, "mine", "SKILL") == ("mine\nSKILL", True)  # counts that don't fit


@pytest.mark.fast
def test_harness_seats_are_investments_and_title_generators_are_skipped(world):
    root = world["root"]
    write_session(root, "-private-var-folders-ab-cd-T-seat-9tltwo6d", "s1",
                  [turn("user", "argue the bear case", cwd="/private/var/folders/ab/cd/T/seat-9tltwo6d")])
    write_session(root, "-private-var-folders-ab-cd-T-t3code-claude-title-AbC123", "t1", [turn("user", "title this thread")])
    sessions.ingest(world["doms"], root)
    assert filed("investments") == {"s1"} and filed("skipped") == {"t1"}


@pytest.mark.fast
def test_eval_work_and_its_subagents_are_skipped(world):
    root = world["root"]
    write_session(root, "-Users-x-scratch-e", "e1", [
        turn("user", "build the question set"),
        turn("assistant", [{"type": "tool_use", "name": "Read", "input": {"file_path": "/Users/x/.local/share/engram/eval/medical.toml"}}]),
    ])
    write_session(root, "-Users-x-scratch-e/e1/subagents", "agent-1", [turn("user", "check the key")])
    sessions.ingest(world["doms"], root)
    assert filed("skipped") == {"e1", "agent-1"}


@pytest.mark.fast
def test_a_classifier_change_refiles_known_sessions(world, monkeypatch):
    root = world["root"]
    write_session(root, "-Users-x-scratch-g", "g2", [turn("user", "fix the build")])
    sessions.ingest(world["doms"], root)
    assert filed("general") == {"g2"}
    monkeypatch.setattr(sessions, "CLASSIFY_VERSION", "test-next")
    monkeypatch.setattr(sessions, "classify", lambda s, doms: "investments")
    out = sessions.ingest(world["doms"], root)
    assert out["read"] == 1 and filed("investments") == {"g2"} and filed("general") == set()


def linked(uuid, parent, kind, content, **rest):
    return json.dumps({"type": kind, "uuid": uuid, "parentUuid": parent, "timestamp": "2026-10-18T20:00:00Z", "cwd": "/tmp/x",
                       "message": {"role": kind, "content": content}, **rest})


@pytest.mark.fast
def test_a_rewound_message_was_never_said(env):
    from engram import capture
    root = env["tmp"] / "projects"
    p = write_session(root, "-tmp-x", "r1", [
        linked("a", None, "user", "the frost took the north bed"),
        linked("b", "a", "assistant", [{"type": "text", "text": "Did the south bed look black or green?"}]),
        linked("c", "b", "user", "they were black"),
        linked("d", "c", "assistant", [{"type": "text", "text": "Was that on old growth or new?"}]),
        linked("e", "b", "user", "green, no change at all"),
        linked("f", "e", "assistant", [{"type": "text", "text": "Then the south bed was spared."}]),
    ])
    s = sessions.parse(p, root)
    assert [x.asked for x in s.exchanges] == ["the frost took the north bed", "green, no change at all"]
    assert s.exchanges[1].line == 5 and s.exchanges[1].replies == ["Then the south bed was spared."]
    assert capture.turn_before(s)[5] == "Did the south bed look black or green?"


@pytest.mark.fast
def test_a_tool_calls_forks_stay_and_an_end_without_a_retype_stays(env):
    root = env["tmp"] / "projects"
    p = write_session(root, "-tmp-x", "r2", [
        linked("a", None, "user", "read both files"),
        linked("b", "a", "assistant", [{"type": "text", "text": "Reading them."}]),
        linked("c", "b", "user", [{"type": "tool_result", "content": "one"}]),
        linked("d", "b", "user", [{"type": "tool_result", "content": "two"}]),
        linked("e", "d", "assistant", [{"type": "text", "text": "Both read."}]),
        linked("f", "e", "user", "thanks"),
    ])
    s = sessions.parse(p, root)
    assert [x.asked for x in s.exchanges] == ["read both files", "thanks"]
    assert s.exchanges[0].results == ["one", "two"] and "Both read." in s.exchanges[0].replies
