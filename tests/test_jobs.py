from pathlib import Path

import pytest

from engram import jobs, refine


@pytest.mark.fast
def test_a_linux_job_is_a_systemd_service_and_timer_that_reads_back(tmp_path, monkeypatch):
    monkeypatch.setattr(jobs, "KIND", "systemd")
    monkeypatch.setenv("ENGRAM_DATA", str(tmp_path / "my data"))
    args = ["/home/sam/.local/bin/engram", "capture", "run"]
    p = jobs.install(tmp_path, "engram.capture", args, tmp_path / "capture.log", load=False, every=3600)
    assert p.name == "engram.capture.service" and jobs.command(tmp_path, "engram.capture") == args
    assert "'ENGRAM_DATA=" + str(tmp_path / "my data") + "'" in p.read_text()
    timer = (tmp_path / "engram.capture.timer").read_text()
    assert "OnUnitActiveSec=3600" in timer and "Persistent=true" in timer

    jobs.install(tmp_path, "engram.refine", ["engram", "refine", "run"], tmp_path / "r.log", load=False, at=refine.SCHEDULE)
    jobs.install(tmp_path, "engram.daily", ["engram", "daily", "run"], tmp_path / "d.log", load=False,
                 at=[{"Hour": 4, "Minute": 0}])
    assert [l for l in (tmp_path / "engram.refine.timer").read_text().splitlines() if l.startswith("OnCalendar")] == [
        "OnCalendar=Sat *-*-* 04:00:00", "OnCalendar=Sun *-*-* 09:30:00", "OnCalendar=Mon *-*-* 19:30:00"]
    assert "OnCalendar=*-*-* 04:00:00" in (tmp_path / "engram.daily.timer").read_text()
    assert jobs.awake(["engram"]) == ["engram"]

    jobs.remove(tmp_path, "engram.capture", load=False)
    assert jobs.command(tmp_path, "engram.capture") is None and not (tmp_path / "engram.capture.timer").exists()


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
