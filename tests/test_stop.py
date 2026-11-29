"""A timed-out call takes everything it started with it: a session's read, a question set's run, the weekly pass and the
landing reviewer, each against a stand-in `claude` that never answers and never ends what it started."""
import contextlib
import json
import os
import signal
import subprocess
import sys
import time

import pytest

from engram import landing, llm, refine
from test_capture import world  # noqa: F401
from test_landing import change, repo  # noqa: F401
from test_refine import served  # noqa: F401

# A CLI that's hung, or slow to end: SIGTERM and SIGINT don't end it, and it ends nothing it started. As the CLI does,
# it starts a server in its own process group and each command in a session of its own: one command ignores SIGTERM,
# and one ends on it and says so, as git takes back its lock.
STAND_IN = """
import json, os, signal, subprocess, sys, time
sys.stdin.read()
log = os.environ["FAKE_LOG"]
quiet = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
kids = [
    subprocess.Popen(["sleep", "300"], **quiet),
    subprocess.Popen(["sh", "-c", 'trap "" TERM; exec sleep 300'], start_new_session=True, **quiet),
    subprocess.Popen(["sh", "-c", 'trap "echo $$ >> $FAKE_LOG.ended; exit" TERM; sleep 300 & wait'],
                     start_new_session=True, **quiet)]
signal.signal(signal.SIGTERM, signal.SIG_IGN)
signal.signal(signal.SIGINT, signal.SIG_IGN)
system = sys.argv[sys.argv.index("--system-prompt") + 1] if "--system-prompt" in sys.argv else ""
with open(log, "a") as f:
    f.write(json.dumps({"pid": os.getpid(), "kids": [k.pid for k in kids], "groups": [k.pid for k in kids[1:]],
                        "ends": [kids[2].pid], "at": time.time(), "system": system[:40]}) + "\\n")
time.sleep(300)
"""


@pytest.fixture
def stand_in(tmp_path, monkeypatch):
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    (bin_ / "claude").write_text(f"#!{sys.executable}" + STAND_IN)
    (bin_ / "claude").chmod(0o755)
    log = tmp_path / "calls.jsonl"
    monkeypatch.setenv("PATH", f"{bin_}:{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_LOG", str(log))
    (tmp_path / "home").mkdir()

    def calls(at_least: int = 0) -> list[dict]:
        for _ in range(600):
            got = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
            if len(got) >= at_least:
                return got
            time.sleep(0.1)
        raise AssertionError(f"{len(got)} calls started, not {at_least}")

    def ended() -> set[int]:
        """The commands that got SIGTERM in time to end themselves."""
        at = log.with_name(log.name + ".ended")
        return {int(p) for p in at.read_text().split()} if at.exists() else set()
    # a job's own environment: this test's data folder, config and sessions, and a home of its own
    env = {**os.environ, "HOME": str(tmp_path / "home"), "ENGRAM_SESSIONS_ROOT": str(tmp_path / "projects")}
    yield {"calls": calls, "ended": ended, "env": env}
    for c in calls():  # nothing outlives the test, whatever it found
        for g in c["groups"]:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(g, signal.SIGKILL)
        for p in (c["pid"], *c["kids"]):
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(p, signal.SIGKILL)


def alive(calls: list[dict]) -> list[int]:
    """Every process of the calls' `claude`s and what they started, in whatever group, that's still running after
    five seconds' grace."""
    pids = {p for c in calls for p in (c["pid"], *c["kids"])}
    groups = {g for c in calls for g in c["groups"]}
    for _ in range(50):
        out = subprocess.run(["ps", "-A", "-o", "pid=,pgid=,stat="], capture_output=True, text=True).stdout
        left = [int(pid) for pid, pgid, stat in (line.split()[:3] for line in out.splitlines())
                if (int(pid) in pids or int(pgid) in groups) and not stat.startswith("Z")]
        if not left:
            break
        time.sleep(0.1)
    return left


def two_due(world):
    """Two sessions of the repo set up, idle long enough to be summarized and filed."""
    s1 = world["path"]
    (s1.parent / "s2.jsonl").write_text(s1.read_text())
    t = s1.stat().st_mtime - 3 * 3600
    for p in s1.parent.glob("*.jsonl"):
        os.utime(p, (t, t))


def test_a_call_past_its_timeout_ends_what_it_started_and_the_run_goes_on_to_the_next_session(world, stand_in):
    two_due(world)
    r = subprocess.run([sys.executable, "-c", "from engram import cli, llm; llm.TIMEOUT = 2; cli.main(['capture', 'run'])"],
                       env=stand_in["env"], capture_output=True, text=True, timeout=180)
    calls = stand_in["calls"]()
    assert not alive(calls)
    assert stand_in["ended"]() == {p for c in calls for p in c["ends"]}  # each was told first, and could end itself
    assert len([c for c in calls if c["system"].startswith("You file what")]) == 2  # each session's filer was asked
    assert "s1: TimedOut" in r.stdout and "s2: TimedOut" in r.stdout, r.stdout + r.stderr[-800:]
    assert {(r["ok"], r["usd"]) for r in llm.calls(job="hourly")} == {(0, llm.CAP)}


@pytest.mark.parametrize("table", ["proc", "ps"])
def test_a_question_sets_run_past_its_timeout_ends_what_it_started(env, stand_in, monkeypatch, table):
    if table == "ps":  # a box with no /proc, as the Mac
        monkeypatch.setattr(llm, "PROC", env["tmp"] / "no-proc")
    with pytest.raises(llm.TimedOut):
        llm.agent("q", tools=["Bash"], model=None, effort="low", env=dict(os.environ), timeout=2)
    assert not alive(stand_in["calls"](1))
    assert [(r["ok"], r["usd"]) for r in llm.calls()] == [(0, llm.CAP)]


def test_a_weekly_pass_past_its_hours_ends_what_it_started_and_costs_its_cap(served, stand_in):
    cfg = served["tmp"] / "config.toml"
    cfg.write_text(cfg.read_text().replace("pass_cap = 30\n", "pass_cap = 30\nhours = 0.0006\n"))  # about two seconds
    assert refine.run(only="med")[0].startswith("med: failed, $30.00")
    assert not alive(stand_in["calls"](1))
    assert refine.ledger()[-1]["error"] == "timed out after 0.0006 hours"


def test_the_reviewer_runs_through_the_gateway_so_one_past_its_timeout_ends_what_it_started(repo, stand_in, monkeypatch):
    monkeypatch.setattr(refine, "REVIEW_TIMEOUT", 2)
    assert not landing.review(change(repo))[0]
    assert not alive(stand_in["calls"](1))
    assert [(r["ok"], r["usd"]) for r in llm.calls(stage="review")] == [(0, landing.CAP)]
