import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from test_capture import TOML, reply, said  # noqa: F401  (the capture world's fixture and session helpers)
from test_capture import world  # noqa: F401
from engram import capture

spec = importlib.util.spec_from_file_location("gate", Path(__file__).parent.parent / "bench/gate.py")
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)


@pytest.mark.fast
def test_importing_the_gate_makes_no_data_folder_and_reads_no_config(tmp_path):
    """Collecting the tests imports the gate before any fixture points engram away from the box, so the import alone
    must leave the box as it was: no data folder made, the config unread (here it doesn't parse)."""
    home = tmp_path / "home"
    (home / ".config/engram").mkdir(parents=True)
    (home / ".config/engram/config.toml").write_text("not toml [\n")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("ENGRAM_", "XDG_"))} | {"HOME": str(home)}
    load = ("import importlib.util, sys; s = importlib.util.spec_from_file_location('gate', sys.argv[1]); "
            "s.loader.exec_module(importlib.util.module_from_spec(s))")
    subprocess.run([sys.executable, "-c", load, spec.origin], env=env, check=True)
    assert sorted(p.relative_to(home).as_posix() for p in home.rglob("*")) == [".config", ".config/engram",
                                                                                ".config/engram/config.toml"]


@pytest.mark.fast
def test_compare_names_each_difference_and_ignores_meta():
    a = {"meta": {"at": "1"}, "index": {"doc": {"rows": 3, "hash": "x"}}, "filer": {"s1": {"asks": 1}}}
    b = {"meta": {"at": "2"}, "index": {"doc": {"rows": 3, "hash": "y"}}, "filer": {"s1": {"asks": 1}, "s2": {"asks": 0}}}
    assert gate.compare(a, a | {"meta": {"at": "9"}}) == []
    assert gate.compare(a, b) == ["filer.s2.asks: (missing) -> 0", "index.doc.hash: x -> y"]
    assert gate.compare(a | {"pack_tree": "t1"}, a | {"pack_tree": "t2"}) == ["pack_tree: t1 -> t2"]
    assert gate.compare(a | {"pack_tree": "t1"}, a | {"pack_tree": None}) == []  # a pack by folder: no tree to compare


@pytest.mark.fast
def test_index_hash_ignores_row_order_timestamps_and_new_columns(tmp_path):
    cols = {"doc": ["ref", "title"]}

    def build(p, rows, extra=False):
        c = sqlite3.connect(p)
        c.execute("CREATE TABLE doc (id INTEGER PRIMARY KEY, ref TEXT, title TEXT, recorded TEXT)")
        c.executemany("INSERT INTO doc (ref, title, recorded) VALUES (?, ?, ?)", rows)
        if extra:
            c.execute("ALTER TABLE doc ADD COLUMN lens TEXT")
        c.commit()
        c.close()
        return gate.index_hash(p, cols)
    one = build(tmp_path / "a.sqlite", [("r1", "a", "t1"), ("r2", "b", "t1")])
    assert one == build(tmp_path / "b.sqlite", [("r2", "b", "t9"), ("r1", "a", "t8")], extra=True)
    assert one != build(tmp_path / "c.sqlite", [("r1", "a", "t1"), ("r2", "B", "t1")])
    assert gate.index_hash(tmp_path / "a.sqlite", {"missing": ["x"]}) == {"missing": {"rows": 0, "hash": gate.sha("")}}


@pytest.mark.fast
def test_replies_answer_by_kind_and_count_what_was_not_recorded():
    rep = gate.Replies([{"kind": "facts", "prompt": gate.sha("p1"), "reply": "F"},
                        {"kind": "verify", "prompt": gate.sha("other"), "reply": "V"}])
    assert rep.ask("verify")("v1") == ("V", 0.0)
    assert rep.ask("facts")("p1") == ("F", 0.0)
    assert rep.ask("facts")("p2") == ("{}", 0.0)
    assert (rep.unrecorded, rep.matched, len(rep.prompts)) == (1, 1, 3)


def test_a_gate_run_refuses_every_model_call_before_claude_starts(env, monkeypatch):
    from engram import llm
    ran = env["tmp"] / "ran"
    (env["tmp"] / "bin").mkdir()
    (env["tmp"] / "bin/claude").write_text(f'#!/bin/sh\necho "$*" >> {ran}\nexit 127\n')  # what a real call would reach
    (env["tmp"] / "bin/claude").chmod(0o755)
    monkeypatch.setenv("PATH", f"{env['tmp'] / 'bin'}:{os.environ['PATH']}")
    monkeypatch.setattr(llm, "spawn", llm.spawn)  # put back after the test
    gate._no_models()
    with pytest.raises(RuntimeError, match="the gate makes no model calls"):
        llm.ask("p", model="m", effort="low")
    assert not ran.exists()


def test_a_replayed_session_is_stable_and_a_changed_reply_shows(world):
    facts = [{"line": 7, "text": "Sam started Orvexa, 1 tablet 40 mg, on 2026-10-15.", "quote": "I started Orvexa, 1 tablet 40 mg, on 2026-10-15",
              "date": "2026-10-15", "kind": "observation", "about": ["story/ankle"]}]

    def replay(recorded):
        rep = gate.Replies(recorded)
        res = capture.file_session("medical", world["repo"], world["path"], dry_run=True,
                                   ask=rep.ask("facts"), ask_verify=rep.ask("verify"), ask_structure=rep.ask("structure"))
        return gate.filer_result(res, rep)
    recorded = [{"kind": "facts", "prompt": "", "reply": json.dumps({"facts": facts})},
                {"kind": "verify", "prompt": "", "reply": json.dumps({"repeats": []})}]
    one = replay(recorded)
    assert one == replay(recorded) and one["would_file"]["n"] == 1 and one["asks"] == 2 and one["unrecorded"] == 0
    other = replay([{**recorded[0], "reply": json.dumps({"facts": [{**facts[0], "text": "Sam began Orvexa, 1 tablet 40 mg."}]})},
                    recorded[1]])  # the quote's written date gives the date whatever the model says, so the text changes
    changed = [d.split(":")[0] for d in gate.compare({"filer": one}, {"filer": other})]
    assert changed == ["filer.prompts", "filer.would_file.hash"]  # the verify prompt shows the title; the entry holds it
