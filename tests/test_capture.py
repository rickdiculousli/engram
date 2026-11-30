import contextlib
import json
import os
import plistlib
import re
import subprocess
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from conftest import PAGE_MD, REWIRE, git, make_repo, health
from engram import capture, cli, config, hourly, llm, pack, parking, rewire, setup, store, summarize, units

TOML = """[domain]
name = "medical"
events_dir = "events"
[about]
prefixes = ["series", "story"]
""" + REWIRE


CWD = "/Users/x/repos/health_notes"  # where a test's session started: the record's folder by its name, gone since


def turn(kind, content, ts="2026-10-18T20:00:00Z", meta=False, cwd=CWD):
    """A line of a session, as Claude Code writes it: with the folder it started in."""
    e = {"type": kind, "timestamp": ts, "cwd": cwd, "message": {"role": kind, "content": content}}
    if meta:
        e["isMeta"] = True
    return json.dumps(e)


def said(text, ts="2026-10-18T20:00:00Z", cwd=CWD):
    return turn("user", text, ts, cwd=cwd)


def reply(text, ts="2026-10-18T20:00:00Z", cwd=CWD):
    return turn("assistant", [{"type": "text", "text": text}], ts, cwd=cwd)


@pytest.fixture
def world(env, monkeypatch):
    tmp = env["tmp"]
    repo = make_repo(tmp / "repos/health_notes", {".engram/engram.toml": TOML, ".engram/README.md": PAGE_MD, ".claude/settings.json": '{\n    "hooks": {}\n}\n'})
    env["set_repo"]("medical", repo)
    st = store.Store(repo)
    with st.transaction() as tx:
        tx.add({"title": "old", "date": "2026-01-01", "kind": "observation", "about": ["series/_observations", "story/ankle"]}, "- old\n")
    root = tmp / "projects"
    monkeypatch.setattr("engram.sources.sessions.ROOT", root)
    path = root / "-Users-x-repos-health-notes" / "s1.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text("\n".join([
        said("how is my knee?"),
        reply("Did you take 10mg of the tablets yesterday?"),
        said("yes"),
        turn("user", "<task-notification>done</task-notification>"),
        turn("user", "Base directory for this skill: ...", meta=True),
        reply("Noted."),
        said("I started Orvexa, 1 tablet 40 mg, on 2026-10-15 and the ache is better"),
        reply("Good."),
    ]) + "\n")
    setup.setup(repo, tmp / "LaunchAgents", load=False)
    return {"repo": repo, "path": path, "tmp": tmp, "payload": {"cwd": str(repo), "session_id": "s1"}}


LATER = datetime(2026, 10, 18, 22, 0, tzinfo=timezone.utc)  # two hours after the session's last message


def fake(facts, calls, verified=None, judge=None):
    def ask(prompt):
        if prompt.startswith(config.voice(pack.load("medical").prompts["verify"])[:40]):  # the repeat check: kept apart, so call counts stay the extractions
            if verified is not None:
                verified.append(prompt)
            return json.dumps({"repeats": judge(prompt) if judge else []}), 0.01
        calls.append(prompt)
        return json.dumps({"facts": facts}), 0.02
    return ask


def run(calls, facts=(), now=LATER, **kw):
    return hourly.run(ask=fake(list(facts), calls), summaries=False, now=now, **kw)


@pytest.mark.fast
def test_sams_messages_include_short_replies_and_skip_injected_text(world):
    got = capture.owners(capture._parse(world["path"]))
    assert list(got.values()) == ["how is my knee?", "yes", "I started Orvexa, 1 tablet 40 mg, on 2026-10-15 and the ache is better"]


def test_files_checked_facts_from_the_whole_session(world):
    calls = []
    facts = [
        {"line": 7, "text": "Sam started Orvexa, 1 tablet 40 mg, on 2026-10-15.", "quote": "I started Orvexa, 1 tablet 40 mg, on 2026-10-15",
         "date": "2026-10-15", "kind": "observation", "about": ["story/ankle"]},
        {"line": 3, "text": "Sam took 10mg of the tablets.", "quote": "yes", "answering": "Did you take 10mg of the tablets yesterday?",
         "date": "2026-10-17", "kind": "observation", "about": ["series/_observations"]},
        {"line": 3, "text": "Sam took 20mg.", "quote": "yes", "answering": "Did you take 20mg?", "date": "not-sure"},
        {"line": 7, "text": "Sam's ache is gone.", "quote": "the ache is gone", "date": "not-sure"},
        {"line": 7, "text": "Sam took 30 mg.", "quote": "I started Orvexa", "date": "not-sure"},
        {"line": 2, "text": "Sam asked about his knee.", "quote": "Did you take", "date": "not-sure"},
    ]
    out = run(calls, facts)
    assert len(calls) == 1 and out["filed"] == 2
    assert "Did you take 10mg" in calls[0] and "<task-notification>" not in calls[0]  # Claude's words go too, injected text doesn't
    assert sorted(d["why"] for d in out["dropped"]) == ["not one of Sam's new messages", "number 30 not in the record",
                                                       "question not in Claude's words", "quote not in Sam's words"]
    new = [e for e in store.Store(world["repo"]).events() if e.fm.get("author") == "engram-capture"]
    assert {e.fm["by"] for e in new} == {"sam"} and all(e.about[0].startswith("series/") for e in new)
    assert "Sam, answering “Did you take 10mg of the tablets yesterday?”: “yes”" in next(e for e in new if "10mg" in e.body).body
    assert git(world["repo"], "status", "--porcelain", "--", "events", "logs").strip() == ""  # committed
    assert run(calls)["sessions"] == 0 and len(calls) == 1  # filed and unchanged: not read again
    assert any("1 sessions filed" in l or "sessions filed: 1" in l for l in setup.status(world["repo"]))


@pytest.fixture
def second_box(env, monkeypatch):
    """The daily copy's second box, `spare`, reached by a fake ssh that runs each command in that box's home and logs it
    in `ssh.log`; with SSH_DOWN set, it fails to connect, as ssh does."""
    home, bin_ = env["tmp"] / "spare-home", env["tmp"] / "bin"
    bin_.mkdir()
    (bin_ / "ssh").write_text('#!/bin/sh\nshift $(($# - 1))\necho "$1" >> "$SSH_LOG"\n'  # ssh <options> <host> <cmd>
                              '[ -n "$SSH_DOWN" ] && { echo "ssh: connect to host spare: No route to host" >&2; exit 255; }\n'
                              'cd "$SPARE_HOME" && exec sh -c "$1"\n')
    (bin_ / "ssh").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_}:{os.environ['PATH']}")
    monkeypatch.setenv("SPARE_HOME", str(home))
    monkeypatch.setenv("SSH_LOG", str(env["tmp"] / "ssh.log"))
    cfg = env["tmp"] / "config.toml"
    cfg.write_text('[daily]\nbox = "spare"\n' + cfg.read_text())
    return home / ".local/share/engram/mirror/claude-projects"


def test_a_session_cleaned_up_from_this_box_is_filed_from_the_daily_copy_as_from_its_own_file(world, second_box):
    facts = [{"line": 7, "text": "Sam started Orvexa, 1 tablet 40 mg, on 2026-10-15.",
              "quote": "I started Orvexa, 1 tablet 40 mg, on 2026-10-15", "date": "2026-10-15", "kind": "observation"}]
    here = []
    assert run(here, facts, dry_run=True)["would_file"]  # what reading its own file sends
    copy = second_box / world["path"].relative_to(world["path"].parents[1])
    copy.parent.mkdir(parents=True)
    copy.write_bytes(world["path"].read_bytes())  # the daily copy has it
    world["path"].unlink()  # and Claude Code cleans it up before the filer ran
    calls = []
    out = run(calls, facts)
    assert calls == here and out["filed"] == 1 and out["error"] is None
    assert [e.fm["date"] for e in store.Store(world["repo"]).events() if e.fm.get("author") == "engram-capture"] == ["2026-10-15"]
    assert run(calls, facts)["sessions"] == 0 and len(calls) == 1  # filed: not fetched again


def test_a_session_cleaned_up_whose_copy_is_shorter_than_this_box_last_saw_is_filed_once(world, second_box):
    run([], dry_run=True)  # this box sees it whole
    copy = second_box / world["path"].relative_to(world["path"].parents[1])
    copy.parent.mkdir(parents=True)
    copy.write_text("".join(world["path"].read_text().splitlines(keepends=True)[:-2]))  # its last exchange missed the copy
    world["path"].unlink()
    calls = []
    out = [run(calls) for _ in range(4)]
    assert [o["sessions"] for o in out] == [1, 0, 0, 0] and len(calls) == 1 and fetched(world) == 1


def fetched(world) -> int:
    log = world["tmp"] / "ssh.log"
    return len(log.read_text().splitlines()) if log.exists() else 0


@pytest.fixture
def summaries(monkeypatch):
    """The hourly run's summaries, each a session's plan as read, with no call made."""
    made = []
    monkeypatch.setattr(summarize, "summarize_session", lambda pl, vocab: made.append(pl["session"]) or {"flagged": []})
    return made


def test_a_session_cleaned_up_is_fetched_from_the_daily_copy_once_a_run_to_file_renew_and_summarize_it(world, second_box,
                                                                                                       summaries, monkeypatch):
    run([], dry_run=True)
    copy = second_box / world["path"].relative_to(world["path"].parents[1])
    copy.parent.mkdir(parents=True)
    copy.write_bytes(world["path"].read_bytes())
    world["path"].unlink()
    os.utime(copy, (copy.stat().st_mtime - 3 * 3600,) * 2)
    monkeypatch.setitem(pack.load("medical").prompts, "renew", "{domain} {things} {exchanges}")  # renewal reads it too
    calls = []
    out = hourly.run(ask=fake([], calls), now=LATER)
    assert out["error"] is None and out["sessions"] == 1 and len(calls) == 1 and len(summaries) == 1
    assert fetched(world) == 1


def test_a_session_cleaned_up_whose_summary_is_set_aside_is_not_fetched_again(world, second_box, monkeypatch):
    run([], dry_run=True)
    copy = second_box / world["path"].relative_to(world["path"].parents[1])
    copy.parent.mkdir(parents=True)
    copy.write_bytes(world["path"].read_bytes())
    world["path"].unlink()

    def unreadable(pl, vocab):
        llm.record(None, model="m", ok=True, began=0, unknown=0.01)  # its read, paid for
        raise llm.Unreadable("neither the reply nor its retry held JSON")
    monkeypatch.setattr(summarize, "summarize_session", unreadable)
    calls = []
    for _ in range(2):
        hourly.run(ask=fake([], calls), now=LATER)
    assert "summary s1: Unreadable" in "\n".join(setup.status()) and fetched(world) == 1


def test_a_session_cleaned_up_whose_copy_the_second_box_lacks_is_said_once_and_not_fetched_again(world, second_box,
                                                                                                  summaries, capsys):
    run([], dry_run=True)
    second_box.mkdir(parents=True)  # the second box answers, without this session
    world["path"].unlink()
    calls = []
    out = [hourly.run(ask=fake([], calls), now=LATER) for _ in range(3)]
    assert out[0]["error"] == "s1: NoCopy: s1.jsonl is gone from this box, and the second box has no copy of it; not read again"
    assert [o["error"] for o in out[1:]] == [None, None] and not calls and not summaries
    assert fetched(world) == 1  # neither the filer nor its summary fetches it again
    health(cli.main)
    assert "set aside" not in capsys.readouterr().out  # nothing to try again: the box's answer would be the same


def test_a_dry_run_says_a_copy_is_missing_and_remembers_nothing(world, second_box):
    run([], dry_run=True)
    second_box.mkdir(parents=True)
    world["path"].unlink()
    assert run([], dry_run=True)["error"] == "s1: NoCopy: s1.jsonl is gone from this box, and the second box has no copy of it"
    assert "NoCopy" in run([])["error"] and fetched(world) == 2  # the real run reads it


def gone_before_setup(world, stems):
    """Sessions Claude Code cleaned up in 2020, before the repo was set up, the filer never read."""
    from engram.sources import sessions
    with contextlib.closing(sessions._state()) as st, st:
        st.executemany("INSERT INTO file (path, bytes, domain, gone) VALUES (?, 500, 'medical', '2020-01-01T00:00:00+00:00')",
                       [(str(world["path"].with_name(f"{s}.jsonl")),) for s in stems])


def test_old_sessions_the_second_box_lacks_are_fetched_once_and_never_shown_as_set_aside(world, second_box, summaries,
                                                                                         capsys):
    gone_before_setup(world, ["old0", "old1", "old2", "old3"])
    second_box.mkdir(parents=True)  # the second box answers, without them
    for _ in range(2):
        assert hourly.run(ask=fake([], []), now=LATER)["error"] is None  # nothing the owner could do about them
    cli.main(["capture", "retry"])
    assert capsys.readouterr().out.startswith("0 set aside")
    hourly.run(ask=fake([], []), now=LATER)
    assert fetched(world) == 4 and not summaries  # each once, retry or not
    parking.failed(capture.FILING, {"s1": "100"}, "ValueError: a check that breaks", tries=parking.TRIES)
    assert "set aside after failing twice: 1 (filing s1: ValueError: a check that breaks)" in "\n".join(setup.status())


def test_many_sessions_cleaned_up_whose_copies_the_second_box_lacks_are_one_clause_of_the_runs_error(world, second_box):
    from engram.sources import sessions
    run([], dry_run=True)
    with contextlib.closing(sessions._state()) as st, st:  # cleaned up after setup, never filed
        st.executemany("INSERT INTO file (path, bytes, domain, gone) VALUES (?, 500, 'medical', ?)",
                       [(str(world["path"].with_name(f"gone{i}.jsonl")), datetime.now().astimezone().isoformat()) for i in range(4)])
    second_box.mkdir(parents=True)
    world["path"].unlink()
    assert run([])["error"] == ("5 sessions gone from this box have no copy on the second box (s1, gone0, gone1, …); "
                                "not read again")


def test_many_sessions_cleaned_up_while_the_second_box_doesnt_answer_are_one_clause_of_the_runs_error(world, second_box,
                                                                                                 monkeypatch):
    from engram.sources import sessions
    run([], dry_run=True)
    with contextlib.closing(sessions._state()) as st, st:  # cleaned up after setup, never filed
        st.executemany("INSERT INTO file (path, bytes, domain, gone) VALUES (?, 500, 'medical', ?)",
                       [(str(world["path"].with_name(f"gone{i}.jsonl")), datetime.now().astimezone().isoformat()) for i in range(4)])
    world["path"].unlink()
    monkeypatch.setenv("SSH_DOWN", "1")
    assert run([])["error"] == ("5 sessions gone from this box weren't read (s1, gone0, gone1, …): Unreachable: the second box "
                                "(spare) didn't answer: ssh: connect to host spare: No route to host")
    assert fetched(world) == 1


def test_a_copy_the_second_box_holds_but_cant_read_is_read_again_the_next_run(world, second_box):
    run([], dry_run=True)
    copy = second_box / world["path"].relative_to(world["path"].parents[1])
    copy.parent.mkdir(parents=True)
    copy.write_bytes(world["path"].read_bytes())
    world["path"].unlink()
    copy.chmod(0)  # there, but `cat` can't read it
    out = run([])
    assert "s1: Unread: the second box (spare) couldn't read its copy of s1.jsonl" in out["error"] and out["sessions"] == 0
    copy.chmod(0o644)
    assert run([])["sessions"] == 1  # never remembered as missing


def test_a_session_fetched_before_the_second_box_stopped_answering_is_still_summarized_that_run(world, second_box, summaries,
                                                                                              monkeypatch):
    other = world["path"].with_name("s2.jsonl")
    other.write_bytes(world["path"].read_bytes())
    run([], dry_run=True)
    for p in (world["path"], other):
        copy = second_box / p.relative_to(world["path"].parents[1])
        copy.parent.mkdir(parents=True, exist_ok=True)
        copy.write_bytes(p.read_bytes())
        p.unlink()
    ssh = world["tmp"] / "bin/ssh"  # s2's fetch finds the box down
    ssh.write_text(ssh.read_text().replace('[ -n "$SSH_DOWN" ]', 'case "$1" in *s2.jsonl*) SSH_DOWN=1;; esac\n[ -n "$SSH_DOWN" ]'))
    out = hourly.run(ask=fake([], []), now=LATER)
    assert "s2: Unreachable" in out["error"] and [s.stem for s in summaries] == ["s1"]


def test_a_run_holds_a_fetched_session_only_while_a_later_step_reads_it(world, second_box, monkeypatch):
    run([], dry_run=True)
    gone_before_setup(world, ["old0", "old1"])
    for stem in ("s1", "old0", "old1"):  # the daily copy has them all
        copy = second_box / world["path"].with_name(f"{stem}.jsonl").relative_to(world["path"].parents[1])
        copy.parent.mkdir(parents=True, exist_ok=True)
        copy.write_bytes(world["path"].read_bytes())
    world["path"].unlink()
    held = []
    monkeypatch.setattr(summarize, "summarize_session", lambda pl, vocab: held.append(len(summarize._FETCHED.get())) or
                        {"flagged": []})
    assert hourly.run(ask=fake([], []), now=LATER)["sessions"] == 1
    assert held == [0, 0, 0] and fetched(world) == 3  # s1 filed and summarized from one fetch; none kept past its summary


def test_a_second_box_that_doesnt_answer_is_tried_once_a_run(world, second_box, monkeypatch):
    run([], dry_run=True)
    gone_before_setup(world, ["old0"])
    world["path"].unlink()
    monkeypatch.setenv("SSH_DOWN", "1")
    out = hourly.run(ask=fake([], []), now=LATER)
    assert "s1: Unreachable: the second box (spare) didn't answer" in out["error"] and fetched(world) == 1


def test_a_session_cleaned_up_while_the_second_box_doesnt_answer_fails_each_run_until_it_does(world, second_box, monkeypatch):
    run([], dry_run=True)
    copy = second_box / world["path"].relative_to(world["path"].parents[1])
    copy.parent.mkdir(parents=True)
    copy.write_bytes(world["path"].read_bytes())
    world["path"].unlink()
    monkeypatch.setenv("SSH_DOWN", "1")
    calls = []
    out = [run(calls) for _ in range(2)]
    assert all("s1: Unreachable: the second box (spare) didn't answer: ssh: connect" in o["error"] for o in out)
    assert not parking.parked() and not calls
    monkeypatch.delenv("SSH_DOWN")
    assert run(calls)["sessions"] == 1 and len(calls) == 1  # it answers: filed


def test_a_session_cleaned_up_before_its_repo_was_set_up_is_never_fetched_to_be_filed(world, second_box):
    from engram.sources import sessions
    gone = lambda stem, at: (str(world["path"].with_name(f"{stem}.jsonl")), 500, "medical", at)
    with contextlib.closing(sessions._state()) as st, st:
        st.executemany("INSERT INTO file (path, bytes, domain, gone) VALUES (?, ?, ?, ?)",
                       [gone("before", "2020-01-01T00:00:00+00:00"), gone("after", "2099-01-01T00:00:00+00:00")])
    assert [p.stem for p in hourly.due("medical", LATER, world["repo"])] == ["after"]  # no backfill of old ones


def test_an_active_session_is_skipped_and_read_once_idle(world):
    calls = []
    assert run(calls, now=LATER - timedelta(minutes=110))["sessions"] == 0 and not calls  # last message 10 minutes ago
    assert run(calls)["sessions"] == 1


def test_a_returning_session_files_only_past_its_mark(world):
    calls = []
    run(calls)
    with world["path"].open("a") as f:
        f.write(reply("Anything else?") + "\n" + said("the tablets make me sleepy today", ts="2026-10-19T09:00:00Z") + "\n")
    assert run(calls)["sessions"] == 0  # the new message is from the future: still going
    old = {"line": 7, "text": "Sam started Orvexa.", "quote": "I started Orvexa", "date": "2026-10-15"}
    new = {"line": 10, "text": "The tablets make me sleepy.", "quote": "the tablets make me sleepy today", "date": "2026-10-19"}
    out = run(calls, [old, new], now=LATER + timedelta(days=1))
    assert len(calls) == 2 and "after line 7" in calls[1] and "Good." in calls[1]  # whole session, read past line 7
    assert out["filed"] == 1 and out["dropped"][0]["why"] == "not one of Sam's new messages"


def test_dry_run_files_nothing_and_keeps_the_mark(world):
    facts = [{"line": 7, "text": "Sam's ache is better.", "quote": "the ache is better", "date": "not-sure"}]
    out = run([], facts, dry_run=True)
    assert len(out["would_file"]) == 1
    assert not [e for e in store.Store(world["repo"]).events() if e.fm.get("author") == "engram-capture"]
    assert run([], facts)["filed"] == 1


def clock(monkeypatch, step):
    """The store's clock, moving `step` seconds at each reading: 0 is two writes in one second, 1 each in its own."""
    class Clock(datetime):
        at = datetime(2026, 10, 18, 22, 0, tzinfo=timezone.utc)

        @classmethod
        def now(cls, tz=None):
            cls.at += timedelta(seconds=step)
            return cls.at
    monkeypatch.setattr("engram.store.datetime", Clock)


@pytest.mark.parametrize("step", [0, 1])
def test_the_same_fact_twice_is_filed_once(world, monkeypatch, step):
    clock(monkeypatch, step)
    fact = {"line": 7, "text": "Sam's ache is better.", "quote": "the ache is better", "date": "not-sure"}
    assert len(run([], [fact, dict(fact)], dry_run=True)["would_file"]) == 1
    out = run([], [fact, dict(fact)])
    assert out["filed"] == 1 and not out["dropped"]
    assert len([e for e in store.Store(world["repo"]).events() if e.fm.get("author") == "engram-capture"]) == 1


def test_setup_teardown_round_trip_and_self_repair(world, monkeypatch):
    repo, agents = world["repo"], world["tmp"] / "LaunchAgents"
    ticks = iter(range(60))  # a clock that moves on every read: one run's repairs still show together
    monkeypatch.setattr(setup, "_now", lambda: f"2026-10-29T04:00:{next(ticks):02d}-07:00")
    before = b'{\n    "hooks": {}\n}\n'
    setup.setup(repo, agents, load=False)  # again: idempotent
    conf = json.loads((repo / ".claude/settings.json").read_text())
    assert conf == {"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": setup._hook_cmd("capture check")}]}]},
                    "permissions": {"allow": [setup.ALLOW]}, "bashOutputMaxChars": setup.BASH_BUDGET}
    assert git(repo, "config", "core.hooksPath").strip() == ".engram/hooks"
    assert "lint --staged" in (repo / ".engram/hooks/pre-commit").read_text()
    plist = agents / f"{setup.LABEL}.plist"
    assert plistlib.loads(plist.read_bytes())["ProgramArguments"][-2:] == ["capture", "run"]
    assert setup.missing(repo, json.loads(capture.db().execute("SELECT setup FROM repo").fetchone()[0])) == {}

    plist.unlink()
    conf["hooks"].pop("SessionStart")
    (repo / ".claude/settings.json").write_text(json.dumps(conf))
    git(repo, "config", "--unset", "core.hooksPath")
    assert hourly.session_start(world["payload"]) == hourly.READ_WHOLE  # repaired, so nothing more to say
    assert plist.exists() and "SessionStart" in json.loads((repo / ".claude/settings.json").read_text())["hooks"]
    assert git(repo, "config", "core.hooksPath").strip() == ".engram/hooks"
    assert sum("— fixed" in l for l in setup.status(repo)) == 3

    setup.teardown(repo)
    assert (repo / ".claude/settings.json").read_bytes() == before
    assert not plist.exists() and not (repo / ".engram/hooks").exists()
    assert setup._git(repo, "config", "--get", "core.hooksPath").stdout.strip() == ""


def test_an_install_from_before_the_window_gets_it_at_its_next_repair_and_loses_it_at_teardown(world):
    repo, sp = world["repo"], world["repo"] / ".claude/settings.json"
    conf = json.loads(sp.read_text())
    conf.pop("bashOutputMaxChars")
    sp.write_text(json.dumps(conf, indent=2) + "\n")
    with capture.db() as c:  # its manifest has no word of the window
        man = json.loads(c.execute("SELECT setup FROM repo").fetchone()[0])
        man.pop("added_window")
        c.execute("UPDATE repo SET setup = ?", (json.dumps(man),))
    assert setup.missing(repo, man) == {"settings": "Claude's Bash window isn't widened"}
    assert hourly.session_start(world["payload"]) == hourly.READ_WHOLE
    assert json.loads(sp.read_text())["bashOutputMaxChars"] == setup.BASH_BUDGET
    setup.teardown(repo)
    assert sp.read_bytes() == b'{\n    "hooks": {}\n}\n'


def test_a_repos_own_bash_window_is_kept_and_left_at_teardown(world):
    repo, sp = world["repo"], world["repo"] / ".claude/settings.json"
    setup.teardown(repo)
    mine = '{\n  "bashOutputMaxChars": 20000\n}\n'
    sp.write_text(mine)
    setup.setup(repo, world["tmp"] / "LaunchAgents", load=False)
    man = json.loads(capture.db().execute("SELECT setup FROM repo").fetchone()[0])
    assert json.loads(sp.read_text())["bashOutputMaxChars"] == 20000 and not man["added_window"]
    assert setup.missing(repo, man) == {}  # in place at its own value: not rewritten every hour
    assert hourly.READ_WHOLE not in hourly.session_start(world["payload"])  # too narrow to hold engram's output whole
    setup.teardown(repo)
    assert sp.read_text() == mine


def test_an_empty_settings_file_is_set_up_repaired_and_put_back_empty(world):
    repo, sp = world["repo"], world["repo"] / ".claude/settings.json"
    setup.teardown(repo)
    sp.write_text("")  # an editor's new file
    assert setup.setup(repo, world["tmp"] / "LaunchAgents", load=False) == [f"medical: set up ({repo})"]
    man = json.loads(capture.db().execute("SELECT setup FROM repo").fetchone()[0])
    assert setup.ALLOW in json.loads(sp.read_text())["permissions"]["allow"] and setup.missing(repo, man) == {}
    sp.write_text("\n")
    assert [r["ok"] for r in setup.repair("medical")] == [True]
    setup.teardown(repo)
    assert sp.read_text() == ""


@pytest.fixture
def loaded(world, monkeypatch):
    """The world's install as the box's real one: its manifest loaded, launchctl stubbed (the label is the real one,
    so a guard bug must never reach the box's own job), and every piece broken, for a repair to find: the owner's own
    settings' check included."""
    repo, ran = world["repo"], []
    monkeypatch.setattr("engram.jobs._run", lambda *a: ran.append(a) or subprocess.CompletedProcess(a, 0, "", ""))
    with capture.db() as c:
        man = json.loads(c.execute("SELECT setup FROM repo").fetchone()[0]) | {"load": True}
        c.execute("UPDATE repo SET setup = ?", (json.dumps(man),))
        c.execute(setup.REPAIR)
    plist = world["tmp"] / "LaunchAgents" / f"{setup.LABEL}.plist"
    plist.unlink()
    sp, own = repo / ".claude/settings.json", setup.user_settings()
    for f in (sp, own):
        f.write_text('{\n    "hooks": {}\n}\n')
    git(repo, "config", "--unset", "core.hooksPath")
    untouched = lambda: (not plist.exists() and sp.read_text() == own.read_text() == '{\n    "hooks": {}\n}\n'
                         and not setup._git(repo, "config", "core.hooksPath").stdout.strip()
                         and not [a for a in ran if a[1] in ("bootout", "bootstrap")]
                         and not capture.db().execute("SELECT count(*) FROM repair").fetchone()[0])
    return {"ran": ran, "plist": plist, "untouched": untouched}


def repair_all() -> list[dict]:
    """What a session start repairs: the repo's pieces, then the box's jobs and the check in the owner's settings."""
    return setup.repair("medical") + setup.repair_jobs() + setup.repair_user()


def test_a_scratch_data_folder_leaves_the_real_install_alone(world, loaded, monkeypatch):
    import shutil
    real, scratch = world["tmp"] / "real", world["tmp"] / "data"
    real.mkdir()
    shutil.copy(scratch / "capture.sqlite", real / "capture.sqlite")  # the scratch copy holds the real rows
    monkeypatch.setattr("engram.paths.default_data_dir", lambda: real)
    monkeypatch.setattr("engram.release.clone", lambda: world["tmp"] / "no-release")  # the release rule off
    assert repair_all() == [] and loaded["untouched"]()
    with pytest.raises(SystemExit, match="scratch data folder"):
        setup.setup(world["repo"], world["tmp"] / "LaunchAgents", load=True)
    assert loaded["untouched"]()
    (world["tmp"] / "sub").mkdir()
    monkeypatch.setenv("ENGRAM_DATA", str(world["tmp"] / "sub/../real"))  # the default, named another way
    shutil.copy(scratch / "capture.sqlite", real / "capture.sqlite")
    assert len([d for d in repair_all() if d["ok"]]) == 4 and loaded["plist"].exists()


def test_only_the_release_repairs_a_loaded_install(world, loaded, monkeypatch):
    rel = world["tmp"] / "data/release"
    rel.mkdir()  # the scratch rule off: the test's data folder is the box's own
    monkeypatch.setattr("engram.paths.default_data_dir", lambda: world["tmp"] / "data")
    assert repair_all() == [] and loaded["untouched"]()
    with pytest.raises(SystemExit, match="not the release clone"):
        setup.setup(world["repo"], world["tmp"] / "LaunchAgents", load=True)
    assert hourly.session_start(world["payload"]) == "" and loaded["untouched"]()
    monkeypatch.setattr("engram.release.clone", lambda: Path(setup.this_code()).parents[1])  # running from the release
    assert len([d for d in repair_all() if d["ok"]]) == 4 and loaded["plist"].exists()
    assert [a[1] for a in loaded["ran"] if a[1] in ("bootout", "bootstrap")] == ["bootout", "bootstrap"]


def test_the_daily_and_weekly_jobs_are_installed_only_where_a_repair_would_be(world, loaded, monkeypatch):
    from engram import daily, refine
    agents = world["tmp"] / "LaunchAgents"
    (world["tmp"] / "data/release").mkdir()
    monkeypatch.setattr("engram.paths.default_data_dir", lambda: world["tmp"] / "data")
    for install in (daily.install, refine.install):
        with pytest.raises(SystemExit, match="not the release clone"):
            install(agents, load=True)
    assert not {p.name for p in agents.iterdir()} & {f"{daily.LABEL}.plist", f"{refine.LABEL}.plist"} and loaded["untouched"]()
    monkeypatch.setattr("engram.release.clone", lambda: Path(setup.this_code()).parents[1])  # running from the release
    assert daily.install(agents, load=True).exists() and refine.install(agents, load=True).exists()


def test_any_engram_repairs_a_loaded_install_with_no_release_clone(world, loaded, monkeypatch):
    monkeypatch.setattr("engram.paths.default_data_dir", lambda: world["tmp"] / "data")
    assert len([d for d in repair_all() if d["ok"]]) == 4 and loaded["plist"].exists()


def test_an_install_puts_its_shells_config_in_the_jobs_and_a_repair_keeps_the_jobs_own(world, loaded, monkeypatch):
    from engram import daily, refine
    from engram.cli import main
    agents, box, other = world["tmp"] / "LaunchAgents", str(world["tmp"] / "config.toml"), world["tmp"] / "other.toml"
    carried = lambda p: plistlib.loads(p.read_bytes())["EnvironmentVariables"].get("ENGRAM_CONFIG")
    monkeypatch.setattr("engram.paths.default_data_dir", lambda: world["tmp"] / "data")  # the box's own data folder
    assert [d["what"] for d in setup.repair_jobs() if d["ok"]] == ["the hourly job is missing"]  # as the box's config has it
    daily.install(agents, load=True)
    job = plistlib.loads(loaded["plist"].read_bytes())
    loaded["plist"].write_bytes(plistlib.dumps(job | {"ProgramArguments": job["ProgramArguments"][2:]}))  # stale
    other.write_text((world["tmp"] / "config.toml").read_text())
    monkeypatch.setenv("ENGRAM_CONFIG", str(other))  # a shell that reads another config
    assert [d["ok"] for d in setup.repair_jobs()] == [True] and carried(loaded["plist"]) == box  # the job's own kept
    loaded["plist"].unlink()
    failed = setup.repair_jobs()  # put back from here, it would carry this shell's config, so it isn't
    assert [(d["what"], d["ok"]) for d in failed] == [("the hourly job is missing", False)] and "ENGRAM_CONFIG" in failed[0]["error"]
    with pytest.raises(SystemExit):
        main(["capture", "repair"])
    assert not loaded["plist"].exists()
    for install in (daily.install, refine.install):  # an install puts in what its shell carries
        assert carried(install(agents, load=True)) == str(other)
    setup.setup(world["repo"], agents, load=True)
    assert carried(loaded["plist"]) == str(other)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(world["tmp"] / "claude"))
    monkeypatch.setenv("ENGRAM_CONFIG", box)
    setup.install(agents, load=True)
    assert carried(loaded["plist"]) == box


def test_setup_refuses_a_repo_with_no_current_rewiring(world):
    repo = world["repo"]
    setup.teardown(repo)
    toml = repo / ".engram/engram.toml"
    toml.write_text(toml.read_text().replace(REWIRE, ""))
    git(repo, "commit", "-qam", "unrewired")
    with pytest.raises(SystemExit, match=r"no current rewiring, so it isn't set up: \.engram/engram\.toml has no \[rewire\]"):
        setup.setup(repo, world["tmp"] / "LaunchAgents", load=False)
    assert not (repo / ".engram/hooks/pre-commit").exists()


def test_a_commit_that_drifts_goes_through_and_repair_rewrites_a_hook_that_still_checks_drift(world):
    repo = world["repo"]
    hook = repo / ".engram/hooks/pre-commit"
    page = repo / ".engram/README.md"
    page.write_text(PAGE_MD + '2. **Remind me.** "remind me"\n')
    git(repo, "add", ".engram/README.md")
    r = subprocess.run(["git", "-C", str(repo), "commit", "-qm", "jobs changed"], capture_output=True, text=True)
    assert r.returncode == 0 and "--drift" not in hook.read_text()
    assert rewire.drift(repo)[0].startswith(".engram/README.md's Jobs section changed since the last rewire")  # health's to show
    man = json.loads(capture.db().execute("SELECT setup FROM repo").fetchone()[0])
    assert setup.missing(repo, man) == {}
    *head, last = hook.read_text().splitlines()  # an older engram's hook: lint, then the drift check
    hook.write_text("\n".join([*head, last.removeprefix("exec ") + " || exit 1",
                               last.replace("lint --staged --repo", "rewire check --drift")]) + "\n")
    assert setup.missing(repo, man) == {"git": "the pre-commit hook is missing, runs other checks than engram's own, or runs an old engram"}
    assert [d["what"] for d in setup.repair("medical") if d["ok"]] == ["git: the pre-commit hook is missing, runs other checks than engram's own, or runs an old engram"]
    assert "--drift" not in hook.read_text() and setup.missing(repo, man) == {}


def test_a_session_start_reading_the_hook_while_another_repairs_it_reads_a_whole_one(world):
    hook = world["repo"] / ".engram/hooks/pre-commit"
    hook.write_text("#!/bin/sh\nexit 0\n")  # not engram's own, so a repair rewrites it
    with hook.open() as reading:  # the other start has it open
        assert [d["ok"] for d in setup.repair("medical")] == [True]
        assert reading.read() == "#!/bin/sh\nexit 0\n"
    assert "lint --staged" in hook.read_text() and os.access(hook, os.X_OK)

def test_teardown_waits_for_a_filing_run_in_progress(world):
    import threading
    done = []
    with hourly.lock() as got:  # a run is filing
        assert got and hourly.run()["skipped"]  # a second run skips
        t = threading.Thread(target=lambda: done.append(setup.teardown(world["repo"])))
        t.start()
        t.join(0.3)
        assert not done and capture.db().execute("SELECT count(*) FROM repo").fetchone()[0] == 1
    t.join(5)
    assert done[0][0] == "waited for the filing run in progress" and "torn down" in done[0][1]
    assert capture.db().execute("SELECT count(*) FROM repo").fetchone()[0] == 0


def test_a_repos_own_pre_commit_keeps_running(world):
    repo = world["repo"]
    setup.teardown(repo)
    (repo / ".engram/hooks").mkdir(parents=True)
    (repo / ".engram/hooks/pre-commit").write_text("#!/bin/sh\necho mine\n")
    setup.setup(repo, world["tmp"] / "LA", load=False)
    assert "pre-commit.before-engram" in (repo / ".engram/hooks/pre-commit").read_text()
    setup.teardown(repo)
    assert (repo / ".engram/hooks/pre-commit").read_text() == "#!/bin/sh\necho mine\n"


@pytest.mark.fast
def test_dates_from_the_day_he_said_it_and_numbers_from_his_words_and_the_question_he_answered():
    later = {5: "stopped Zentrafen, started Quillmar around then", 7: "my knee felt sore last night", 9: "took it 3 days ago",
             11: "it was the same as she said", 13: "ok, go with that", 15: "pain was 7/10 today"}
    turns = {11: "At the 09-17 visit she measured swelling 4 mm. Was it the same as before?",
             13: "Revenue was 135B, spreads near 1,600bp. Go with that?"}
    fact = lambda line, text, quote, asked="": {"line": line, "text": text, "quote": quote, "answering": asked}
    # the day of the message, and what "last night" or "3 days ago" count back from it
    assert capture.check(fact(5, "Sam stopped Zentrafen and started Quillmar on 2026-09-22.", "stopped Zentrafen, started Quillmar"),
                         later, {}, "2026-09-22") is None
    assert capture.check(fact(7, "Sam's knee felt sore on 2026-09-21.", "my knee felt sore last night"), later, {}, "2026-09-22") is None
    assert capture.check(fact(9, "Sam took it on 09-19.", "took it 3 days ago"), later, {}, "2026-09-22") is None
    assert capture.check(fact(7, "Sam's knee felt sore on 2026-09-15.", "my knee felt sore last night"), later, {}, "2026-09-22") \
        == "number 2026-09-15 not in the record"
    # a date or value in the question he answered
    asked = turns[11]
    assert capture.check(fact(11, "Sam says the 09-17 swelling of 4 mm matched what she said.", "it was the same as she said", asked),
                         later, turns, "2026-09-22") is None
    # any other value still has to be in his words
    assert capture.check(fact(11, "Sam's swelling was 6 mm.", "it was the same as she said", asked), later, turns, "2026-09-22") \
        == "number 6 not in the record"
    # Claude's analysis before his "ok" isn't the question he answered: its numbers aren't his
    assert capture.check(fact(13, "Sam puts spreads near 1,600bp.", "ok, go with that", "Go with that?"), later, turns, "2026-09-22") \
        == "number 1,600 not in the record"
    # a number counts only whole, never as a piece of a longer one; a fraction's parts count
    assert capture.check(fact(13, "Sam puts it at 35.", "ok, go with that", turns[13]), later, turns, "2026-09-22") \
        == "number 35 not in the record"
    assert capture.check(fact(13, "Sam says spreads near 60.", "ok, go with that", turns[13]), later, turns, "2026-09-22") \
        == "number 60 not in the record"
    # a number counts by its value: his thousands however they're written, and a number he spelled out
    later[17] = "about 2,000 units for two weeks, twice a day, twenty-five drops"
    took = lambda text: capture.check(fact(17, text, "about 2,000 units"), later, {}, "2026-09-22")
    assert took("Sam took about 2000 units for 2 weeks, 2 times a day, 25 drops.") is None
    assert took("Sam took it 3 times a day.") == "number 3 not in the record" and took("Sam took 20 drops.") == "number 20 not in the record"
    # a number glued to letters is part of a name: it counts when he used that whole name himself, anywhere in the session
    later[19] = "i'll skip it then"
    mine = "is the VX-200 any good? https://example.com/vx-200-home"
    skip = lambda text, his=mine: capture.check(fact(19, text, "i'll skip it then"), later, {}, "2026-09-22", his)
    assert skip("Sam decided to skip the VX-200.") is None
    assert skip("Sam decided to skip the VX-20.") == "number 20 not in the record"  # the whole name, never a piece of one
    assert skip("Sam decided to skip 200 of them.") == "number 200 not in the record"  # an amount is still his to give
    assert skip("Sam decided to skip the VX-200.", "is that device any good?") == "number 200 not in the record"  # only Claude named it
    assert skip("Sam's surgery was in mid-2024, at week-6.", "the surgery was last summer") == "number 2024 not in the record"
    # a when or a how-often he wrote glued, of one thing, never dates or doses another
    earlier = "dad's bypass was mid-2024. doc said the other one 400 q6h, and I took it x2. my Q3 was rough, post-op-day-3 worst"
    for text, n in [("Sam had his own scan in mid-2024.", "2024"), ("Sam skips it q6h.", "6"), ("Sam skipped it x2.", "2"),
                    ("Sam skipped it in Q3.", "3"), ("Sam skipped it on post-op-day-3.", "3")]:
        assert skip(text, earlier) == f"number {n} not in the record", text
    # never "one" (mostly a pronoun), nor the first word of a larger number
    later[21] = "no one told me, I'll start it with two hundred units"
    start = lambda text: capture.check(fact(21, text, "I'll start it"), later, {}, "2026-09-22")
    assert start("Sam will start 1 tablet.") == "number 1 not in the record" and start("Sam will start 2 units.") == "number 2 not in the record"
    assert capture.check(fact(15, "Sam's pain was 7 out of 10 on 2026-09-22.", "pain was 7/10 today"), later, {}, "2026-09-22") is None


@pytest.mark.fast
def test_the_question_he_answered_is_in_claudes_turn_just_before_his_words(env):
    path = env["tmp"] / "projects" / "-Users-x-repos-notes" / "s.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text("\n".join([
        said("how is my knee?"),
        turn("assistant", [{"type": "text", "text": "Did you take 10mg of the tablets?"},
                           {"type": "text", "text": "I'll check the notes either way."}]),
        said("yes"),
        reply("How many tablets a day?"),
        json.dumps({"type": "attachment", "attachment": {"type": "queued_command", "prompt": "two"}}),
        reply("Thanks, noted."),
        turn("user", "Base directory for this skill: ...", meta=True),
        reply("Shall I log the swelling as 4 mm?"),
        said("sure"),
    ]) + "\n")
    s = capture._parse(path)
    later, turns = capture.owners(s), capture.turn_before(s)
    why = lambda line, quote, asked, text: capture.check({"line": line, "quote": quote, "answering": asked, "text": text},
                                                         later, turns, "2026-10-18")
    assert why(3, "yes", "Did you take 10mg of the tablets?", "Sam took 10mg of the tablets.") is None  # not the turn's last block
    assert why(3, "two", "How many tablets a day?", "Sam takes two tablets a day.") is None  # sent while Claude worked: same line
    assert why(9, "sure", "Shall I log the swelling as 4 mm?", "Sam's swelling was 4 mm.") is None  # asked after a skill's turn
    assert why(9, "sure", "Did you take 10mg of the tablets?", "Sam took 10mg.") == "question not in Claude's words"  # two turns back
    # a plan he agrees to adopts amounts Claude gave in its last few turns; any other kind keeps to his words and the question
    recent = capture.turn_before(s, capture.RECENT)
    assert capture.turn_before(s, 1) == turns and all(recent[line].endswith(turn) for line, turn in turns.items())
    adopts = lambda text, recent=recent: capture.check({"line": 9, "quote": "sure", "text": text}, later, turns, "2026-10-18", "", recent)
    assert adopts("Sam will take 10mg of the tablets.") is None
    assert adopts("Sam will take 30mg of the tablets.") == "number 30 not in the record"  # an amount Claude never gave
    assert adopts("Sam will take 10mg of the tablets.", turns) == "number 10 not in the record"  # not in the turns handed in
    assert adopts("Sam took 10mg of the tablets.", None) == "number 10 not in the record"  # any other kind: an "ok" doesn't make a figure his


def test_a_fact_whose_reply_gives_its_question_as_null_is_filed_as_his_own_words(world):
    fact = {"line": 7, "text": "Sam's ache is better.", "quote": "the ache is better", "answering": None, "date": "not-sure"}
    out = run([], [fact])
    assert out["filed"] == 1 and not out["dropped"]
    [e] = [e for e in store.Store(world["repo"]).events() if e.fm.get("author") == "engram-capture"]
    assert e.body.endswith("- Sam: “the ache is better”\n")


def test_a_fact_whose_reply_gives_its_text_as_null_has_no_text_and_is_not_filed(world):
    fact = {"line": 7, "text": None, "quote": "the ache is better", "date": "not-sure"}
    out = run([], [fact])
    assert out["filed"] == 0 and [(d["why"], d["text"]) for d in out["dropped"]] == [("missing text or quote", "")]
    assert not [e for e in store.Store(world["repo"]).events() if e.fm.get("author") == "engram-capture"]


def test_a_fact_whose_reply_gives_its_quote_as_null_is_not_filed_even_where_his_words_say_none(world):
    world["path"].write_text(world["path"].read_text().replace("and the ache is better", "and none of it hurt, the ache is better"))
    fact = {"line": 7, "text": "Sam's ache is better.", "quote": None, "date": "not-sure"}
    out = run([], [fact])
    assert out["filed"] == 0 and [(d["why"], d["quote"]) for d in out["dropped"]] == [("quote not in Sam's words", "")]
    assert not [e for e in store.Store(world["repo"]).events() if e.fm.get("author") == "engram-capture"]


THEORY_TOML = TOML + """[links.theory]
rels = ["feeds", "shared-cause", "amplifier"]
"""


def node(id_, kind, short):
    return f"---\nid: {id_}\nkind: {kind}\nshort: {short}\n---\n# {short}\n\nAbout {short}.\n"


@pytest.fixture
def graph(env, monkeypatch):
    """A record with a theory graph, and a session where Claude proposes things and Sam agrees to some."""
    tmp = env["tmp"]
    repo = make_repo(tmp / "repos/health_notes", {".engram/engram.toml": THEORY_TOML, ".engram/README.md": PAGE_MD, "theory/node-A.md": node("node/A", "node", "stiffness"),
                                         "theory/node-B.md": node("node/B", "node", "knee"),
                                         "theory/loop-1.md": node("loop/1", "loop", "Loop 1"),
                                         "evidence/staging/P-01.md": "# P-01 Cold and the knee\n"})
    env["set_repo"]("medical", repo)
    st = store.Store(repo)
    with st.transaction() as tx:
        tx.add({"title": "old", "date": "2026-01-01", "kind": "observation", "about": ["series/_observations"]}, "- old\n")
        tx.add({"title": "P-01: proposed", "date": "2026-02-01", "kind": "status", "about": ["pattern/P-01"], "status": "proposed",
                "recorded": "2026-02-01T10:00:00-07:00"}, "")
    root = tmp / "projects"
    monkeypatch.setattr("engram.sources.sessions.ROOT", root)
    path = root / "-Users-x-repos-health-notes" / "s2.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text("\n".join([
        said("the cold days line up with the achy knee again"),
        reply("Should we mark P-01 as provisional now?"),
        said("yes, mark it provisional"),
        reply("I think the knee tension amplifies the stiffness."),
        said("ok"),
        reply("Maybe the cold pattern is confirmed, too."),
        said("I feel pretty hopeless about all of this, nothing ever gets better"),
        reply("That sounds hard."),
        said("I'm discouraged but my knee is stiff today"),
        reply("Noted."),
    ]) + "\n")
    setup.setup(repo, tmp / "LaunchAgents", load=False)
    return {"repo": repo}


def captured(repo, kind=None):
    return [e for e in store.Store(repo).events(kind=kind) if e.fm.get("author") == "engram-capture"]


def ask_theory(theory, facts=(), calls=None):
    def ask(prompt):
        if calls is not None:
            calls.append(prompt)
        return json.dumps({"facts": list(facts), "theory": theory}), 0.0
    return ask


def test_a_status_sam_agrees_to_is_filed_and_one_only_claude_proposed_is_not(graph):
    calls = []
    agreed = {"line": 3, "quote": "yes, mark it provisional", "answering": "Should we mark P-01 as provisional now?",
              "status": {"id": "pattern/P-01", "to": "provisional"}}
    claudes = {"line": 5, "quote": "Maybe the cold pattern is confirmed", "status": {"id": "pattern/P-01", "to": "confirmed"}}
    unknown = {"line": 3, "quote": "yes", "answering": "Should we mark P-01 as provisional now?",
               "status": {"id": "pattern/P-99", "to": "provisional"}}
    odd = {"line": 3, "quote": "yes", "status": {"id": "pattern/P-01", "to": "probably"}}
    out = hourly.run(ask=ask_theory([agreed, claudes, unknown, odd], calls=calls), summaries=False, now=LATER)
    assert "pattern/P-01\tpattern\tproposed" in calls[0] and "loop/1" in calls[0]  # real ids and statuses go to the model
    assert out["filed"] == 1
    assert sorted(d["why"] for d in out["dropped"]) == ["quote not in Sam's words", "unknown status probably",
                                                       "unknown theory id pattern/P-99"]
    [st] = captured(graph["repo"], "status")
    assert st.about == ["pattern/P-01"] and st.fm["status"] == "provisional" and st.fm["by"] == "sam"
    assert "agreeing to “Should we mark P-01 as provisional now?”" in st.body
    from engram import theory
    assert theory.load(graph["repo"]).status["pattern/P-01"][0] == "provisional"  # the latest status event wins


def test_a_status_whose_reply_gives_its_question_as_null_is_filed_as_his_own_words(graph):
    agreed = {"line": 3, "quote": "yes, mark it provisional", "answering": None, "status": {"id": "pattern/P-01", "to": "provisional"}}
    out = hourly.run(ask=ask_theory([agreed]), summaries=False, now=LATER)
    assert out["filed"] == 1 and not out["dropped"]
    [st] = captured(graph["repo"], "status")
    assert st.fm["status"] == "provisional" and st.body == "- Sam: “yes, mark it provisional”\n"


def test_a_link_sam_agrees_to_is_a_theory_link_in_links_jsonl(graph):
    link = {"from": "node/B", "to": "node/A", "rel": "amplifier", "mechanism": "knee tension raises the urge to rest",
            "strength": "medium"}
    ok = {"line": 5, "quote": "ok", "answering": "I think the knee tension amplifies the stiffness.", "link": link}
    bad_rel = {**ok, "link": {**link, "rel": "causes"}}
    bad_id = {**ok, "link": {**link, "to": "node/Z"}}
    out = hourly.run(ask=ask_theory([ok, bad_rel, bad_id]), summaries=False, now=LATER)
    assert out["filed"] == 1 and sorted(d["why"] for d in out["dropped"]) == ["unknown rel causes", "unknown theory id node/Z"]
    [e] = captured(graph["repo"], "link")
    assert e.path.startswith("events/links.jsonl:")
    assert git(graph["repo"], "status", "--porcelain", "--", "events").strip() == ""  # appended and committed through the store
    assert (e.fm["family"], e.fm["rel"], e.fm["from"], e.fm["to"], e.fm["strength"], e.fm["by"]) == \
        ("theory", "amplifier", "node/B", "node/A", "medium", "sam")
    from engram import theory
    [edge] = theory.load(graph["repo"]).joins()
    assert edge.note.startswith("knee tension raises the urge to rest") and edge.since == "2026-10-18"


def test_a_theory_link_whose_reply_gives_its_mechanism_as_null_is_not_written_to_links_jsonl(graph):
    link = {"from": "node/B", "to": "node/A", "rel": "amplifier", "mechanism": None, "strength": "medium"}
    ok = {"line": 5, "quote": "ok", "answering": "I think the knee tension amplifies the stiffness.", "link": link}
    out = hourly.run(ask=ask_theory([ok]), summaries=False, now=LATER)
    assert out["filed"] == 0 and [d["why"] for d in out["dropped"]] == ["mechanism missing or over 40 words"]
    assert not captured(graph["repo"], "link") and not (graph["repo"] / "events/links.jsonl").exists()


def test_a_structural_revision_whose_reply_gives_its_why_as_null_is_refused_as_needing_why(graph, monkeypatch):
    monkeypatch.setenv("ENGRAM_NO_RELINK", "1")  # a change that lands starts its re-check, which would call the model
    st = store.Store(graph["repo"])
    with st.transaction() as tx:  # loop/1: stiffness feeds the knee, and the knee the stiffness
        for i, (a, b) in enumerate([("node/A", "node/B"), ("node/B", "node/A")], 1):
            tx.add({"title": f"Loop 1 {a} feeds {b}", "date": "2026-01-01", "kind": "link", "about": ["loop/1"], "from": a,
                    "to": b, "family": "theory", "rel": "feeds", "loop": "loop/1", "step": i, "since": "2026-01-01"}, f"step {i}")
    ops = [{"op": "add-node", "id": "node/X", "title": "Hip tightness", "short": "hip"},
           {"op": "insert-step", "loop": "loop/1", "after": "node/A", "node": "node/X", "mechanisms": ["stiff → hip", "hip → knee"]}]
    revision = {"ops": ops, "line": 5, "quote": "ok", "answering": "I think the knee tension amplifies the stiffness.", "why": None}

    def ask(prompt):
        if "Write the change as\noperations" in prompt:  # the structural backstop's call
            return json.dumps(revision), 0.0
        return json.dumps({"facts": [], "theory": [], "structural": 5}), 0.0
    out = hourly.run(ask=ask, summaries=False, now=LATER)
    assert out["filed"] == 0 and [d["why"] for d in out["dropped"]] == ["retiring node/A → node/B needs why (--why)"]
    assert not (graph["repo"] / "theory/node-x.md").exists()


@pytest.mark.parametrize("step", [0, 1])
def test_the_same_theory_link_twice_is_filed_once(graph, monkeypatch, step):
    clock(monkeypatch, step)
    link = {"from": "node/B", "to": "node/A", "rel": "amplifier", "mechanism": "knee tension raises the urge to rest",
            "strength": "medium"}
    ok = {"line": 5, "quote": "ok", "answering": "I think the knee tension amplifies the stiffness.", "link": link}
    out = hourly.run(ask=ask_theory([ok, dict(ok)]), summaries=False, now=LATER)
    assert out["filed"] == 1 and len(captured(graph["repo"], "link")) == 1


def test_an_agreement_counts_only_for_claudes_turn_just_before_it(graph):
    link = {"from": "node/B", "to": "node/A", "rel": "amplifier", "mechanism": "knee tension raises the urge to rest",
            "strength": "medium"}
    near = {"line": 5, "quote": "ok", "answering": "I think the knee tension amplifies the stiffness.", "link": link}
    far = {"line": 5, "quote": "ok", "answering": "Should we mark P-01 as provisional now?",
           "status": {"id": "pattern/P-01", "to": "provisional"}}
    out = hourly.run(ask=ask_theory([near, far]), summaries=False, now=LATER)
    assert out["filed"] == 1 and [d["why"] for d in out["dropped"]] == ["question not in Claude's words"]
    assert len(captured(graph["repo"], "link")) == 1 and not captured(graph["repo"], "status")


def add_session(world, name, lines, ts):
    path = world["path"].parent / f"{name}.jsonl"
    path.write_text("\n".join(said(t, ts) if i % 2 == 0 else reply(t, ts) for i, t in enumerate(lines)) + "\n")
    return path


@pytest.fixture
def knee(world):
    """The record already holds a week of knee-tablet entries; a later session repeats them in other words."""
    st = store.Store(world["repo"])
    with st.transaction() as tx:
        tx.add({"title": "Quillmar started; Zentrafen stopped", "date": "2026-09-21", "kind": "observation",
                "about": ["series/_observations"]}, "- switched tablets\n")
        tx.add({"title": "Knee a bit stiffer over first 2 days of Quillmar; stair climbing induced soreness",
                "date": "2026-09-23", "kind": "observation", "about": ["series/_observations"]}, "- noticed both\n")
        tx.add({"title": "Long ago", "date": "2026-06-01", "kind": "observation", "about": ["series/_observations"]}, "- far\n")
        tx.add({"title": "Torvanex stopped", "date": "2026-09-01", "kind": "med-change", "about": ["series/_observations"],
                "entity": "Torvanex (torvanexide)", "status": "stopped", "aliases": ["TVX tablets"]}, "- stopped\n")
        tx.add({"title": "Brevonal prescribed, never started", "date": "2026-08-01", "kind": "med-change",
                "about": ["series/_observations"], "entity": "Brevonal", "status": "prescribed-not-started"}, "- never\n")
    world["path"].unlink()  # only the new session is due
    path = add_session(world, "s3", ["my knee is a bit stiffer in the 2 days since Quillmar, and the stairs made it sore",
                                     "Noted.", "torvanex quietly stopped, and I never used brevonal", "Ok.",
                                     "I started it about 2 days ago", "Ok.", "back in August the swelling began", "Ok."],
                       "2026-09-23T20:00:00Z")
    return path


def test_a_relative_day_is_counted_from_when_he_said_it_and_a_bare_month_stays(knee):
    facts = [{"line": 5, "text": "Sam started Quillmar", "quote": "I started it about 2 days ago", "date": "2026-09",
              "kind": "observation"},
             {"line": 7, "text": "\"Swelling began\"", "quote": "back in August the swelling began", "date": "2026-08",
              "kind": "observation"}]
    out = run([], facts, now=datetime(2026, 9, 23, 23, 0, tzinfo=timezone.utc), dry_run=True)
    started, swelling = out["would_file"]
    assert (started["title"], started["date"], started["date_note"], started["approx"]) == ("Started Quillmar", "2026-09-21", "approx", "true")
    assert (swelling["title"], swelling["date"]) == ("Swelling began", "2026-08") and "approx" not in swelling
    assert "“I started it about 2 days ago”" in started["body"]  # the verbatim quote stays in the body


@pytest.mark.fast
def test_relative_phrases():
    days = lambda w: [(a, est) for a, b, est, _ in capture.relative_days(w, "2026-09-23")]  # a Wednesday
    assert days("about 2 days ago") == [("2026-09-21", True)]
    assert days("3 days ago") == [("2026-09-20", False)]
    assert days("last night") == [("2026-09-22", False)]
    assert days("since Monday") == [("2026-09-21", False)]
    assert days("since Wednesday") == [("2026-09-16", False)]
    assert days("this week") == [("2026-09-21", True)]
    assert days("a few days ago") == [("2026-09-20", True)]
    assert capture.relative_days("3 months ago", "2026-05-31") == [("2026-02-28", "2026-02-28", True, "3 months ago")]  # by calendar months
    assert days("the day before yesterday") == [("2026-09-21", False)]
    assert days("the night before last week's game") == [("2026-09-16", True)]  # "last week" is read as it always was
    assert days("1.5 years ago") == [("2025-03-23", True)] and days("half a year ago") == [("2026-03-23", True)]  # never "5 years", "a year"
    assert days("a year and a half ago") == [("2025-03-23", True)] and days("1.25 years ago") == []  # a count never starts inside a number
    assert days("48 hours ago") == [("2026-09-21", True)] and days("it started 72 hours ago") == [("2026-09-20", True)]  # days back, an estimate
    assert days("36 hours ago") == [("2026-09-21", True)] and days("30 hours ago") == [("2026-09-22", True)]  # the nearest day
    assert days("approximately 48 hours ago") == [("2026-09-21", True)] and days("a good 48 hours ago") == [("2026-09-21", True)]  # never firm
    today = [("2026-09-23", False)]  # anything but one plain count is read as it always was
    for other in ("5 hours ago", "half an hour ago", "24 or 48 hours ago", "24–48 hours ago", "24 - 48 hours ago", "24/48 hours ago",
                  "between 24 and 48 hours ago", "24 to 48 hours ago", "24 through 48 hours ago", "24, maybe 48 hours ago", "24 if not 48 hours ago",
                  "less than 24 hours ago", "under 48 hours ago", "almost 48 hours ago", "more than 48 hours ago", "within 48 hours ago", "like 48 hours ago", "probably 48 hours ago",
                  "48 hours ago or so", "at 3pm, 48 hours ago"):
        assert [(a, est) for a, b, est, _ in capture.relative_days(other, "2026-09-23")] == today, other


@pytest.mark.fast
def test_a_time_further_back_than_the_calendar_goes_dates_nothing_and_the_fact_is_still_filed():
    for words in ("my family came here 3000 years ago", "that was 999999 days ago", "100000000 hours ago, give or take"):
        assert capture.relative_days(words, "2026-10-18") == [], words  # no day it can name, and never "today"
        fact = {"line": 1, "text": "Sam's family history goes far back.", "quote": words, "date": "not-sure"}
        assert capture.check(fact, {1: words}, {}, "2026-10-18") is None, words
        fm, _ = capture.entry(fact, "2026-10-18", "s1", ["observation"], [], "", words)
        assert (fm["date"], fm["date_note"]) == ("not-sure", "reported; when it happened wasn't said"), words


def test_a_fact_dated_further_back_than_the_calendar_goes_is_filed_and_still_counts_as_one_of_its_quotes_dates(world):
    far, both = "my family came here 3000 years ago", "my family came here 3000 years ago, my aunt told me yesterday"
    world["path"].write_text("\n".join([said(far), reply("Noted."), said(both), reply("Noted.")]) + "\n")
    facts = [{"line": 1, "text": "Family came here long ago.", "quote": far, "date": "not-sure"},
             {"line": 3, "text": "Aunt told him about the family.", "quote": both, "date": "not-sure"}]
    out = run([], facts)
    assert (out["error"], out["filed"]) == (None, 2)
    got = {e.fm["title"]: e.fm for e in store.Store(world["repo"]).events() if e.fm.get("author") == "engram-capture"}
    assert got["Family came here long ago."]["date"] == "not-sure"
    aunt = got["Aunt told him about the family."]  # two ways of saying when, and the model didn't pick: never yesterday
    assert aunt["date"] != "2026-10-17" and "as_said" not in aunt


@pytest.mark.fast
def test_a_stretch_up_to_the_day_said_is_read_and_what_only_looks_like_one_is_not():
    span = lambda w: [(a, b) for a, b, _ in capture.stretches(w, "2026-09-23")]
    assert span("the past week and a half-ish") == [("2026-09-12", "2026-09-23")] and span("the last 3 months") == [("2026-06-23", "2026-09-23")]
    assert span("past couple of weeks") == [("2026-09-09", "2026-09-23")] and span("for the past month or so") == [("2026-08-23", "2026-09-23")]
    for not_one in ("the relief didn't last a week", "the last two weeks of September", "my last 3 months at the old job", "last week",
                    "the past weeks", "the past day or two", "past week 3 of the plan", "the last week before the trip"):
        assert span(not_one) == [], not_one  # the verb, a stretch of or beside something else, no length


SAID = "2026-10-24"  # a Saturday


def filed(quote: str, date: str = "not-sure") -> dict:
    """The front matter a fact with this quote and the model's date files as, said on SAID."""
    return capture.entry({"text": "Knee ached", "quote": quote, "date": date}, SAID, "s1", ["observation"], [], "", quote)[0]


def when(fm: dict) -> tuple:
    return tuple(fm.get(k) for k in ("date", "approx", "range_from", "range_to", "as_said"))


@pytest.mark.fast
def test_a_fact_whose_own_when_is_a_stretch_is_filed_as_the_stretch_and_what_he_gave_stands():
    def fm(date, words, quote="the knee ached after the stairs", said=SAID, **more):
        return capture.entry({"text": "Knee ached after the stairs", "quote": quote, "date": date, **more}, said, "s1", ["observation"], [], "", words)[0]
    rough = "a rough report of the past week and a half-ish. the knee ached after the stairs"
    half = "the past week and a half-ish"
    # the reply gives the fact's when as his stretch, and its day lies inside: his stretch, in his words
    assert when(fm("2026-10-15", rough, as_said=half)) == ("2026-10-13", "true", "2026-10-13", SAID, half)
    assert when(fm("2026-09", "the last 3 months were rough. the knee ached after the stairs", as_said="the last 3 months"))[:4] == \
        ("2026-07-24", "true", "2026-07-24", SAID)
    both = "the past 3 months, and worse these last 2 weeks"
    assert when(fm("2026-10-22", both + ". the knee ached after the stairs", as_said=both))[2] == "2026-10-10"  # the shortest that holds it
    # a stretch the message names that the reply doesn't give as this fact's when doesn't date it: as before, never said
    assert fm("2026-10-15", rough)["date"] == "not-sure" and fm("2026-10-15", rough, as_said="after the stairs")["date"] == "not-sure"
    third = "The past week was rough. On the 3rd I fell"  # his own when, which code can't count, is never traded for the stretch
    assert when(fm("2026-10-20", third, "On the 3rd I fell", as_said="On the 3rd"))[::4] == ("not-sure", "On the 3rd")
    assert fm("2026-10-15", "how was the past week?\nbad, the knee ached after the stairs", as_said="the past week", answering="how was the past week?")["date"] == "not-sure"
    # words that aren't his, a date only overlapping the stretch or outside it, or a year, isn't a point in it
    assert fm("2026-10-15", rough, as_said="the past two weeks")["date"] == "not-sure"
    for guess in ("2026-10", "2019-05-01", "2026"):
        assert fm(guess, rough, as_said=half)["date"] == "not-sure", guess
    assert fm("2025", "the past 3 years were hard. the knee ached after the stairs", as_said="the past 3 years")["date"] == "not-sure"
    assert capture.stretches("the past 3000 years", SAID) == []
    assert fm(SAID, rough, as_said=half)["date"] == SAID  # the day he said it stands
    # a fact tied to a landmark keeps the landmark's date, whatever stretch it names
    blur = "The past 3 months have been a blur. The move came and the knee ached after the stairs"
    pinned = capture.entry({"text": "Knee ached", "quote": "The move came and the knee ached after the stairs", "date": "2026-09-20", "landmark": "move",
                            "as_said": "The past 3 months"}, SAID, "s1", ["observation"], [], "", blur, marks={"move": "2026-09-20"})[0]
    assert (pinned["date"], pinned.get("landmark"), pinned.get("range_from")) == ("2026-09-20", "move", None)
    # a day, month or year he did give stands, even when the reply names the stretch beside it
    sore = "my knee has been sore the past week and "
    assert when(fm("2026-10-22", sore + "I fell on Thursday", sore + "I fell on Thursday", as_said="the past week"))[:3] == ("2026-10-22", None, None)
    assert when(fm("2026-10-23", sore + "worst yesterday", sore + "worst yesterday", as_said="the past week"))[:3] == ("2026-10-23", None, None)
    job = "The past two months have been rough. I started the new job in October"
    assert fm("2026-10-01", job, "I started the new job in October", as_said="The past two months")["date"] == "2026-10"
    assert fm("2019-06-01", "sore for the past 10 years, and had surgery in 2019", "had surgery in 2019", as_said="the past 10 years")["date"] == "2019"


@pytest.mark.fast
def test_his_date_words_are_kept_and_his_hedges_set_the_ends():
    from engram import periods
    assert when(filed("a couple of weeks ago my knee ached")) == ("2026-09-26", "true", "2026-09-26", "2026-10-17", "a couple of weeks ago")
    assert when(filed("two or three weeks ago it ached")) == ("2026-10-03", "true", "2026-10-03", "2026-10-10", "two or three weeks ago")
    assert when(filed("a year or two ago it ached")) == ("2024-10-24", "true", "2024-10-24", "2025-10-24", "a year or two ago")
    assert when(filed("one or two years ago it ached")) == ("2024-10-24", "true", "2024-10-24", "2025-10-24", "one or two years ago")
    assert when(filed("it ached last spring")) == ("2026-03-01", "true", "2026-03-01", "2026-05-31", "last spring")
    assert when(filed("it ached in late September")) == ("2026-09-21", "true", "2026-09-21", "2026-09-30", "late September")
    assert when(filed("it ached early 2024")) == ("2024-01-01", "true", "2024-01-01", "2024-04-30", "early 2024")
    assert when(filed("it ached mid-1998")) == ("1998-05-01", "true", "1998-05-01", "1998-08-31", "mid-1998")
    six = filed("about six months ago it ached")  # a point, widened when read: about two months either way
    assert when(six) == ("2026-04-24", "true", None, None, "about six months ago")
    a, b = periods.of(six, SAID)
    assert 50 <= (date(2026, 4, 24) - a).days <= 70 and b - date(2026, 4, 24) == date(2026, 4, 24) - a
    ten = filed("about ten years ago it ached")
    assert when(ten)[:2] == ("2016-10-24", "true")
    a, _ = periods.of(ten, SAID)
    assert 2 * 365 <= (date(2016, 10, 24) - a).days <= 3 * 366
    assert when(filed("yesterday it ached", SAID)) == ("2026-10-23", None, None, None, "yesterday")
    for quote in ("a couple of weeks ago my knee ached", "two or three weeks ago", "a year or two ago", "last spring", "late September"):
        fm = filed(quote)
        assert fm["range_from"] <= fm["range_to"] and fm["date"] == fm["range_from"], quote
    for quote in ("a couple of weeks ago", "two or three weeks ago", "a year or two years ago"):  # one span, no point inside it
        assert [a < b for a, b, *_ in capture.relative_days(quote, SAID)] == [True], quote


@pytest.mark.fast
def test_a_written_date_or_a_month_stays_as_said_and_code_counts_over_the_model():
    assert when(filed("on the 3rd of September it ached", "2026-09-03")) == ("2026-09-03", None, None, None, None)
    assert when(filed("on the 3rd of September, about six months ago", "2026-09-03"))[:3] == ("2026-09-03", None, None)
    for quote in ("in September it ached", "before September it was fine", "since September it aches"):
        assert when(filed(quote, "2026-09")) == ("2026-09", None, None, None, None), quote
    assert when(filed("3 weeks ago it ached", "2026-10-10"))[:2] == ("2026-10-03", "true")  # code's count, not the model's day
    assert filed("yesterday, and 3 days ago", "2026-10-21")["date"] == "2026-10-21"  # two phrases: the model's day must be one
    assert filed("yesterday, and 3 days ago", "2026-10-23")["date"] == "2026-10-23"
    for model in ("not-sure", SAID, "2016"):
        fm = filed("it ached ages ago", model)  # an "ago" code can't count is not sure, never the day said
        assert (fm["date"], "as_said" in fm) == ("not-sure", False), model
    assert when(filed("two hours ago it ached", SAID))[:2] == (SAID, None)  # counted: today


@pytest.mark.fast
def test_the_verb_may_a_later_third_his_words_in_the_text_and_a_written_day_over_a_count():
    assert when(filed("staying up late may be why it aches", SAID)) == (SAID, None, None, None, None)
    assert when(filed("it ached in late May"))[2:] == ("2026-05-21", "2026-05-31", "late May")
    assert when(filed("it ached late May 2024"))[2:4] == ("2024-05-21", "2024-05-31")
    assert when(filed("the summer of 1998 it ached", "1998")) == ("1998-06-01", "true", "1998-06-01", "1998-08-31", "summer of 1998")
    assert capture.relative_days("late October", "2026-10-05")[0][:2] == ("2025-10-21", "2025-10-31")  # the latest one up to then
    assert capture.relative_days("early October", "2026-10-05")[0][:2] == ("2026-10-01", "2026-10-10")
    fm = capture.entry({"text": "Knee ached yesterday", "quote": "my knee ached", "date": "not-sure"}, SAID, "s1",
                       ["observation"], [], "", "my knee ached")[0]
    assert when(fm) == ("2026-10-23", None, None, None, None)  # read from the text; as_said only from his quote
    assert when(filed("on the 3rd of September, about six months ago", "2026-09-03")) == ("2026-09-03", None, None, None, None)
    assert when(filed("on the 3rd of September it ached", "2026-09-03")) == ("2026-09-03", None, None, None, None)
    # a day written without its year only confirms the model's date, never sets one; "may" alone is mostly the verb
    assert filed("on March 15th it ached", "2025-03-15")["date"] == "2025-03-15"
    assert filed("I booked the scan for Nov 12", SAID)["date"] == SAID
    assert filed("I may 5 times a day", SAID)["date"] == SAID
    assert filed("since 3 May I take 20 mg", "2025-05-03")["date"] == "2025-05-03"
    assert when(filed("it ached on September 3rd 2019")) == ("2019-09-03", None, None, None, None)  # its own year
    # a written date is one of the quote's phrases: with two or more, the model's date must fall in one
    assert filed("my appointment is on Nov 12, and yesterday my knee ached", "2026-10-23")["date"] == "2026-10-23"
    assert filed("on September 3rd 2019, about seven years ago", "2019-09-03")["date"] == "2019-09-03"
    assert filed("since Oct 1, and it ached yesterday", "2026-10-23")["date"] == "2026-10-23"
    assert filed("on the 3rd of September, about six months ago")["date"] == "not-sure"  # a not-sure model stays not sure
    assert when(filed("an hour or two ago it ached", SAID))[:2] == (SAID, None)
def _landmarks(tmp_path, entries: list[dict], links: list[dict] = ()) -> dict:
    (tmp_path / ".engram").mkdir(parents=True)
    (tmp_path / ".engram/engram.toml").write_text('[domain]\nname = "medical"\ncommit = "none"\n')
    st = store.Store(tmp_path)
    for fm in entries:
        st.add({"kind": "observation", "title": "x", **fm}, "- x\n")
    for fm in links:
        st.add({"kind": "link", "title": "corrected", "date": "2026-10-01", "family": "timeline", **fm}, "")
    return capture.landmarks(store.Store(tmp_path))


BORN = "1990-06-15"  # made up


@pytest.mark.fast
def test_a_landmark_is_dated_by_the_firm_entry_heading_its_chain(tmp_path):
    born = {"id": "20261001-090000-observation-b0b0", "date": BORN, "landmark": "birth"}
    assert _landmarks(tmp_path / "a", [born]) == {"birth": BORN}
    assert _landmarks(tmp_path / "b", [{"date": "1990-06-01", "approx": "true", "landmark": "birth"}]) == {}  # a pinned memory isn't firm
    assert _landmarks(tmp_path / "c", [born, {"date": "1991-02-03", "landmark": "birth"}]) == {}  # two unlinked dates: ambiguous
    fix = {"id": "20261002-090000-observation-c1c1", "date": "1990-07-15", "landmark": "birth"}
    assert _landmarks(tmp_path / "d", [born, fix], [{"from": fix["id"], "to": born["id"], "rel": "supersedes"}]) == {"birth": "1990-07-15"}
    assert _landmarks(tmp_path / "e", [{"date": "1990-06", "landmark": "birth"}, born]) == {"birth": BORN}  # a month restating a day


@pytest.mark.fast
def test_an_age_is_years_from_the_birth_landmark_else_not_sure():
    age = lambda quote, birth=BORN, model="not-sure": when(capture.entry(
        {"text": "Knee ached", "quote": quote, "date": model}, SAID, "s1", ["observation"], [], "", quote,
        marks={"birth": birth} if birth else {})[0])
    assert age("when I was 12 my knee ached") == ("2002-06-15", "true", "2002-06-15", "2003-06-14", "when I was 12")
    assert age("it ached at age 12") == age("aged 12, it ached")[:4] + ("at age 12",)
    assert age("ages 12-14 it ached")[2:4] == ("2002-06-15", "2005-06-14")
    assert age("at 12 years old it ached")[2:4] == ("2002-06-15", "2003-06-14")
    assert age("in my teens it ached")[2:4] == age("in adolescence it ached")[2:4] == ("2002-06-15", "2009-06-14")
    assert age("when I was 12 my knee ached", birth=None) == ("not-sure", None, None, None, "when I was 12")
    assert age("in 2004, when I was 12, it ached", model="2004")[:3] == ("2004", None, None)  # a firmer date wins
    assert age("when I was twelve my knee ached")[2:] == ("2002-06-15", "2003-06-14", "when I was twelve")
    assert age("when I was twenty-five, it ached")[2:] == ("2015-06-15", "2016-06-14", "when I was twenty-five")
    for quote in ("ages 15-17 it ached", "when I was twenty-five, it ached", "ages 12 to 14 it ached", "ages 17-15 it ached",
                  "aged twenty one, it ached", "in my teens it ached"):
        assert age(quote)[2] <= age(quote)[3], quote  # ends always from <= to
    assert age("when I was 12 I broke my arm")[2:4] == age("when I was 12, it ached")[2:4] == ("2002-06-15", "2003-06-14")
    assert age("when I was 40 it will ache") == ("not-sure", None, None, None, "when I was 40")  # starts after it was said
    for quote, model in (("I take it at 20 mg", SAID), ("2–3 times a day it aches", SAID), ("I woke at 3 with it", SAID),
                         ("when I was 3 weeks in it ached", SAID), ("when I was 5 minutes into the run", SAID),
                         ("when I was 2 years into treatment", SAID), ("when I was 10 km into the run", SAID),
                         ("when I was 80 kg it ached", SAID)):
        assert age(quote, model=model)[0] == SAID and "as_said" not in filed(quote, model), quote


MOVED = "2016-10-01"  # made up


@pytest.mark.fast
def test_a_landmark_pins_a_memory_and_a_firm_fact_dates_it():
    from engram import periods
    pin = lambda quote, marks={"move": MOVED}, **f: capture.entry(
        {"text": "Knee ached", "quote": quote, "date": "not-sure", "landmark": "move", **f}, SAID, "s1", ["observation"], [],
        "", quote, marks=marks)[0]
    dating = pin("we moved to the coast on 2016-10-01", marks={})
    assert (dating["date"], dating.get("approx"), dating["landmark"]) == (MOVED, None, "move")  # it dates the move
    memory = pin("it started around when I moved", as_said="around when I moved")
    assert when(memory) == (MOVED, "true", None, None, "around when I moved") and memory["landmark"] == "move"
    a, b = periods.of(memory, SAID)  # the move's date plus a fixed pad, not a share of ten years
    assert (date(2016, 10, 1) - a).days == (b - date(2016, 10, 1)).days == periods.PAD
    assert pin("it started around when I moved", date=MOVED)["date"] == MOVED  # the model copying the list's date
    undated = pin("it started around when I moved", marks={}, as_said="around when I moved")
    assert (undated["date"], undated["landmark"], undated["as_said"]) == ("not-sure", "move", "around when I moved")
    assert "as_said" not in pin("it started around when I moved", as_said="right after the move")  # not his words
    assert pin("yesterday, around when I moved", as_said="around when I moved")["as_said"] == "yesterday"  # code's phrase wins
    assert "landmark" not in pin("about ten years ago, around when I moved")  # his own hedge dates it
    assert periods.of({"date": BORN, "landmark": "birth"}, SAID) == (date(1990, 6, 15),) * 2  # a dating entry is its own day
    # a dating entry's date rests on his quote: the model's day said is no date of the move's, and pins like any memory
    for marks, got in (({"move": MOVED}, (MOVED, "true")), ({}, ("not-sure", None))):
        fm = pin("the itch started around when I moved", marks=marks, date=SAID, approx=False)
        assert (fm["date"], fm.get("approx"), fm["landmark"]) == (*got, "move")
    assert pin("the itch started around when I moved", date=SAID, approx=True)["date"] == MOVED
    assert (lambda fm: (fm["date"], fm.get("approx")))(pin("we moved today", marks={}, date=SAID)) == (SAID, None)
    assert pin(f"we moved on {SAID}", marks={}, date=SAID)["landmark"] == "move"  # a written day is his word for it
    assert pin("we moved", marks={}, text="Moved yesterday")["date"] == "not-sure"  # the model's text alone isn't evidence
    assert "as_said" not in capture.entry(  # his own message, not the question he answered
        {"text": "Knee ached", "quote": "yes", "date": "not-sure", "answering": "Did it start around the move?",
         "as_said": "around the move"}, SAID, "s1", ["observation"], [], "", "yes\nDid it start around the move?")[0]


def test_the_filer_is_shown_each_landmark_and_its_date(world):
    with store.Store(world["repo"]).transaction() as tx:
        tx.add({"title": "Moved to the coast", "date": MOVED, "kind": "observation", "landmark": "move",
                "about": ["series/_observations"]}, "- moved\n")
    calls = []
    run(calls, [], dry_run=True)
    assert f"move ({MOVED})" in calls[0]


@pytest.mark.fast
def test_a_two_ended_row_prints_both_ends(tmp_path, env):
    from engram import search, timeline
    from test_store import _searchable
    _searchable(tmp_path, env, "", {}, [
        ({"id": "20261024-090000-report-e5e5", "title": "Knee ached on the stairs", "date": "2026-03-01", "date_note": "approx",
          "approx": "true", "range_from": "2026-03-01", "range_to": "2026-05-31", "kind": "report", "about": ["story/knee"]}, "- ached\n"),
        ({"id": "20261024-090000-report-f6f6", "title": "Knee swelled after the walk", "date": "2026-04-24", "date_note": "approx",
          "approx": "true", "kind": "report", "about": ["story/knee"]}, "- swelled\n")])
    _, rows = timeline.chain("medical", ["knee"])
    assert [r["date"] for r in rows] == ["~2026-03-01 to 2026-05-31", "~2026-04-24"]
    assert rows[0]["what"].endswith("— Knee ached on the stairs") and "2026" not in rows[0]["what"]
    out = search.render(search.search("knee ached stairs", ["medical"], limit=5))
    assert "(~2026-03-01 to 2026-05-31, " in out


@pytest.mark.fast
def test_a_date_he_never_gave_is_not_sure_and_a_named_month_is_kept():
    said = "2026-10-24"  # a Saturday
    last_time = {"date": "2026-10-07", "quote": "Last time I was going to sleep"}
    assert capture.full_date(last_time, said, "Last time I was going to sleep and my back got tweaked") == ("never-said", False, {})
    assert capture.full_date({"date": "2026-10-07"}, said, "it was sometime in October") == ("2026-10", False, {})
    for day, words in [("2026-10-24", "my back is tight"), ("2026-10-23", "yesterday it hurt"), ("2026-10-07", "on Oct 7th"),
                       ("2026-10-07", "on 10/7"), ("2026-10-07", "7 October"), ("2026-10-20", "on Tuesday it flared"),
                       ("2026-10-18", "last weekend"), ("2026-10-10", "a couple of weeks ago")]:
        assert capture.said_date(day, words, said), (day, words)
    assert not capture.said_date("2026-05", "I may have", said) and capture.said_date("2026-05", "since may", said)
    assert capture.said_date("2026-09", "last month", said) and not capture.said_date("2026-08", "last month", said)
    fm, _ = capture.entry({"text": "Prior back cramp came lying flat", "quote": "Last time I was going to sleep", **last_time},
                          said, "s1", ["observation"], [], "", "Last time I was going to sleep")
    assert (fm["date"], fm["date_note"], fm["reported"]) == ("not-sure", "reported; when it happened wasn't said", said)


@pytest.mark.fast
def test_an_impossible_day_is_never_filed():
    assert capture.full_date({"date": "2026-02-30"}, "2026-03-02") == ("not-sure", False, {})
    fm, _ = capture.entry({"text": "Knee ached", "quote": "knee ached", "date": "2026-02-30"},
                          "2026-03-02", "s1", ["observation"], [], "", "knee ached")
    assert fm["date"] != "2026-02-30"


@pytest.mark.fast
def test_a_past_episode_dated_the_day_he_said_it_is_not_sure_and_a_month_is_the_latest_one():
    said, words = "2026-10-24", "Last time I was going to sleep and my back got tweaked"
    assert capture.full_date({"date": said, "quote": words}, said, words) == ("never-said", False, {})
    assert capture.full_date({"date": said, "quote": "it hurts again today"}, said, "it hurts again today") == (said, False, {"as_said": "today"})
    assert capture.said_date("2026-10", "in October", said) and capture.said_date("2025-11", "in November", said)
    assert not capture.said_date("2025-10", "in October", said) and not capture.said_date("2026-11", "in November", said)


@pytest.mark.fast
def test_a_past_episode_left_not_sure_is_never_filed_at_the_day_he_said_it():
    said, past = "2026-10-24", "Last time I was going to sleep my back got tweaked"
    assert capture.full_date({"date": "not-sure", "quote": past}, said, past) == ("never-said", False, {})
    assert capture.full_date({"date": "not-sure", "quote": "my back is tight"}, said, "my back is tight") == ("not-sure", False, {})
    for often in ("I take magnesium once a day", "I run once or twice a week", "once again my back is tight"):
        assert capture.full_date({"date": "not-sure", "quote": often}, said, often) == ("not-sure", False, {})  # how often, not when
    counted = "last time, 3 days ago, my back got tweaked"
    assert capture.full_date({"date": "not-sure", "quote": counted}, said, counted) == ("2026-10-21", False, {"as_said": "3 days ago"})
    note = lambda quote: (lambda fm: (fm["date"], fm["date_note"]))(capture.entry(
        {"text": "Back cramp", "quote": quote, "date": "not-sure"}, said, "s1", ["observation"], [], "", quote)[0])
    assert note(past) == ("not-sure", "reported; when it happened wasn't said")
    assert note("my back is tight") == (said, "reported")


def test_the_job_files_a_date_never_said_as_not_sure_and_an_undated_repeat_stays_dropped(world):
    with world["path"].open("a") as f:
        f.write(said("last time my back got tweaked going to sleep, and the bicycle knee is sore again", ts="2026-10-18T20:05:00Z") + "\n")
    back = {"line": 9, "text": "The earlier back cramp came going to sleep.", "quote": "last time my back got tweaked going to sleep",
            "date": "2026-10-07", "kind": "observation"}
    knee = {"line": 9, "text": "Bicycle knee is sore.", "quote": "the bicycle knee is sore again", "date": "2026-10-01",
            "kind": "observation"}
    from engram import ingest
    doc = world["repo"] / "reference/knee.md"
    doc.parent.mkdir(parents=True)
    doc.write_text("# Knee\n\nThe bicycle knee gets sore again now and then.\n")
    git(world["repo"], "add", "-A")
    git(world["repo"], "commit", "-qm", "doc")
    ingest.record("medical")
    calls, verified = [], []
    out = hourly.run(ask=fake([back, knee], calls, verified, stating("bicycle")), summaries=False,
                      now=LATER + timedelta(minutes=5), dry_run=True)
    filed = out["would_file"]
    assert [(f["title"], f["date"], f["date_note"]) for f in filed] == \
        [("The earlier back cramp came going to sleep.", "not-sure", "reported; when it happened wasn't said")]
    assert [d["text"] for d in out["dropped"] if d["why"].startswith("already in")] == ["Bicycle knee is sore."]


@pytest.mark.fast
def test_a_long_title_is_cut_at_a_word():
    text = "Left mid-trap cramp (centre line to scapula) plus a little left lat; came on at rest, sitting at the computer after waking up"
    assert capture.cut_title(text) == "Left mid-trap cramp (centre line to scapula) plus a little left lat; came on at rest, sitting at the computer after…"
    assert capture.cut_title("Short") == "Short"
    assert capture.cut_title("a" * 119 + " b", 120) == "a" * 119 + "…" and capture.cut_title("abc def", 3) == "abc…"


def test_refile_clears_the_mark_and_keeps_the_entries(world):
    calls = []
    fact = {"line": 7, "text": "Ache is better", "quote": "the ache is better", "date": "2026-10-18"}
    assert run(calls, [fact])["filed"] == 1 and run(calls)["sessions"] == 0
    assert capture.refile(["nomatch"]) == {"nomatch": []}
    assert capture.refile(["s"]) == {"s": ["s1"]}
    with capture.db() as c:
        assert c.execute("SELECT upto FROM filed").fetchone() == (0,)
    run(calls, [])
    assert len(calls) == 2 and "after line 0" in calls[1] and "Ache is better" in calls[1]  # read again, its entries shown
    assert len(captured(world["repo"])) == 1  # nothing deleted


def stating(phrase):
    """A stand-in for the repeat check's judgment: a candidate holding the phrase repeats the first record shown under
    it that holds it too."""
    def judge(prompt):
        out = []
        for block in re.split(r"\n(?=Candidate \d+ )", prompt)[1:]:
            m = re.match(r"Candidate (\d+) ", block)
            head, recs = block.split("Records:")
            for ref, text in re.findall(r"  - \[ref (.+?)\] (.*)", recs):
                if phrase in head.lower() and phrase in text.lower():
                    out.append({"n": int(m.group(1)), "ref": ref, "why": "same"})
                    break
        return out
    return judge


@pytest.fixture
def ankle(world):
    from engram import ingest
    doc = world["repo"] / "reference/treatments/ankle.md"
    doc.parent.mkdir(parents=True)
    doc.write_text("# Ankle brace\n\nThe ankle injury dates from a bicycle fall on 2019-06-02, landing on the right side.\n")
    git(world["repo"], "add", "-A")
    git(world["repo"], "commit", "-qm", "doc")
    ingest.record("medical")
    with world["path"].open("a") as f:
        f.write(said("my ankle started when I slid off my bicycle, and ice helped tonight", ts="2026-10-18T20:05:00Z") + "\n")
    return world


SLID = {"line": 9, "text": "The ankle injury began when Sam slid off his bicycle.", "quote": "my ankle started when I slid off my bicycle",
        "date": "2019-06-02", "kind": "observation"}
ICE = {"line": 9, "text": "Ice helped the ankle tonight.", "quote": "ice helped tonight", "date": "2026-10-18", "kind": "observation"}


def test_a_fact_already_in_a_document_is_dropped_and_a_new_detail_kept(ankle):
    calls, verified = [], []
    out = hourly.run(ask=fake([SLID, ICE], calls, verified, stating("bicycle")), summaries=False, now=LATER + timedelta(minutes=5))
    assert out["filed"] == 1 and [e.fm["title"] for e in captured(ankle["repo"])] == ["Ice helped the ankle tonight."]
    drop = [d for d in out["dropped"] if d["why"].startswith("already in")]
    assert drop == [{"session": "s1", "line": 9, "why": "already in reference/treatments/ankle.md#Ankle brace",
                     "text": "The ankle injury began when Sam slid off his bicycle."}]
    assert len(calls) == 1 and len(verified) == 1  # one repeat check per session, beside the one extraction


def test_the_repeat_check_is_shown_the_search_hits_on_the_candidates_own_text(ankle):
    calls, verified = [], []
    hourly.run(ask=fake([SLID], calls, verified), summaries=False, now=LATER + timedelta(minutes=5))
    prompt = verified[0]
    assert "Candidate 1 [" in prompt and "slid off his bicycle" in prompt
    hits = prompt.split("Records:")[1]
    assert "[ref reference/treatments/ankle.md#Ankle brace] " in hits and "dates from a bicycle fall on 2019-06-02" in hits


def test_a_repeat_naming_a_record_not_shown_is_kept(ankle):
    calls = []
    made_up = lambda prompt: [{"n": 1, "ref": "reference/elsewhere.md#X", "why": "same"}]
    out = hourly.run(ask=fake([ICE], calls, judge=made_up), summaries=False, now=LATER + timedelta(minutes=5))
    assert out["filed"] == 1


def naming(where):
    """A model that calls every candidate a repeat of the first record shown under it whose ref holds `where`."""
    def judge(prompt):
        out = []
        for block in re.split(r"\n(?=Candidate \d+ )", prompt)[1:]:
            n = int(re.match(r"Candidate (\d+) ", block).group(1))
            refs = [ref for ref in re.findall(r"  - \[ref (.+?)\] ", block.split("Records:")[1]) if where in ref]
            if refs:
                out.append({"n": n, "ref": refs[0], "why": "same"})
        return out
    return judge


@pytest.fixture
def tension(world):
    """Knee stiffness is in the record on 2026-10-13, as an entry and on its complaint page; a session on
    2026-11-05 says it's back."""
    from engram import ingest
    st = store.Store(world["repo"])
    with st.transaction() as tx:
        tx.add({"title": "Knee stiffness behind the kneecap", "date": "2026-10-13", "kind": "symptom",
                "about": ["series/_observations"]}, "- knee stiffness, eased with heat\n")
        tx.add({"title": "Knee stiffness comes from desk posture", "date": "2026-10-13", "kind": "interpretation",
                "about": ["series/_observations"]}, "- knee stiffness blamed on posture\n")
    doc = world["repo"] / "complaints/knee-stiffness.md"
    doc.parent.mkdir(parents=True)
    doc.write_text("# Knee stiffness\n\nPast occurrences of knee stiffness:\n- 2026-10-13: knee stiffness, eased with heat\n")
    git(world["repo"], "add", "-A")
    git(world["repo"], "commit", "-qm", "tension")
    ingest.record("medical")
    world["path"].unlink()
    add_session(world, "s4", ["knee stiffness is back, and it comes from my desk posture", "Noted."], "2026-11-05T20:00:00Z")
    return world


NOV5 = datetime(2026, 11, 5, 23, 0, tzinfo=timezone.utc)


def back(date, kind="symptom", approx=False):
    f = {"line": 1, "text": "Knee stiffness is back", "quote": "knee stiffness is back", "date": date, "kind": kind}
    return {**f, "approx": True} if approx else f


def test_the_same_occurrence_is_still_a_repeat(tension):
    cases = [(back("2026-10-13"), "symptom"),  # a same-day restatement
             (back("2026-10-16", approx=True), "symptom"),  # an approximate date within 4 days
             (back("2026-10-14"), "complaints/"),  # the complaint page lists the candidate's own occurrence
             ({**back("2026-11-05", kind="interpretation"), "text": "Knee stiffness comes from desk posture",
               "quote": "it comes from my desk posture"}, "interpretation")]  # an interpretation, on any day
    for fact, where in cases:
        out = hourly.run(ask=fake([fact], [], None, naming(where)), summaries=False, now=NOV5, dry_run=True)
        assert out["would_file"] == [] and not out["kept"], (fact, where)
        assert [d["why"].startswith("already in") and where in d["why"] for d in out["dropped"]] == [True], (fact, where)


@pytest.mark.fast
def test_a_restart_or_a_changed_dose_is_not_a_repeat():
    from engram import now
    cur = pack.Current(entity_kind="med-change", detail="dose", repeats={"taking": {"taking"}}, ongoing=frozenset({"taking"}))
    at = lambda thing, status, dose="": (now.Current(thing, "Quillmar", status, "", dose, "", ""), {"quillmar"})
    start = {"entity": "Quillmar", "status": "taking"}
    two = [at("treatment/quillmar", "taking"), at("med/quillmar", "stopped")]  # one thing on two chains
    assert capture.entity_repeat(start, two, cur, "med/quillmar") is None  # the chain it joins stands stopped: a restart
    assert capture.entity_repeat(start, two, cur, "treatment/quillmar") == "repeat: Quillmar is already taking in the record"
    assert capture.entity_repeat(start, two, cur)  # no chain of its own: any chain its name matches
    dose = lambda said, held: capture.entity_repeat({**start, "dose": said}, [at("med/quillmar", "taking", held)], cur, "med/quillmar")
    assert dose("5 mg", "5 mg nightly") and dose("nightly", "5 mg nightly") and dose("10 mg", "10 mg (two 5 mg tablets)")
    assert dose("5 mg", "2.5 mg nightly") is None and dose("5 mg", "15 mg nightly") is None  # a new dose that reads inside the old one


def test_a_later_occurrence_is_kept_unless_this_session_saved_the_document_that_states_it(tension):
    from dataclasses import replace
    from engram import ingest
    repo = tension["repo"]
    (repo / "reference").mkdir()
    (repo / "reference/form.md").write_text("# Clinic form\n\n## Where is it stiff\n\nKnee stiffness, behind the kneecap.\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "form")
    ingest.record("medical")
    p = replace(pack.load("medical"), occurrence_kinds=frozenset({"symptom"}))
    entries = [({"title": "Knee stiffness is back", "date": "2026-11-05", "kind": "symptom", "date_note": "reported"}, "- knee stiffness is back\n")]
    judged = lambda where, saved=frozenset(): capture.verify("medical", store.Store(repo), entries, lambda prompt: (
        json.dumps({"repeats": naming(where)(prompt)}), 0.0), p, saved)
    for where in ("complaints/", "reference/form"):  # a page that lists another day, or says no day: a new occurrence is always filed
        hit, kept = judged(where)
        assert not hit and list(kept) == [0], where
    hit, kept = judged("reference/form", {"reference/form.md"})  # the form this session filled in: the model's verdict stands
    assert list(hit) == [0] and not kept
    hit, kept = judged("reference/form", {"reference/other.md"})  # it saved another file: this one is judged as any page
    assert not hit and list(kept) == [0]
    entries[0][0].pop("date_note")  # a day he gave: a new occurrence is filed, even written into the form this session saved
    hit, kept = judged("reference/form", {"reference/form.md"})
    assert not hit and list(kept) == [0]
    path = add_session(tension, "s5", ["fill in the clinic form"], "2026-11-05T21:00:00Z")
    tool = lambda name, **inp: turn("assistant", [{"type": "tool_use", "name": name, "input": inp}], "2026-11-05T21:00:00Z")
    with path.open("a") as f:
        f.write("\n".join([tool("Write", file_path=f"{repo}/reference/form.md", content="x"), tool("Edit", file_path=f"{repo}/reference/form.md"),
                           tool("Write", file_path="/tmp/elsewhere.md", content="x"), tool("Bash", command=f"cat {repo}/notes.md")]) + "\n")
    assert capture.wrote(capture._parse(path), repo) == {"reference/form.md"}
    # a form is a saved document with no written date anywhere in it; a brief dated only in its top section is no form
    assert capture.forms(capture._parse(path), repo) == {"reference/form.md"}
    brief = repo / "reference/planned.md"
    brief.write_text("# Planned visit\n\n**Visit date:** 2026-11-12\n\n## What's active\n\nKnee stiffness is back.\n")
    with path.open("a") as f:
        f.write(tool("Write", file_path=str(brief), content="x") + "\n" + tool("Write", file_path=f"{repo}/reference/gone.md", content="x") + "\n")
    assert capture.wrote(capture._parse(path), repo) == {"reference/form.md", "reference/planned.md", "reference/gone.md"}
    assert capture.forms(capture._parse(path), repo) == {"reference/form.md"}  # nor is a file that isn't there any more
    (repo / "reference/2026-11-form.md").write_text("# Form\n\nKnee stiffness.\n")
    with path.open("a") as f:
        f.write(tool("Edit", file_path=f"{repo}/reference/2026-11-form.md") + "\n")
    assert capture.forms(capture._parse(path), repo) == {"reference/form.md"}  # a date in its name counts


@pytest.mark.fast
def test_same_occurrence_dates():
    same = capture.same_occurrence
    week = {"date": "2026-10-24", "approx": "true", "range_from": "2026-10-24", "range_to": "2026-11-04"}  # filed as a stretch
    assert same(week, [("2026-11-03", False)]) and same(week, [("2026-11-07", False)]) and not same(week, [("2026-11-10", False)])
    assert not same(week, [("2026-10-18", False)])  # any day of the stretch, give or take the allowance
    assert same({"date": "2026-11-05"}, [("2026-11-03", False)]) and not same({"date": "2026-11-05"}, [("2026-11-02", False)])
    assert same({"date": "2026-11-05", "approx": "true"}, [("2026-11-01", False)])
    assert same({"date": "2026-11-05"}, [("2026-11-01", True)]) and not same({"date": "2026-11-05"}, [("2026-10-31", True)])
    assert same({"date": "2026-11"}, [("2026-11-20", False)]) and not same({"date": "2026-11"}, [("2026-10-31", False)])
    assert same({"date": "2026-11-05"}, [("2026-11", False)]) and not same({"date": "2026-11-05"}, [])


ACHE = [{"line": 7, "text": "The ache is better.", "quote": "the ache is better", "date": "not-sure"}]


def test_a_reply_without_json_is_an_error_and_the_mark_stays(world):
    out = hourly.run(ask=lambda p: ("I looked and there is nothing to file.", 0.01), summaries=False, now=LATER)
    assert out["sessions"] == 0 and "held no JSON" in out["error"]
    with capture.db() as c:
        assert c.execute("SELECT count(*) FROM filed").fetchone() == (0,)
        assert c.execute("SELECT ok, error FROM run ORDER BY rowid DESC LIMIT 1").fetchone()[0] == 0
    assert any("held no JSON" in l for l in setup.status(world["repo"]))
    assert run([], ACHE)["filed"] == 1  # the next run reads it again


def test_the_hourly_run_ends_with_the_index_read_and_a_domain_it_cant_read_isnt_the_runs_failure(world, env):
    from engram import ingest
    from engram.index import open_index
    from engram.paths import index_path
    env["set_repo"]("elsewhere", env["tmp"] / "repos/not-on-this-box", pack=None)
    out = run([], ACHE)
    assert out["filed"] == 1 and out["error"] is None
    with contextlib.closing(open_index(index_path("medical"), readonly=True)) as idx:
        mark = idx.db.execute("SELECT watermark FROM ingest_state WHERE source = 'repo-sections'").fetchone()[0]
    assert mark == ingest.state(config.load()["medical"])  # what it filed is in the index: no question has to read it first


def test_a_plan_he_agrees_to_is_filed_with_claudes_amounts_and_any_other_kind_is_not(world):
    repo = world["repo"]
    agrees = lambda kind, **more: {"line": 3, "quote": "yes", "kind": kind, "date": "not-sure", "text": "Will take 10mg of the tablets.", **more}
    filed = lambda *facts: run([], facts, dry_run=True)
    assert [d["why"] for d in filed(agrees("plan"))["dropped"]] == ["number 10 not in the record"]  # a record that keeps no plans: as any kind
    with store.Store(repo).transaction() as tx:  # the record keeps plans, so the filer may write one
        tx.add({"title": "Rest the knee", "date": "2026-01-02", "kind": "plan", "about": ["series/_observations"]}, "- rest\n")
    out = filed(agrees(["plan"]), ACHE[0])  # a kind that isn't a word is no plan, and never stops the session's other facts
    assert [w["title"] for w in out["would_file"]] == ["The ache is better."] and [d["why"] for d in out["dropped"]] == ["number 10 not in the record"]
    # Claude's last five turns before his words, and no further back
    path = add_session(world, "s9", [x for n in range(1, 8) for x in (f"question {n}", f"Use {n}{n} units.")] + ["sure"], "2026-10-18T21:00:00Z")
    s = capture._parse(path)
    reach = lambda text: capture.check({"line": 15, "quote": "sure", "text": text}, capture.owners(s), capture.turn_before(s), "2026-10-18", "",
                                       capture.turn_before(s, capture.RECENT))
    assert reach("Will use 77 units.") is None and reach("Will use 33 units.") is None  # one turn back, and five
    assert reach("Will use 22 units.") == "number 22 not in the record"  # six
    path.unlink()
    out = filed(agrees("plan"))
    assert [w["title"] for w in out["would_file"]] == ["Will take 10mg of the tablets."] and not out["dropped"]
    # what the reply says he answered is kept only when Claude asked it just before; a plan needs none
    out = filed(agrees("plan", answering="Noted."))
    assert len(out["would_file"]) == 1 and "answering" not in out["would_file"][0]["body"] and not out["dropped"]
    assert "answering “Did you take 10mg" in filed(agrees("plan", answering="Did you take 10mg of the tablets yesterday?"))["would_file"][0]["body"]
    assert [d["why"] for d in filed(agrees("plan", text="Will take 30mg of the tablets."))["dropped"]] == ["number 30 not in the record"]
    assert [d["why"] for d in filed(agrees("observation"))["dropped"]] == ["number 10 not in the record"]
    assert [d["why"] for d in filed(agrees("observation", answering="Noted."))["dropped"]] == ["question not in Claude's words"]


def test_a_failed_commit_takes_back_its_entry_files(world):
    repo = world["repo"]
    links = repo / "events" / store.LINKS
    (repo / ".engram/hooks/pre-commit").write_text("#!/bin/sh\nexit 1\n")  # a pre-commit that refuses
    st = store.Store(repo)
    before = len(st.events())
    with pytest.raises(RuntimeError, match="commit failed"):
        with st.transaction() as tx:
            tx.add({"title": "x", "date": "2026-10-18", "kind": "observation", "about": ["series/_observations"]}, "- x\n")
            tx.add({"title": "l", "date": "2026-10-18", "kind": "link", "from": "a", "to": "b", "family": "timeline", "rel": "led-to"}, "")
    assert git(repo, "status", "--porcelain", "--untracked-files=all", "--", "events").strip() == ""
    assert not links.exists() and len(store.Store(repo).events()) == before
    with pytest.raises(Exception):
        capture.file_session("medical", repo, world["path"], ask=fake(ACHE, []))
    assert git(repo, "status", "--porcelain", "--untracked-files=all", "--", "events").strip() == ""
    with capture.db() as c:
        assert c.execute("SELECT count(*) FROM filed").fetchone() == (0,)  # the mark stays: the next run files it once
    (repo / "events/2026").mkdir(parents=True, exist_ok=True)
    (repo / "events/2026/stray.md").write_text("---\nid: stray\n---\n")
    assert any("1 entry files aren't committed: events/2026/stray.md" in l for l in setup.status(repo))


def test_an_area_whose_head_is_on_no_branch_waits_with_no_call_and_files_once_it_is_back(world):
    """Mid-rebase nothing could be committed, so the hourly run asks nothing there: no call paid for twice, no session
    set aside, and the run says why."""
    repo, calls = world["repo"], []
    git(repo, "checkout", "-q", "--detach")  # as a rebase under way leaves it
    out = run(calls, ACHE)
    assert not calls and out["filed"] == 0
    assert "filing medical: HEAD is on no branch here, so nothing is filed until HEAD is back on a branch" in out["error"]
    git(repo, "checkout", "-q", "main")
    assert run(calls, ACHE)["filed"] == 1 and len(calls) == 1


def test_a_failed_push_is_recorded_shown_and_retried(world):
    repo, bare = world["repo"], world["tmp"] / "hub.git"
    (repo / ".engram/engram.toml").write_text(TOML.replace('events_dir = "events"', 'events_dir = "events"\npush = true'))
    git(repo, "commit", "-qam", "push")
    git(repo, "remote", "add", "origin", str(bare))
    git(repo, "config", "branch.main.remote", "origin")
    git(repo, "config", "branch.main.merge", "refs/heads/main")
    run([], ACHE)  # the hub isn't there: the push fails
    assert store.push_failure(repo)
    assert hourly.session_start(world["payload"]) == hourly.READ_WHOLE  # the next hourly run retries it
    assert any("last push failed" in l for l in setup.status(repo))
    for _ in range(hourly.FAILS - 1):  # every retry failing too: the session start says so
        assert "push health_notes:" in run([])["error"]
    assert "push health_notes:" in hourly.session_start(world["payload"]).split("\n\n")[0]
    git(bare.parent, "init", "-q", "--bare", str(bare))
    out = hourly.run(ask=fake([], []), summaries=False, now=LATER)  # the next hourly run retries
    assert store.push_failure(repo) is None and out["error"] is None
    assert hourly.unpushed(repo)[0] == 0 and hourly.session_start(world["payload"]) == hourly.READ_WHOLE


def test_a_push_that_hangs_is_a_failed_push_and_retried(world, monkeypatch):
    repo, bare = world["repo"], world["tmp"] / "hub.git"
    git(bare.parent, "init", "-q", "--bare", str(bare))
    git(repo, "remote", "add", "origin", str(bare))
    git(repo, "config", "branch.main.remote", "origin")
    git(repo, "config", "branch.main.merge", "refs/heads/main")
    hook = repo / ".engram/hooks/pre-push"  # a push that never answers, as a dead ssh link
    hook.write_text("#!/bin/sh\nsleep 30\n")
    hook.chmod(0o755)
    monkeypatch.setattr(store, "PUSH_TIMEOUT", 1)
    assert store.Store(repo).push() is False
    assert "timed out" in store.push_failure(repo)[1]
    hook.unlink()
    (repo / ".engram/engram.toml").write_text(TOML.replace('events_dir = "events"', 'events_dir = "events"\npush = true'))
    out = {"error": None}
    hourly.retry_push(repo, out)  # the hourly retry
    assert store.push_failure(repo) is None and out["error"] is None


@pytest.mark.parametrize("at", ["filing", "record summaries"])
def test_a_usage_limit_stops_the_run_for_every_area_and_the_next_starts_from_the_same_marks(world, env, monkeypatch, at):
    tmp = world["tmp"]
    garden = make_repo(tmp / "repos/garden_notes", {".engram/engram.toml": TOML.replace('"medical"', '"garden"'),
                                                    ".engram/README.md": PAGE_MD, ".claude/settings.json": '{\n    "hooks": {}\n}\n'})
    env["set_repo"]("garden", garden)
    chat = tmp / "projects/-Users-x-repos-garden-notes/g1.jsonl"
    chat.parent.mkdir(parents=True)
    chat.write_text("\n".join([said("the tomatoes went in today", cwd=str(garden)), reply("Good.", cwd=str(garden))]) + "\n")
    setup.setup(garden, tmp / "LaunchAgents", load=False)
    asked = []

    def limit(*a):
        raise llm.UsageLimit("You've hit your usage limit")

    def ask(prompt):
        asked.append(prompt)
        return limit() if at == "filing" else (json.dumps({"facts": []}), 0.01)
    if at == "record summaries":  # a job after the first area's filing, before the next area's
        monkeypatch.setattr(hourly.recsum, "run", limit)
    out = hourly.run(ask=ask, summaries=False, now=LATER)
    assert "stopped for every area: UsageLimit" in out["error"] and len(asked) == 1  # nothing asked after it, anywhere
    with capture.db() as c:  # only a session filed whole before it keeps its mark
        assert c.execute("SELECT session FROM filed").fetchall() == ([] if at == "filing" else [("s1",)])
    monkeypatch.setattr(hourly.recsum, "run", lambda d: {})
    calls = []
    out = run(calls)
    assert out["error"] is None and len(calls) == (2 if at == "filing" else 1)  # the next run picks up where it stopped


@pytest.mark.fast
def test_a_data_folder_from_before_the_spend_ledger_opens_with_its_runs_and_no_cost_column(env):
    import sqlite3
    from engram.paths import data_path
    with contextlib.closing(sqlite3.connect(data_path("capture.sqlite"))) as c, c:
        c.execute("CREATE TABLE run (at TEXT, ok INTEGER, sessions INTEGER, filed INTEGER, dropped INTEGER, usd REAL, error TEXT)")
        c.execute("INSERT INTO run VALUES ('2026-11-01T10:00:00-07:00', 1, 2, 1, 0, 0.5, NULL)")
    with contextlib.closing(capture.db()) as c:
        assert [r[1] for r in c.execute("PRAGMA table_info(run)")] == ["at", "ok", "sessions", "filed", "dropped", "error", "run"]
        assert c.execute("SELECT at, sessions, run FROM run").fetchall() == [("2026-11-01T10:00:00-07:00", 2, None)]


def test_a_data_folder_from_before_the_spend_ledger_opens_at_once_from_many_processes(tmp_path):
    import sqlite3
    import sys
    import time
    opens = "import sys, time\nfrom engram import capture\ntime.sleep(float(sys.argv[1]) - time.time())\ncapture.db().close()\n"
    for n in range(2):
        data = tmp_path / f"d{n}"
        data.mkdir()
        with contextlib.closing(sqlite3.connect(data / "capture.sqlite")) as c, c:
            c.execute("CREATE TABLE run (at TEXT, ok INTEGER, sessions INTEGER, filed INTEGER, dropped INTEGER, usd REAL, error TEXT)")
        env = {**os.environ, "ENGRAM_DATA": str(data)}
        at = str(time.time() + 3)  # all five open it in the same instant
        ps = [subprocess.Popen([sys.executable, "-c", opens, at], env=env, stderr=subprocess.PIPE, text=True) for _ in range(5)]
        assert [(p.wait(), p.stderr.read()[-200:]) for p in ps] == [(0, "")] * 5  # one changes it, the rest see it done


def test_a_run_longer_than_three_hours_isnt_read_as_a_stalled_job(world, monkeypatch):
    clock = [LATER]
    monkeypatch.setattr(capture, "_now", lambda: clock[0])

    def slow(prompt):  # the session's filing takes four hours
        clock[0] = LATER + timedelta(hours=4)
        return json.dumps({"facts": []}), 0.01
    assert hourly.run(ask=slow, summaries=False, now=LATER)["sessions"] == 1
    assert not any("hourly job" in line for line in hourly.failing())


def test_a_summaries_run_that_stops_is_the_runs_error(world, monkeypatch):
    monkeypatch.setattr(hourly.summarize, "run", lambda d, **_: {"summarized": 0, "stopped": "out of quota"})
    out = hourly.run(ask=fake([], []), now=LATER)
    assert "out of quota" in out["error"]


def test_one_areas_unreadable_summary_leaves_every_other_areas_summarized_indexed_and_searchable(world, env, monkeypatch):
    from engram import search, summarize
    from test_summarize import GOOD
    env["set_repo"]("garden", make_repo(env["tmp"] / "repos/garden", {"beds.md": "# Beds\n"}), summaries=True)
    beds = world["path"].parent.parent / "-Users-x-repos-garden" / "g1.jsonl"
    beds.parent.mkdir()
    garden = str(env["tmp"] / "repos/garden")
    beds.write_text("\n".join([said("my knee is 6/10 since Tuesday, worse than 2026-10-01", cwd=garden), reply("Ice tonight.", cwd=garden)]) + "\n")
    for p in (world["path"], beds):
        os.utime(p, (p.stat().st_mtime - 3 * 3600,) * 2)  # idle long enough to be summarized
    summarize.store_dir("medical").mkdir(parents=True)
    (summarize.store_dir("medical") / "s1.json").write_text("{")  # a stored summary that doesn't read

    def read(prompt, model):
        out = json.loads(json.dumps(GOOD))
        line = int(prompt.split("<<<\n[L")[1].split(" ")[0])
        out["claims"], out["decisions"], out["filed"] = out["claims"][:1], [], []
        for item in out["claims"] + out["reported"] + out["complaints"] + out["tenor"]["quotes"]:
            item["line"] = line
        return json.dumps(out), 0.001
    monkeypatch.setattr(summarize, "_claude", read)
    out = hourly.run(ask=fake([], []), now=LATER)
    assert any(h["ref"] == "summary:g1" for h in search.search("knee", ["garden"], limit=5))
    assert "summaries medical: JSONDecodeError" in out["error"] and "garden" not in out["error"]


def test_the_hourly_run_summarizes_the_records_of_an_area_it_files_for(world, monkeypatch):
    got = []
    monkeypatch.setattr(hourly.recsum, "run", lambda d: got.append(d) or {})
    assert run([], dry_run=True)["error"] is None and got == []  # a dry run spends nothing
    out = run([])
    assert got == ["medical"] and out["error"] is None
    monkeypatch.setattr(hourly.pack, "load", lambda d: pack.NONE)  # its pack has no `file` words: not filed for
    run([], now=LATER + timedelta(days=1))
    assert got == ["medical"]


def test_a_record_summaries_failure_is_the_runs_error(world, monkeypatch):
    def fail(d):
        raise RuntimeError("usage limit")
    monkeypatch.setattr(hourly.recsum, "run", fail)
    assert "record summaries medical: RuntimeError: usage limit" in run([])["error"]


def test_a_daily_copy_that_failed_twice_in_a_row_or_had_no_run_for_two_days_is_named_at_session_start(world):
    from engram import daily
    cfg, daily_json = world["tmp"] / "config.toml", world["tmp"] / "data/daily.json"
    def last(ok, ago, since=None):
        at = (datetime.now().astimezone() - ago).isoformat(timespec="seconds")
        daily_json.write_text(json.dumps({"started": at, "ok": ok, "finished": at, "since": since or at}
                                         | ({} if ok else {"failed_step": "pull backups"})))
        return hourly.session_start(world["payload"])
    assert last(False, timedelta(hours=1)) == hourly.READ_WHOLE  # no daily copy configured: nothing to say
    cfg.write_text(cfg.read_text() + '[daily]\nbox = "spare"\n')
    daily_json.unlink()
    assert hourly.session_start(world["payload"]).startswith("engram's background jobs need fixing: the daily copy has never run.")
    assert daily.status() == "daily copy to spare: never run"
    good = (datetime.now().astimezone() - timedelta(days=3)).isoformat(timespec="seconds")
    assert last(False, timedelta(hours=1), since=good) == hourly.READ_WHOLE  # one failed run: the next day's retries it
    daily_json.write_text(json.dumps(json.loads(daily_json.read_text()) | {"fails": daily.FAILS}))
    failed = hourly.session_start(world["payload"])
    assert failed.startswith(f"engram's background jobs need fixing: the daily copy has failed since {good}") and "pull backups" in failed
    quiet = last(True, timedelta(days=3))
    assert quiet.startswith("engram's background jobs need fixing: the daily copy hasn't run since")
    assert last(True, timedelta(hours=20)) == hourly.READ_WHOLE
    # one failed run is the next day's to retry: it keeps when the copy last went right
    before = json.loads(daily_json.read_text())["since"]
    with pytest.MonkeyPatch.context() as m:
        m.setattr(daily.subprocess, "run", lambda cmd, **kw: daily.subprocess.CompletedProcess(cmd, int(cmd[0] == "ssh"), "", ""))
        assert not daily.run()["ok"]
    assert json.loads(daily_json.read_text())["since"] == before
    assert hourly.session_start(world["payload"]) == hourly.READ_WHOLE


def test_a_daily_copy_just_installed_just_woken_failed_once_or_running_isnt_a_stopped_one(world, monkeypatch):
    from engram import daily
    cfg, daily_json = world["tmp"] / "config.toml", world["tmp"] / "data/daily.json"
    cfg.write_text(cfg.read_text() + '[daily]\nbox = "spare"\n')
    now = datetime.now().astimezone()
    job = daily.install(world["tmp"] / "LaunchAgents", load=False)
    assert hourly.session_start(world["payload"]) == hourly.READ_WHOLE  # its first 04:00 is still to come
    os.utime(job, ((now - timedelta(days=3)).timestamp(),) * 2)
    assert "the daily copy has never run" in hourly.session_start(world["payload"])
    good = (now - timedelta(days=2, hours=4)).isoformat(timespec="seconds")
    daily_json.write_text(json.dumps({"started": good, "ok": True, "finished": good}))  # as an older engram wrote it
    monkeypatch.setattr(hourly.jobs, "up_since", lambda: now - timedelta(minutes=5))  # shut for a weekend, just woken
    assert hourly.session_start(world["payload"]) == hourly.READ_WHOLE  # the run missed asleep starts on wake

    def fails():  # the box out of reach
        with pytest.MonkeyPatch.context() as m:
            m.setattr(daily.subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, int(cmd[0] == "ssh"), "", ""))
            assert not daily.run()["ok"]
    fails()  # and fails, the link not back yet
    assert hourly.session_start(world["payload"]) == hourly.READ_WHOLE  # the next day's run retries it
    fails()
    assert f"the daily copy has failed since {good}, last at archive on the box" in hourly.session_start(world["payload"])
    daily_json.write_text(json.dumps({"started": good, "ok": True, "finished": good, "since": good}))
    monkeypatch.setattr(hourly.jobs, "up_since", lambda: now - timedelta(days=5))
    assert "the daily copy hasn't run since" in hourly.session_start(world["payload"])
    monkeypatch.setattr(setup, "jobs_at", lambda: (world["tmp"] / "LaunchAgents", True))
    monkeypatch.setattr(daily.jobs, "running", lambda label: label == daily.LABEL)  # a run of it going, however long
    assert daily.stalled() is None


def test_a_daily_copy_that_stops_without_saying_so_is_named_two_days_on_however_often_the_mac_wakes(world, monkeypatch):
    from engram import daily
    cfg, daily_json = world["tmp"] / "config.toml", world["tmp"] / "data/daily.json"
    cfg.write_text(cfg.read_text() + '[daily]\nbox = "spare"\n')
    now = datetime.now().astimezone()
    job = daily.install(world["tmp"] / "LaunchAgents", load=False)
    os.utime(job, ((now - timedelta(days=30)).timestamp(),) * 2)
    monkeypatch.setattr(hourly.jobs, "up_since", lambda: now - timedelta(hours=1))  # it woke an hour ago

    def good(ago):
        at = (now - ago).isoformat(timespec="seconds")
        daily_json.write_text(json.dumps({"started": at, "ok": True, "finished": at, "since": at, "fails": 0}))
        return at
    at = good(timedelta(days=10))
    assert f"the daily copy hasn't run since {at}" in hourly.session_start(world["payload"])
    at = good(timedelta(days=1))
    for quiet in (True, False):
        with pytest.MonkeyPatch.context() as m:  # a run whose first step can't start: no program is there
            m.setattr(daily.subprocess, "run", lambda cmd, **kw: (_ for _ in ()).throw(FileNotFoundError(cmd[0])))
            assert daily.run()["failed_step"] == "index sessions"
        start = hourly.session_start(world["payload"])  # one failed run is the next day's to retry; two are named
        assert (start == hourly.READ_WHOLE) if quiet else f"the daily copy has failed since {at}, last at index sessions" in start
    at = good(timedelta(days=2, hours=1))  # and none since
    assert f"the daily copy hasn't run since {at}" in hourly.session_start(world["payload"])


def test_the_session_start_cuts_only_the_picture_at_a_line_to_fit_the_hooks_window(world, monkeypatch):
    toml = world["repo"] / ".engram/engram.toml"
    toml.write_text(TOML + "[index]\nevents = true\n")
    picture = "\n".join(f"- thing {n}: taking since 2026-01-01; 10mg [{n:04d}]" for n in range(400))
    monkeypatch.setattr(hourly.now_mod, "text", lambda repo, mark_shown=False: picture)
    monkeypatch.setattr(hourly, "failing", lambda: ["the hourly job hasn't run since 2026-10-01 00:00"])
    surface = "For you, not the owner: " + "x" * 1500
    monkeypatch.setattr(hourly.refine, "surface", lambda root: surface)
    out = hourly.session_start(world["payload"])
    parts = out.split("\n\n")
    assert hourly.HOOK_BUDGET - 100 < len(out) <= hourly.HOOK_BUDGET
    assert parts[0].startswith("engram's background jobs need fixing") and parts[1] == hourly.READ_WHOLE and parts[3] == surface
    shown = parts[2].splitlines()
    assert shown[-1] == hourly.MORE and shown[:-1] == picture.splitlines()[:len(shown) - 1]
    monkeypatch.setattr(hourly.now_mod, "text", lambda repo, mark_shown=False: "- one thing: taking")
    assert hourly.session_start(world["payload"]).split("\n\n")[2] == "- one thing: taking"  # it fits: whole


def test_a_launcher_at_another_path_running_the_same_code_is_not_old(world):
    repo, tmp = world["repo"], world["tmp"]
    other = tmp / "bin/engram"  # another install of the same checkout, as ~/.local/bin/engram is
    other.parent.mkdir()
    other.write_text(Path(setup.engram_cmd()[0]).read_text())
    other.chmod(0o755)
    here = setup.engram_cmd()[0]
    sp = repo / ".claude/settings.json"
    sp.write_text(sp.read_text().replace(here, str(other)))
    hook = repo / ".engram/hooks/pre-commit"
    hook.write_text(hook.read_text().replace(here, str(other)))
    plist = tmp / "LaunchAgents" / f"{setup.LABEL}.plist"
    conf = plistlib.loads(plist.read_bytes())
    conf["ProgramArguments"][2] = str(other)  # after the wrapper that keeps the Mac awake
    plist.write_bytes(plistlib.dumps(conf))
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "installed from elsewhere")
    man = json.loads(capture.db().execute("SELECT setup FROM repo").fetchone()[0])
    assert setup.missing(repo, man) == {}
    assert hourly.session_start(world["payload"]) == hourly.READ_WHOLE
    assert git(repo, "status", "--porcelain").strip() == ""  # nothing rewritten
    stale = tmp / "gone/engram"
    sp.write_text(sp.read_text().replace(str(other), str(stale)))
    assert setup.missing(repo, man) == {"settings": "the SessionStart hook runs an old engram"}


@pytest.fixture
def flare(world):
    """Knee stiffness is a recurring symptom with its own page; the record holds a long drive on 2026-11-04."""
    from engram import ingest
    repo = world["repo"]
    (repo / ".engram/engram.toml").write_text(TOML + '[index]\nevents = true\n[links.timeline]\nrels = ["led-to", "occurrence"]\n')
    (repo / "complaints").mkdir()
    (repo / "complaints/knee-stiffness.md").write_text(
        "# Knee stiffness\n\nSam's words: “tight behind my kneecap”\n\nStories: knee, leg\n\n## Occurrences\n\n"
        "| Date | How it felt |\n|---|---|\n| 2026-10-13 | tight behind my kneecap |\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "a complaint page")
    st = store.Store(repo)
    with st.transaction() as tx:
        drive = tx.add({"title": "Four-hour drive to Tahoe", "date": "2026-11-04", "kind": "observation",
                        "about": ["series/_observations", "story/knee"]}, "- long drive\n").id
    ingest.record("medical")
    world["path"].unlink()
    add_session(world, "s6", ["knee stiffness is back today, it started after the long drive yesterday", "Noted."],
                "2026-11-05T20:00:00Z")
    return {**world, "drive": drive}


def test_placement_with_unknown_ids_files_the_fact_unplaced(flare):
    fact = {"line": 1, "text": "Knee stiffness is back", "quote": "knee stiffness is back today", "date": "2026-11-05",
            "kind": "symptom", "stories": ["nonsense"], "occurrence_of": "no-such-symptom", "led_from": "20990101-000000-x-0000"}
    assert hourly.run(ask=fake([fact], []), summaries=False, now=NOV5)["filed"] == 1
    st = store.Store(flare["repo"])
    assert not [l for l in st.events(kind="link") if l.fm.get("author") == "engram-capture"]
    interp = {**fact, "kind": "interpretation", "occurrence_of": "knee-stiffness"}  # not an occurrence kind
    assert capture.place(interp, {"kind": "interpretation"}, st, ["knee"], {"knee-stiffness": ("x", ["knee"])},
                         ["occurrence"])["occurrence"] is None


def test_a_refiled_session_sees_its_facts_as_already_filed_from_the_store(flare):
    fact = {"line": 1, "text": "Knee stiffness is back", "quote": "knee stiffness is back today", "date": "2026-11-05",
            "kind": "symptom", "led_from": flare["drive"]}
    assert hourly.run(ask=fake([fact], []), summaries=False, now=NOV5)["filed"] == 1
    st = store.Store(flare["repo"])
    assert [l.fm["family"] for l in st.events(kind="link") if l.fm.get("author") == "engram-capture"] == ["timeline"]
    with st.transaction() as tx:  # a renewal from the same session shares its source
        tx.add({"title": "Orvexa: still on it", "date": "2026-11-05", "kind": "renewal", "thing": "orvexa",
                "source": "said in session s6 on 2026-11-05", "author": "engram-capture"}, "- still on it\n")
    with capture.db() as c, c:
        c.execute("UPDATE filed SET entries = '[]'")  # nothing kept per session: the store is what's filed
    assert capture.refile(["s6"]) == {"s6": ["s6"]}
    calls = []
    hourly.run(ask=fake([], calls), summaries=False, now=NOV5)
    assert "2026-11-05 Knee stiffness is back:" in calls[0]
    assert "2026-11-05 led to:" not in calls[0] and "2026-11-05 Orvexa: still on it:" not in calls[0]


def test_a_failed_renewal_leaves_the_mark_so_the_next_run_reads_the_session_again(world, monkeypatch):
    renew = capture.renew

    def broken(*a, **k):
        raise RuntimeError("renew broke")
    monkeypatch.setattr(capture, "renew", broken)
    calls = []
    out = run(calls, ACHE)
    assert out["filed"] == 1 and "renew broke" in out["error"]
    with capture.db() as c:
        assert c.execute("SELECT count(*) FROM filed").fetchone() == (0,)  # the mark didn't move
    monkeypatch.setattr(capture, "renew", renew)
    assert run(calls)["sessions"] == 1 and len(calls) == 2  # read again
    with capture.db() as c:
        assert c.execute("SELECT upto FROM filed").fetchone() == (7,)


def test_near_matches_a_month_dated_entry_only_within_its_month_and_skips_year_and_not_sure_dates(world):
    st = store.Store(world["repo"])
    with st.transaction() as tx:
        ids = {d: tx.add({"title": f"entry {d}", "date": d, "kind": "observation",
                          "about": ["series/_observations", "story/ankle"]}, "- x\n").id
               for d in ["2026-06-17", "2026-06", "2026-05", "2026-07", "2026", "not-sure"]}
    got = {e.id for e in capture.near(store.Store(world["repo"]), {"2026-06-15"}, span=3)}
    assert ids["2026-06-17"] in got  # a day, 2 days off
    assert ids["2026-06"] in got  # the message day is inside the month
    assert ids["2026-05"] not in got and ids["2026-07"] not in got  # 15 and 16 days off
    assert ids["2026"] not in got and ids["not-sure"] not in got


WRONG = {"line": 7, "text": "The ache was in the left knee", "quote": "I started Orvexa", "date": "2026-10-15", "kind": "observation"}
RIGHT = {"line": 9, "text": "The ache was in the right knee", "quote": "it was the right knee", "date": "not-sure", "kind": "observation"}
NEXT_DAY = LATER + timedelta(days=1)


def _scripted(confirm: str, calls: list, *facts: dict, repeats=()):
    """The model, as fixed replies: the facts, the repeat check, and `confirm` to each correction, whose asks go in `calls`."""
    def ask(prompt):
        if "was wrong, not that things changed" in prompt:
            calls.append(prompt)
            return confirm, 0.01
        return json.dumps({"facts": list(facts), "repeats": list(repeats)}), 0.01
    return ask


def _added(world, title="Ache in the right knee", **fm) -> str:
    with store.Store(world["repo"]).transaction() as tx:
        return tx.add({"title": title, "date": "2026-10-10", "kind": "observation", "about": ["series/_observations"], **fm}, f"- {title}\n").id


def _first_pass(world) -> store.Event:
    """The session files WRONG, then grows past its mark by a message that corrects it."""
    assert hourly.run(ask=_scripted("no", [], WRONG), summaries=False, now=LATER)["filed"] == 1
    with world["path"].open("a") as f:
        f.write(said("no sorry it was the right knee", ts="2026-10-19T09:00:00Z") + "\n")
    return next(e for e in store.Store(world["repo"]).events() if e.fm.get("title") == WRONG["text"])


def _target(world, monkeypatch, what: str) -> str:
    """The entry a correction names, in each state one can be in."""
    filed = _first_pass(world)
    mine = {"source": "said in session s1 on 2026-10-18", "author": "engram-capture"}
    if what == "stale":
        monkeypatch.setattr(capture, "_now", lambda: datetime.now().astimezone() + capture.EDIT_WINDOW + timedelta(days=1))
    elif what == "refused":  # another event file left changed: the fix won't commit around it
        other = store.Store(world["repo"]).root / next(e.path for e in store.Store(world["repo"]).events() if e.fm.get("title") == "old")
        other.write_text(other.read_text() + "edited\n")
    elif what == "no words":
        monkeypatch.delitem(pack.load("medical").prompts, "correct_confirm")
    elif what == "taken":
        with store.Store(world["repo"]).transaction() as tx:
            tx.add({"title": "x", "date": "2026-10-11", "kind": "link", "about": [], "from": "story/ankle", "to": filed.id, "family": "evidence", "rel": "supersedes"}, "")
    elif what == "a link":
        with store.Store(world["repo"]).transaction() as tx:
            return tx.add({"title": "x", "date": "2026-10-11", "kind": "link", "about": [], "from": "story/ankle", "to": filed.id, "family": "evidence", "rel": "strengthens"}, "").id
    return {"another session's": lambda: _added(world, source="said in session s2 on 2026-10-10", author="engram-capture"),
            "hand filed": lambda: _added(world),
            "another kind": lambda: _added(world, **mine, kind="symptom"),
            "missing": lambda: "no-such-entry"}.get(what, lambda: filed.id)()


NOTHING_TO_CORRECT = {"taken", "missing", "a link", "no words"}
NOT_REWRITTEN = {"another session's", "hand filed", "another kind", "stale", "refused"}


def _expected(what: str, word: str) -> tuple[str, int]:
    """The rules, as (what happens, confirming calls): every state of an entry against every answer."""
    if what in NOTHING_TO_CORRECT:
        return "alone", 0
    if word not in ("slip", "learned"):
        return "alone", 1
    return "rewritten" if word == "slip" and what not in NOT_REWRITTEN else "linked", 1


@pytest.mark.parametrize("word", ["slip", "learned", "no", "no idea"])
@pytest.mark.parametrize("what", ["the session's own", "stale", "refused", "another session's", "hand filed", "another kind", *sorted(NOTHING_TO_CORRECT)])
def test_a_correction_in_every_state_against_every_answer(world, monkeypatch, what, word):
    target, calls = _target(world, monkeypatch, what), []
    before = {e.id: e.fm.get("title") for e in store.Store(world["repo"]).events()}
    out = hourly.run(ask=_scripted(word, calls, {**RIGHT, "corrects": target}), summaries=False, now=NEXT_DAY)
    st = store.Store(world["repo"])
    outcome, asks = _expected(what, word)
    assert out["error"] is None and out["filed"] == 1 and len(calls) == asks
    links = [l for l in st.events(kind="link") if l.fm.get("author") == "engram-capture" and l.fm.get("rel") == "supersedes"]
    new = [e for e in st.events() if e.id not in before and e.kind != "link"]
    if outcome == "rewritten":
        assert next(e for e in st.events() if e.id == target).fm["title"] == RIGHT["text"] and not new and not links
    elif outcome == "linked":
        assert before[target] == next(e for e in st.events() if e.id == target).fm["title"]
        assert [e.fm["supersedes"] for e in new] == [target] and [(l.fm["from"], l.fm["to"]) for l in links] == [(new[0].id, target)]
        assert "it was the right knee" in links[0].body and links[0].id not in [e.id for e in capture.filed_from(st, "s1")]  # the link isn't a fact
    else:
        assert [e.fm.get("title") for e in new] == [RIGHT["text"]] and "supersedes" not in new[0].fm and not links


def test_a_rewrite_keeps_what_it_should_and_git_keeps_the_rest(world):
    old = _first_pass(world)
    with store.Store(world["repo"]).transaction() as tx:  # the weekly sweep's link, say: no session's source
        link = tx.add({"title": "x", "date": "2026-10-18", "kind": "link", "about": [], "from": old.id, "to": "story/ankle",
                       "family": "evidence", "rel": "strengthens", "author": "engram-sweep"}, "").id
    hourly.run(ask=_scripted("slip", [], {**RIGHT, "corrects": old.id}), summaries=False, now=NEXT_DAY)
    st = store.Store(world["repo"])
    new = next(e for e in st.events() if e.id == old.id)
    assert "it was the right knee" in new.body and "left knee" not in new.body and new.fm["source"].startswith("said in session s1 ")
    assert (new.fm["date"], new.fm["reported"], new.fm["recorded"]) == (old.fm["date"], old.fm["reported"], old.fm["recorded"])  # no date given
    assert next(l for l in st.events(kind="link") if l.id == link).fm["from"] == old.id
    assert "Engram-Fix:" in git(world["repo"], "log", "-1", "--format=%B") and git(world["repo"], "status", "--porcelain", "--", "events").strip() == ""
    assert "left knee" in git(world["repo"], "log", "-p", "-3", "--format=", "--", old.path)


def test_a_rewrite_takes_a_date_the_correction_gives(world):
    old = _first_pass(world)
    hourly.run(ask=_scripted("slip", [], {**RIGHT, "corrects": old.id, "quote": "it was the right knee", "date": "2026-10-19"}), summaries=False, now=NEXT_DAY)
    new = next(e for e in store.Store(world["repo"]).events() if e.id == old.id)
    assert (new.fm["date"], new.fm["reported"]) == ("2026-10-19", "2026-10-19") and new.fm["recorded"] == old.fm["recorded"]


def test_a_second_slip_rewrites_the_same_entry_again(world):
    old = _first_pass(world)
    hourly.run(ask=_scripted("slip", [], {**RIGHT, "corrects": old.id}), summaries=False, now=NEXT_DAY)
    with world["path"].open("a") as f:
        f.write(said("wait no it was the left hip", ts="2026-10-20T09:00:00Z") + "\n")
    third = {**RIGHT, "line": 10, "text": "The ache was in the left hip", "quote": "it was the left hip", "corrects": old.id}
    hourly.run(ask=_scripted("slip", [], third), summaries=False, now=NEXT_DAY + timedelta(days=1))
    st = store.Store(world["repo"])
    assert next(e for e in st.events() if e.id == old.id).fm["title"] == third["text"] and len(capture.filed_from(st, "s1")) == 1


def test_two_corrections_of_one_entry_in_a_pass_keep_the_first(world):
    old, calls = _first_pass(world), []
    with world["path"].open("a") as f:
        f.write(said("and it was the right hip too", ts="2026-10-19T09:00:00Z") + "\n")
    other = {**RIGHT, "line": 10, "text": "The ache was in the right hip", "quote": "it was the right hip"}
    out = hourly.run(ask=_scripted("learned", calls, {**RIGHT, "corrects": old.id}, {**other, "corrects": old.id}), summaries=False, now=NEXT_DAY)
    st = store.Store(world["repo"])
    assert out["filed"] == 2 and len(calls) == 1 and units.corrected(st) == {old.id}
    assert [e.fm["title"] for e in st.events() if e.fm.get("supersedes") == old.id] == [RIGHT["text"]]


def test_a_correction_the_repeat_check_drops_asks_nothing_and_changes_nothing(world, monkeypatch):
    old, calls = _first_pass(world), []
    monkeypatch.setattr(capture, "verify", lambda *a, **k: ({0: old.id}, {}, 0.0))
    out = hourly.run(ask=_scripted("slip", calls, {**RIGHT, "corrects": old.id}), summaries=False, now=NEXT_DAY)
    assert out["filed"] == 0 and not calls and next(e for e in store.Store(world["repo"]).events() if e.id == old.id).fm["title"] == WRONG["text"]


def test_a_dry_run_says_what_it_would_rewrite_and_changes_nothing(world):
    old = _first_pass(world)
    head = git(world["repo"], "rev-parse", "HEAD")
    out = hourly.run(ask=_scripted("slip", [], {**RIGHT, "corrects": old.id}), summaries=False, now=NEXT_DAY, dry_run=True)
    assert [f["edits"] for f in out["would_file"]] == [old.id] and git(world["repo"], "rev-parse", "HEAD") == head


def test_a_domain_engram_only_reads_has_its_summaries_kept_current_and_nothing_filed(world, env, monkeypatch):
    other = make_repo(world["tmp"] / "repos/desk", {".engram/engram.toml": '[domain]\nname = "desk"\n'})
    head = git(other, "rev-parse", "HEAD")
    env["set_repo"]("desk", other, pack=None, summaries=True)
    env["set_repo"]("quiet", make_repo(world["tmp"] / "repos/quiet", {"a.md": "a"}), pack=None)
    got = []
    monkeypatch.setattr(hourly.summarize, "run", lambda d, **_: got.append(d) or {"stopped": None})
    out = hourly.run(ask=fake([], []), now=LATER)
    assert out["error"] is None and got == ["medical", "desk"]  # the set-up repo, then the one that asks; never the rest
    with contextlib.closing(capture.db()) as c:
        assert [d for (d,) in c.execute("SELECT domain FROM repo")] == ["medical"]
    assert git(other, "rev-parse", "HEAD") == head and not git(other, "status", "--porcelain")
    assert hourly.run(ask=fake([], []), dry_run=True, now=LATER)["error"] is None and got == ["medical", "desk"]  # spends nothing


def test_the_hourly_job_stays_while_a_domain_only_wants_its_summaries(world, env):
    plist = world["tmp"] / "LaunchAgents" / f"{setup.LABEL}.plist"
    env["set_repo"]("desk", world["tmp"] / "repos/desk", pack=None, summaries=True)
    setup.teardown(world["repo"])
    assert plist.exists()


@pytest.mark.fast
def test_the_hourly_job_installs_on_a_box_with_no_repo_set_up(env, monkeypatch):
    got = {}
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(env["tmp"] / "claude"))
    monkeypatch.setattr(setup.jobs, "install", lambda agents, label, args, log, load, **when: got.update(label=label, args=args, load=load, **when))
    setup.install()
    assert got["label"] == setup.LABEL and got["args"][-2:] == ["capture", "run"] and got["load"] and got["hourly"]


def test_a_job_that_exits_doesnt_end_the_hourly_run_which_still_finishes_and_logs_itself(world, env):  # test 45, second half
    from engram import theorychange
    elsewhere = env["tmp"] / "repos/no-pack-words"  # no domain's record, so no pack: its re-check has no `relink` words
    with contextlib.closing(theorychange.db()) as c, c:
        c.execute("INSERT INTO change (id, domain, repo, at, summary, state) VALUES ('c1', 'other', ?, ?, '{}', 'queued')",
                  (str(elsewhere), "2026-01-01T00:00:00+00:00"))
    out = run([], ACHE)
    assert out["filed"] == 1 and "relink c1" in out["error"] and "no `relink` words" in out["error"]
    with contextlib.closing(capture.db()) as c:
        assert c.execute("SELECT ok, filed, error FROM run ORDER BY rowid DESC LIMIT 1").fetchone()[:2] == (0, 1)


def test_a_paused_box_files_nothing_and_logs_an_ok_run(world, monkeypatch):
    cfg = Path(os.environ["ENGRAM_CONFIG"])
    cfg.write_text('[jobs]\npaused = "the rebuild"\n' + cfg.read_text())
    calls, read = [], []
    monkeypatch.setattr(hourly.ingest, "record", lambda d: read.append(d) or "read")
    out = run(calls, facts=[{"line": 7, "text": "x", "quote": "I started Orvexa"}])
    assert out["paused"] == "the rebuild" and not calls and out["filed"] == 0
    assert "medical" in read  # the index still takes in the record's own changes
    with contextlib.closing(capture.db()) as c:
        assert c.execute("SELECT ok, sessions, filed FROM run ORDER BY rowid DESC LIMIT 1").fetchone() == (1, 0, 0)
    assert not hourly.failing()
