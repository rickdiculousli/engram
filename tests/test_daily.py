import json
import subprocess
from datetime import datetime, timedelta

import pytest

from engram import daily, summarize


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
    monkeypatch.setattr(daily.subprocess, "run", lambda cmd, **kw: ran.append(cmd) or subprocess.CompletedProcess(cmd, 0, b"", b""))
    assert daily.run()["ok"]
    summarize.load_session(env["tmp"] / "projects/-repo/s1.jsonl")  # a session cleaned up here, read from the mirror

    def ssh_of(cmd):  # the ssh a step runs: itself, or the one rsync runs for it
        if cmd[0] == "ssh":
            return cmd
        return cmd[cmd.index("-e") + 1].split() if "-e" in cmd else ["ssh"]
    remote = [c for c in ran if c[0] == "ssh" or any(a.startswith("spare:") for a in c)]
    assert len(remote) >= 6 and any("mirror/claude-projects/-repo/s1.jsonl" in c[-1] for c in remote)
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


@pytest.mark.fast
def test_a_step_that_cant_start_says_why_in_the_daily_log(env, monkeypatch, capsys):
    (env["tmp"] / "config.toml").write_text('[daily]\nbox = "spare"\n')
    gone = env["tmp"] / "no-such-program"
    monkeypatch.setattr(daily, "steps", lambda: [("copy usage logs", [str(gone)])])
    assert daily.run()["failed_step"] == "copy usage logs"
    assert capsys.readouterr().out == f"== copy usage logs\nFileNotFoundError: [Errno 2] No such file or directory: '{gone}'\n"

@pytest.mark.fast
def test_a_run_after_an_older_engrams_file_keeps_when_the_copy_last_went_right(env, monkeypatch):
    (env["tmp"] / "config.toml").write_text('[daily]\nbox = "spare"\n')
    at = (datetime.now().astimezone() - timedelta(days=3)).isoformat(timespec="seconds")
    env["data"].mkdir(parents=True, exist_ok=True)
    f = env["data"] / "daily.json"
    monkeypatch.setattr(daily.subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, int(cmd[0] == "ssh"), "", ""))
    f.write_text(json.dumps({"started": at, "ok": False, "failed_step": "pull backups", "finished": at}))  # no `since`
    assert daily.stalled() == f"hasn't run since {at}"
    assert not daily.run()["ok"]  # failing since the older engram's failed run started, not since this one
    assert daily.stalled().startswith(f"has failed since {at}, last at archive on the box")
    f.write_text(json.dumps({"started": at, "ok": True, "finished": at}))
    assert daily.run()["since"] == at  # a good run of an older engram's is when it last went right
    f.write_text('{"started": "2026-')  # a file cut off partway
    assert daily.stalled() == "has never run" and not daily.run()["ok"]
    assert json.loads(f.read_text())["fails"] == 1 and [p.name for p in env["data"].glob(".daily*")] == []
