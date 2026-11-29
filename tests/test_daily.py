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
    cmd = dict(daily.steps(daily.settings()))["copy moved records"]
    assert cmd == ["rsync", "-a", str(env["data"] / "moved"), "spare:.local/share/engram/"]
