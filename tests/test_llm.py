"""The model gateway, against a fake `claude` on PATH: what each call sends, how it fails, and the row it writes."""
import json
import os
import sys
import time

import pytest

from engram import capture, hourly, llm, recsum, relink, setup, summarize
from test_capture import LATER, world  # noqa: F401

FAKE = """#!{python}
import json, os, sys, time
stdin = sys.stdin.read()
open(os.environ["FAKE_LOG"], "a").write(json.dumps({{"argv": sys.argv[1:], "stdin": stdin, "cwd": os.getcwd(),
                                                    "listing": os.listdir("."), "env": dict(os.environ)}}) + "\\n")
mode = os.environ["FAKE_MODE"]
if mode == "ok":
    print(json.dumps({{"result": ' Filed: {{"facts": []}}\\n', "total_cost_usd": 0.5,
                      "usage": {{"input_tokens": 1, "cache_read_input_tokens": 2, "cache_creation_input_tokens": 4,
                                "output_tokens": 3}}}}))
elif mode == "is_error":
    print(json.dumps({{"is_error": True, "result": "something went wrong", "total_cost_usd": 0.01}}))
elif mode == "limit":
    print(json.dumps({{"is_error": True, "result": "You've hit your usage limit", "total_cost_usd": 0}})); sys.exit(1)
elif mode == "status":
    print(json.dumps({{"is_error": True, "result": "API Error", "api_error_status": 429, "total_cost_usd": 0}})); sys.exit(1)
elif mode == "login":
    print(json.dumps({{"is_error": True, "result": "Not logged in · Please run /login", "total_cost_usd": 0}})); sys.exit(1)
elif mode == "empty":
    sys.stderr.write("boom\\n"); sys.exit(2)
elif mode == "nonjson":
    print("not json")
elif mode == "hang":  # no answer
    time.sleep(60)
"""


@pytest.fixture
def fake(tmp_path, monkeypatch):
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    (bin_ / "claude").write_text(FAKE.format(python=sys.executable))
    (bin_ / "claude").chmod(0o755)
    log = tmp_path / "calls.jsonl"
    monkeypatch.setenv("PATH", f"{bin_}:{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_LOG", str(log))
    monkeypatch.setenv("ENGRAM_DATA", str(tmp_path / "data"))
    monkeypatch.setenv("CLAUDE_EFFORT", "max")  # a session's own: never passed on
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")

    def calls(mode: str = "ok"):
        monkeypatch.setenv("FAKE_MODE", mode)
        return lambda: [json.loads(l) for l in log.read_text().splitlines()] if log.exists() else []
    return calls


@pytest.mark.parametrize("mode,kind,said", [
    ("is_error", llm.Failed, "something went wrong"), ("empty", llm.Failed, "boom"), ("nonjson", llm.Failed, "not json"),
    ("limit", llm.UsageLimit, "You've hit your usage limit"), ("status", llm.UsageLimit, "API Error"),
    ("login", llm.LoggedOut, "Please run /login")])
def test_a_failed_call_fails_as_its_kind_with_what_it_said_and_its_row(fake, mode, kind, said):
    fake(mode)
    with llm.on(job="hourly", area="notes", stage="file"), pytest.raises(kind, match=said):
        llm.ask("p", "s", model="m", effort="low")
    [row] = llm.calls()
    assert (row["job"], row["area"], row["stage"], row["ok"]) == ("hourly", "notes", "file", 0)
    assert row["usd"] == {"is_error": 0.01, "empty": llm.CAP, "nonjson": llm.CAP}.get(mode, 0)  # as reported, else its cap
    assert issubclass(kind, llm.Outage) == (mode in ("limit", "status", "login"))  # these stop a run for every area


def test_a_call_whose_cli_doesnt_start_is_an_outage_that_spent_nothing(fake, monkeypatch):
    fake("ok")

    def missing(cmd, *a, **k):  # no `claude` on the job's PATH
        raise FileNotFoundError(2, "No such file or directory", cmd[0])
    monkeypatch.setattr(llm, "spawn", missing)
    with pytest.raises(llm.NotStarted, match="didn't start"):
        llm.ask("p", model="m", effort="low")
    assert issubclass(llm.NotStarted, llm.Outage)  # no call on this box answers: the run stops for every area
    assert [(r["ok"], r["usd"]) for r in llm.calls()] == [(0, 0)]


@pytest.mark.parametrize("code,said", [(127, "env: 'node': No such file or directory"), (126, "env: 'node': Permission denied")])
def test_a_launcher_that_cant_run_claude_is_an_outage_that_spent_nothing(fake, tmp_path, monkeypatch, code, said):
    fake("ok")
    bin_ = tmp_path / "launcher"
    bin_.mkdir()
    (bin_ / "claude").write_text(f"#!/bin/sh\necho \"{said}\" >&2\nexit {code}\n")  # a shell's "not found", "can't run"
    (bin_ / "claude").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_}:{os.environ['PATH']}")
    with pytest.raises(llm.NotStarted, match=said):
        llm.ask("p", model="m", effort="low")
    assert [(r["ok"], r["usd"]) for r in llm.calls()] == [(0, 0)]


def test_a_call_past_its_timeout_times_out_and_writes_its_row(fake, monkeypatch):
    fake("hang")
    monkeypatch.setattr(llm, "TIMEOUT", 2)
    began = time.time()
    with pytest.raises(llm.TimedOut):
        llm.ask("p", model="m", effort="low")
    assert time.time() - began < 20
    assert [(r["ok"], r["usd"]) for r in llm.calls()] == [(0, llm.CAP)]  # its cost unknown: counted at its cap


def test_every_answered_call_writes_its_row_with_what_the_cli_reported(fake):
    fake("ok")
    with llm.on(job="hourly") as run, llm.on(area="notes", stage="summary"):
        assert llm.ask("p", model="claude-opus-5-5", effort="low") == (' Filed: {"facts": []}\n', 0.5)
    with llm.on(job="hourly") as other:
        llm.ask("p", model="claude-opus-5-5", effort="low")
    [row] = llm.calls(run=run["run"])
    assert {k: row[k] for k in ("job", "area", "stage", "model", "tokens_in", "tokens_out", "cache_read", "cache_write",
                                "usd", "ok")} == {"job": "hourly", "area": "notes", "stage": "summary",
                                                  "model": "claude-opus-5-5", "tokens_in": 1, "tokens_out": 3,
                                                  "cache_read": 2, "cache_write": 4, "usd": 0.5, "ok": 1}
    assert run["run"] != other["run"] and llm.spent(job="hourly") == 1.0


def test_calls_ending_at_once_on_a_fresh_data_folder_each_write_their_row(tmp_path):
    """Eight processes write their first rows into twelve fresh ledgers, each round in the same instant: none is lost,
    since a lost row is a paid reply thrown away and the call paid again."""
    import sqlite3
    import subprocess
    writes = ("import os, sys, time\nfrom engram import llm\n"
              "for n, at in enumerate(sys.argv[2:]):\n"
              "    os.environ['ENGRAM_SPEND'] = f'{sys.argv[1]}/spend{n}.sqlite'\n"
              "    time.sleep(max(0, float(at) - time.time()))\n"
              "    llm.record({'total_cost_usd': 0.25}, model='m', ok=True, began=time.time())\n")
    start = time.time() + 3
    ats = [str(start + n * 0.25) for n in range(12)]
    ps = [subprocess.Popen([sys.executable, "-c", writes, str(tmp_path), *ats], stderr=subprocess.PIPE, text=True)
          for _ in range(8)]
    assert [(p.wait(), p.stderr.read()[-300:]) for p in ps] == [(0, "")] * 8
    for n in range(12):
        with sqlite3.connect(tmp_path / f"spend{n}.sqlite") as c:
            assert c.execute("SELECT count(*), sum(usd) FROM call").fetchone() == (8, 2.0)


@pytest.mark.fast
def test_a_reply_is_its_first_json_object_and_one_with_none_is_unreadable():
    assert llm.parse('Here: {"a": {"b": 1}} and later {"c": 2}') == {"a": {"b": 1}}
    for reply in ("nothing to file", '{"a": ', "{not json} then {}"):
        with pytest.raises(llm.Unreadable):
            llm.parse(reply)


BASE = ["-p", "--model", "claude-opus-5-5", "--effort", "{effort}", "--output-format", "json", "--setting-sources", "project",
        "--strict-mcp-config", "--no-session-persistence", "--max-budget-usd", "5.00", "--tools", ""]
SITES = [  # each call site, the system prompt and effort it sends, and what it returns for the fake's reply
    (lambda: capture._ask("P"), "You file what a person said into their record, carefully and literally.", "low",
     (' Filed: {"facts": []}\n', 0.5)),
    (lambda: capture._ask_structure("P"), "You file what a person said into their record, carefully and literally.", "medium",
     (' Filed: {"facts": []}\n', 0.5)),
    (lambda: relink._asker("")("P"), "", "low", (' Filed: {"facts": []}\n', 0.5)),  # a pack with no relink_system words
    (lambda: relink._ask("P", "pack words", "medium"), "pack words", "medium", (' Filed: {"facts": []}\n', 0.5)),
    (lambda: recsum._ask("P"), recsum.SYSTEM, "low", (' Filed: {"facts": []}\n', 0.5)),
    (lambda: summarize._claude("P", summarize.SEGMENT_MODEL), summarize.SYSTEM, "low", ('Filed: {"facts": []}', 0.5)),
    (lambda: llm.ask_json("P"), llm.SYSTEM, "low", ({"facts": []}, 0.5)),
]


@pytest.mark.fast
@pytest.mark.parametrize("call,system,effort,returned", SITES)
def test_each_call_site_sends_its_own_words_from_an_empty_folder(fake, call, system, effort, returned):
    calls = fake("ok")
    assert call() == returned
    [c] = calls()
    assert c["argv"] == [x.format(effort=effort) for x in BASE] + ["--system-prompt", system]
    assert c["stdin"] == "P" and c["listing"] == [] and "engram-llm-" in c["cwd"]
    assert "CLAUDE_EFFORT" not in c["env"] and "CLAUDE_CODE_SESSION_ID" not in c["env"] and c["env"]["FAKE_MODE"] == "ok"


@pytest.mark.fast
def test_no_system_prompt_sends_no_flag(fake):
    calls = fake("ok")
    llm.ask("P", model="m", effort="low")
    assert "--system-prompt" not in calls()[0]["argv"]


def test_the_hourly_runs_spend_is_every_call_it_made_its_summaries_included(fake, world):
    calls = fake("ok")  # every call answers at $0.50
    t = world["path"].stat().st_mtime - 3 * 3600  # a session idle long enough to be summarized, then filed
    os.utime(world["path"], (t, t))
    out = hourly.run(now=LATER)
    made = [c["argv"][c["argv"].index("--system-prompt") + 1] for c in calls()]
    assert summarize.SYSTEM in made and len(made) > made.count(summarize.SYSTEM)  # it summarized, and it filed
    assert out["usd"] == 0.5 * len(made)
    assert f"${0.5 * len(made):.2f}" in "\n".join(setup.status(world["repo"]))
