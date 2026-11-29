import json
import subprocess

import pytest

from engram import daily


@pytest.mark.fast
def test_the_copy_stops_at_the_first_failing_step_and_health_names_it(env, monkeypatch):
    (env["tmp"] / "config.toml").write_text('[daily]\nbox = "spare"\ncopy = [["~/area/store", "mirror/area/"]]\n')
    ran = []

    def fake(cmd, **kw):
        ran.append(cmd)
        return subprocess.CompletedProcess(cmd, 1 if cmd[0] == "ssh" else 0, "", "")

    monkeypatch.setattr(daily.subprocess, "run", fake)
    state = daily.run()
    assert not state["ok"] and state["failed_step"] == "archive on the box"
    assert any(c[-2:] == [str(daily.Path("~/area/store").expanduser()), "spare:.local/share/engram/mirror/area/"] for c in ran)
    assert ran[-1][0] == "ssh"  # the backups aren't pulled after a failed archive
    assert ran[-1][-1].endswith("; engram archive ingest --backup") and "git" not in ran[-1][-1]  # the box's own release
    assert json.loads((env["data"] / "daily.json").read_text())["failed_step"] == "archive on the box"
    assert daily.status().startswith("daily copy to spare: last run ") and daily.status().endswith("FAILED at archive on the box")


@pytest.mark.fast
def test_the_copy_carries_where_moved_records_lived_and_never_deletes(env):
    (env["tmp"] / "config.toml").write_text('[daily]\nbox = "spare"\n')
    (env["data"] / "moved").mkdir(parents=True)
    cmd = dict(daily.steps())["copy moved records"]
    assert cmd[0] == "rsync" and cmd[-2:] == [str(env["data"] / "moved"), "spare:.local/share/engram/"]
    assert not any(a.startswith("--del") for a in cmd)


@pytest.mark.fast
def test_every_call_to_the_box_gives_up_on_a_dead_link(env, monkeypatch):
    (env["tmp"] / "config.toml").write_text('[daily]\nbox = "spare"\ncopy = [["~/area/store", "mirror/area/"]]\n')
    (env["data"] / "summaries").mkdir(parents=True)
    ran = []
    monkeypatch.setattr(daily.subprocess, "run", lambda cmd, **kw: ran.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", ""))
    assert daily.run()["ok"]

    def ssh_of(cmd):  # the ssh a step runs: itself, or the one rsync runs for it
        if cmd[0] == "ssh":
            return cmd
        return cmd[cmd.index("-e") + 1].split() if "-e" in cmd else ["ssh"]
    remote = [c for c in ran if c[0] == "ssh" or any(a.startswith("spare:") for a in c)]
    assert len(remote) >= 5
    for cmd in remote:
        opts = " ".join(ssh_of(cmd))
        assert "ConnectTimeout=" in opts and "ServerAliveInterval=" in opts and "BatchMode=yes" in opts, cmd


@pytest.mark.fast
def test_a_step_that_never_finishes_is_stopped_as_failed(env, monkeypatch):
    (env["tmp"] / "config.toml").write_text('[daily]\nbox = "spare"\n')
    waits = []

    def fake(cmd, timeout=None, **kw):
        waits.append(timeout)
        if cmd[0] == "ssh":  # the box answers, and its archive hangs
            raise subprocess.TimeoutExpired(cmd, timeout)
        return subprocess.CompletedProcess(cmd, 0, "", "")
    monkeypatch.setattr(daily.subprocess, "run", fake)
    state = daily.run()
    assert not state["ok"] and state["failed_step"] == "archive on the box"
    assert waits and all(w == daily.STEP_TIMEOUT for w in waits)
