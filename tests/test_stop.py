"""A stopped or timed-out call takes everything it started with it: the hourly run as launchd, systemd, Ctrl-C and a
closed terminal stop it, a call past its timeout, the weekly pass and sweep, a question set's run and the landing
reviewer, each against a stand-in `claude` that never answers and never ends what it started."""
import contextlib
import json
import os
import shutil
import signal
import subprocess
import sys
import time
import uuid

import pytest

from engram import capture, landing, llm, refine, summarize
from test_capture import world  # noqa: F401
from test_landing import change, repo  # noqa: F401
from test_refine import _sweeps_med, served  # noqa: F401

# A CLI that's hung, or slow to end: SIGTERM, SIGINT and SIGHUP don't end it, and it ends nothing it started. As the CLI
# does, it starts a server in its own process group and each command in a session of its own: one command ignores
# SIGTERM, and one ends on it and says so, as git takes back its lock. With FAKE_HANGS, only a call whose system prompt
# starts with it hangs, and the rest answer; with FAKE_STOPS_JOB, a command told to end stops the job that started
# claude; with FAKE_NESTED, the pass's stand-in also runs an engram command that makes a call of its own, as the pass
# runs the landing review.
STAND_IN = """
import json, os, signal, subprocess, sys, time
sys.stdin.read()
system = sys.argv[sys.argv.index("--system-prompt") + 1] if "--system-prompt" in sys.argv else ""
if os.environ.get("FAKE_MODE") == "ok" or not system.startswith(os.environ.get("FAKE_HANGS", "")):
    print(json.dumps({"result": '{"facts": []}', "total_cost_usd": 0.01}))
    sys.exit()
log = os.environ["FAKE_LOG"]
quiet = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
kids = [] if os.environ.get("FAKE_KIDS") == "0" else [
    subprocess.Popen(["sleep", "300"], **quiet),
    subprocess.Popen(["sh", "-c", 'trap "" TERM; exec sleep 300'], start_new_session=True, **quiet),
    subprocess.Popen(["sh", "-c", 'trap "echo $$ >> $FAKE_LOG.ended; exit" TERM; sleep 300 & wait'],
                     start_new_session=True, **quiet)]
if os.environ.get("FAKE_STOPS_JOB"):
    kids.append(subprocess.Popen(["sh", "-c", f'trap "kill -TERM {os.getppid()}; exit" TERM; sleep 300 & wait'],
                                 start_new_session=True, **quiet))
if os.environ.pop("FAKE_NESTED", None):
    review = ("from engram import llm\\n"
              "with llm.stopping(), llm.on(job='weekly', stage='review'):\\n"
              "    llm.ask('review', model='m', effort='low')")
    kids.append(subprocess.Popen([sys.executable, "-c", review], start_new_session=True, env={**os.environ, "FAKE_KIDS": "0"},
                                 **quiet))
for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
    signal.signal(s, signal.SIG_IGN)
with open(log, "a") as f:
    f.write(json.dumps({"pid": os.getpid(), "kids": [k.pid for k in kids], "groups": [k.pid for k in kids[1:]],
                        "ends": [kids[2].pid] if kids else [], "at": time.time(), "system": system[:40]}) + "\\n")
time.sleep(300)
"""
CAPTURE_RUN = [sys.executable, "-m", "engram.cli", "capture", "run"]
EXIT_TIMEOUT = 5  # seconds launchd gives a job between its SIGTERM and its SIGKILL to the job's group, as measured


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
    jobs = []

    def job(cmd: list[str], env: dict) -> subprocess.Popen:
        """A job started in a group of its own, as launchd and a terminal give one."""
        jobs.append(subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                     start_new_session=True))
        return jobs[-1]
    yield {"calls": calls, "ended": ended, "env": env, "job": job}
    for j in jobs:  # nothing outlives the test, whatever it found: a job a failed test left running first
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(j.pid, signal.SIGKILL)
        j.wait()
        j.stdout.close()
        j.stderr.close()
    for c in calls():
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


def files_both_next(stand_in):
    r = subprocess.run(CAPTURE_RUN, env={**stand_in["env"], "FAKE_MODE": "ok"}, capture_output=True, text=True, timeout=120)
    assert "2 sessions read" in r.stdout, r.stdout + r.stderr[-800:]
    with contextlib.closing(capture.db()) as c:
        assert {s for (s,) in c.execute("SELECT session FROM filed")} == {"s1", "s2"}


def stopped_as_launchd_stops(job: subprocess.Popen):
    """SIGTERM to the job, then, past its exit timeout, SIGKILL to its group."""
    job.send_signal(signal.SIGTERM)
    with contextlib.suppress(subprocess.TimeoutExpired):
        job.wait(EXIT_TIMEOUT)
    with contextlib.suppress(ProcessLookupError, PermissionError):  # macOS: a group left with zombies only
        os.killpg(job.pid, signal.SIGKILL)


@pytest.mark.parametrize("stop", ["launchd", "ctrl-c", "hangup"])
def test_a_stopped_hourly_run_ends_every_call_in_every_thread_and_what_it_started_and_keeps_no_summary_it_cut_short(
        world, stand_in, stop):
    two_due(world)
    job = stand_in["job"](CAPTURE_RUN, {**stand_in["env"], "FAKE_HANGS": summarize.SYSTEM})  # the filer answers
    running = stand_in["calls"](2)  # the two sessions' summaries, each in a thread of its own
    if stop == "launchd":
        stopped_as_launchd_stops(job)
    else:  # the terminal's SIGINT, or its SIGHUP when it closes, to the foreground group
        os.killpg(job.pid, signal.SIGINT if stop == "ctrl-c" else signal.SIGHUP)
    out, err = job.communicate(timeout=60)
    assert job.returncode == {"launchd": 143, "ctrl-c": 130, "hangup": 129}[stop], err[-800:]
    calls = stand_in["calls"]()
    assert not alive(calls) and calls == running  # none started after the stop
    assert [(r["stage"], r["ok"], r["usd"]) for r in llm.calls(job="hourly")] == \
        [("file", 1, 0.01)] * 2 + [("summary", 0, llm.CAP)] * len(calls)  # no call of a later step started
    with contextlib.closing(capture.db()) as c:
        assert {s for (s,) in c.execute("SELECT session FROM filed")} == {"s1", "s2"}  # filed before the stop
        assert not c.execute("SELECT * FROM run").fetchall() and "sessions read" not in out  # and it went no further
    assert not list(summarize.store_dir("medical").glob("*.json"))
    r = subprocess.run(CAPTURE_RUN, env={**stand_in["env"], "FAKE_MODE": "ok"}, capture_output=True, text=True, timeout=120)
    assert sorted(p.name for p in summarize.store_dir("medical").glob("*.json")) == ["s1.json", "s2.json"], r.stderr[-800:]
    assert len(llm.calls(stage="file")) == 2  # the next run summarizes both and files neither again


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


def test_a_stop_while_a_timed_out_call_is_being_ended_still_ends_everything_it_started(world, stand_in):
    two_due(world)
    env = {**stand_in["env"], "FAKE_HANGS": "You file what", "FAKE_STOPS_JOB": "1"}  # the filer's call, in the main thread
    r = subprocess.run([sys.executable, "-c", "from engram import cli, llm; llm.TIMEOUT = 2; cli.main(['capture', 'run'])"],
                       env=env, capture_output=True, text=True, timeout=180)
    assert r.returncode == 143 and "sessions read" not in r.stdout, r.stdout + r.stderr[-800:]
    calls = stand_in["calls"]()
    assert len(calls) == 1 and not alive(calls)  # the command that ignores SIGTERM got its SIGKILL; no session after


def by(request, name: str):
    """A call by `ask`, or by the landing reviewer."""
    if name == "ask":
        return lambda: llm.ask("p", model="m", effort="low")
    return lambda wt=change(request.getfixturevalue("repo")): landing.review(wt)


@pytest.mark.parametrize("caller", ["ask", "reviewer"])
def test_a_stop_as_a_call_starts_ends_it(env, stand_in, monkeypatch, request, caller):
    started, call = [], by(request, caller)

    class Starting(subprocess.Popen):  # the stop lands as claude has started, before the call has it
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            if not started and self.args[0].endswith("/claude"):  # not the reviewer's git
                started.append(self.pid)
                os.kill(os.getpid(), signal.SIGTERM)
                for _ in range(3):  # the handler runs here
                    pass
    with monkeypatch.context() as m, pytest.raises(llm.Stopped):
        m.setattr(llm.subprocess, "Popen", Starting)
        with llm.stopping():
            call()
    with pytest.raises(ProcessLookupError):  # ended, and reaped
        os.kill(started[0], 0)
    assert not alive(stand_in["calls"]())
    assert [(r["ok"], r["usd"]) for r in llm.calls()] == [(0, llm.CAP)]


@pytest.mark.parametrize("caller", ["ask", "reviewer"])
@pytest.mark.parametrize("ended,row", [("answered", (1, 0.01)), ("timed out", (0, llm.CAP)), ("never started", (0, 0))])
def test_a_stop_as_a_calls_row_is_written_waits_for_it_and_comes_from_the_call(env, stand_in, monkeypatch, request, caller,
                                                                              ended, row):
    monkeypatch.setenv("FAKE_MODE", "ok" if ended == "answered" else "hang")
    monkeypatch.setenv("FAKE_KIDS", "0")
    monkeypatch.setattr(llm, "TIMEOUT", 1)
    monkeypatch.setattr(refine, "REVIEW_TIMEOUT", 1)
    call, record, sent = by(request, caller), llm.record, []

    def missing(cmd, **kw):  # no `claude` on the job's PATH
        raise FileNotFoundError(2, "No such file or directory", cmd[0])

    def stopped(*a, **kw):  # the stop lands as the call's row is about to be written
        if not sent:
            sent.append(signal.SIGTERM)
            signal.raise_signal(signal.SIGTERM)
        return record(*a, **kw)
    monkeypatch.setattr(llm, "record", stopped)
    if ended == "never started":
        monkeypatch.setattr(llm, "spawn", missing)
    with pytest.raises(llm.Stopped), llm.stopping():
        call()
        pytest.fail("the call went on past the stop, and so would its caller")
    assert sent and [(r["ok"], r["usd"]) for r in llm.calls()] == [row]


def _user_manager() -> bool:
    return bool(shutil.which("systemd-run")) and not subprocess.run(["systemctl", "--user", "show-environment"],
                                                                     capture_output=True).returncode


@pytest.mark.skipif(not _user_manager(), reason="no systemd user manager runs here")
def test_systemd_stopping_the_hourly_run_ends_every_call_and_the_next_run_files_both(world, stand_in):
    two_due(world)
    unit = f"engram-stop-test-{uuid.uuid4().hex[:8]}"
    keep = ("PATH", "HOME", "ENGRAM_DATA", "ENGRAM_CONFIG", "XDG_CONFIG_HOME", "ENGRAM_SESSIONS_ROOT", "FAKE_LOG")
    subprocess.run(["systemd-run", "--user", "--quiet", "--collect", f"--unit={unit}", f"--working-directory={world['tmp']}",
                    *[f"--setenv={k}={stand_in['env'][k]}" for k in keep if k in stand_in["env"]], *CAPTURE_RUN],
                   check=True)
    try:
        running = stand_in["calls"](1)  # s1's filing: s2's and the summaries never start
    finally:  # SIGTERM to its every process, and to every one it starts while it stops; the stop waits for them all
        subprocess.run(["systemctl", "--user", "stop", unit], check=True, timeout=30)  # well before systemd's own kill
    calls = stand_in["calls"]()
    assert not alive(calls) and calls == running
    assert [(r["ok"], r["usd"]) for r in llm.calls(job="hourly")] == [(0, llm.CAP)] * len(calls)
    with contextlib.closing(capture.db()) as c:
        assert not c.execute("SELECT * FROM run").fetchall()  # it went no further than the stop
    files_both_next(stand_in)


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


@pytest.mark.parametrize("during", ["pass", "sweep"])
def test_a_stopped_weekly_run_ends_what_its_call_started_and_counts_every_call_at_its_cap(served, stand_in, during):
    env = stand_in["env"]
    if during == "sweep":  # med's sweep makes one call, which hangs
        _sweeps_med(served)
    else:  # the pass is running the review, whose call is an engram command's own
        env = {**env, "FAKE_NESTED": "1"}
    code = ("from engram import cli, llm, relink; "
            "relink.sweep = lambda repo, cap: llm.ask('p', model='m', effort='low'); cli.main(['refine', 'run'])")
    job = stand_in["job"]([sys.executable, "-c", code], env)
    running = stand_in["calls"](2 if during == "pass" else 1)
    stopped_as_launchd_stops(job)  # caffeinate passes launchd's SIGTERM on to the weekly job
    out, err = job.communicate(timeout=60)
    assert job.returncode == 143, err[-800:]
    assert not alive(running) and stand_in["calls"]() == running  # nothing after it: no pass, no other repo's
    rows = sorted((r["stage"], r["ok"], r["usd"]) for r in llm.calls(job=refine.WEEKLY))
    assert rows == ([("pass", 0, 30.0), ("review", 0, llm.CAP)] if during == "pass" else [("sweep", 0, llm.CAP)])


def test_the_reviewer_runs_through_the_gateway_so_one_past_its_timeout_ends_what_it_started(repo, stand_in, monkeypatch):
    monkeypatch.setattr(refine, "REVIEW_TIMEOUT", 2)
    assert not landing.review(change(repo))[0]
    assert not alive(stand_in["calls"](1))
    assert [(r["ok"], r["usd"]) for r in llm.calls(stage="review")] == [(0, landing.CAP)]
