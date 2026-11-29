"""What the hourly job pays for item by item is set aside once it has failed twice on the same input (`parking`): run
three times against a model that always fails the same way, each job pays at most twice. Every call goes through the
real gateway, so what was paid is the spend ledger's count."""
import json
import os
import subprocess

import pytest

from conftest import health

from engram import capture, cli, config, hourly, llm, pack, parking, recsum, relink, setup, store, summarize
from inner_work import D, LATER as INNER_LATER, chat1_note, inner, zone  # noqa: F401  (fixtures)
from test_capture import LATER, graph, said, second_box, world  # noqa: F401  (fixtures)

RECSUM_ASK = recsum._ask  # the real one: conftest swaps it out so no other test calls a model
PROSE = "I read it closely, and there's nothing I can add here."


@pytest.fixture
def model(monkeypatch):
    """A fake CLI under the gateway: `answer(prompt, system)` gives each reply, every call costing $0.50."""
    def use(answer):
        def spawn(cmd, input=None, **_):
            system = cmd[cmd.index("--system-prompt") + 1] if "--system-prompt" in cmd else ""
            reply = json.dumps({"result": answer(input or "", system), "total_cost_usd": 0.5})
            return subprocess.CompletedProcess(cmd, 0, reply, "")
        monkeypatch.setattr(llm, "spawn", spawn)
        monkeypatch.setattr(recsum, "_ask", RECSUM_ASK)
    return use


def words(domain: str, prompt: str) -> str:
    """The opening of a pack's words, as a prompt made from them starts."""
    t = config.voice(pack.load(domain).prompts[prompt])
    return t[:t.find("{")] if "{" in t else t


def runs(n: int = 3, **kw) -> list[dict]:
    return [hourly.run(now=kw.pop("now", LATER), **kw) for _ in range(n)]


def status() -> str:
    return "\n".join(setup.status())


def test_a_session_whose_checks_crash_after_the_paid_call_is_read_twice_then_set_aside_until_it_grows(world, model, monkeypatch,
                                                                                                    capsys):
    fact = {"line": 7, "text": "Sam's ache is better.", "quote": "the ache is better", "date": "not-sure"}
    model(lambda prompt, system: json.dumps({"facts": [fact]}))

    def crash(*a, **k):
        raise ValueError("a check that breaks on this fact")
    monkeypatch.setattr(capture, "check", crash)
    out = runs(summaries=False)
    assert len(llm.calls(stage="file")) == 2 and "set aside" in out[1]["error"] and out[2]["error"] is None
    health(cli.main)
    assert "set aside after failing twice: 1 (filing s1: ValueError: a check that breaks on this fact)" in capsys.readouterr().out
    with world["path"].open("a") as f:  # it grows: read again
        f.write(said("and the knee is fine today", ts="2026-10-18T20:30:00Z") + "\n")
    runs(1, summaries=False)
    assert len(llm.calls(stage="file")) == 3


def test_a_session_whose_filing_is_set_aside_in_a_repo_with_notes_is_summarized_after_all(inner, model, monkeypatch):
    w = inner()
    path = w.chat(1, upto=40)
    os.utime(path, (path.stat().st_mtime - 3 * 3600,) * 2)  # idle long enough to be summarized
    model(lambda prompt, system: "{}" if system == summarize.SYSTEM else json.dumps(chat1_note()))

    def crash(*a, **k):
        raise ValueError("a check that breaks on this note")
    monkeypatch.setattr(capture.notes, "check", crash)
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


def test_a_session_set_aside_is_read_again_after_engram_capture_retry(world, model, monkeypatch, capsys):
    model(lambda prompt, system: json.dumps({"facts": []}))
    real = capture.turn_before
    monkeypatch.setattr(capture, "turn_before", lambda *a, **k: 1 / 0)  # the filer breaks after its call
    runs(summaries=False)
    assert len(llm.calls(stage="file")) == 2 and "`engram capture retry`" in status()
    cli.main(["capture", "retry"])
    assert capsys.readouterr().out.startswith("1 set aside")
    monkeypatch.setattr(capture, "turn_before", real)  # fixed
    runs(1, summaries=False)
    assert len(llm.calls(stage="file")) == 3 and "set aside after failing twice" not in status()
    with capture.db() as c:
        assert c.execute("SELECT session FROM filed").fetchall() == [("s1",)]


def test_a_filed_session_set_aside_after_it_grew_is_read_again_after_engram_capture_refile(world, model, monkeypatch):
    facts = []
    model(lambda prompt, system: json.dumps({"facts": facts}))
    runs(1, summaries=False)  # filed
    with world["path"].open("a") as f:
        f.write(said("the ache is better", ts="2026-10-18T20:30:00Z") + "\n")
    facts.append({"line": 9, "text": "Sam's ache is better.", "quote": "the ache is better", "date": "not-sure"})
    monkeypatch.setattr(capture, "check", lambda *a, **k: 1 / 0)
    runs(summaries=False)
    assert len(llm.calls(stage="file")) == 3 and "filing s1" in status()
    capture.refile(["s1"])
    runs(1, summaries=False)
    assert len(llm.calls(stage="file")) == 4  # the owner asked for it: read again at the same size


def test_a_session_set_aside_on_its_first_read_is_read_again_after_engram_capture_refile(world, model, monkeypatch, capsys):
    model(lambda prompt, system: json.dumps({"facts": []}))
    monkeypatch.setattr(capture, "turn_before", lambda *a, **k: 1 / 0)  # the filer breaks after its call
    runs(summaries=False)
    assert len(llm.calls(stage="file")) == 2 and "filing s1" in status()  # never filed: no mark to clear
    cli.main(["capture", "refile", "s"])
    assert "s1" in capsys.readouterr().out and "filing s1" not in status()
    runs(1, summaries=False)
    assert len(llm.calls(stage="file")) == 3  # the owner asked for it: read again at the same size


def test_a_hold_between_two_failed_reads_keeps_the_count_so_the_second_sets_the_session_aside(graph, model, monkeypatch):
    model(lambda prompt, system: json.dumps({"facts": [], "theory": []}))
    page = graph["repo"] / "theory/node-A.md"
    good = page.read_text()
    monkeypatch.setattr(capture, "turn_before", lambda *a, **k: 1 / 0)  # the filer breaks after its call
    runs(1, summaries=False)
    page.write_text(good.replace("short: stiffness", "short: [stiffness"))  # the filer holds it: no try made
    held = runs(1, summaries=False)[0]
    assert "doesn't read" in held["dropped"][0]["why"] and len(llm.calls(stage="file")) == 1
    page.write_text(good)
    out = runs(2, summaries=False)
    assert len(llm.calls(stage="file")) == 2 and "set aside" in out[0]["error"] and out[1]["error"] is None


def test_a_failure_before_any_paid_call_never_sets_a_session_aside(world, model, monkeypatch):
    model(lambda prompt, system: json.dumps({"facts": []}))
    monkeypatch.setattr(capture, "record_context", lambda *a, **k: 1 / 0)  # before the filer's call
    runs(summaries=False)
    assert not llm.calls(stage="file") and "set aside" not in status()


def spawn_fails(kind: str):
    """A fake CLI that doesn't start, or whose every call meets the usage limit or a lost sign-in."""
    said = {"limit": "You've hit your usage limit", "login": "Not logged in · Please run /login"}

    def spawn(cmd, *a, **k):
        if kind == "start":
            raise FileNotFoundError(2, "No such file or directory", "claude")
        return subprocess.CompletedProcess(cmd, 1, json.dumps({"is_error": True, "result": said[kind], "total_cost_usd": 0}), "")
    return spawn


@pytest.mark.parametrize("kind,why", [("start", "NotStarted: didn't start"), ("limit", "UsageLimit: You've hit"),
                                      ("login", "LoggedOut: Not logged in")])
def test_an_outage_fails_each_run_and_sets_nothing_aside_nor_moves_a_mark(world, monkeypatch, kind, why):
    st = store.Store(world["repo"])
    with st.transaction() as tx:
        tx.add({"title": "Knee, the long story", "date": "2026-10-01", "kind": "observation", "about": ["story/ankle"]},
               "- " + "The knee ached on the stairs and eased after icing. " * 20 + "\n")
    hourly.ingest.record("medical")
    os.utime(world["path"], (world["path"].stat().st_mtime - 3 * 3600,) * 2)  # idle long enough to be summarized
    monkeypatch.setattr(llm, "spawn", spawn_fails(kind))
    monkeypatch.setattr(recsum, "_ask", RECSUM_ASK)
    out = runs()
    assert all(f"stopped for every area: {why}" in o["error"] for o in out)  # a job failing: a box that can't start claude
    for job in (lambda: summarize.run("medical"), lambda: recsum.run("medical")):  # each path that sets work aside
        with pytest.raises(llm.Outage):
            job()
    assert not parking.parked() and "set aside" not in status()
    with capture.db() as c:
        assert c.execute("SELECT session FROM filed").fetchall() == []  # no mark moved


def test_a_failure_that_cost_nothing_sets_nothing_aside_and_the_run_after_it_reads_from_the_same_marks(world, model,
                                                                                                        monkeypatch):
    st = store.Store(world["repo"])
    with st.transaction() as tx:
        tx.add({"title": "Knee, the long story", "date": "2026-10-01", "kind": "observation", "about": ["story/ankle"]},
               "- " + "The knee ached on the stairs and eased after icing. " * 20 + "\n")
    hourly.ingest.record("medical")
    os.utime(world["path"], (world["path"].stat().st_mtime - 3 * 3600,) * 2)  # idle long enough to be summarized
    overloaded = json.dumps({"is_error": True, "result": "API Error: 529 Overloaded", "api_error_status": 529,
                             "total_cost_usd": 0})
    monkeypatch.setattr(llm, "spawn", lambda cmd, *a, **k: subprocess.CompletedProcess(cmd, 1, overloaded, ""))
    monkeypatch.setattr(recsum, "_ask", RECSUM_ASK)
    out = runs(2)
    assert all("Failed: API Error: 529 Overloaded" in o["error"] for o in out)
    assert not parking.parked() and "set aside" not in status()
    with capture.db() as c:
        assert c.execute("SELECT session FROM filed").fetchall() == []  # no mark moved
    model(lambda prompt, system: json.dumps({"facts": [], "summaries": []}))
    runs(1)  # the API back: the session read, and its summary and the record's asked for
    with capture.db() as c:
        assert c.execute("SELECT session FROM filed").fetchall() == [("s1",)]
    assert {r["stage"] for r in llm.calls() if r["ok"]} >= {"file", "summary", "record summaries"}


def test_a_first_read_whose_reply_and_retry_hold_no_json_is_paid_for_once_then_set_aside(world, model):
    os.utime(world["path"], (world["path"].stat().st_mtime - 3 * 3600,) * 2)  # idle long enough to be summarized
    model(lambda prompt, system: PROSE if system == summarize.SYSTEM else json.dumps({"facts": []}))
    runs()
    assert len(llm.calls(stage="summary")) == 2  # the read and its retry, in the first run
    assert "summary s1: Unreadable: neither the reply nor its retry held JSON" in status()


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


@pytest.mark.parametrize("reply,why", [(PROSE, "Unreadable: the reply held no JSON"),
                                       (json.dumps({"summaries": []}), "the reply left it out")])
def test_a_record_summary_the_reply_never_gives_is_asked_for_twice_then_set_aside(world, model, reply, why):
    st = store.Store(world["repo"])
    with st.transaction() as tx:
        tx.add({"title": "Knee, the long story", "date": "2026-10-01", "kind": "observation", "about": ["story/ankle"]},
               "- " + "The knee ached on the stairs and eased after icing. " * 20 + "\n")
    hourly.ingest.record("medical")
    model(lambda prompt, system: reply if prompt.startswith("Summarize each record below") else json.dumps({"facts": []}))
    runs(summaries=False)
    assert len(llm.calls(stage="record summaries")) == 2
    assert why in status() and not list(recsum._cache("medical").glob("*.json"))


@pytest.mark.parametrize("change", ["shortened", "deleted"])
def test_a_record_summary_set_aside_leaves_the_line_once_its_record_is_shortened_or_deleted(world, model, change):
    st = store.Store(world["repo"])
    with st.transaction() as tx:
        e = tx.add({"title": "Knee, the long story", "date": "2026-10-01", "kind": "observation", "about": ["story/ankle"]},
                   "- " + "The knee ached on the stairs and eased after icing. " * 20 + "\n")
    hourly.ingest.record("medical")
    model(lambda prompt, system: json.dumps({"summaries": []}) if prompt.startswith("Summarize each record below")
          else json.dumps({"facts": []}))
    runs(2, summaries=False)
    assert "record summary medical" in status()
    p = world["repo"] / e.path
    p.unlink() if change == "deleted" else p.write_text(p.read_text().split("\n- ")[0] + "\n- The knee ached.\n")
    hourly.ingest.record("medical")
    runs(1, summaries=False)
    assert "set aside" not in status()


def test_a_record_summary_set_aside_keeps_its_place_while_its_areas_index_is_missing(world, model):
    from engram.paths import index_path
    st = store.Store(world["repo"])
    with st.transaction() as tx:
        tx.add({"title": "Knee, the long story", "date": "2026-10-01", "kind": "observation", "about": ["story/ankle"]},
               "- " + "The knee ached on the stairs and eased after icing. " * 20 + "\n")
    hourly.ingest.record("medical")
    model(lambda prompt, system: json.dumps({"summaries": []}))
    for _ in range(2):
        recsum.run("medical")
    aside = parking.parked()
    assert [x["job"] for x in aside] == [recsum.JOB]
    index_path("medical").unlink()  # being rebuilt: its records can't be listed
    recsum.run("medical")
    assert parking.parked() == aside


def test_a_structural_change_whose_reply_holds_no_json_files_the_session_and_pays_once(graph, model):
    model(lambda prompt, system: PROSE if prompt.startswith(words("medical", "structure"))
          else json.dumps({"facts": [], "theory": [], "structural": 5}))
    out = runs(summaries=False)
    assert len(llm.calls()) == 2 and out[0]["sessions"] == 1 and out[1]["sessions"] == 0  # filed, so read once
    assert [d["why"] for d in out[0]["dropped"]] == ["the structural change's reply didn't read: the reply held no JSON: "
                                                     f"{PROSE!r}"]


@pytest.mark.fast
def test_an_item_comes_back_when_its_input_changes_and_its_count_starts_over(env):
    assert parking.failed("filing", {"s1": "100"}, "boom") == set()
    assert parking.failed("filing", {"s1": "100"}, "boom again") == {"s1"}
    assert parking.held("filing", {"s1": "100", "s2": "5"}) == {"s1"} and parking.held("summary", {"s1": "100"}) == set()
    assert parking.held("filing", {"s1": "250"}) == set()  # it grew: back
    assert parking.failed("filing", {"s1": "250"}, "boom") == set() and not parking.parked()
    parking.clear("filing", ["s1"])  # it went through: only failures in a row count
    assert parking.failed("filing", {"s1": "250"}, "boom") == set()
