import json
import os
import re
import sqlite3

import pytest

from engram import config, llm, parking, search, summarize
from engram.paths import data_path
from engram.sources import sessions
from conftest import make_repo
from test_sessions import MED, world, write_session  # noqa: F401  (world is a fixture)
from test_sessions import turn as _turn


def turn(kind, content, ts="2026-10-18T20:00:00Z", cwd=MED):  # a session started in the medical record
    return _turn(kind, content, ts, cwd)


def reply(text):
    return turn("assistant", [{"type": "text", "text": text}])


def test_a_session_past_one_read_keeps_its_ends_and_tells_the_read_its_middle_is_left_out(world, monkeypatch):
    root = world["root"]
    monkeypatch.setattr(sessions, "ROOT", root)
    monkeypatch.setattr(summarize, "READ", 3000)
    lines = []
    for i in range(10):  # each turn about 350 characters: 10 of them past the read
        lines += [turn("user", f"a question about the same topic {i} " + "x" * 300), reply(f"answer {i}")]
    p = write_session(root, "-Users-x-repos-health-notes", "long", lines)
    os.utime(p, (p.stat().st_mtime - 3 * 3600,) * 2)
    sessions.ingest(world["doms"], root)
    prompts = []

    def fake(prompt, model):
        prompts.append(prompt)
        line = int(prompt.split("<<<\n[L")[1].split(" ")[0])
        claim = {"line": line, "text": "x", "relayed_from": "own", "act": "report", "confidence": "unstated", "basis": "y",
                 "evidence": "a question about the", "quote": False}
        return json.dumps({"topics": [], "claims": [claim], "reported": [], "complaints": [], "decisions": [], "updates": [],
                           "contradictions": [], "filed": [], "open": [], "tenor": {"sam": "calm", "quotes": []}}), {"usd": 0.01}

    monkeypatch.setattr(summarize, "_claude", fake)
    assert summarize.run()["flagged"] == 0
    read = prompts[0].split("<<<\n", 1)[1]
    assert "topic 0 " in read and "topic 9 " in read and "topic 4 " not in read and "topic 5 " not in read
    assert "turns in its middle are left out" in prompts[0] and len(prompts) == 2  # one read and its second pass
    data = json.loads((summarize.store_dir("medical") / "long.json").read_text())
    assert len(data["segments"]) == 1 and data["turns"] == 10


@pytest.mark.fast
def test_cleaning_keeps_sams_words_and_names_who_wrote_the_rest(tmp_path):
    root = tmp_path / "p"
    p = write_session(root, "proj", "s1", [
        turn("user", "Base directory for this skill: /x/skills/grilling\n\nLong skill text"), reply("Question one?"),
        turn("user", "my knee is 6/10 since Tuesday"), turn("user", "my knee is 6/10 since Tuesday"), reply("Noted."),
        turn("user", "Another Claude session sent a message: <m>hi</m>"), reply("Thanks."),
        json.dumps({"type": "user", "isMeta": True, "message": {"content": "# Update Config Skill\n\nModify settings."}}),
        turn("user", "This session is being continued from a previous conversation. Summary..."), reply("ok"),
        turn("user", "open a new thread"),
        json.dumps({"type": "assistant", "message": {"stop_reason": "tool_use", "content": [{"type": "text", "text": "Checking the threads."}]}}),
        reply("Opening it."),
        json.dumps({"type": "attachment", "attachment": {"type": "queued_command", "prompt": [{"type": "text", "text": "no, the old thread"}]}}),
        reply("My mistake, the old one."),
    ])
    s = sessions.parse(p, root)
    turns = summarize.clean(s)
    assert [t.text.split(":")[0] for t in turns] == ["Skill loaded", "Sam", "Another Claude session", "Skill loaded", "Sam"]
    assert turns[3].text == "Skill loaded: Update Config Skill"
    assert turns[0].text.startswith("Skill loaded: grilling\n") and "Long skill text" not in turns[0].text
    assert turns[1].text == "Sam: my knee is 6/10 since Tuesday\n\nClaude: Noted."
    assert turns[4].text == ("Sam: open a new thread\n\nClaude: Opening it.\n\nSam (while Claude worked): no, the old thread"
                             "\n\nClaude: My mistake, the old one.")
    q = write_session(root, "proj", "s2", [json.dumps({"type": "user", "entrypoint": "sdk-cli", "message": {"content": "Today is 2026-10-10. Window: ..."}})])
    assert summarize.clean(sessions.parse(q, root)) == []


GOOD = {"topics": ["knee"],
        "claims": [{"line": 10, "text": "Knee pain at 6/10", "relayed_from": "own", "act": "report", "confidence": "unstated",
                    "basis": "his report", "evidence": "my knee is 6/10", "quote": False},
                   {"line": 20, "text": "Ice tonight, and rest", "relayed_from": "own", "act": "advice", "taken_up_at": 30,
                    "uptake_evidence": "I'll ice it tonight",
                    "confidence": "probably",
                    "basis": "inflammation", "evidence": "Ice tonight, and rest", "quote": True}],
        "reported": [{"line": 10, "text": "knee pain began", "when_said": "since Tuesday", "evidence": "6/10 since Tuesday"}],
        "complaints": [{"line": 10, "tag": "new:complaint/knee-pain", "intensity": "6/10", "direction": "worse"}],
        "decisions": [{"line": 30, "text": "Ice it tonight", "why": "not stated", "evidence": "I'll ice it tonight"}],
        "updates": [], "contradictions": [], "filed": [{"line": 30, "what": "knee pain logged", "where": "logs/knee.md"}],
        "open": [], "tenor": {"sam": "worried", "quotes": [{"line": 10, "text": "my knee is 6/10"}]}}
TURNS = {10: "Sam: my knee is 6/10 since Tuesday, worse than 2026-10-01",
         20: "Prompt: what now\n\nClaude: Ice tonight, and rest; it's probably inflamed.",
         30: "Sam: ok I'll ice it tonight\n\nClaude: Good."}
TEXT = "\n\n".join(f"[L{k} · 2026-10-18 20:00]\n{v}" for k, v in TURNS.items())


def bad(**changes):
    out = json.loads(json.dumps(GOOD))
    for path, value in changes.items():
        *keys, last = path.split(".")
        node = out
        for k in keys:
            node = node[int(k)] if k.isdigit() else node[k]
        node[int(last) if last.isdigit() else last] = value
    return summarize.lint(summarize.characterize(out, TURNS), TURNS, TEXT, set())


@pytest.mark.fast
def test_lint_holds_summaries_to_the_rules():
    assert bad() == []
    assert bad(**{"claims.0.text": 'He said "my knee is 7/10"'})  # a quote that isn't word for word
    assert not bad(**{"claims.0.text": 'He said "my knee is 6/10"'})
    assert bad(**{"claims.0.evidence": "knee pain at six"})  # evidence not in the cited turn
    assert bad(**{"claims.0.line": 30, "claims.0.by": "claude-suggestion"})  # right words, wrong turn
    assert bad(**{"claims.1.taken_up_at": 99})  # taken up in a turn that isn't there
    assert bad(**{"claims.1.taken_up_at": 20})  # ... and that turn must be Sam's
    assert bad(**{"claims.1.uptake_evidence": None})  # ... and quote his words taking it up
    assert bad(**{"claims.1.uptake_evidence": "Good."})  # Claude's words in that turn don't count
    assert bad(**{"claims.0.relayed_from": "the doctor"})  # clinician:<name> (<role>) or other:<source>
    assert not bad(**{"claims.1.relayed_from": "clinician:Dr. Lee (GP)"})  # a relayed finding can be in either's words
    assert bad(**{"claims.1.raised_first_at": 10, "claims.1.raised_first_evidence": "my knee is 6/10"})  # Sam raised it first
    assert not bad(**{"claims.1.raised_first_at": 20, "claims.1.raised_first_evidence": "Ice tonight, and rest"})  # Claude did
    assert bad(**{"claims.1.quote": False})  # advice is quoted exactly
    assert bad(**{"claims.1.relayed_from": "other:drug interaction subagent"})  # Claude's subagent is Claude
    assert bad(**{"decisions.0.text": "commit and push the log"}) and bad(**{"open": [{"line": 20, "text": "add it to the record"}]})
    assert bad(**{"claims.0.act": "decision"}) and bad(**{"claims.0.act": "opinion"})
    assert bad(**{"claims.0.text": "The knee note was filed as noted"})
    assert bad(**{"decisions.0.why": "inflammation"})  # a reason needs Sam's words
    assert bad(**{"decisions.0.why": "inflammation", "decisions.0.why_evidence": "it's probably inflamed"})  # ... not Claude's
    assert not bad(**{"decisions.0.why": "he wants it gone", "decisions.0.why_evidence": "my knee is 6/10"})
    assert bad(**{"open": [{"line": 99, "text": "is it inflamed?", "evidence": "it's probably inflamed"}]})  # a turn that's there
    assert bad(**{"updates": [{"line": 30, "earlier_line": 20, "what": "plan", "before": "rest", "after": "ice"}]})  # no evidence
    assert not bad(**{"updates": [{"line": 30, "earlier_line": 20, "what": "plan", "before": "rest", "after": "ice",
                                   "evidence": "ok I'll ice it tonight"}]})
    assert bad(**{"open": [{"line": 20, "text": "is it inflamed?"}]})  # with words showing it's still open
    assert not bad(**{"open": [{"line": 20, "text": "is it inflamed?", "evidence": "it's probably inflamed"}]})
    asked = {**TURNS, 40: "Sam: should I see someone about it?\n\nClaude: Yes, see your doctor this week."}
    out = json.loads(json.dumps(GOOD))
    out["open"] = [{"line": 40, "text": "whether to see someone", "evidence": "should I see someone about it?"}]
    assert summarize.lint(summarize.characterize(out, asked), asked, TEXT, set())  # his question, answered in the same turn
    out["open"][0]["evidence"] = "should I see someone about it"  # copied without its question mark
    assert summarize.lint(summarize.characterize(out, asked), asked, TEXT, set())
    assert bad(**{"updates": [{"line": 30, "earlier_line": 20, "what": "plan", "before": "", "after": "ice"}]})
    assert bad(**{"decisions.0.line": 20, "decisions.0.evidence": "Ice tonight, and rest"})  # a decision is Sam's
    assert bad(**{"open": [{"line": 20, "text": "the reply was truncated", "evidence": "it's probably inflamed"}]})
    assert bad(**{"claims.0.text": "Claude logged the knee pain in the record"})  # Claude's own record-keeping
    assert bad(**{"claims.0.text": "Knee pain since 2026-10-05"})  # a date the source doesn't have
    assert not bad(**{"claims.0.text": "Worse than on 2026-10-01"})
    assert bad(**{"claims.0.line": 20})  # by sam, on a turn Sam didn't write
    assert bad(**{"claims.0.line": 99})
    assert bad(**{"claims.0.confidence": "fairly confident"})  # not his words, not a status
    assert not bad(**{"claims.0.confidence": "suspected"})
    assert bad(**{"claims.0.basis": ""})
    assert bad(**{"reported.0.when_said": "since Monday"})
    assert bad(**{"complaints.0.tag": "complaint/knee-pain"})  # not in the vocabulary and not marked new
    assert bad(**{"complaints.0.intensity": "7/10"})
    assert bad(**{"tenor.quotes.0.text": "my knee hurts"})
    assert summarize.lint({"topics": []}, TURNS, TEXT, set())


@pytest.mark.fast
def test_who_said_it_comes_from_where_the_evidence_sits_and_record_notes_are_filed():
    out = summarize.characterize(json.loads(json.dumps(GOOD)), TURNS)
    assert [c["by"] for c in out["claims"]] == ["sam", "with-claude"]
    out = json.loads(json.dumps(GOOD))
    out["claims"][1]["taken_up_at"] = None
    out["claims"][0]["relayed_from"] = "clinician:Dr. Lee (GP)"
    out["claims"].append({"line": 30, "text": "knee logged", "act": "record", "evidence": "Good."})
    out["claims"].append({"line": 20, "text": "is it inflamed?", "act": "question", "evidence": "it's probably inflamed"})
    out = summarize.characterize(out, TURNS)
    assert [c["by"] for c in out["claims"]] == ["clinician:Dr. Lee (GP)", "claude-suggestion"]
    out["claims"][1]["relayed_from"] = "sam"  # Claude passing on Sam's own earlier report
    assert summarize.characterize(out, TURNS)["claims"][1]["by"] == "sam"
    assert out["filed"][-1]["what"] == "knee logged"
    assert out["open"] == [{"line": 20, "text": "is it inflamed?", "evidence": "it's probably inflamed"}]
    out["updates"] = [{"line": 30, "what": "plan", "before": "rest", "after": "ice", "evidence": "I'll ice it tonight"},
                      {"line": 20, "what": "cause", "before": "a strain", "after": "inflamed", "evidence": "it's probably inflamed"}]
    assert [u["speaker"] for u in summarize.characterize(out, TURNS)["updates"]] == ["sam", "claude"]  # a change is whose words state it


def test_a_session_is_summarized_stored_indexed_and_withdrawn_with_its_session(world, monkeypatch):
    root = world["root"]
    monkeypatch.setattr(sessions, "ROOT", root)
    p = write_session(root, "-Users-x-repos-health-notes", "m1", [
        turn("user", "my knee is 6/10 since Tuesday, worse than 2026-10-01"), reply("Ice tonight."),
    ])
    old = p.stat().st_mtime - 3 * 3600
    os.utime(p, (old, old))
    sessions.ingest(world["doms"], root)
    calls = []

    def fake(prompt, model):
        calls.append(model)
        out = json.loads(json.dumps(GOOD))
        line = int(prompt.split("<<<\n[L")[1].split(" ")[0])
        out["claims"] = out["claims"][:1]
        for item in out["claims"] + out["reported"] + out["complaints"] + out["tenor"]["quotes"]:
            item["line"] = line
        out["decisions"], out["filed"] = [], []
        return json.dumps(out), {"in": 1000, "out": 200, "usd": 0.001}

    monkeypatch.setattr(summarize, "_claude", fake)
    out = summarize.run()
    assert out["summarized"] == 1 and out["flagged"] == 0 and calls == [summarize.SEGMENT_MODEL] * 2  # a read, then the self-check
    assert summarize.run()["current"] == 1 and len(calls) == 2
    assert summarize.index_all() == {"medical": 1, "investments": 0, "general": 0}
    hits = search.search("knee", ["medical"], limit=5)
    assert any(h["class"] == "summary" and h["ref"] == "summary:m1" for h in hits)
    st = sqlite3.connect(data_path("sessions-state.sqlite"))
    with st:
        st.execute("UPDATE file SET domain = 'skipped' WHERE path = ?", (str(p),))
    summarize.index_all()
    assert not any(h["class"] == "summary" for h in search.search("knee", ["medical"], limit=5))
    assert not list(data_path("summaries").glob("*/*.json"))


def test_engram_summarize_stopped_by_an_outage_makes_what_it_summarized_before_it_searchable(world, monkeypatch):
    from engram import cli
    root = world["root"]
    monkeypatch.setattr(sessions, "ROOT", root)
    for stem, words in (("m1", "my knee is 6/10 since Tuesday, worse than 2026-10-01"), ("m2", "my elbow clicks")):
        p = write_session(root, "-Users-x-repos-health-notes", stem, [turn("user", words), reply("Ice tonight.")])
        os.utime(p, (p.stat().st_mtime - 3 * 3600,) * 2)
    sessions.ingest(world["doms"], root)

    def fake(prompt, model):
        if "elbow" in prompt:
            raise llm.UsageLimit("You've hit your weekly limit")
        out = json.loads(json.dumps(GOOD))
        line = int(prompt.split("<<<\n[L")[1].split(" ")[0])
        out["claims"], out["decisions"], out["filed"] = out["claims"][:1], [], []
        for item in out["claims"] + out["reported"] + out["complaints"] + out["tenor"]["quotes"]:
            item["line"] = line
        return json.dumps(out), 0.001
    monkeypatch.setattr(summarize, "_claude", fake)
    with pytest.raises(SystemExit, match="UsageLimit"):
        cli.main(["summarize", "--workers", "1"])
    assert any(h["ref"] == "summary:m1" for h in search.search("knee", ["medical"], limit=5))


def test_a_record_whose_config_cant_be_read_holds_back_only_its_own_areas_summaries(world, env, monkeypatch):
    root = world["root"]
    monkeypatch.setattr(sessions, "ROOT", root)
    env["set_repo"]("desk", make_repo(env["tmp"] / "repos/desk", {"a.md": "a"}), pack=None, summaries=True)  # no pack
    for project, stem in (("-Users-x-repos-health-notes", "m1"), ("-Users-x-repos-portfolio", "i1"), ("-Users-x-repos-desk", "d1")):
        cwd = MED if stem == "m1" else "/Users/x/repos/" + project.rsplit("-", 1)[1]
        p = write_session(root, project, stem, [turn("user", "my knee is 6/10 since Tuesday, worse than 2026-10-01", cwd=cwd),
                                                turn("assistant", [{"type": "text", "text": "Ice tonight."}], cwd=cwd)])
        os.utime(p, (p.stat().st_mtime - 3 * 3600,) * 2)
    sessions.ingest(config.load(), root)
    for area in ("investments", "desk"):  # one with a pack, one engram only reads
        toml = config.load()[area].repo / ".engram/engram.toml"
        toml.parent.mkdir()
        toml.write_text("[sessions]\npaws = 20\n")  # a key engram doesn't read

    def fake(prompt, model):
        out = json.loads(json.dumps(GOOD))
        line = int(prompt.split("<<<\n[L")[1].split(" ")[0])
        out["claims"], out["decisions"], out["filed"] = out["claims"][:1], [], []
        for item in out["claims"] + out["reported"] + out["complaints"] + out["tenor"]["quotes"]:
            item["line"] = line
        return json.dumps(out), 0.001
    monkeypatch.setattr(summarize, "_claude", fake)
    assert summarize.run()["summarized"] == 1
    assert [p.stem for p in data_path("summaries").glob("*/*.json")] == ["m1"]
    from engram import cli
    for ask in (["--repo", "desk"], ["--session", "m1,d1"]):  # asked for that area, or its chat: why it does no work
        with pytest.raises(SystemExit) as stop:
            cli.main(["summarize", *ask])
        assert str(stop.value).startswith("engram: ") and "engram.toml" in str(stop.value) and "paws" in str(stop.value)


def test_engram_summarize_stopped_by_an_outage_says_so_in_one_line_when_indexing_fails_too(world, monkeypatch):
    from engram import cli
    def raises(error):
        def f(*a, **k):
            raise error
        return f
    monkeypatch.setattr(summarize, "run", raises(llm.UsageLimit("You've hit your weekly limit")))
    monkeypatch.setattr(summarize, "index_all", raises(OSError("the index is locked")))
    with pytest.raises(SystemExit) as stop:
        cli.main(["summarize"])
    assert str(stop.value) == "engram: stopped, UsageLimit: You've hit your weekly limit. Run it again later to pick up the rest."


def test_a_summary_that_went_through_between_two_failures_is_not_set_aside(world, monkeypatch):
    root = world["root"]
    monkeypatch.setattr(sessions, "ROOT", root)
    p = write_session(root, "-Users-x-repos-health-notes", "m1", [turn("user", "my knee is 6/10 since Tuesday"),
                                                                  reply("Ice tonight.")])
    os.utime(p, (p.stat().st_mtime - 3 * 3600,) * 2)
    sessions.ingest(world["doms"], root)
    fails = []

    def fake(prompt, model):
        if fails:
            llm.record(None, model=model, ok=False, began=0, unknown=0.001)  # a failure past a paid call
            raise fails[0]
        out = json.loads(json.dumps(GOOD))
        line = int(prompt.split("<<<\n[L")[1].split(" ")[0])
        out["claims"], out["decisions"], out["filed"] = out["claims"][:1], [], []
        for item in out["claims"] + out["reported"] + out["complaints"] + out["tenor"]["quotes"]:
            item["line"] = line
        return json.dumps(out), 0.001
    monkeypatch.setattr(summarize, "_claude", fake)
    fails.append(llm.Failed("boom"))
    assert summarize.run()["stopped"] == "Failed: boom"
    fails.clear()
    assert summarize.run()["summarized"] == 1
    (summarize.store_dir("medical") / "m1.json").unlink()  # its summary lost: read again, on the same text
    fails.append(llm.Failed("boom"))
    assert summarize.run()["stopped"] == "Failed: boom" and not parking.parked()  # one failure since it went through
    assert summarize.run()["stopped"] == "Failed: boom" and [x["item"] for x in parking.parked()] == ["m1"]


@pytest.mark.fast
def test_a_failed_call_stops_the_run(world, monkeypatch):
    root = world["root"]
    monkeypatch.setattr(sessions, "ROOT", root)
    for i in range(3):
        p = write_session(root, "-Users-x-repos-health-notes", f"m{i}", [turn("user", "hello"), reply("hi")])
        os.utime(p, (p.stat().st_mtime - 3 * 3600,) * 2)
    sessions.ingest(world["doms"], root)

    calls = []

    def failing(error):
        def call(prompt, model):
            calls.append(prompt)
            raise error
        return call

    monkeypatch.setattr(summarize, "_claude", failing(llm.TimedOut("timed out after 600 seconds")))
    out = summarize.run(workers=1)
    assert out["stopped"] == "TimedOut: timed out after 600 seconds" and out["summarized"] == 0 and len(calls) == 1
    monkeypatch.setattr(summarize, "_claude", failing(llm.UsageLimit("You've hit your weekly limit")))
    with pytest.raises(llm.UsageLimit):  # an outage stops its caller too: the hourly run, for every area
        summarize.run(workers=1)
    assert len(calls) == 2


def test_a_session_is_read_once_and_checked_once_and_an_old_summary_gets_its_days_with_no_call(world, monkeypatch):
    root = world["root"]
    monkeypatch.setattr(sessions, "ROOT", root)
    lines = []
    for i in range(30):
        lines += [turn("user", f"a question about the same topic {i}"), reply(f"answer {i}")]
    p = write_session(root, "-Users-x-repos-health-notes", "long", lines)
    os.utime(p, (p.stat().st_mtime - 3 * 3600,) * 2)
    sessions.ingest(world["doms"], root)
    prompts = []

    def fake(prompt, model):
        prompts.append(prompt)
        line = int(prompt.split("<<<\n[L")[1].split(" ")[0])
        claim = {"line": line, "text": "x", "relayed_from": "own", "act": "report", "confidence": "unstated", "basis": "y",
                 "evidence": "a question about the", "quote": False}
        return json.dumps({"topics": [], "claims": [claim], "reported": [], "complaints": [], "decisions": [], "updates": [],
                           "contradictions": [], "filed": [], "open": [], "tenor": {"sam": "calm", "quotes": []}}), {"usd": 0.01}

    monkeypatch.setattr(summarize, "_claude", fake)
    assert summarize.run()["flagged"] == 0
    data = json.loads((summarize.store_dir("medical") / "long.json").read_text())
    assert len(prompts) == 2 and "this segment, first reading: " in prompts[1]  # the whole session, then its second pass
    assert len(data["segments"]) == 1 and data["segments"][0]["pass"] == "second"
    assert len(data["days"]) == data["turns"] and set(data["days"].values()) == {data["first"][:10]}  # the day each turn was said
    # a current summary made before those were kept gets them from its session, and each update's speaker, with no call
    days = data.pop("days")
    line = int(next(iter(days)))
    change = {"line": line, "what": "plan", "before": "rest", "after": "walk", "evidence": "a question about the"}
    data["stitch"]["summary"]["updates"], data["segments"][0]["summary"]["updates"] = [dict(change)], [dict(change)]
    (summarize.store_dir("medical") / "long.json").write_text(json.dumps(data))
    monkeypatch.setattr(summarize, "_claude", lambda *a: pytest.fail("a call was made"))
    assert summarize.run()["current"] == 1
    data = json.loads((summarize.store_dir("medical") / "long.json").read_text())
    assert data["days"] == days
    assert data["stitch"]["summary"]["updates"][0]["speaker"] == data["segments"][0]["summary"]["updates"][0]["speaker"] == "sam"


@pytest.mark.fast
def test_a_second_pass_that_doesnt_read_leaves_the_first_reading_kept_and_asked_no_more(world, monkeypatch):
    root = world["root"]
    monkeypatch.setattr(sessions, "ROOT", root)
    p = write_session(root, "-Users-x-repos-health-notes", "cut", [turn("user", "a question about the same topic"), reply("ok")])
    os.utime(p, (p.stat().st_mtime - 3 * 3600,) * 2)
    sessions.ingest(world["doms"], root)
    prompts = []

    def fake(prompt, model):
        prompts.append(prompt)
        if "this segment, first reading: " in prompt:  # the second pass, cut off before its JSON both times
            return "Here is the revised reading, part one of", 0.01
        line = int(prompt.split("<<<\n[L")[1].split(" ")[0])
        claim = {"line": line, "text": "x", "relayed_from": "own", "act": "report", "confidence": "unstated", "basis": "y",
                 "evidence": "a question about the", "quote": False}
        return json.dumps({"topics": [], "claims": [claim], "reported": [], "complaints": [], "decisions": [], "updates": [],
                           "contradictions": [], "filed": [], "open": [], "tenor": {"sam": "calm", "quotes": []}}), 0.01

    monkeypatch.setattr(summarize, "_claude", fake)
    assert summarize.run()["summarized"] == 1 and len(prompts) == 3  # the read, the second pass and its retry
    [g] = json.loads((summarize.store_dir("medical") / "cut.json").read_text())["segments"]
    assert g["pass"] == "first" and g["summary"]["claims"] and g["second"]["flagged"]
    assert summarize.run()["current"] == 1 and len(prompts) == 3  # kept: the next run pays nothing again


def test_a_long_one_segment_session_keeps_its_segments_cap(world, monkeypatch):
    root = world["root"]
    monkeypatch.setattr(sessions, "ROOT", root)
    lines = []
    for i in range(70):
        lines += [turn("user", f"a question about the same topic {i} " + "x" * 600), reply(f"answer {i}")]
    p = write_session(root, "-Users-x-repos-health-notes", "one", lines)
    os.utime(p, (p.stat().st_mtime - 3 * 3600,) * 2)
    sessions.ingest(world["doms"], root)

    def fake(prompt, model):
        lines = sorted({int(x) for x in re.findall(r"^\[L(\d+) ", prompt.split("<<<\n", 1)[1], re.M)})
        claims = [{"line": n, "text": "x", "relayed_from": "own", "act": "report", "confidence": "unstated", "basis": "y",
                   "evidence": "a question about the", "quote": False} for n in lines[:65]]
        return json.dumps({"topics": [], "claims": claims, "reported": [], "complaints": [], "decisions": [], "updates": [],
                           "contradictions": [], "filed": [], "open": [], "tenor": {"sam": "calm", "quotes": []}}), {"usd": 0.01}

    monkeypatch.setattr(summarize, "_claude", fake)
    assert summarize.run()["flagged"] == 0
    data = json.loads((summarize.store_dir("medical") / "one.json").read_text())
    assert len(data["segments"]) == 1 and len(data["stitch"]["summary"]["chronology"]) == 65 and not data["stitch"]["lint"]


@pytest.mark.fast
def test_a_summary_is_withdrawn_once_its_session_turns_out_to_be_a_programs_run(world, monkeypatch):
    root = world["root"]
    monkeypatch.setattr(sessions, "ROOT", root)
    p = write_session(root, "-private-var-folders-x-T-seat-abc", "d1", [turn("user", "# Scout packet, week to 2026-10-10"), reply("ok")])
    os.utime(p, (p.stat().st_mtime - 3 * 3600,) * 2)
    sessions.ingest(world["doms"], root)
    dom = sqlite3.connect(data_path("sessions-state.sqlite")).execute("SELECT domain FROM file").fetchone()[0]
    stale = summarize.store_dir(dom) / "d1.json"
    stale.parent.mkdir(parents=True)
    stale.write_text("{}")
    summarize.run()
    assert not stale.exists()


@pytest.mark.fast
def test_a_child_claude_never_inherits_the_calling_sessions_effort(monkeypatch):
    from engram import claude_env
    monkeypatch.setenv("CLAUDE_EFFORT", "xhigh")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "abc")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/x")
    env = claude_env.clean(ENGRAM_TAG="t")
    assert "CLAUDE_EFFORT" not in env and "CLAUDE_CODE_SESSION_ID" not in env
    assert env["CLAUDE_CONFIG_DIR"] == "/x" and env["ENGRAM_TAG"] == "t"


@pytest.mark.fast
def test_items_that_still_fail_after_the_retry_are_dropped_and_the_rest_stands(monkeypatch):
    out = json.loads(json.dumps(GOOD))
    out["claims"].append({**GOOD["claims"][0], "evidence": "words that are not there"})
    replies = iter([json.dumps(out), json.dumps(out)])
    monkeypatch.setattr(summarize, "_claude", lambda prompt, model: (next(replies), {}))
    got = summarize._ask("p", summarize.SEGMENT_MODEL, TURNS, TEXT, set(), False)
    assert got["tries"] == 2 and not got["flagged"] and len(got["dropped"]) == 1
    assert len(got["summary"]["claims"]) == 2


@pytest.mark.fast
def test_a_delegated_agents_session_is_never_the_owners_words(tmp_path):
    ex = lambda text: sessions.Exchange(line=1, ts="2026-10-01T10:00:00Z", asked=text)
    agent = sessions.Session(path=tmp_path / "a.jsonl", stem="a", project="-home-sam-notes", entrypoint="sdk-ts",
                             exchanges=[ex("Act as the review sub-agent for this task.\n\nReview the beds"), ex("and the log")])
    mine = sessions.Session(path=tmp_path / "b.jsonl", stem="b", project="-home-sam-notes", entrypoint="sdk-ts",
                            exchanges=[ex("which bed for the tomatoes?")])
    assert summarize.speaker(agent, "and the log", "Sam") == ("Prompt", "and the log")
    assert summarize.speaker(mine, "which bed for the tomatoes?", "Sam") == ("Sam", "which bed for the tomatoes?")


@pytest.mark.fast
def test_a_session_cleaned_up_here_is_fetched_again_only_if_something_could_have_changed(world, env, monkeypatch):
    monkeypatch.setattr(summarize, "LAUNCHED", ("-T-desk-",))
    root = sessions.ROOT
    sql = sqlite3.connect(data_path("sessions-state.sqlite"))
    sql.execute("CREATE TABLE IF NOT EXISTS file (path TEXT PRIMARY KEY, bytes INTEGER, mtime_ns INTEGER, head_sha TEXT, "
                "domain TEXT, exchanges INTEGER, docs INTEGER, rewrites INTEGER DEFAULT 0, seen TEXT, gone TEXT)")
    gone = {n: root / folder / f"{n}.jsonl" for n, folder in
            [("kept", "proj"), ("old", "proj"), ("lost", "proj"), ("bare", "proj"), ("seat", "x-T-desk-1")]}
    for p in gone.values():
        sql.execute("INSERT OR REPLACE INTO file (path, domain, gone) VALUES (?, 'medical', 'now')", (str(p),))
    sql.commit()
    sql.close()
    now = {"segment": summarize.segment_version("medical"), "stitch": summarize.STITCH_VERSION}
    d = summarize.store_dir("medical")
    d.mkdir(parents=True, exist_ok=True)
    (d / "kept.json").write_text(json.dumps({"prompt_version": now, "days": {}}))
    (d / "old.json").write_text(json.dumps({"prompt_version": {**now, "stitch": "older"}, "days": {}}))
    (d / "bare.json").write_text(json.dumps({"prompt_version": now}))  # made before its turns' days were kept: fetched for them
    assert sorted(p.stem for p, _ in summarize.known_sessions("medical")) == ["bare", "lost", "old"]
    assert [p.stem for p, _ in summarize.known_sessions("medical", ["kept"])] == ["kept"]  # asked for by name
