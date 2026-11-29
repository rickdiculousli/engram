import json
import os
import shlex
import shutil
import subprocess
import sys
import time
from datetime import timedelta
from pathlib import Path

import pytest

from engram import capture, hourly, pack, setup
from engram.paths import data_path


@pytest.fixture(autouse=True)
def fresh_launchers():
    setup.code_of.cache_clear()
    yield
    setup.code_of.cache_clear()


def launcher(d: Path, name: str, text: str) -> str:
    p = d / name
    p.write_text(text)
    p.chmod(0o755)
    return str(p)


@pytest.mark.fast
def test_a_launcher_runs_this_engram_however_its_first_line_names_the_python(tmp_path, monkeypatch):
    python = Path(sys.executable)
    monkeypatch.setenv("PATH", f"{python.parent}{os.pathsep}{os.environ['PATH']}")
    here = setup.this_code()
    assert setup.code_of(launcher(tmp_path, "direct", f"#!{python}\nimport engram\n")) == here
    assert setup.code_of(launcher(tmp_path, "env", f"#!/usr/bin/env {python.name}\nimport engram\n")) == here
    # what uv and pip write when the Python's path is too long for a first line
    long = f"#!/bin/sh\n'''exec' '{python}' \"$0\" \"$@\"\n' '''\n# -*- coding: utf-8 -*-\nimport sys\n"
    assert setup.code_of(launcher(tmp_path, "long", long)) == here
    assert setup.code_of(str(python)) == here  # a Python runs itself


@pytest.mark.fast
def test_a_launcher_that_runs_no_engram_reads_as_none_and_never_stops_a_repair(tmp_path):
    assert setup.code_of(launcher(tmp_path, "empty", "")) is None
    assert setup.code_of(launcher(tmp_path, "gone", "#!/no/such/python\n")) is None
    assert setup.code_of(str(tmp_path / "missing")) is None
    assert not setup.runs_this_engram(launcher(tmp_path, "empty2", ""))


@pytest.mark.fast
def test_a_launcher_whose_first_line_leaves_a_quote_open_runs_no_engram(tmp_path):
    assert setup.code_of(launcher(tmp_path, "open", '#!/usr/bin/env "python3\nimport engram\n')) is None


def test_session_starts_repairing_the_same_settings_at_once_never_see_or_leave_it_half_written(tmp_path):
    sp = tmp_path / "repo/.claude/settings.json"
    sp.parent.mkdir(parents=True)
    mine = {f"key{i}": "x" * 200 for i in range(2000)}  # a big file, so a write takes a while
    sp.write_text(json.dumps(mine))
    starts = ("import json, sys, time\nfrom pathlib import Path\nfrom engram import setup\n"
              "time.sleep(max(0, float(sys.argv[2]) - time.time()))\n"
              "for _ in range(30):\n"
              "    setup.install_settings(Path(sys.argv[1]), {})\n"
              "    p = Path(sys.argv[1]) / '.claude/settings.json'\n"
              "    json.loads(p.read_text())\n")
    at = str(time.time() + 2)  # all of them in the same instant
    ps = [subprocess.Popen([sys.executable, "-c", starts, str(tmp_path / "repo"), at], stderr=subprocess.PIPE, text=True)
          for _ in range(6)]
    assert [(p.wait(), p.stderr.read()[-300:]) for p in ps] == [(0, "")] * 6
    conf = json.loads(sp.read_text())
    assert {k: conf[k] for k in mine} == mine and setup.ALLOW in conf["permissions"]["allow"]
    assert [p.name for p in sp.parent.iterdir()] == ["settings.json"]  # nothing left beside it


@pytest.mark.fast
def test_a_linked_settings_file_stays_a_link_and_keeps_its_mode(tmp_path):
    real = tmp_path / "dotfiles/settings.json"
    real.parent.mkdir()
    real.write_text("{}\n")
    real.chmod(0o600)
    sp = tmp_path / "repo/.claude/settings.json"
    sp.parent.mkdir(parents=True)
    sp.symlink_to(real)
    setup.install_settings(tmp_path / "repo", {})
    assert sp.is_symlink() and setup.ALLOW in real.read_text() and real.stat().st_mode & 0o777 == 0o600


@pytest.mark.fast
def test_a_settings_write_that_stops_partway_leaves_no_copy_readable_wider_than_the_file(tmp_path):
    sp = tmp_path / "claude/settings.json"
    sp.parent.mkdir()
    sp.write_text("{}\n")
    sp.chmod(0o600)
    old = os.umask(0o022)
    try:
        with pytest.raises(UnicodeEncodeError):
            setup._write(sp, '{"a": "\ud800"}\n')  # stops after the new file is made, before it's whole
    finally:
        os.umask(old)
    assert sp.read_text() == "{}\n"
    assert all(p.stat().st_mode & 0o077 == 0 for p in sp.parent.iterdir()), [(p.name, oct(p.stat().st_mode)) for p in sp.parent.iterdir()]


REPAIR = "import sys\nfrom pathlib import Path\nfrom engram import setup\nsetup.install_settings(Path(sys.argv[1]), {})\n"


def _repairs_once_released(held: Path, repo: Path, written: Path):
    """While one process edits `held`, another's repair of `repo` neither writes `written` nor finishes; then it does."""
    before = written.read_text()
    with setup._editing(held):
        p = subprocess.Popen([sys.executable, "-c", REPAIR, str(repo)], stderr=subprocess.PIPE, text=True)
        time.sleep(1.5)
        waiting = p.poll()
        assert (waiting, written.read_text()) == (None, before)
    assert (p.wait(timeout=30), p.stderr.read()[-300:]) == (0, "")
    assert setup.ALLOW in written.read_text()


def test_a_repair_waits_for_a_settings_file_another_process_is_editing(tmp_path):
    sp = tmp_path / "repo/.claude/settings.json"
    sp.parent.mkdir(parents=True)
    sp.write_text("{}\n")
    _repairs_once_released(sp, tmp_path / "repo", sp)


def test_two_repos_linking_one_settings_file_wait_for_each_other(tmp_path):
    real = tmp_path / "dotfiles/settings.json"
    real.parent.mkdir()
    real.write_text("{}\n")
    for r in ("a", "b"):
        (tmp_path / r / ".claude").mkdir(parents=True)
        (tmp_path / r / ".claude/settings.json").symlink_to(real)
    _repairs_once_released(tmp_path / "a/.claude/settings.json", tmp_path / "b", real)


@pytest.mark.fast
def test_a_settings_file_the_owner_made_read_only_is_left_as_it_is(tmp_path):
    sp = tmp_path / "repo/.claude/settings.json"
    sp.parent.mkdir(parents=True)
    sp.write_text("{}\n")
    sp.chmod(0o444)
    with pytest.raises(PermissionError):
        setup.install_settings(tmp_path / "repo", {})
    assert sp.read_text() == "{}\n" and sp.stat().st_mode & 0o777 == 0o444


# The box's timed jobs are put right at a session start and by `engram capture repair`, never by a job's own run
from test_capture import LATER, TOML, fake, world  # noqa: E402,F401  (world is the fixture)


def test_a_daily_job_an_older_engram_wrote_is_rewritten_at_the_next_session_start(world, env):
    import plistlib
    from engram import daily, hourly
    agents = world["tmp"] / "LaunchAgents"
    p = daily.install(agents, load=False)
    job = plistlib.loads(p.read_bytes())
    args = job["ProgramArguments"][2:]
    env_was = {k: v for k, v in job["EnvironmentVariables"].items() if k != "ENGRAM_CONFIG"}
    p.write_bytes(plistlib.dumps(job | {"ProgramArguments": args, "EnvironmentVariables": env_was}))  # as the release before writes it
    assert hourly.session_start(world["payload"]) == hourly.READ_WHOLE
    job = plistlib.loads(p.read_bytes())
    assert job["ProgramArguments"] == ["/usr/bin/caffeinate", "-i", *args]  # kept awake
    assert job["EnvironmentVariables"] == env_was  # carrying what it did: a repair fixes only its shape
    p.write_bytes(plistlib.dumps(job | {"ProgramArguments": args}))
    from engram.cli import main
    main(["capture", "repair"])  # what a release runs, with the code it moved to
    assert plistlib.loads(p.read_bytes())["ProgramArguments"][:2] == ["/usr/bin/caffeinate", "-i"]
    status = setup.status()
    assert "daily job: in place, not loaded (test setup)" in status and "  the daily job isn't the one this engram writes — fixed" in status
    assert not (agents / "engram.refine.plist").exists()  # a job never installed isn't put in


def test_the_hourly_run_never_rewrites_a_job_and_the_next_session_start_does(world, monkeypatch):
    import plistlib
    from engram import hourly
    plist = world["tmp"] / "LaunchAgents" / f"{setup.LABEL}.plist"
    job = plistlib.loads(plist.read_bytes())
    plist.write_bytes(plistlib.dumps(job | {"ProgramArguments": job["ProgramArguments"][2:]}))  # not kept awake
    stale = plist.read_bytes()
    out = hourly.run(ask=fake([], []), summaries=False, now=LATER)  # on a Mac, its reload would stop this very run
    assert plist.read_bytes() == stale and not out["repairs"]
    monkeypatch.setattr(setup.jobs, "running", lambda label: True)
    with capture_db() as c, c:  # loaded, with a run of it going: the session start waits for the run to end
        c.execute("UPDATE repo SET setup = json_set(setup, '$.load', json('true'))")
    monkeypatch.setattr(setup.jobs, "loaded", lambda label: True)
    assert hourly.session_start(world["payload"]) == hourly.READ_WHOLE and plist.read_bytes() == stale
    monkeypatch.setattr(setup.jobs, "running", lambda label: False)
    monkeypatch.setattr(setup.jobs, "_run", lambda *a: setup.jobs.subprocess.CompletedProcess(a, 0, "", ""))
    assert hourly.session_start(world["payload"]) == hourly.READ_WHOLE
    assert plistlib.loads(plist.read_bytes())["ProgramArguments"][:2] == ["/usr/bin/caffeinate", "-i"]


def capture_db():
    import contextlib
    from engram import capture
    return contextlib.closing(capture.db())


def test_a_session_start_from_another_environment_neither_rewrites_nor_reloads_a_job(world, monkeypatch):
    import os
    import plistlib
    from engram import hourly
    plist = world["tmp"] / "LaunchAgents" / f"{setup.LABEL}.plist"
    installs, install = [], setup.jobs.install
    monkeypatch.setattr(setup.jobs, "install", lambda *a, **k: installs.append(a[1]) or install(*a, **k))
    was = plist.read_bytes()
    for claude in ("a", None, "b", None):  # a terminal's session, then T3 Code's, and so on
        if claude:
            monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(world["tmp"] / claude))
        else:
            monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
        assert hourly.session_start(world["payload"]) == hourly.READ_WHOLE
    assert installs == [] and plist.read_bytes() == was
    job = plistlib.loads(was)
    plist.write_bytes(plistlib.dumps(job | {"ProgramArguments": job["ProgramArguments"][2:]}))  # its shape stale
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(world["tmp"] / "c"))
    monkeypatch.setenv("PATH", os.environ["PATH"] + os.pathsep + "/elsewhere")
    assert hourly.session_start(world["payload"]) == hourly.READ_WHOLE
    assert installs == [setup.LABEL] and plistlib.loads(plist.read_bytes()) == job  # put right, carrying what it did


def test_two_session_starts_at_once_put_a_stale_job_right_once(world, monkeypatch):
    import plistlib
    import threading
    import time
    plist = world["tmp"] / "LaunchAgents" / f"{setup.LABEL}.plist"
    job = plistlib.loads(plist.read_bytes())
    plist.write_bytes(plistlib.dumps(job | {"ProgramArguments": job["ProgramArguments"][2:]}))  # stale
    installs, install = [], setup.jobs.install

    def slow(*a, **k):  # a reload takes a moment
        installs.append(a[1])
        time.sleep(0.5)
        return install(*a, **k)
    monkeypatch.setattr(setup.jobs, "install", slow)
    starts = [threading.Thread(target=setup.repair_jobs) for _ in range(2)]
    for t in starts:
        t.start()
    for t in starts:
        t.join()
    assert installs == [setup.LABEL] and setup.job_problem(plist.parent, load=False) is None


@pytest.mark.fast
def test_a_job_file_cut_off_partway_reads_as_stale_and_one_being_written_is_never_half(tmp_path, monkeypatch):
    from pathlib import Path
    from engram import jobs
    tmp_path = tmp_path / "agents"
    setup.install_job({"launch_agents_dir": str(tmp_path), "load": False})
    plist = tmp_path / f"{setup.LABEL}.plist"
    whole = plist.read_bytes()
    plist.write_bytes(whole[:len(whole) // 2])  # as a crash mid-write left it
    assert setup.job_problem(tmp_path, load=False)
    plist.write_bytes(whole)
    write = Path.write_bytes

    def cut(self, data):  # the box stops partway through the write
        write(self, data[:len(data) // 2])
        raise OSError("no space left")
    monkeypatch.setattr(Path, "write_bytes", cut)
    with pytest.raises(OSError):
        jobs.install(tmp_path, setup.LABEL, ["engram", "capture", "run"], tmp_path / "c.log", load=False, hourly=True)
    monkeypatch.setattr(Path, "write_bytes", write)
    assert plist.read_bytes() == whole and [p.name for p in tmp_path.iterdir()] == [plist.name]


def test_a_job_left_stale_because_its_run_is_going_is_recorded_and_capture_repair_says_so(world, monkeypatch, capsys):
    import plistlib
    from engram import hourly
    from engram.cli import main
    plist = world["tmp"] / "LaunchAgents" / f"{setup.LABEL}.plist"
    job = plistlib.loads(plist.read_bytes())
    plist.write_bytes(plistlib.dumps(job | {"ProgramArguments": job["ProgramArguments"][2:]}))  # stale
    with capture_db() as c, c:
        c.execute("UPDATE repo SET setup = json_set(setup, '$.load', json('true'))")
    monkeypatch.setattr(setup.jobs, "loaded", lambda label: True)
    monkeypatch.setattr(setup.jobs, "running", lambda label: True)
    with pytest.raises(SystemExit) as stop:
        main(["capture", "repair"])  # what a release runs
    assert stop.value.code not in (0, None)
    assert "left: the hourly job isn't the one this engram writes (a run of it is going" in capsys.readouterr().out
    assert "  the hourly job isn't the one this engram writes — left: a run of it is going; the next session start repairs it" in setup.status()
    assert hourly.session_start(world["payload"]) == hourly.READ_WHOLE  # a run going is nothing to fix


def test_on_linux_a_job_whose_run_is_going_is_still_put_right(world, monkeypatch):
    monkeypatch.setattr(setup.jobs, "KIND", "systemd")
    monkeypatch.setattr(setup.jobs, "_run", lambda *a: setup.jobs.subprocess.CompletedProcess(a, 0, "", ""))
    monkeypatch.setattr(setup.jobs, "running", lambda label: True)  # systemd's reload leaves a running oneshot be
    with capture_db() as c, c:
        c.execute("UPDATE repo SET setup = json_set(setup, '$.load', json('true'))")
    assert [(d["what"], d["ok"]) for d in setup.repair_jobs()] == [("the hourly job is missing", True)]
    assert (world["tmp"] / "LaunchAgents" / f"{setup.LABEL}.timer").exists()


# What still fails in the box's background jobs reaches the owner as one line at a session start, once a retry hasn't
# cleared it


def test_the_hourly_job_failing_is_said_only_once_three_runs_in_a_row_have_failed(world, monkeypatch):
    plist = world["tmp"] / "LaunchAgents" / f"{setup.LABEL}.plist"
    os.utime(plist, (LATER.timestamp() - 3600,) * 2)  # installed an hour before
    monkeypatch.setattr(hourly.summarize, "run", lambda d, **_: {"summarized": 0, "stopped": "out of quota"})
    for _ in range(hourly.FAILS - 1):
        assert "out of quota" in hourly.run(ask=fake([], []), now=LATER)["error"]
        assert hourly.session_start(world["payload"]) == hourly.READ_WHOLE  # the next run retries it
    assert hourly.run(ask=fake([], []), now=LATER)["error"]
    line = hourly.session_start(world["payload"]).split("\n\n")[0]
    assert line.startswith(f"engram's background jobs need fixing: the hourly job's last {hourly.FAILS} runs failed (")
    assert "out of quota" in line and "tell Sam in one line" in line
    assert hourly.run(ask=fake([], []), summaries=False, now=LATER)["error"] is None  # a clean run
    assert hourly.session_start(world["payload"]) == hourly.READ_WHOLE


def asleep(world, monkeypatch, hours: float):
    """A clean run at LATER, the hourly job's file written before it, then the box's clock `hours` on."""
    os.utime(world["tmp"] / "LaunchAgents" / f"{setup.LABEL}.plist", (LATER.timestamp() - 3600,) * 2)
    monkeypatch.setattr(capture, "_now", lambda: LATER)
    assert hourly.run(ask=fake([], []), summaries=False, now=LATER)["error"] is None
    monkeypatch.setattr(capture, "_now", lambda: LATER + timedelta(hours=hours))
    return LATER + timedelta(hours=hours)


def test_one_failed_run_after_a_night_asleep_isnt_a_failing_job(world, monkeypatch):
    woke = asleep(world, monkeypatch, 8)
    monkeypatch.setattr(hourly.jobs, "up_since", lambda: woke - timedelta(minutes=2))
    monkeypatch.setattr(hourly.summarize, "run", lambda d, **_: {"summarized": 0, "stopped": "offline"})
    assert "offline" in hourly.run(ask=fake([], []), now=woke)["error"]  # the run missed asleep, on wake
    assert hourly.session_start(world["payload"]) == hourly.READ_WHOLE  # the next run retries it


def test_a_run_going_or_a_box_just_woken_isnt_a_stopped_job_and_one_really_stopped_is(world, monkeypatch):
    now = asleep(world, monkeypatch, 8)
    monkeypatch.setattr(hourly.jobs, "up_since", lambda: now - timedelta(minutes=1))  # woke a minute ago
    assert hourly.session_start(world["payload"]) == hourly.READ_WHOLE  # the run missed asleep hasn't started yet
    monkeypatch.setattr(hourly.jobs, "up_since", lambda: LATER - timedelta(days=1))  # up all along
    with hourly.lock():  # a run that's going: its row is written when it ends
        assert hourly.session_start(world["payload"]) == hourly.READ_WHOLE
    line = hourly.session_start(world["payload"]).split("\n\n")[0]
    assert line.startswith(f"engram's background jobs need fixing: the hourly job hasn't run since {LATER:%Y-%m-%d %H:%M}")


def test_a_run_that_hangs_holding_the_lock_reads_as_a_stopped_job_once_it_has_held_it_past_a_day(world, monkeypatch):
    asleep(world, monkeypatch, 30)
    monkeypatch.setattr(hourly.jobs, "up_since", lambda: LATER - timedelta(days=1))  # up all along
    with hourly.lock():  # a run that took the lock an hour ago is going
        took = time.time() - 3600
        os.utime(data_path("capture.lock"), (took, took))
        assert hourly.session_start(world["payload"]) == hourly.READ_WHOLE
        took = time.time() - (hourly.HUNG + timedelta(hours=1)).total_seconds()  # one that took it past HUNG has hung
        os.utime(data_path("capture.lock"), (took, took))
        line = hourly.session_start(world["payload"]).split("\n\n")[0]
        assert line.startswith(f"engram's background jobs need fixing: the hourly job hasn't run since {LATER:%Y-%m-%d %H:%M}")
        with hourly.lock() as got:  # a second start finds it taken and leaves its time alone
            assert not got
        assert os.stat(data_path("capture.lock")).st_mtime == took


def test_a_missing_hourly_job_a_session_under_another_config_wont_put_back_is_its_line(world, monkeypatch):
    from engram import daily
    agents, box = world["tmp"] / "LaunchAgents", world["tmp"] / "config.toml"
    asleep(world, monkeypatch, 48)  # a clean run, then two days on
    daily.install(agents, load=False)  # the box's jobs carry the box's config
    (agents / f"{setup.LABEL}.plist").unlink()
    (world["tmp"] / "copy.toml").write_text(box.read_text())
    monkeypatch.setenv("ENGRAM_CONFIG", str(world["tmp"] / "copy.toml"))  # the session's shell reads a copy
    line = hourly.session_start(world["payload"]).split("\n\n")[0]
    assert line.startswith("engram's background jobs need fixing: the hourly job is missing, and repairing it failed: "
                           f"this engram reads ENGRAM_CONFIG {world['tmp'] / 'copy.toml'} and the box's jobs {box}")
    assert not (agents / f"{setup.LABEL}.plist").exists()
    monkeypatch.setenv("ENGRAM_CONFIG", str(box))  # a session from the jobs' own shell puts it back
    assert hourly.session_start(world["payload"]) == hourly.READ_WHOLE
    assert (agents / f"{setup.LABEL}.plist").exists()


def another_area(world, env, **more):
    """A second set-up repo on the box, `inner`, whose sessions the test never starts."""
    from conftest import PAGE_MD, make_repo
    other = make_repo(world["tmp"] / "repos/inner", {".engram/engram.toml": TOML.replace('"medical"', '"inner"'),
                                                     ".engram/README.md": PAGE_MD})
    env["set_repo"]("inner", other, **more)
    setup.setup(other, world["tmp"] / "LaunchAgents", load=False)
    return other


def test_runs_failing_in_an_area_never_opened_are_said_at_a_session_start_in_another(world, env, monkeypatch):
    another_area(world, env)
    os.utime(world["tmp"] / "LaunchAgents" / f"{setup.LABEL}.plist", (LATER.timestamp() - 3600,) * 2)
    monkeypatch.setattr(hourly.summarize, "run", lambda d, **_: {"summarized": 0, "stopped": "out of quota" if d == "inner" else None})
    for _ in range(hourly.FAILS - 1):
        assert "summaries inner stopped" in hourly.run(ask=fake([], []), now=LATER)["error"]
        assert hourly.session_start(world["payload"]) == hourly.READ_WHOLE  # medical's session; the next run retries
    hourly.run(ask=fake([], []), now=LATER)
    line = hourly.session_start(world["payload"]).split("\n\n")[0]
    assert line.startswith(f"engram's background jobs need fixing: the hourly job's last {hourly.FAILS} runs failed "
                           "(summaries inner stopped: out of quota)")


def test_a_repair_that_fails_in_another_area_is_one_line_at_the_start_of_a_session_here(world, env):
    osp = another_area(world, env) / ".claude/settings.json"
    osp.write_text("{}\n")  # its hook gone, and a repair can put it back: nothing to say
    assert hourly.session_start(world["payload"]) == hourly.READ_WHOLE
    assert "SessionStart" in json.loads(osp.read_text())["hooks"]
    osp.write_text("{}\n")
    osp.parent.chmod(0o555)  # now the repair fails
    try:
        start = hourly.session_start(world["payload"]).split("\n\n")
    finally:
        osp.parent.chmod(0o755)
    assert start[0].startswith("engram's background jobs need fixing: inner's settings: the SessionStart hook is missing")
    assert "repairing it failed" in start[0] and "tell Sam in one line" in start[0] and "\n" not in start[0]
    assert start[1:] == [hourly.READ_WHOLE]


def test_a_set_up_repo_whose_folder_is_gone_is_left_gone_and_said_once(world, env, monkeypatch):
    from conftest import NOTES_PACK
    shutil.copytree(NOTES_PACK, world["tmp"] / "repos/inner/.engram")
    other = another_area(world, env, pack=world["tmp"] / "repos/inner/.engram")  # its pack in its folder, as shop's is
    shutil.rmtree(other)
    monkeypatch.setattr(pack, "_loaded", {})  # a session start is a fresh process
    line = hourly.session_start(world["payload"]).split("\n\n")[0]
    parts = line.removeprefix("engram's background jobs need fixing: ").split(". `engram capture status`")[0].split("; ")
    assert parts[0] == f"inner's folder {other} is gone, and repairing it failed: {setup.GONE}" and len(parts) == 1
    assert hourly.run(ask=fake([], []), summaries=False, now=LATER)["error"] is None  # the run skips it, so a failed
    assert not other.exists()  # run never names it again, nor makes it
    status = setup.status()
    assert status[status.index(f"inner ({other})") + 1].startswith("  folder: gone (")


def test_a_job_file_the_repair_cant_read_is_its_part_of_the_line_and_the_repos_are_still_repaired(world, monkeypatch):
    plist, hook = world["tmp"] / "LaunchAgents" / f"{setup.LABEL}.plist", world["repo"] / ".engram/hooks/pre-commit"
    hook.unlink()
    plist.chmod(0)
    try:
        line = hourly.session_start(world["payload"]).split("\n\n")[0]
    finally:
        plist.chmod(0o644)
    assert line.startswith("engram's background jobs need fixing: the jobs' repair stopped at PermissionError") and hook.exists()


@pytest.mark.fast
def test_the_line_stays_one_line_whatever_a_git_error_holds():
    line = hourly.needs_fixing(["the last push failed: ERROR: denied\n\nPlease make sure you have\n  the rights."])
    assert "\n" not in line and "ERROR: denied Please make sure you have the rights." in line


def test_one_repos_repair_that_raises_is_its_part_and_the_rest_are_still_repaired(world, env, monkeypatch):
    name = {another_area(world, env): "inner", world["repo"]: "medical"}
    missing, first = setup.missing, []
    def raising(root, man):  # in whichever repo is repaired first
        first[:] = first or [root]
        if root == first[0]:
            raise UnicodeDecodeError("utf-8", b"", 0, 1, "bad")
        return missing(root, man)
    monkeypatch.setattr(setup, "missing", raising)
    for root in name:
        (root / ".engram/hooks/pre-commit").unlink()  # each one's hook gone, which its repair puts back
    (world["tmp"] / "LaunchAgents" / f"{setup.LABEL}.plist").unlink()
    monkeypatch.setattr(setup.jobs, "install", lambda *a, **k: (_ for _ in ()).throw(OSError("read-only")))
    line = hourly.session_start(world["payload"]).split("\n\n")[0]
    [rest] = [root for root in name if root != first[0]]
    assert line.startswith(f"engram's background jobs need fixing: {name[first[0]]}: its repair stopped at UnicodeDecodeError")
    assert line.count("the hourly job is missing, and repairing it failed: OSError: read-only") == 1  # shared by both
    assert (rest / ".engram/hooks/pre-commit").exists() and name[rest] not in line


def test_a_pack_that_stops_loading_in_another_area_is_one_line_at_a_session_start_here(world, env):
    from conftest import NOTES_PACK
    own = world["tmp"] / "inner-pack"
    shutil.copytree(NOTES_PACK, own)
    another_area(world, env, pack=own)
    assert hourly.session_start(world["payload"]) == hourly.READ_WHOLE
    cfg = world["tmp"] / "config.toml"
    cfg.write_text(cfg.read_text().replace(str(own), str(world["tmp"] / "no-pack")))  # its area's hourly work stops
    line = hourly.session_start(world["payload"]).split("\n\n")[0]
    assert line.startswith("engram's background jobs need fixing: inner: its pack didn't load, so nothing is filed")


def test_another_areas_record_config_that_cant_be_used_is_named_as_its_config_at_a_session_start_here(world, env):
    toml = another_area(world, env) / ".engram/engram.toml"
    assert hourly.session_start(world["payload"]) == hourly.READ_WHOLE
    toml.write_text(toml.read_text() + "\n[no_such_table]\nkey = 1\n")  # its hourly work stops
    line = hourly.session_start(world["payload"]).split("\n\n")[0]
    assert line.startswith(f"engram's background jobs need fixing: inner: {toml} can't be used, so nothing is filed for it")
    assert "pack" not in line
    for _ in range(hourly.FAILS):  # each run's error is that file, which the line names already
        assert str(toml) in hourly.run(ask=fake([], []), summaries=False, now=LATER)["error"]
    assert hourly.session_start(world["payload"]).split("\n\n")[0] == line


# The check in the owner's own Claude Code settings says that line in every folder, and a set-up repo's own check
# alone says it there

def anywhere(folder: Path, capsys) -> str:
    """What a session starting in `folder` hears from the check in the owner's own settings, as Claude Code runs it."""
    from engram.cli import main
    main(["capture", "check", "--anywhere", "--payload", json.dumps({"cwd": str(folder), "session_id": "s9"})])
    return capsys.readouterr().out


def owners_settings() -> Path:
    return Path.home() / ".claude/settings.json"  # the test's own home


def test_a_failing_hourly_job_is_one_line_at_the_start_of_a_session_in_any_folder_and_one_in_a_set_up_repo(world, env, monkeypatch, capsys):
    elsewhere = world["tmp"] / "code/some-app"  # no record, not set up
    elsewhere.mkdir(parents=True)
    os.utime(world["tmp"] / "LaunchAgents" / f"{setup.LABEL}.plist", (LATER.timestamp() - 3600,) * 2)
    monkeypatch.setattr(hourly.summarize, "run", lambda d, **_: {"summarized": 0, "stopped": "out of quota"})
    for _ in range(hourly.FAILS - 1):
        hourly.run(ask=fake([], []), now=LATER)
        assert anywhere(elsewhere, capsys) == ""  # the next run retries it
    hourly.run(ask=fake([], []), now=LATER)
    line = anywhere(elsewhere, capsys)
    assert line.startswith(f"engram's background jobs need fixing: the hourly job's last {hourly.FAILS} runs failed (")
    assert line.count("\n") == 1 and "out of quota" in line and "tell Sam in one line" in line
    assert anywhere(world["repo"], capsys) == ""  # a set-up repo's own check says it there, once
    assert hourly.session_start(world["payload"]).split("\n\n")[0] == line.strip()
    assert anywhere(world["repo"] / ".engram", capsys) == line  # a session in its subfolder runs no check of the repo's
    (elsewhere / ".claude").mkdir()  # a clone of a repo set up on another box: its check's engram isn't on this one
    gone = f"{world['tmp'] / 'other-box/bin/engram'} capture check  {setup.TAG}"
    (elsewhere / ".claude/settings.json").write_text(json.dumps({"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": gone}]}]}}))
    assert anywhere(elsewhere, capsys) == line
    assert hourly.run(ask=fake([], []), summaries=False, now=LATER)["error"] is None
    assert anywhere(elsewhere, capsys) == ""


def test_setup_puts_one_check_in_the_owners_settings_and_the_last_teardown_takes_it_out_byte_for_byte(world):
    sp = owners_settings()
    assert [rest for _, rest in setup._checks(json.loads(sp.read_text()))] == [setup.ANYWHERE]
    setup.teardown(world["repo"])  # the last repo: the file goes, as it came
    assert not sp.parent.exists()
    sp.parent.mkdir()
    before = '{"model": "opus",\n "hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "echo mine"}]}]}}\n'
    sp.write_text(before)
    for _ in range(2):
        setup.setup(world["repo"], world["tmp"] / "LaunchAgents", load=False)
    written = sp.read_text()
    hooks = json.loads(written)["hooks"]["SessionStart"]
    assert hooks[0]["hooks"][0]["command"] == "echo mine" and [rest for _, rest in setup._checks(json.loads(written))] == [setup.ANYWHERE]
    assert setup.repair_user() == [] and hourly.session_start(world["payload"]) == hourly.READ_WHOLE and sp.read_text() == written
    assert f"session-start check in {sp}: in place" in setup.status()
    setup.teardown(world["repo"])
    assert sp.read_text() == before


def test_a_check_gone_from_the_owners_settings_or_an_old_one_is_put_back_by_the_hourly_run_a_release_and_a_session_start(world, capsys):
    from engram.cli import main
    sp = owners_settings()
    conf = json.loads(sp.read_text())
    mine = {"hooks": [{"type": "command", "command": "echo mine"}]}
    sp.write_text(json.dumps({"hooks": {"SessionStart": [mine]}}))  # the owner's edit took it out
    out = hourly.run(ask=fake([], []), summaries=False, now=LATER)
    assert [r["what"] for r in out["repairs"]] == [f"the session-start check in {sp} is missing"]
    assert json.loads(sp.read_text())["hooks"]["SessionStart"] == [mine, *conf["hooks"]["SessionStart"]]
    sp.write_text(json.dumps({"hooks": {"SessionStart": [mine]}}))
    main(["capture", "repair"])  # what a release runs, with the code it moved to
    assert capsys.readouterr().out == f"repaired: the session-start check in {sp} is missing\n"
    assert json.loads(sp.read_text())["hooks"]["SessionStart"] == [mine, *conf["hooks"]["SessionStart"]]
    old = f"{shlex.join(setup.engram_cmd())} capture check --vault  {setup.TAG}"  # an older engram's
    sp.write_text(json.dumps({"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": old}]}, mine]}}))
    assert hourly.session_start(world["payload"]) == hourly.READ_WHOLE
    assert json.loads(sp.read_text())["hooks"]["SessionStart"] == [*conf["hooks"]["SessionStart"], mine]


def test_owners_settings_that_dont_parse_are_left_as_they_are_and_said_in_the_line(world):
    sp = owners_settings()
    sp.write_text('{"model": "opus",\n')
    line = hourly.session_start(world["payload"]).split("\n\n")[0]
    assert line.startswith(f"engram's background jobs need fixing: the session-start check in {sp} is missing, and "
                           "repairing it failed: JSONDecodeError") and sp.read_text() == '{"model": "opus",\n'


def test_session_starts_putting_the_owners_check_in_at_once_leave_one_check_and_the_owners_own_settings(world):
    sp = owners_settings()
    mine = {f"key{i}": "x" * 200 for i in range(2000)}  # a big file, so a write takes a while
    sp.write_text(json.dumps(mine))
    starts = ("import json, sys, time\nfrom engram import setup\n"
              "time.sleep(max(0, float(sys.argv[1]) - time.time()))\n"
              "for _ in range(20):\n"
              "    setup.install_user()\n"
              "    json.loads(setup.user_settings().read_text())\n")
    at = str(time.time() + 2)  # all of them in the same instant
    ps = [subprocess.Popen([sys.executable, "-c", starts, at], stderr=subprocess.PIPE, text=True) for _ in range(6)]
    assert [(p.wait(), p.stderr.read()[-300:]) for p in ps] == [(0, "")] * 6
    conf = json.loads(sp.read_text())
    assert {k: conf[k] for k in mine} == mine and [rest for _, rest in setup._checks(conf)] == [setup.ANYWHERE]
    assert [p.name for p in sp.parent.iterdir()] == ["settings.json"]


# What fails on one box reaches a session on the other: the daily copy trades the boxes' words

@pytest.fixture
def spare(world, env, monkeypatch):
    """The second box, `spare`, which this box's daily copy goes to: its own home, data folder and config, its engram
    the one under test, reached by a fake ssh that runs each command there as its login shell would (with SSH_DOWN set,
    it can't connect, as ssh can't)."""
    from engram import daily
    home, bin_ = world["tmp"] / "spare", world["tmp"] / "bin"
    (home / ".local/bin").mkdir(parents=True)
    launcher(home / ".local/bin", "engram", f'#!/bin/sh\nexec "{sys.executable}" -m engram.cli "$@"\n')
    bin_.mkdir()
    launcher(bin_, "ssh", '#!/bin/sh\nshift $(($# - 1))\n'  # ssh <options> <host> <command>
             '[ -n "$SSH_DOWN" ] && { echo "ssh: connect to host spare: No route to host" >&2; exit 255; }\n'
             'export HOME="$SPARE" ENGRAM_DATA="$SPARE/data" ENGRAM_CONFIG="$SPARE/config.toml" XDG_CONFIG_HOME="$SPARE/xdg"\n'
             'cd "$HOME" && exec sh -c "$1"\n')
    monkeypatch.setenv("PATH", f"{bin_}:{os.environ['PATH']}")
    monkeypatch.setenv("SPARE", str(home))
    (home / "config.toml").write_text('owner = "Sam"\n')
    cfg = world["tmp"] / "config.toml"
    cfg.write_text('[daily]\nbox = "spare"\n' + cfg.read_text())
    monkeypatch.setattr(daily, "steps", lambda: [])  # what's copied is test_daily's; here, only the words traded
    return home


def on_spare(home: Path):
    """This process as the second box sees itself: its home, data folder, config, and its platform's jobs."""
    m = pytest.MonkeyPatch()
    for k, v in {"HOME": home, "ENGRAM_DATA": home / "data", "ENGRAM_CONFIG": home / "config.toml", "XDG_CONFIG_HOME": home / "xdg"}.items():
        m.setenv(k, str(v))
    m.setattr("engram.jobs.KIND", "launchd" if sys.platform == "darwin" else "systemd")
    return m


def spare_runs(home: Path, error: str | None):
    """The second box's hourly runs: three that fail at `error`, or one clean."""
    m = on_spare(home)
    try:
        if not setup.jobs_at():
            setup.install(home / "agents", load=False)  # its hourly job, an hour ago
            os.utime(setup.jobs.path(home / "agents", setup.LABEL), (time.time() - 3600,) * 2)
        if error:
            m.setattr(hourly.sessions, "ingest", lambda *a: (_ for _ in ()).throw(OSError(error)))
        for _ in range(hourly.FAILS if error else 1):
            err = hourly.run()["error"]
            assert f"indexing sessions: OSError: {error}" in err if error else err is None
    finally:
        m.undo()


def spare_session(home: Path) -> str:
    """What a session on the second box hears from the check in its owner's settings, in a folder of no repo: run
    there, whatever the link between the boxes."""
    from engram import daily
    (home / "code").mkdir(exist_ok=True)
    payload = json.dumps({"cwd": str(home / "code"), "session_id": "s9"})
    r = subprocess.run(["ssh", "spare", f"{daily.ON_BOX} capture check --anywhere --payload {shlex.quote(payload)}"],
                       capture_output=True, text=True, timeout=120, env=os.environ | {"SSH_DOWN": ""})
    assert r.returncode == 0, r.stderr[-500:]
    return r.stdout


def test_a_failing_job_on_either_box_is_one_line_at_a_session_start_on_the_other_once_the_daily_copy_has_run(world, env, spare, monkeypatch):
    from engram import daily
    import socket
    another_area(world, env)  # this box's area no session here opens
    os.utime(world["tmp"] / "LaunchAgents" / f"{setup.LABEL}.plist", (LATER.timestamp() - 3600,) * 2)
    monkeypatch.setattr(hourly.summarize, "run", lambda d, **_: {"summarized": 0, "stopped": "out of quota" if d == "inner" else None})
    for _ in range(hourly.FAILS):
        hourly.run(ask=fake([], []), now=LATER)
    spare_runs(spare, "disk full")
    monkeypatch.setenv("SSH_DOWN", "1")  # a copy that can't reach the box: each box hears only its own
    assert daily.run()["ok"]
    mine = hourly.session_start(world["payload"]).split("\n\n")[0]
    assert "inner stopped: out of quota" in mine and "disk full" not in mine and "inner" not in spare_session(spare)
    monkeypatch.delenv("SSH_DOWN")
    assert daily.run()["ok"]
    line = hourly.session_start(world["payload"]).split("\n\n")[0]
    assert line.startswith(mine.split(". `engram")[0] + f"; on {socket.gethostname()}, as it said on ")
    assert "the hourly job's last 3 runs failed (indexing sessions: OSError: disk full" in line and "\n" not in line
    there = spare_session(spare)
    assert there.count("\n") == 1 and "disk full" in there
    assert f"; on {socket.gethostname()}, as it said on " in there and "(summaries inner stopped: out of quota)" in there

    monkeypatch.setenv("SSH_DOWN", "1")  # the relay can't say: the word held stays, as old as it is
    assert daily.run()["ok"] and hourly.session_start(world["payload"]).split("\n\n")[0] == line
    monkeypatch.delenv("SSH_DOWN")
    spare_runs(spare, None)  # the second box's job runs clean again
    assert daily.run()["ok"]
    assert hourly.session_start(world["payload"]).split("\n\n")[0] == mine  # it said all is well
    assert daily.heard_status().endswith(": all well")
    monkeypatch.setenv("SSH_DOWN", "1")
    assert daily.run()["ok"] and hourly.session_start(world["payload"]).split("\n\n")[0] == mine  # a silent box isn't a failing one
