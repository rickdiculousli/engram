"""Inner work's part in setting aside what failed twice (moved from test_parking.py with the plugin)."""
import json
import os
import subprocess

from engram import capture, cli, hourly, llm, parking, relink, store, summarize
from engram.plugins.inner_work import notes
from inner_work import D, LATER as INNER_LATER, chat1_note, inner, zone  # noqa: F401  (fixtures)
from test_parking import PROSE, model, runs, status, words  # noqa: F401  (model is a fixture)


def test_a_session_whose_filing_is_set_aside_in_a_repo_with_notes_is_summarized_after_all(inner, model, monkeypatch):
    w = inner()
    path = w.chat(1, upto=40)
    os.utime(path, (path.stat().st_mtime - 3 * 3600,) * 2)  # idle long enough to be summarized
    model(lambda prompt, system: "{}" if system == summarize.SYSTEM else json.dumps(chat1_note()))

    def crash(*a, **k):
        raise ValueError("a check that breaks on this note")
    monkeypatch.setattr(notes, "check", crash)
    hourly.run(now=INNER_LATER)
    assert not llm.calls(stage="summary")  # its filing failed: the summary waits for its note
    out = hourly.run(now=INNER_LATER)
    assert "set aside" in out["error"] and llm.calls(stage="summary")  # no note is coming: its summary is how it's found


def test_a_refiling_set_aside_of_a_cleaned_up_chat_its_note_covers_whole_is_read_again_after_engram_capture_retry(
        inner, model, request, monkeypatch):
    w = inner()
    second_box = request.getfixturevalue("second_box")  # once the record's config is written
    path = w.chat(1, upto=40)
    os.utime(path, (path.stat().st_mtime - 3 * 3600,) * 2)  # idle long enough to be summarized
    model(lambda prompt, system: "{}" if system == summarize.SYSTEM else json.dumps(chat1_note()))
    hourly.run(now=INNER_LATER)  # noted whole
    copy = second_box / path.relative_to(path.parents[1])
    copy.parent.mkdir(parents=True)
    copy.write_bytes(path.read_bytes())
    path.unlink()
    capture.refile([path.stem])
    real = capture.turn_before
    monkeypatch.setattr(capture, "turn_before", lambda *a, **k: 1 / 0)  # the filer breaks after its call
    out = runs(2, now=INNER_LATER)
    assert "set aside" in out[1]["error"] and f"filing {path.stem}" in status() and len(llm.calls(stage="file")) == 3
    cli.main(["capture", "retry"])
    monkeypatch.setattr(capture, "turn_before", real)  # fixed
    runs(1, now=INNER_LATER)
    assert len(llm.calls(stage="file")) == 4 and path.stem not in status()  # nor is its summary's memory shown
    with capture.db() as c:
        assert c.execute("SELECT bytes FROM filed WHERE session = ?", (path.stem,)).fetchone()[0] > 0


def test_a_sweep_batch_whose_reply_holds_no_json_is_read_twice_then_set_aside_and_blocks_no_later_batch(inner, model, monkeypatch):
    w = inner()
    st = store.Store(w.repo)
    with st.transaction() as tx:
        stuck = tx.add({"title": "nobody likes me", "date": "2026-11-07", "kind": "observation", "about": [], "by": "sam",
                        "domain": D}, "- Sam: “nobody likes me, I know it.”\n").id
    monkeypatch.setattr(relink, "SWEEP_BUDGET", 1)  # each record a batch of its own
    read = []

    def answer(prompt, system):
        if not prompt.startswith(words(D, "sweep")):
            return json.dumps({"facts": []})
        read.append(stuck in prompt)
        return PROSE if stuck in prompt else json.dumps({"links": []})
    model(answer)
    runs(1, now=INNER_LATER, summaries=False)
    first = list(read)
    assert first.count(True) == 1 and first.count(False) > 0  # the batches after it read too
    runs(2, now=INNER_LATER, summaries=False)
    assert read == first + [True] and len(llm.calls(stage="link")) == len(read)  # then only it, once more
    assert f"linking {D} {stuck}: Unreadable" in status()


def test_a_sweep_batch_whose_call_failed_at_no_cost_is_set_aside_by_no_run(inner, monkeypatch):
    inner()
    monkeypatch.setattr(relink, "SWEEP_BUDGET", 1)  # each record a batch of its own
    overloaded = json.dumps({"is_error": True, "result": "API Error: 529 Overloaded", "api_error_status": 529,
                             "total_cost_usd": 0})
    filing = json.dumps({"result": json.dumps({"facts": []}), "total_cost_usd": 0.5})

    def spawn(cmd, input=None, **_):  # the sweep's batches fail at no cost, the filer's calls answer
        code, out = (1, overloaded) if (input or "").startswith(words(D, "sweep")) else (0, filing)
        return subprocess.CompletedProcess(cmd, code, out, "")
    monkeypatch.setattr(llm, "spawn", spawn)
    out = runs(2, now=INNER_LATER, summaries=False)
    assert all("Overloaded" in o["error"] for o in out) and len(llm.calls(stage="link")) == 2  # tried in each run
    assert not parking.parked()


def test_a_record_the_linking_job_set_aside_leaves_the_line_once_it_is_deleted(inner, model, monkeypatch):
    w = inner()
    st = store.Store(w.repo)
    with st.transaction() as tx:
        stuck = tx.add({"title": "nobody likes me", "date": "2026-11-07", "kind": "observation", "about": [], "by": "sam",
                        "domain": D}, "- Sam: “nobody likes me, I know it.”\n")
    monkeypatch.setattr(relink, "SWEEP_BUDGET", 1)  # each record a batch of its own
    model(lambda prompt, system: (PROSE if stuck.id in prompt else json.dumps({"links": []}))
          if prompt.startswith(words(D, "sweep")) else json.dumps({"facts": []}))
    runs(2, now=INNER_LATER, summaries=False)
    assert f"linking {D} {stuck.id}" in status()
    (w.repo / stuck.path).unlink()
    runs(1, now=INNER_LATER, summaries=False)
    assert "set aside" not in status()
