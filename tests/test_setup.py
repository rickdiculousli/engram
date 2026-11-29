import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from engram import setup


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
