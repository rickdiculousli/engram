"""The daily copy's log starts afresh as the capture log does (moved from test_jobs.py with the plugin)."""
from engram import jobs
from engram.plugins.daily_copy import daily


def test_each_jobs_log_starts_afresh_past_its_cap_and_keeps_a_few(env, monkeypatch):
    from engram import hourly, paths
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
