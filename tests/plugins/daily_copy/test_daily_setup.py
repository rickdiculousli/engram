"""The daily copy's timed job, and what fails on one box reaching a session on the other: the daily copy trades the
boxes' words (moved from test_setup.py with the plugin)."""
import json
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path

import pytest

from engram import hourly, setup
from engram.plugins.daily_copy import daily
from test_capture import LATER, fake, world  # noqa: F401  (world is the fixture)
from test_setup import another_area, asleep, launcher


def test_a_daily_job_an_older_engram_wrote_is_rewritten_at_the_next_session_start(world, env):
    import plistlib
    from engram import hourly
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


def test_a_missing_hourly_job_a_session_under_another_config_wont_put_back_is_its_line(world, monkeypatch):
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


@pytest.fixture
def spare(world, env, monkeypatch):
    """The second box, `spare`, which this box's daily copy goes to: its own home, data folder and config, its engram
    the one under test, reached by a fake ssh that runs each command there as its login shell would (with SSH_DOWN set,
    it can't connect, as ssh can't)."""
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
    (home / "code").mkdir(exist_ok=True)
    payload = json.dumps({"cwd": str(home / "code"), "session_id": "s9"})
    r = subprocess.run(["ssh", "spare", f"{daily.ON_BOX} capture check --anywhere --payload {shlex.quote(payload)}"],
                       capture_output=True, text=True, timeout=120, env=os.environ | {"SSH_DOWN": ""})
    assert r.returncode == 0, r.stderr[-500:]
    return r.stdout


def test_a_failing_job_on_either_box_is_one_line_at_a_session_start_on_the_other_once_the_daily_copy_has_run(world, env, spare, monkeypatch):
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
