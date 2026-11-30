"""Inner work's part in setting aside what failed twice (moved from test_parking.py with the plugin)."""
import json
import os

from engram import hourly, llm, relink, store, summarize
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
