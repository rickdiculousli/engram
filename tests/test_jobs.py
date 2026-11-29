from pathlib import Path

import pytest

from engram import jobs, refine


@pytest.mark.fast
def test_a_linux_job_is_a_systemd_service_and_timer_that_reads_back(tmp_path, monkeypatch):
    monkeypatch.setattr(jobs, "KIND", "systemd")
    monkeypatch.setenv("ENGRAM_DATA", str(tmp_path / "my data"))
    args = ["/home/sam/.local/bin/engram", "capture", "run"]
    p = jobs.install(tmp_path, "engram.capture", args, tmp_path / "capture.log", load=False, hourly=True)
    assert p.name == "engram.capture.service" and jobs.written(tmp_path, "engram.capture")[0] == args
    assert jobs.current(tmp_path, "engram.capture", args, tmp_path / "capture.log", hourly=True)
    assert "'ENGRAM_DATA=" + str(tmp_path / "my data") + "'" in p.read_text()
    timer = (tmp_path / "engram.capture.timer").read_text().splitlines()
    # on the clock, so a run missed while the box slept catches up when it wakes (Persistent has no effect otherwise)
    assert "OnCalendar=hourly" in timer and "Persistent=true" in timer and not any("OnUnitActiveSec" in l for l in timer)

    jobs.install(tmp_path, "engram.refine", ["engram", "refine", "run"], tmp_path / "r.log", load=False, at=refine.SCHEDULE)
    jobs.install(tmp_path, "engram.daily", ["engram", "daily", "run"], tmp_path / "d.log", load=False,
                 at=[{"Hour": 4, "Minute": 0}])
    assert [l for l in (tmp_path / "engram.refine.timer").read_text().splitlines() if l.startswith("OnCalendar")] == [
        "OnCalendar=Sat *-*-* 04:00:00", "OnCalendar=Sun *-*-* 09:30:00", "OnCalendar=Mon *-*-* 19:30:00"]
    assert "OnCalendar=*-*-* 04:00:00" in (tmp_path / "engram.daily.timer").read_text()
    assert jobs.awake(["engram"]) == ["engram"]

    jobs.remove(tmp_path, "engram.capture", load=False)
    assert jobs.written(tmp_path, "engram.capture") is None and not (tmp_path / "engram.capture.timer").exists()


@pytest.mark.fast
def test_a_mac_job_stays_awake_and_carries_where_engrams_config_and_claudes_sign_in_are(tmp_path, monkeypatch):
    import plistlib
    monkeypatch.setenv("ENGRAM_CONFIG", str(tmp_path / "my config.toml"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-not-a-real-key")
    args = ["/Users/sam/.local/bin/engram", "daily", "run"]
    p = jobs.install(tmp_path, "engram.daily", args, tmp_path / "d.log", load=False, at=[{"Hour": 4, "Minute": 0}])
    job = plistlib.loads(p.read_bytes())
    assert job["ProgramArguments"] == ["/usr/bin/caffeinate", "-i", *args] and jobs.written(tmp_path, "engram.daily")[0] == args
    current = lambda: jobs.current(tmp_path, "engram.daily", args, tmp_path / "d.log", at=[{"Hour": 4, "Minute": 0}])
    monkeypatch.setenv("PATH", "/elsewhere")  # a session's own PATH is no reason to rewrite it
    assert current()
    env = job["EnvironmentVariables"]
    assert env["ENGRAM_CONFIG"] == str(tmp_path / "my config.toml") and env["CLAUDE_CONFIG_DIR"] == str(tmp_path / "claude")
    assert "ANTHROPIC_API_KEY" not in env and "sk-not-a-real-key" not in p.read_text()
    monkeypatch.setenv("ENGRAM_CONFIG", str(tmp_path / "moved.toml"))
    assert current()  # nor another process's config: what a job carries is set when it's installed
    job["ProgramArguments"] = args  # as an engram that didn't keep it awake wrote it
    p.write_bytes(plistlib.dumps(job))
    assert jobs.written(tmp_path, "engram.daily")[0] == args and not current()  # not install's: a repair rewrites it


def test_each_jobs_log_starts_afresh_past_its_cap_and_keeps_a_few(env, monkeypatch):
    from engram import daily, hourly, paths
    monkeypatch.setattr(jobs, "LOG_CAP", 100)
    log = env["data"] / "capture.log"
    env["data"].mkdir(parents=True, exist_ok=True)
    for n in range(5):
        log.write_text(f"run {n}\n" * 50)  # past the cap
        hourly.run(summaries=False)
    assert not log.exists() or log.stat().st_size < 100
    assert [(env["data"] / f"capture.log.{n}").read_text().split("\n")[0] for n in (1, 2, 3)] == ["run 4", "run 3", "run 2"]
    assert not (env["data"] / "capture.log.4").exists()
    assert not paths.strays(["general"])  # what's kept is the log's own

    (env["tmp"] / "config.toml").write_text('[daily]\nbox = "spare"\n')
    monkeypatch.setattr(daily.subprocess, "run", lambda cmd, **kw: daily.subprocess.CompletedProcess(cmd, 0, "", ""))
    (env["data"] / "logs").mkdir()
    (env["data"] / "logs/daily.log").write_text("x" * 200)
    daily.run()
    assert (env["data"] / "logs/daily.log.1").read_text() == "x" * 200


@pytest.mark.fast
def test_a_linux_hourly_job_that_runs_on_an_interval_is_put_back_on_the_clock(tmp_path, monkeypatch):
    from engram import setup
    monkeypatch.setattr(jobs, "KIND", "systemd")
    setup.install_job({"launch_agents_dir": str(tmp_path), "load": False})
    assert setup.job_problem(tmp_path, load=False) is None
    timer = tmp_path / f"{setup.LABEL}.timer"
    timer.write_text(timer.read_text().replace("OnCalendar=hourly", "OnUnitActiveSec=3600"))  # as an older engram wrote it
    assert setup.job_problem(tmp_path, load=False)
    setup.install_job({"launch_agents_dir": str(tmp_path), "load": False})  # what a repair does with it
    assert "OnCalendar=hourly" in timer.read_text() and setup.job_problem(tmp_path, load=False) is None


@pytest.mark.fast
def test_a_log_another_start_rotates_meanwhile_is_skipped_not_an_error(tmp_path, monkeypatch):
    log = tmp_path / "capture.log"
    log.write_text("x" * 200)
    (tmp_path / "capture.log.1").write_text("older")
    (tmp_path / "capture.log.2").write_text("oldest")
    monkeypatch.setattr(jobs, "LOG_CAP", 100)
    replace = Path.replace

    def raced(self, target):  # the other start moved this one on first
        if self.name == "capture.log.2":
            self.unlink()
        return replace(self, target)
    monkeypatch.setattr(Path, "replace", raced)
    jobs.rotate(log)
    assert not log.exists() and (tmp_path / "capture.log.1").read_text() == "x" * 200


# `launchctl print gui/<uid>/<label>` as a Mac prints it (macOS 26): the job's own state on the line with one tab, and
# `state = active` lines, two tabs in, inside its coalition blocks whatever the job does
IDLE = "gui/501/engram.daily = {\n\tactive count = 0\n\tpath = /Users/sam/Library/LaunchAgents/engram.daily.plist\n" \
       "\ttype = LaunchAgent\n\tstate = not running\n\n\tresource coalition = {\n\t\tID = 1234\n\t\tstate = active\n\t}\n" \
       "\tjetsam coalition = {\n\t\tID = 1235\n\t\tstate = active\n\t}\n}\n"
GOING = IDLE.replace("\tstate = not running\n", "\tstate = running\n")


@pytest.mark.fast
def test_a_mac_jobs_run_is_read_from_launchctls_own_state_line(monkeypatch):
    monkeypatch.setattr(jobs, "KIND", "launchd")
    said = {}
    monkeypatch.setattr(jobs, "_run", lambda *a: jobs.subprocess.CompletedProcess(
        a, 0 if a[0] == "/bin/launchctl" else 127, said["out"] if a[0] == "/bin/launchctl" else "", ""))
    said["out"] = IDLE
    assert not jobs.running("engram.daily")
    said["out"] = GOING
    assert jobs.running("engram.daily")


@pytest.mark.fast
def test_a_mac_reads_when_it_last_woke_from_sysctls_two_lines(monkeypatch):
    from datetime import datetime
    from conftest import UP_SINCE
    monkeypatch.setattr(jobs, "KIND", "launchd")
    said = ("{ sec = 1795122350, usec = 923136 } Thu Nov 19 13:05:50 2026\n"  # kern.boottime, as a Mac prints it
            "{ sec = 1795912401, usec = 783620 } Sat Nov 28 16:33:21 2026\n")  # kern.waketime
    asked = ("/usr/sbin/sysctl", "-n", "kern.boottime", "kern.waketime")
    monkeypatch.setattr(jobs, "_run", lambda *a: jobs.subprocess.CompletedProcess(a, 0, said if a == asked else "", ""))
    assert UP_SINCE() == datetime.fromtimestamp(1795912401).astimezone()
