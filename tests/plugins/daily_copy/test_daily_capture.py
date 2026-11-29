"""The daily copy's part in filing, summaries and the box's jobs (moved from test_capture.py with the plugin)."""
import contextlib
import json
import os
import plistlib
import subprocess
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from conftest import health
from engram import capture, cli, hourly, llm, pack, parking, setup, store, summarize
from engram.plugins.daily_copy import daily
from test_capture import LATER, fake, loaded, repair_all, run, world  # noqa: F401  (loaded and world are fixtures)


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


def test_the_daily_and_weekly_jobs_are_installed_only_where_a_repair_would_be(world, loaded, monkeypatch):
    from engram import refine
    agents = world["tmp"] / "LaunchAgents"
    (world["tmp"] / "data/release").mkdir()
    monkeypatch.setattr("engram.paths.default_data_dir", lambda: world["tmp"] / "data")
    for install in (daily.install, refine.install):
        with pytest.raises(SystemExit, match="not the release clone"):
            install(agents, load=True)
    assert not {p.name for p in agents.iterdir()} & {f"{daily.LABEL}.plist", f"{refine.LABEL}.plist"} and loaded["untouched"]()
    monkeypatch.setattr("engram.release.clone", lambda: Path(setup.this_code()).parents[1])  # running from the release
    assert daily.install(agents, load=True).exists() and refine.install(agents, load=True).exists()


def test_an_install_puts_its_shells_config_in_the_jobs_and_a_repair_keeps_the_jobs_own(world, loaded, monkeypatch):
    from engram import refine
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


def test_a_daily_copy_that_failed_twice_in_a_row_or_had_no_run_for_two_days_is_named_at_session_start(world):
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
