"""Change 4 of the inner-work spec: each working session is saved as one note in the repo (tests 17-31). The model's
replies are canned: these check what engram's code does with them."""
import contextlib
import json
import os
import subprocess
import time
from datetime import timedelta

import pytest

from conftest import health

from engram import hourly, ingest, search, summarize
from test_capture import second_box  # noqa: F401  (a fixture)
from inner_work import (D, LATER, SAMPLE, SECTIONS, Model, answering, chat1_note, chat1_second_note, fact, guide,
                        inner, line_of, made, note, rows, said, text_of, zone)  # noqa: F401  (fixtures)

EXERCISE = text_of(rows(1)[3])


def one_note(w, n=1):
    notes = w.notes_of(n)
    assert len(notes) == 1, f"chat {n} has {len(notes)} notes"
    return notes[0]


def rejected(out, line):
    """The run's report of a note it rejected for this line."""
    return [d for d in out["dropped"] if "note" in d["why"] and d.get("line") == line]


def test_17_a_forty_message_exercise_is_one_note_with_its_five_sections(inner):
    w = inner()
    w.chat(1, upto=40)
    w.run(Model(chat1_note()))
    n = one_note(w)
    assert list(n["sections"]) == SECTIONS
    [line] = [l for l in n["sections"]["what you found"].splitlines() if "chest. tight." in l]
    assert answering(1, "chest. tight.") in line  # beside the question it answered


def test_18_no_is_not_found_in_i_know(inner):
    w = inner()
    w.chat(1, upto=40)
    reply = chat1_note()
    reply["note"]["sections"]["what you found"].append({"line": line_of(1, "I know"), "quote": "no", "by": "owner"})
    reply["facts"] = [fact(1, "I know", "Sam said no to that.", quote="no")]
    out = w.run(Model(reply))
    assert all("“no”" not in n["text"] for n in w.notes())
    assert rejected(out, line_of(1, "I know"))
    assert [d["why"] for d in out["dropped"] if d.get("quote") == "no"] == ["quote not in Sam's words"]


def test_19_one_line_he_never_typed_rejects_the_whole_note_and_the_run_says_so(inner):
    w = inner()
    w.chat(1, upto=40)
    reply = chat1_note()
    at = line_of(1, "it loosens a bit. not all the way.")
    reply["note"]["sections"]["what changed"] = [{"line": at, "quote": "it loosens completely", "by": "owner"}]
    out = w.run(Model(reply))
    assert not w.notes_of(1)
    assert rejected(out, at)


@pytest.mark.parametrize("credited", ["owner", "guide"])
def test_20_the_guides_words_under_what_changed_are_dropped_and_the_section_reads_not_said(inner, credited):
    w = inner()
    w.chat(1, upto=40)
    reply = chat1_note()
    reply["note"]["sections"]["what changed"] = [{"line": line_of(1, "That sounds lighter."), "quote": "That sounds lighter.",
                                                  "by": credited}]
    w.run(Model(reply))
    changed = one_note(w)["sections"]["what changed"]
    assert "lighter" not in changed and "not said" in changed


def test_21_a_rejected_note_still_files_the_facts_gets_a_summary_and_is_retried_once(inner):
    w = inner()
    path = w.chat(1, upto=40)
    reply = chat1_note()
    reply["note"]["sections"]["what changed"] = [{"line": line_of(1, "it loosens a bit."), "quote": "it loosens completely",
                                                  "by": "owner"}]
    reply["facts"] = [fact(1, "chest. tight.", "Sam's chest went tight in the exercise.", answering=answering(1, "chest. tight."))]
    model = Model(reply)
    for hours in range(3):
        w.run(model, now=LATER + timedelta(hours=hours))
    assert not w.notes_of(1)
    # the facts, as entries: a reply of two words as the question and the reply (change 6)
    assert [e.fm["title"] for e in w.mine()] == [f"“{answering(1, 'chest. tight.')}” — Sam: “chest. tight.”"]
    plan = summarize.plan(path, D)
    assert plan and not plan.get("empty") and "chest. tight." in "\n".join(t.text for t in plan["turns"])  # a summary
    assert len(model.of("file")) == 2  # the note tried, then retried once, not every hour


def test_22_a_return_two_days_later_is_a_second_note_linked_to_the_first_which_never_changes(inner):
    w = inner()
    w.chat(1, upto=40)
    w.run(Model(chat1_note()))
    first = one_note(w)
    was = first["path"].read_bytes()
    w.chat(1)  # two days later, the same chat
    w.run(Model(chat1_second_note()), now=LATER + timedelta(days=1))
    notes = w.notes_of(1)
    assert len(notes) == 2 and notes[1]["fm"].get("follows") == first["fm"]["id"]
    assert first["path"].read_bytes() == was


def test_a_session_carrying_on_another_chats_note_links_both(inner):
    """It follows the previous note of its own chat, and continues the recent note of another chat it carries on."""
    w = inner()
    w.chat(1, upto=40)
    w.run(Model(chat1_note()))
    first = one_note(w)
    w.chat(7, lines=made(7, "2026-11-05T04:00:00", [("O", "can we pick up the dinner thing from the other chat?"),
                                                      ("G", "Yes. What comes up when you think of sunday?")]))
    w.run(Model(note(what_you_brought=[{"line": 1, "quote": "can we pick up the dinner thing from the other chat?", "by": "owner"}],
                     what_was_done=[{"line": 2, "quote": "What comes up when you think of sunday?", "by": "guide"}],
                     what_you_found=[], what_changed=[], where_you_stopped=[])), now=LATER + timedelta(days=1))
    [other] = w.notes_of(7)
    w.chat(1)
    second = chat1_second_note()
    second["note"]["follows"] = other["fm"]["id"]
    w.run(Model(second), now=LATER + timedelta(days=2))
    got = w.notes_of(1)[1]["fm"]
    assert got.get("follows") == first["fm"]["id"] and got.get("continues") == other["fm"]["id"]


def test_23_a_forty_minute_silence_mid_exercise_makes_two_linked_notes_holding_every_message_once(inner):
    w = inner(2)
    before = note(what_you_brought=[said(2, "can we do the breathing exercise from last time?")],
                  what_was_done=[guide(2, "Breathe in for four, hold for four, out for six.")],
                  what_you_found=[said(2, "my shoulders dropped.")], what_changed=[], where_you_stopped=[])
    after = note(what_you_brought=[said(2, "it's the same quiet thing as with dad.")],
                 what_was_done=[guide(2, "What would you have said if you weren't quiet?")],
                 what_you_found=[said(2, "that the data came in on thursday and I did it in a day.")],
                 what_changed=[said(2, "I can tell him tomorrow.")], where_you_stopped=[])
    w.run(Model(by={"the report was late": before, "had to step away": after}))
    notes = w.notes_of(2)
    assert len(notes) == 2 and notes[1]["fm"].get("follows") == notes[0]["fm"]["id"]
    held = [line for n in notes for line in range(int(n["fm"]["lines"][0]), int(n["fm"]["lines"][1]) + 1)]  # front matter reads as text
    assert sorted(held) == list(range(1, len(rows(2)) + 1))  # every message in exactly one of them


def test_24_a_chat_rewritten_after_its_note_gets_no_second_note(inner):
    w = inner()
    path = w.chat(1, upto=40)
    model = Model(chat1_note())
    w.run(model)
    one_note(w)
    old = path.read_text().splitlines()
    compacted = {**json.loads(old[-1]), "uuid": "5e110000-0000-4000-8000-0001ffffffff", "type": "user",
                 "message": {"role": "user", "content": "This session is being continued from a previous conversation. "
                                                        "Summary: an exercise about going quiet."}}
    w.chat(1, lines=[json.dumps(json.loads(r), sort_keys=True) for r in old] + [json.dumps(compacted)])  # every byte moves
    w.run(model, now=LATER + timedelta(hours=1))
    one_note(w)


def test_a_refiled_session_is_read_again_beside_its_note_which_never_changes(inner):
    from engram import capture
    w = inner(record=False)
    w.chat(1, upto=40)
    w.run(Model(chat1_note()))
    path = w.repo / one_note(w)["path"]
    before = path.read_bytes()
    capture.refile(["5e110000"])
    reply = chat1_note()
    reply["facts"] = [fact(1, "it's the kitchen in the old house", "The feeling goes back to the old kitchen."),
                      fact(1, "chest. tight.", "His chest is tight.")]
    out = w.run(Model(reply), now=LATER + timedelta(hours=1))
    assert path.read_bytes() == before and one_note(w)
    [kept] = w.mine()
    assert "kitchen" in kept.body and kept.fm.get("note") == one_note(w)["fm"]["id"]
    assert [d for d in out["dropped"] if "in the note" in d["why"]]
    w.run(Model(reply), now=LATER + timedelta(hours=2))  # the mark is back: nothing is read a third time
    assert len(w.mine()) == 1


def test_a_refile_beside_a_note_that_doesnt_read_waits_and_goes_ahead_once_it_is_mended(inner):
    from engram import capture
    w = inner(record=False)
    w.chat(1, upto=40)
    w.run(Model(chat1_note()))
    path = w.repo / one_note(w)["path"]
    good = path.read_bytes()
    path.write_text(path.read_text().replace("---\n", "---\nstories: [x\n", 1))  # a hand edit gone wrong
    broken = path.read_bytes()
    capture.refile(["5e110000"])
    reply = chat1_note()
    reply["facts"] = [fact(1, "it's the kitchen in the old house", "The feeling goes back to the old kitchen.")]
    filer = Model(reply)
    out = w.run(filer, now=LATER + timedelta(hours=1))
    assert not filer.of("file") and path.read_bytes() == broken and not w.mine()  # never asked for a new note
    assert [d for d in out["dropped"] if path.relative_to(w.repo).as_posix() in d["why"]]
    path.write_bytes(good)  # mended
    w.run(filer, now=LATER + timedelta(hours=2))
    [kept] = w.mine()
    assert "kitchen" in kept.body and path.read_bytes() == good
    w.run(filer, now=LATER + timedelta(hours=3))  # the mark is back: filed once
    assert len(w.mine()) == 1 and len(filer.of("file")) == 1


def test_a_refile_of_two_sessions_waits_whole_while_the_first_ones_note_doesnt_read(inner):
    from engram import capture
    w = inner(record=False)
    w.chat(1, upto=40)
    w.run(Model(chat1_note()))
    w.chat(1)  # two days later, the same chat: its second session
    w.run(Model(chat1_second_note()), now=LATER + timedelta(days=1))
    first, second = (n["path"] for n in w.notes_of(1))
    good = first.read_bytes()
    first.write_text(first.read_text().replace("---\n", "---\nstories: [x\n", 1))
    capture.refile(["5e110000"])
    filer = Model(chat1_note())
    w.run(filer, now=LATER + timedelta(days=1, hours=1))
    assert not filer.of("file")  # the second session isn't refiled alone, which would end the refile for the first
    first.write_bytes(good)
    w.run(filer, now=LATER + timedelta(days=1, hours=2))
    assert len(filer.of("file")) == 2  # both sessions read again, each beside its note
    assert len(w.notes_of(1)) == 2 and first.read_bytes() == good


@pytest.mark.parametrize("how", ["broken", "start edited"])
def test_a_return_to_a_chat_whose_note_doesnt_read_waits_so_its_note_follows_it_once_mended(inner, capsys, how):
    from engram import capture
    from engram.cli import main
    w = inner(record=False)
    w.chat(1, upto=40)
    w.run(Model(chat1_note()))
    first = one_note(w)
    path, good = first["path"], first["path"].read_bytes()
    rel = path.relative_to(w.repo).as_posix()
    text = path.read_text()
    path.write_text(text.replace("---\n", "---\nstories: [x\n", 1) if how == "broken"
                    else text.replace(f"start: {first['fm']['start']}", "start: x", 1))
    chat = w.chat(1)  # two days later, the same chat: its second session
    filer = Model(chat1_second_note())
    for hour in (0, 1):
        out = w.run(filer, now=LATER + timedelta(days=1, hours=hour))
        assert not filer.of("file") and len(list((w.repo / "notes").rglob("*.md"))) == 1  # no second note
        assert [d for d in out["dropped"] if rel in d["why"] and "waits" in d["why"]]
    with contextlib.closing(capture.db()) as c:
        assert c.execute("SELECT bytes FROM filed WHERE session = ?", (chat.stem,)).fetchone() == (0,)
    assert summarize.plan(chat, D) is None  # its lines aren't summarized meanwhile
    capsys.readouterr()
    health(main)
    assert rel in capsys.readouterr().out
    path.write_bytes(good)  # mended
    w.run(filer, now=LATER + timedelta(days=1, hours=2))
    notes = w.notes_of(1)
    assert len(notes) == 2 and notes[1]["fm"].get("follows") == first["fm"]["id"] and len(filer.of("file")) == 1




def test_a_session_grown_past_its_note_that_doesnt_read_is_passed_over_with_a_line_to_mend_it_and_refile(inner):
    w = inner(record=False)
    w.chat(1, upto=40)
    w.run(Model(chat1_note()))
    path = one_note(w)["path"]
    rel = path.relative_to(w.repo).as_posix()
    path.write_text(path.read_text().replace("---\n", "---\nstories: [x\n", 1))
    broken = path.read_bytes()
    more = rows(1)[38] | {"uuid": "5e110000-0000-4000-8000-000100000099", "parentUuid": rows(1)[39]["uuid"],
                          "timestamp": "2026-11-04T03:30:00Z", "message": {"role": "user", "content": "one more thing."}}
    w.chat(1, lines=[json.dumps(r) for r in rows(1)[:40] + [more]])  # the same session, a line longer
    filer = Model(chat1_note())
    out = w.run(filer, now=LATER + timedelta(hours=1))
    assert not filer.of("file") and path.read_bytes() == broken  # passed over: never asked for a new note
    assert [d for d in out["dropped"] if rel in d["why"] and d["why"].endswith("mend it and refile")]

def test_a_note_whose_id_alone_is_edited_is_still_its_sessions_and_health_doesnt_list_it(inner, capsys):
    from engram.cli import main
    w = inner(record=False)
    w.chat(1, upto=40)
    w.run(Model(chat1_note()))
    first = one_note(w)
    first["path"].write_text(first["path"].read_text().replace(f"id: {first['fm']['id']}", "id: my-own-name", 1))
    w.chat(1)  # its second session: the note is still the first one's, found by its chat and start
    filer = Model(chat1_second_note())
    w.run(filer, now=LATER + timedelta(days=1))
    assert len(filer.of("file")) == 1 and w.notes_of(1)[1]["fm"].get("follows") == "my-own-name"
    capsys.readouterr()
    health(main)
    assert "no session takes" not in capsys.readouterr().out

def test_a_file_with_no_front_matter_in_the_notes_folder_is_read_whole(inner):
    from engram import relink
    w = inner()
    (w.repo / "notes").mkdir(exist_ok=True)
    (w.repo / "notes/how-these-are-kept.md").write_text("# How these are kept\n\nOne note a session.\n")
    (w.repo / "notes/scratch.txt").write_text("---\nfirst thought\n---\nsecond thought\n")  # text, whatever its first line
    read = {r: day for r, day, _ in relink.records(w.repo)}
    assert read["notes/how-these-are-kept.md"] == "" and read["notes/scratch.txt"] == ""


def test_a_return_to_a_chat_whose_note_doesnt_read_makes_no_call_of_any_kind_and_is_renewed_once_mended(inner):
    from inner_work import add
    w = inner(record=False, pack_tail='pack.prompts["renew"] = "Did {owner} say he\'s still on these?\\n{things}\\n{exchanges}"')
    add(w, {"title": "Started saying the sentence", "date": "2026-07-01", "kind": "practice", "entity": "the sentence",
            "status": "started", "about": ["practice/the-sentence"], "by": "sam"}, "- Sam: “I'll say the sentence”\n")
    w.chat(1, upto=40)
    w.run(Model(chat1_note()))
    path = one_note(w)["path"]
    good = path.read_bytes()
    path.write_text(path.read_text().replace("---\n", "---\nstories: [x\n", 1))
    w.chat(1)  # its second session names the practice, marked "last mentioned"
    filer = Model(chat1_second_note())
    for hour in (0, 1):
        w.run(filer, now=LATER + timedelta(days=1, hours=hour))
        assert filer.calls == []  # no call of any kind: neither the filer's nor the renewal's
    path.write_bytes(good)
    w.run(filer, now=LATER + timedelta(days=1, hours=2))
    assert len(filer.of("file")) == 1 and len(filer.of("renew")) == 1  # with the filing, its linking after it


def test_a_session_that_files_beside_a_later_one_held_in_the_same_run_is_renewed_that_run(inner):
    """The renewal reads up to the filer's mark: the earlier session's word on a practice is renewed with its filing,
    though the later session's note is refused and that one is read again next run."""
    from engram import now
    from inner_work import add, chat_id
    w = inner(record=False, pack_tail='pack.prompts["renew"] = "Did {owner} say he\'s still on these?\\n{things}\\n{exchanges}"')
    add(w, {"title": "Started saying the sentence", "date": "2026-07-01", "kind": "practice", "entity": "the sentence",
            "status": "started", "about": ["practice/the-sentence"], "by": "sam"}, "- Sam: “I'll say the sentence”\n")
    still, work = "I'm still saying the sentence at dinner.", "today I want to talk about work."
    rows8 = [json.loads(r) for r in made(8, "2026-11-04T03:00:00", [("O", still), ("G", "Good. What do you notice?"),
                                                                       ("O", work), ("G", "What happened at work?")])]
    for k, r in enumerate(rows8[2:]):  # two days later: the chat's second session
        r["timestamp"] = f"2026-11-06T03:0{k}:00Z"
    w.chat(8, lines=[json.dumps(r) for r in rows8])
    first = note(what_you_brought=[{"line": 1, "quote": still, "by": "owner"}],
                 what_was_done=[{"line": 2, "quote": "Good. What do you notice?", "by": "guide"}],
                 what_you_found=[], what_changed=[], where_you_stopped=[])
    second, refused = (note(what_you_brought=[{"line": 3, "quote": work, "by": "owner"}],
                            what_was_done=[{"line": 4, "quote": "What happened at work?", "by": "guide"}],
                            what_you_found=[], what_changed=changed, where_you_stopped=[])
                       for changed in ([], [{"line": 3, "quote": "work is fine now", "by": "owner"}]))  # never typed

    class Renewing(Model):
        def __call__(self, prompt):
            if self._kind(prompt) != "renew":
                return super().__call__(prompt)
            self.calls.append(("renew", prompt))
            return json.dumps({"renewals": [{"thing": "practice/the-sentence", "line": 1, "quote": still}]}), 0.0
    model = Renewing(first, refused, second)
    w.run(model, now=LATER)
    assert [k for k, _ in model.calls if k in ("file", "renew")] == ["file", "file", "renew"]
    assert "[line 1]" in model.of("renew")[0] and "[line 3]" not in model.of("renew")[0]  # the first session's only
    w.run(model, now=LATER + timedelta(hours=1))  # the later session, read again: its note this time
    assert len(model.of("file")) == 3 and len(model.of("renew")) == 1 and len(w.notes_of(8)) == 2
    [kept] = w.events(kind=now.RENEWAL)
    assert kept.fm["thing"] == "practice/the-sentence" and still in kept.body
    assert str(kept.fm["source"]).startswith(f"said in session {chat_id(8)[:8]} ")


def test_25_a_check_in_gets_no_note_and_its_one_fact_is_an_entry(inner):
    """True today in full: notes aren't written yet, and the fact is filed as it always was."""
    w = inner(3)
    w.run(Model({"working": False, "facts": [fact(3, "I did the breathing this morning.", "Sam did the breathing this morning.")]}))
    assert not w.notes()
    assert [e.fm["title"] for e in w.mine()] == ["Did the breathing this morning."]


def test_26_the_note_is_pushed_and_comes_back_from_a_fresh_clone_with_no_data(inner, monkeypatch):
    w = inner()
    w.chat(1, upto=40)
    w.run(Model(chat1_note()))
    fresh = w["tmp"] / "fresh/inner-work"
    subprocess.run(["git", "clone", "-q", str(w["remote"]), str(fresh)], check=True)
    notes = sorted((fresh / "notes").rglob("*.md")) if (fresh / "notes").exists() else []
    assert len(notes) == 1
    cfg = w["tmp"] / "fresh/config.toml"
    cfg.write_text(f'[domains.{D}]\nrepo = "{fresh}"\npack = "{fresh / ".engram"}"\n')
    monkeypatch.setenv("ENGRAM_CONFIG", str(cfg))
    monkeypatch.setenv("ENGRAM_DATA", str(w["tmp"] / "fresh/data"))
    ingest.record(D)
    assert any(r["ref"].startswith("notes/") for r in search.search("chest tight", [D]))


def test_27_a_themes_history_shows_the_session_once_as_its_note_with_its_entries_under_it(inner):
    from engram import timeline
    w = inner()
    path = w.chat(1, upto=40)
    reply = chat1_note()  # the note names no theme: it's on those of what it states
    reply["facts"] = [
        fact(1, "chest. tight.", "Sam's chest went tight.", answering=answering(1, "chest. tight."), about=["theme/going-quiet"]),
        fact(1, "yes, once a day.", "Sam will practise saying the sentence once a day.", kind="practice",
             entity="say the sentence at dinner", status="started", answering=answering(1, "yes, once a day."),
             origin="insight/quiet-kept-me-safe", about=["theme/going-quiet"])]
    w.run(Model(reply))
    n = one_note(w)
    assert [e.fm.get("entity") for e in w.mine()] == ["say the sentence at dinner"]  # the note states the rest
    [practice] = w.mine()
    assert practice.fm.get("note") == n["fm"]["id"]
    plan = summarize.plan(path, D)
    assert not plan or plan.get("empty")  # no separate summary for those messages
    ingest.refresh_if_stale([D])  # as `engram timeline` does first
    _, got = timeline.chain(D, "going quiet")
    shown = [r for r in got if n["fm"]["id"] in json.dumps(r)]
    assert len(shown) == 1 and practice.id in json.dumps(shown[0])
    assert not [r for r in got if r is not shown[0] and practice.id in json.dumps(r)]


def test_a_note_is_on_the_threads_the_facts_it_states_started(inner):
    from engram import timeline
    w = inner(record=False)
    w.chat(1, upto=40)
    reply = chat1_note()
    reply["facts"] = [fact(1, "young. maybe ten. it's the kitchen in the old house", "The feeling goes back to the old kitchen.",
                           create=[{"kind": "event", "name": "the kitchen in the old house"}])]
    w.run(Model(reply))
    n, event = one_note(w), "event/the-kitchen-in-the-old-house"
    assert event in (n["fm"].get("about") or [])
    ingest.refresh_if_stale([D])
    assert n["fm"]["id"] in json.dumps(timeline.chain(D, "the kitchen in the old house")[1])


def test_a_fact_from_another_sentence_of_a_line_the_note_cites_is_filed_beside_it(inner):
    """The note quotes one sentence of a long message; what he said in its other sentences isn't lost."""
    w = inner(record=False)
    w.chat(1, upto=40)
    reply = chat1_note()  # it cites "young. maybe ten." from this line
    reply["facts"] = [fact(1, "it's the kitchen in the old house", "The feeling goes back to the old kitchen."),
                      fact(1, "maybe ten.", "It feels about ten years old.")]
    out = w.run(Model(reply))
    [kept] = w.mine()
    assert "kitchen" in kept.body and kept.fm.get("note") == one_note(w)["fm"]["id"]
    assert [d["text"] for d in out["dropped"] if "in the note" in d["why"]] == ["“maybe ten.”"]


def test_a_practice_filed_beside_a_note_keeps_its_own_detail(inner):
    """The pack's detail field is the practice's own: the note it was filed beside goes in engram's field, never over it."""
    from datetime import date
    from engram import now as now_mod, pack, store
    w = inner()
    w.chat(1, upto=40)
    detail = pack.load(D).current.detail
    reply = chat1_note()
    reply["facts"] = [fact(1, "yes, once a day.", "Sam will practise saying the sentence once a day.", kind="practice",
                           entity="say the sentence at dinner", status="started", answering=answering(1, "yes, once a day."),
                           origin="insight/quiet-kept-me-safe", **{detail: "once a day, before dinner"})]
    w.run(Model(reply))
    [practice] = w.mine()
    assert practice.fm.get(detail) == "once a day, before dinner" and practice.fm.get("note") == one_note(w)["fm"]["id"]
    assert set(practice.fm) - {detail} <= store.WRITTEN  # every other field is one engram writes: none a pack may name
    line = next(l for l in now_mod.text(w.repo, date(2026, 11, 5)).splitlines() if "say the sentence at dinner" in l)
    assert "once a day, before dinner" in line


@pytest.mark.fast
@pytest.mark.parametrize("name", ["note", "status", "title", "thing", "entity"])
def test_a_pack_detail_named_like_a_field_engram_writes_is_refused(name):
    from engram import pack
    with pytest.raises(ValueError, match=name):
        pack.Current(entity_kind="practice", detail=name)


def test_28_a_correction_to_what_only_a_note_holds_shows_with_it(inner):
    w = inner()
    w.chat(1, upto=40)
    w.run(Model(chat1_note()))
    n = one_note(w)
    w.chat(6, lines=made(6, "2026-11-12T04:00:00", [
        ("O", "about those dinners I brought last week: it was my uncle, not my dad, who started in on my job."),
        ("G", "Thank you, your uncle then.")]))
    w.run(Model({"facts": [{"line": 1, "quote": "it was my uncle, not my dad", "text": "It was Sam's uncle, not his dad.",
                            "date": "not-sure", "kind": "observation", "corrects": n["fm"]["id"]}]}),
          now=LATER + timedelta(days=1))
    hits = [r for r in search.search("the thing with my dad", [D]) if r["ref"].startswith("notes/")]
    assert hits and "uncle" in json.dumps(hits[0])


def test_29_the_note_is_dated_the_sessions_first_day_in_the_owners_zone(inner):
    w = inner()
    w.chat(1, upto=40)  # it starts at 03:00 UTC on the 4th: 7 pm on the 3rd in US Pacific
    w.run(Model(chat1_note()))
    assert str(one_note(w)["fm"]["date"]) == "2026-11-03"


def test_30_an_exercise_longer_than_a_line_is_kept_by_its_opening_words_as_the_guides(inner):
    w = inner()
    w.chat(1, upto=40)
    w.run(Model(chat1_note()))
    [line] = [l for l in one_note(w)["sections"]["what was done"].splitlines() if l.strip()]
    assert "guide" in line and "Here is the exercise. Close your eyes" in line
    assert "we'll talk instead" not in line  # cut to the line's length, the rest a line of the chat away


def test_an_offer_he_answered_later_in_the_session_is_not_where_he_stopped(inner):
    """"Where you stopped" takes what the guide offered that he didn't answer: one he took up after is left out."""
    w = inner()
    w.chat(1, upto=40)
    reply = chat1_note()
    reply["note"]["sections"]["where you stopped"].append(guide(1, "Would it help to practise it once a day until then, out loud?"))
    out = w.run(Model(reply))
    stopped = one_note(w)["sections"]["where you stopped"]
    assert "practise it once a day" not in stopped
    assert "Next time we can start from the sentence" in stopped  # nothing of his came after this one
    assert [d for d in out["dropped"] if d.get("line") == line_of(1, "Would it help to practise")]


def test_a_line_of_the_owners_is_kept_whole_however_long(inner):
    """Only the guide's lines and the question beside a reply are cut to `line_words`: his words are his, of any length."""
    text = (SAMPLE / ".engram/engram.toml").read_text()
    w = inner(toml=text.replace("line_words = 40", "line_words = 3"))
    w.chat(1, upto=40)
    w.run(Model(chat1_note()))
    n = one_note(w)
    assert "“maybe quiet isn't the only way to be safe with him.”" in n["sections"]["what you found"]
    assert "“I want to try saying it at sunday dinner.”" in n["sections"]["where you stopped"]
    [done] = [l for l in n["sections"]["what was done"].splitlines() if l.strip()]
    assert done.endswith("“Here is the …”")  # the guide's, cut


def test_31_a_pack_with_no_note_settings_writes_nothing_and_leaves_the_summaries(inner):
    """True today: no repo has note settings engram reads."""
    text = (SAMPLE / ".engram/engram.toml").read_text()
    w = inner(toml=text[:text.index("[notes]")] + text[text.index("[threads]"):], pack_tail='pack.prompts.pop("note")')
    summaries = summarize.store_dir(D)
    before = sorted((p.name, p.read_bytes()) for p in summaries.glob("*.json")) if summaries.exists() else []
    w.chat(1, upto=40)
    w.run(Model(chat1_note()))
    assert not (w.repo / "notes").exists()
    assert (sorted((p.name, p.read_bytes()) for p in summaries.glob("*.json")) if summaries.exists() else []) == before


def test_a_committed_note_is_never_rewritten(inner):
    """The record's pre-commit refuses an edit to a note, as to an entry."""
    from engram import lint
    w = inner()
    w.chat(1, upto=40)
    w.run(Model(chat1_note()))
    n = one_note(w)
    n["path"].write_text(n["text"].replace("chest. tight.", "chest. loose."))
    subprocess.run(["git", "-C", str(w.repo), "add", "-A"], check=True)
    assert [b.split("\t")[0] for b in lint.staged_event_violations(w.repo)] == ["M"]


def test_a_line_the_filer_leaves_out_is_told_in_the_run_with_its_reason(inner):
    """Where the pack asks the filer to account for each of his lines (M6: talk about the tools isn't his record),
    what it leaves out is a row of the run's `dropped`."""
    w = inner()
    w.chat(1, upto=4)
    out = w.run(Model({"working": False, "left": [{"line": 1, "why": "tools"}]}))
    assert [d for d in out["dropped"] if d["line"] == 1 and d["why"] == "left out by the filer: tools"]


def test_a_note_with_bad_front_matter_is_named_once_and_the_rest_of_the_area_still_refreshes(inner, capsys):
    from engram.cli import main
    w = inner()
    w.chat(1, upto=40)
    w.run(Model(chat1_note()))
    bad = w.repo / "notes/2026/01/20260110-090000-note-beef.md"
    bad.parent.mkdir(parents=True, exist_ok=True)
    bad.write_text("---\nid: 20260110-090000-note-beef\nabout: [theme/going-quiet\n---\n# A hand edit gone wrong\n")
    out = ingest.record(D)
    assert " failed" not in out and "ways in" in out and "summaries" in out
    assert any(r["ref"].startswith("notes/") for r in search.search("chest tight", [D]))  # the good note still found
    capsys.readouterr()
    health(main)
    told = [l for l in capsys.readouterr().out.splitlines() if "error" in l.lower()]
    assert len(told) == 1 and "notes/2026/01/20260110-090000-note-beef.md" in told[0]


def test_a_session_its_note_holds_is_filed_before_the_summaries_run_so_it_is_never_summarized(inner, monkeypatch):
    w = inner()
    path = w.chat(1, upto=40)
    os.utime(path, (path.stat().st_mtime - 3 * 3600,) * 2)  # idle long enough to be summarized
    read = []
    monkeypatch.setattr(summarize, "_claude", lambda prompt, model: read.append(prompt) or ("{}", 0.0))
    hourly.run(ask=Model(chat1_note()), now=LATER)
    assert one_note(w) and not read  # paid for once, as its note


def test_a_session_in_a_repo_whose_pause_is_over_two_hours_is_never_summarized_before_its_note(inner, monkeypatch):
    from engram import capture
    w = inner(toml=(SAMPLE / ".engram/engram.toml").read_text().replace("pause = 20", "pause = 180"))
    path = w.chat(1, upto=40)
    read = []
    monkeypatch.setattr(summarize, "_claude", lambda prompt, model: read.append(prompt) or ("{}", 0.0))
    for idle in (2.5, 3.5):  # one hourly run inside the summaries' two hours to the pause's three, one past both
        os.utime(path, (time.time() - idle * 3600,) * 2)
        hourly.run(ask=Model(chat1_note()), now=capture.last_message(path) + timedelta(hours=idle))
        assert not read, idle
    assert one_note(w)  # paid for once, as its note


def test_a_session_whose_note_is_refused_once_is_not_summarized_until_a_later_run_files_it(inner, monkeypatch):
    w = inner()
    path = w.chat(1, upto=40)
    os.utime(path, (path.stat().st_mtime - 3 * 3600,) * 2)  # idle long enough to be summarized
    read = []
    monkeypatch.setattr(summarize, "_claude", lambda prompt, model: read.append(prompt) or ("{}", 0.0))
    made_up = {**said(1, "chest. tight."), "quote": "words he never typed"}  # a line in no one's words refuses the note
    hourly.run(ask=Model(note(what_you_brought=[made_up])), now=LATER)
    assert not w.notes() and not read  # refused once: the next run asks for its note again
    hourly.run(ask=Model(chat1_note()), now=LATER)
    assert one_note(w) and not read  # paid for once, as its note


def test_a_session_cleaned_up_from_this_box_whose_note_is_refused_is_asked_for_its_note_again(inner, request):
    from engram import config
    from engram.sources import sessions
    w = inner()
    second_box = request.getfixturevalue("second_box")  # once the record's config is written
    path = w.chat(1, upto=40)
    sessions.ingest(config.load())  # this box sees it
    copy = second_box / path.relative_to(path.parents[1])
    copy.parent.mkdir(parents=True)
    copy.write_bytes(path.read_bytes())
    path.unlink()  # cleaned up: the filer reads the daily copy's mirror
    made_up = {**said(1, "chest. tight."), "quote": "words he never typed"}  # a line in no one's words refuses the note
    hourly.run(ask=Model(note(what_you_brought=[made_up])), summaries=False, now=LATER)
    assert not w.notes()
    hourly.run(ask=Model(chat1_note()), summaries=False, now=LATER)
    assert one_note(w)  # its mark stayed before it, so it was asked again


def noted_whole_then_cleaned_up(inner, request, monkeypatch):
    """Chat 1 noted whole while on this box, its summaries' calls kept in `read`, then cleaned up with the second box
    holding its copy."""
    w = inner()
    second_box = request.getfixturevalue("second_box")  # once the record's config is written
    path = w.chat(1, upto=40)
    os.utime(path, (path.stat().st_mtime - 3 * 3600,) * 2)  # idle long enough to be summarized
    read, model = [], Model(chat1_note())
    monkeypatch.setattr(summarize, "_claude", lambda prompt, m: read.append(prompt) or ("{}", 0.0))
    hourly.run(ask=model, now=LATER)
    assert one_note(w) and not read  # its note stands for the whole chat
    copy = second_box / path.relative_to(path.parents[1])
    copy.parent.mkdir(parents=True)
    copy.write_bytes(path.read_bytes())
    path.unlink()  # cleaned up: only the summaries would read it again
    return path, model, read


def test_a_chat_its_notes_cover_whole_cleaned_up_from_this_box_is_fetched_from_the_second_box_once(inner, env, request,
                                                                                                  monkeypatch):
    path, model, read = noted_whole_then_cleaned_up(inner, request, monkeypatch)
    for _ in range(3):
        assert hourly.run(ask=model, now=LATER)["error"] is None
    assert len((env["tmp"] / "ssh.log").read_text().splitlines()) == 1 and not read


def test_a_refiled_chat_its_notes_cover_whole_cleaned_up_from_this_box_is_read_again_after_engram_summarize(
        inner, request, monkeypatch):
    from engram import capture, cli
    path, model, read = noted_whole_then_cleaned_up(inner, request, monkeypatch)
    hourly.run(ask=model, now=LATER)  # its summary finds none of the owner's turns left to read
    capture.refile([path.stem])
    cli.main(["summarize"])  # before the next run: the same
    hourly.run(ask=model, now=LATER)
    assert len(model.of("file")) == 2 and not read  # the filer read it again, as the owner asked
    with contextlib.closing(capture.db()) as c:
        assert c.execute("SELECT bytes FROM filed WHERE session = ?", (path.stem,)).fetchone()[0] > 0
