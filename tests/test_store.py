import contextlib
import errno
import json
import os
import re
import subprocess
import textwrap
from pathlib import Path

import pytest

from conftest import git, make_repo, write_pack
from engram import dates, frontmatter, lint
from engram.store import Store, event_id

LOG = textwrap.dedent("""\
    # Example — Treatment Log

    ## Background
    Why it matters, 2026-01-01 mentioned in prose.

    ## Procedure Log

    ### 2026-03-01 — First session

    - went well
    - mild soreness

    ### 2026-03-01 — Same day, second note
    - written after the first

    ### 2026-02-10 (approx; reported 2026-02-20) — Filed out of order
    - earlier date

    ## Symptom Log

    ### 2026-03-05 — Soreness gone
    - after 4 days
    """)
ENTRIES = [  # the log's dated entries, as written: heading, run, kind, body
    ("### 2026-03-01 — First session", "Procedure Log", "procedure", "\n- went well\n- mild soreness"),
    ("### 2026-03-01 — Same day, second note", "Procedure Log", "procedure", "- written after the first"),
    ("### 2026-02-10 (approx; reported 2026-02-20) — Filed out of order", "Procedure Log", "procedure", "- earlier date"),
    ("### 2026-03-05 — Soreness gone", "Symptom Log", "symptom", "- after 4 days"),
]


def file_log(st: Store) -> list[str]:
    """The example log as a page, and each of its entries as an event; their ids, in the order written."""
    (st.root / "logs/example.md").write_text(LOG)
    out = []
    for n, (heading, run, kind, body) in enumerate(ENTRIES):
        day = heading.split()[1]
        out.append(st.add({"title": heading.split(" — ")[1], "date": day, "heading": heading, "recorded": f"2026-10-21T12:00:0{n}-07:00",
                           "kind": kind, "about": ["series/example"], "run": run, "level": "3", "source": f"migrated logs/example.md:{n + 1}"},
                          body).id)
    return out


@pytest.fixture
def repo(tmp_path):
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs/example.md").write_text(LOG)
    (tmp_path / ".engram").mkdir(exist_ok=True)
    (tmp_path / ".engram/engram.toml").write_text('[domain]\nname = "medical"\ncommit = "none"\n')
    return tmp_path


@pytest.mark.fast
def test_events_are_append_only_and_ids_are_stable(repo):
    st = Store(repo)
    fm = {"kind": "symptom", "date": "2026-03-05", "recorded": "2026-03-05T10:00:00-07:00", "about": ["story/x"]}
    e = st.add(fm, "- body")
    assert e.id.startswith("20260305-100000-symptom-") and e.path == f"events/2026/03/{e.id}.md"
    with pytest.raises(FileExistsError):
        st.add(fm, "- body")
    assert event_id("2026-03-05T10:00:00-07:00", "symptom", "a") != event_id("2026-03-05T10:00:00-07:00", "symptom", "b")
    assert Store(repo).events(about="story/x")[0].body.strip() == "- body"


def test_engram_add_commits_one_event(repo, monkeypatch, capsys):
    import io
    import subprocess
    from engram.cli import main
    from conftest import git
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.email", "t@x")
    git(repo, "config", "user.name", "t")
    (repo / ".engram").mkdir(exist_ok=True)
    (repo / ".engram/engram.toml").write_text('[domain]\nname = "medical"\ncommit = "per-write"\n[about]\nprefixes = ["series", "story"]\n')
    file_log(Store(repo))
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "migrated")
    monkeypatch.setattr("sys.stdin", io.StringIO("- woke locked, ~30° left rotation\n"))
    main(["add", "--kind", "symptom", "--date", "2026-03-06", "--reported", "2026-03-07", "--about", "series/example,story/knee",
          "--by", "sam", "--title", "Knee locked", "--repo", str(repo)])
    assert "added" in capsys.readouterr().out
    log = git(repo, "log", "--name-only", "--format=%s", "-1")
    assert log.startswith("engram: symptom 2026-03-06") and "events/2026/" in log
    assert git(repo, "status", "--porcelain").strip() == ""
    main(["add", "--kind", "observation", "--date", "1990-06-15", "--title", "Born", "--by", "sam", "--landmark", "birth",
          "--repo", str(repo)])  # a made-up birth date
    from engram import capture
    assert capture.landmarks(Store(repo)) == {"birth": "1990-06-15"}
    from datetime import date
    born = next(e.id for e in Store(repo).events() if e.fm.get("landmark"))
    main(["add", "--kind", "observation", "--date", "1990-07-15", "--title", "Born", "--by", "sam", "--landmark", "birth",
          "--supersedes", born, "--repo", str(repo)])  # a correction the chain reads re-dates the slug
    assert capture.landmarks(Store(repo)) == {"birth": "1990-07-15"}
    link = next(e for e in Store(repo).events(kind="link") if e.fm.get("to") == born)  # filed as `engram link` files it
    assert (link.fm["rel"], link.body, link.fm["date"]) == ("supersedes", "corrected", date.today().isoformat())
    with pytest.raises(SystemExit):
        main(["add", "--kind", "symptom", "--date", "March", "--repo", str(repo)])
    with pytest.raises(SystemExit):
        main(["add", "--kind", "symptom", "--date", "2026-03-06", "--about", "nowhere/x", "--repo", str(repo)])


@pytest.mark.fast
def test_a_malformed_entry_or_link_line_names_itself(repo):
    st = Store(repo)
    st.add({"title": "fine", "date": "2026-03-01", "kind": "symptom"}, "")
    bad = repo / "events/2026/03/20260301-000000-symptom-0000.md"
    bad.parent.mkdir(parents=True, exist_ok=True)
    for text in ("---\ntitle: [unclosed\n---\n", "---\ntitle: caf\xe9\n---\n"):  # bad YAML, or not UTF-8
        bad.write_bytes(text.encode("latin-1"))
        with pytest.raises(ValueError, match="events/2026/03/20260301-000000-symptom-0000.md: "):
            Store(repo).events()
    for text in ("no front matter\n", "---\ntitle: never closed\n"):  # a file under events/ that isn't an entry never vanishes
        bad.write_text(text)
        with pytest.raises(ValueError, match="events/2026/03/20260301-000000-symptom-0000.md: "):
            Store(repo).events()
    bad.unlink()
    (repo / "events/files").mkdir()
    (repo / "events/files/0a1b.md").write_text("# a handed-over page, kept beside its source entry\n")
    assert [e.fm["title"] for e in Store(repo).events()] == ["fine"]
    for line in ("{not json", '{"kind": "link"}', "[1]"):  # not JSON, no id, not an object
        (repo / "events/links.jsonl").write_text('{"id": "a", "kind": "link"}\n' + line + "\n")
        with pytest.raises(ValueError, match="events/links.jsonl:2: "):
            Store(repo).events()


@pytest.mark.fast
def test_an_entry_whose_closing_dashes_end_the_file_without_a_newline_is_in_the_record(repo):
    p = repo / "events/2026/03/20260302-000000-symptom-0000.md"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("---\nid: knee-cleared\ntitle: Knee cleared\ndate: 2026-03-02\nkind: symptom\n---")  # an editor dropped it
    assert [(e.id, e.fm["title"], e.body) for e in Store(repo).events()] == [("knee-cleared", "Knee cleared", "")]


@pytest.mark.fast
def test_a_hit_arrives_with_its_story_neighbours(repo, env):
    from engram import config, search
    from engram.cli import main
    first, _, _, gone = file_log(Store(repo))
    st = Store(repo)
    for e in st.events():
        e.fm["ref"] = {first: "logs/example.md#2026-03-01 — First session",
                       gone: "logs/example.md#2026-03-05 — Soreness gone"}.get(e.id, "")
    st.add({"title": "led to", "date": "2026-03-05", "recorded": "2026-10-21T12:00:01-07:00", "kind": "link",
            "about": ["story/ankle"], "from": first, "to": gone, "family": "timeline", "rel": "led-to"}, "")
    from engram.store import render_event
    for e in st.events():
        if e.fm.get("ref"):
            (repo / e.path).write_text(render_event(e.fm, e.body))
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    env["set_repo"]("medical", repo)
    main(["ingest", "--repo", "medical"])
    hits = search.search("First session", ["medical"], limit=3)
    top = next(h for h in hits if h["ref"] == "logs/example.md#2026-03-01 — First session")
    assert top["surroundings"][0]["ref"] == "logs/example.md#2026-03-05 — Soreness gone"
    assert top["surroundings"][0]["rel"] == "led to" and top["surroundings"][0]["story"] == "ankle"


@pytest.mark.fast
def test_a_search_naming_an_impossible_day_reads_it_as_no_date(repo, env):
    from engram import search
    from engram.cli import main
    file_log(Store(repo))
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    env["set_repo"]("medical", repo)
    main(["ingest", "--repo", "medical"])
    assert search.search("soreness gone on 2026-02-30", ["medical"], limit=3)


@pytest.mark.fast
def test_links_reach_theory_sections_and_the_query_picks_among_them(repo, env, capsys):
    from engram import search
    from engram.cli import main
    (repo / "evidence").mkdir()
    (repo / "evidence/D01-soreness.md").write_text("# D01 — Soreness\n\n## Observation\nSoreness after every session.\n\n"
                                                  "## Mechanism\nJoint guarding after the fitting, settling in days.\n")
    (repo / ".engram/engram.toml").write_text((repo / ".engram/engram.toml").read_text() + '[nodes]\ndiscovery = "evidence/{id}-*"\n')
    first = file_log(Store(repo))[0]
    st = Store(repo)
    for e in st.events():
        if e.id == first:
            e.fm["ref"] = "logs/example.md#2026-03-01 — First session"
            from engram.store import render_event
            (repo / e.path).write_text(render_event(e.fm, e.body))
    st = Store(repo)
    st.add({"title": "strengthens", "date": "2026-03-01", "recorded": "2026-10-21T12:00:01-07:00", "kind": "link",
            "about": ["discovery/D01"], "from": first, "to": "discovery/D01", "family": "evidence", "rel": "strengthens"}, "")
    st.add({"title": "outdates", "date": "2026-03-01", "recorded": "2026-10-21T12:00:02-07:00", "kind": "link", "about": [],
            "from": first, "to": "evidence/D01-soreness.md#Observation", "family": "evidence", "rel": "supersedes"}, "- note")
    st.add({"title": "disagrees", "date": "2026-03-05", "recorded": "2026-10-21T12:00:03-07:00", "kind": "link", "about": [],
            "from": "logs/example.md#2026-03-05 — Soreness gone", "to": "evidence/D01-soreness.md#Mechanism", "family": "evidence",
            "rel": "disagrees"}, "- how long it lasted: “after 4 days” against “settling in days”")
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    env["set_repo"]("medical", repo)
    main(["ingest", "--repo", "medical"])
    from engram.paths import index_path
    for a, b in [("logs/example.md#2026-03-05 — Soreness gone", "evidence/D01-soreness.md#Mechanism"),
                 ("evidence/D01-soreness.md#Mechanism", "logs/example.md#2026-03-05 — Soreness gone")]:
        side = {"ref": a}
        search._surround(index_path("medical"), [side], "anything")
        assert side["surroundings"][0]["rel"] == "disagrees with" and side["surroundings"][0]["ref"] == b  # at both ends
        assert "against" in side["surroundings"][0]["title"]
    flagged = {"ref": "evidence/D01-soreness.md#Observation"}
    search._surround(index_path("medical"), [flagged], "anything")
    assert flagged["surroundings"][0]["rel"] == "outdated by"  # a flag always shows, first
    assert flagged["surroundings"][0]["ref"] == "logs/example.md#2026-03-01 — First session"
    top = {"ref": "logs/example.md#2026-03-01 — First session"}
    search._surround(index_path("medical"), [top], "why the guarding")
    assert [n["rel"] for n in top["surroundings"]][:2] == ["outdates", "bears on"]  # the flag shows at its other end too
    assert top["surroundings"][1] == {"rel": "bears on", "ref": "evidence/D01-soreness.md#Mechanism", "story": "",
                                      "title": "evidence/D01-soreness.md › D01 — Soreness › Mechanism"}
    capsys.readouterr()
    main(["show", "../evidence/D01-soreness.md#mechanism"])  # a page's link: relative, with GitHub's anchor
    assert "Joint guarding" in capsys.readouterr().out
    main(["show", "evidence/D01-soreness.md"])
    out = capsys.readouterr().out  # a bare file opens whole, each section with its ref
    assert "[ref: evidence/D01-soreness.md#Observation]\n## Observation\nSoreness after every session." in out
    assert "[ref: evidence/D01-soreness.md#Mechanism]\n## Mechanism\nJoint guarding" in out


@pytest.mark.fast
def test_show_opens_a_document_whole_within_the_window_else_lists_its_sections(env, tmp_path, capsys, monkeypatch):
    import shutil
    from conftest import make_repo
    from engram import cli
    from engram.cli import main
    garden = tmp_path / "garden"
    shutil.copytree(Path(__file__).resolve().parents[1] / "examples/notes", garden)  # ingest never writes into the checkout's copy
    make_repo(garden, {"garden/long.md": "# Long\n" + "".join(f"\n## Part {i}\n" + "Mulch. " * 1500 + "\n" for i in range(3))})
    env["set_repo"]("garden", garden)
    main(["ingest", "--repo", "garden"])
    capsys.readouterr()
    main(["show", "garden/beds.md", "--repo", "garden"])
    out = beds = capsys.readouterr().out
    assert out.startswith("garden/beds.md\nref: garden/beds.md\n")
    assert "[ref: garden/beds.md#North bed]\n## North bed\nTomatoes since 2026-04-12" in out
    assert "[ref: garden/beds.md#South bed]\n## South bed\nHerbs; the basil bolted" in out
    main(["show", "garden/long.md", "--repo", "garden"])  # three sections of 10,500 characters: past the window
    out = capsys.readouterr().out
    assert "Mulch." not in out
    assert out.startswith("'garden/long.md' is past the 28,500 characters show prints whole; its sections:\n")
    assert "- Part 0\n  ref: garden/long.md#Part 0" in out and "  ref: garden/long.md#Part 2" in out
    assert out.count("- Part 0") == 1 and "@" not in out  # a section cut into chunks is listed once, whole
    from engram.labels import nid
    main(["show", nid("garden/long.md"), "--repo", "garden"])  # by the short name a timeline row gives it
    assert "Mulch." not in capsys.readouterr().out
    monkeypatch.setattr(cli, "_room", lambda: len(beds) - 1)  # what's printed counts, not only the body
    main(["show", "garden/beds.md", "--repo", "garden"])
    assert "past the" in capsys.readouterr().out
    monkeypatch.setattr(cli, "_room", lambda: 10)
    main(["show", "20260928-090030-harvest-42d9", "--repo", "garden"])  # an entry has no sections to list: it prints
    assert "ref: 20260928-090030-harvest-42d9" in capsys.readouterr().out


def test_show_prints_whole_what_a_timeline_would_print_whole_in_the_same_repo(env, tmp_path, capsys, monkeypatch):
    import shutil
    from conftest import make_repo
    from engram.cli import main
    garden = tmp_path / "garden"
    shutil.copytree(Path(__file__).resolve().parents[1] / "examples/notes", garden)
    make_repo(garden, {"garden/long.md": "# Long\n" + "".join(f"\n## Part {i}\n" + "Mulch. " * 1500 + "\n" for i in range(3)),
                       ".claude/settings.json": '{"bashOutputMaxChars": 100000}'})  # the window setup widens
    env["set_repo"]("garden", garden)
    monkeypatch.chdir(garden)
    main(["ingest"])
    capsys.readouterr()
    main(["show", "garden/long.md"])  # 31,500 characters: past Claude Code's default, inside this repo's window
    out = capsys.readouterr().out
    assert out.count("Mulch.") == 4500 and "its sections" not in out



def test_timeline_rows_say_what_they_are_and_drop_columns_empty_in_every_row(env, tmp_path, capsys, monkeypatch):
    import shutil
    from conftest import make_repo
    from engram import timeline
    from engram.cli import main
    garden = tmp_path / "garden"
    shutil.copytree(Path(__file__).resolve().parents[1] / "examples/notes", garden)  # ingest never writes into the checkout's copy
    link = {"id": "20260929-090000-link-c0c0", "date": "2026-09-29", "recorded": "2026-09-29T09:00:00-07:00", "kind": "link",
            "author": "sam", "from": "20260928-090030-harvest-42d9", "to": "garden/compost.md#Heap", "family": "timeline", "rel": "led-to"}
    (garden / "events/links.jsonl").write_text((garden / "events/links.jsonl").read_text() + json.dumps(link) + "\n")
    make_repo(garden, {"garden/compost.md": "# Compost\n\n## Heap\nTurned the heap; the worms are back.\n"})  # on no story
    env["set_repo"]("garden", garden)
    main(["ingest", "--repo", "garden"])
    monkeypatch.setattr(timeline, "SEEDS", 4)  # the four records the question's words match; this small record would fill 20
    _, rows = timeline.chain("garden", [], "what happened with the north bed this season?")
    on = {r["_ref"]: r["on"] for r in rows}
    assert on["garden/beds.md#North bed"] == "search match"  # the search found it
    assert on["garden/compost.md#Heap"] == "linked to a row"  # only the harvest's led-to brought it
    capsys.readouterr()
    main(["timeline", "north-bed", "--repo", "garden"])
    assert capsys.readouterr().out.splitlines()[1] == "n\tdate\twho\tkind\twhat\tid"  # no milestone, no after: empty in every row
    main(["timeline", "what happened with the north bed this season?", "--repo", "garden"])
    assert capsys.readouterr().out.splitlines()[1] == "n\tdate\ton\twho\tkind\twhat\tid\tafter"
    import contextlib
    from engram.index import open_index
    from engram.paths import index_path
    with contextlib.closing(open_index(index_path("garden"))) as idx:
        idx.record_error("repo-sections", "boom")
    main(["timeline", "north-bed", "--repo", "garden"])
    assert json.loads(capsys.readouterr().out.splitlines()[0])["errors in"] == "repo-sections"  # a read that failed is said
    assert timeline.render({"records": 0}, [], "tsv") == '{"records":0}'  # no rows, no column line
    with pytest.raises(SystemExit):
        main(["timeline", "--help"])
    assert "name  " in (h := capsys.readouterr().out) and "free text" in h.split("name  ", 1)[1].split("\n", 1)[0]

@pytest.mark.fast
def test_a_timeline_past_the_window_folds_the_day_to_day_runs_of_the_stories_the_search_picked():
    from engram import timeline
    rows = [{"n": i, "_ref": f"r{i}", "date": f"2026-01-{i:02}", "on": "knee", "kind": "symptom", "what": "ached " * 12,
             **({"milestone": 1} if i in (1, 6, 12) else {"_fold": True})} for i in range(1, 13)]
    theory = [{"theory": "D1", "status": "open", "what": "posture drives it", "id": "abc234", "_refs": []}]
    header = {"chain": "knee", "records": 12}
    assert timeline.fit(header, rows + theory, 10_000, "tsv") == (header, rows + theory)  # it fits: as it is
    h, out = timeline.fit(header, rows + theory, 900, "tsv")
    assert [r.get("n", r.get("theory")) for r in out] == [1, "2-5", 6, "7-11", 12, "D1"]  # milestones and the theory stay
    assert out[1] == {"n": "2-5", "_refs": [], "date": "2026-01-02 to 2026-01-05", "on": "knee", "what": "4 day-to-day rows: 4 symptom"}
    assert h["folded"].startswith("9 day-to-day rows") and len(timeline.render(h, out, "tsv")) < 900
    assert all(json.loads(l) for l in timeline.render(h, out, "jsonl").splitlines())
    named = [{k: v for k, v in r.items() if k != "_fold"} for r in rows]  # a chain the caller named has nothing to fold
    assert timeline.fit(header, named, 900, "tsv") == (header, named)
    # a row another row follows on, or the theory holds against itself, is never folded out of sight
    rows[5]["after"], theory[0]["against"] = [3], [9]
    _, out = timeline.fit(header, rows + theory, 900, "tsv")
    assert [r.get("n", r.get("theory")) for r in out] == [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, "D1"]  # no run of three is left
    rows[5].pop("after")
    _, out = timeline.fit(header, rows + theory, 900, "tsv")
    assert [r.get("n", r.get("theory")) for r in out] == [1, "2-5", 6, 7, 8, 9, 10, 11, 12, "D1"]
    short = [{"n": i, "_ref": f"r{i}", "what": "x", "_fold": True} for i in range(1, 4)]  # folding these would print more, not less
    assert timeline.fit({}, short, 5, "tsv") == ({}, short)


@pytest.mark.fast
def test_a_whole_section_matches_any_of_its_chunks():
    from engram.evalset import matches
    assert matches("evidence/_staging.md#P-x@2", "evidence/_staging.md#P-x")
    assert not matches("evidence/_staging.md#P-x@2", "evidence/_staging.md#P-x@1")


@pytest.mark.fast
def test_a_lens_weighs_records_by_kind(repo, env, capsys):
    from engram import search
    from engram.cli import main
    (repo / ".engram/engram.toml").write_text((repo / ".engram/engram.toml").read_text() + '[lenses.milestones]\nabout = "turning points"\n'
                                      'for = "how it went"\n[lenses.milestones.weights]\nday-to-day = 0.1\n"node:story" = 2.0\n'
                                      '"by:clinician" = 3.0\n"file:logs/*" = 0.5\n')
    env["set_repo"]("medical", repo)
    w = search.lenses("medical")["milestones"].weights
    f = search.lens_factor
    assert f({"ref": "logs/a.md#x", "node": "symptom", "milestone": 0}, w) == 0.1 * 0.5
    assert f({"ref": "stories/a.md#x", "node": "story", "milestone": 1}, w) == 2.0
    assert f({"ref": "consults/a.md#x", "node": "visit", "milestone": 1, "author": "clinician:x (doctor)"}, w) == 3.0
    assert f({"ref": "reference/a.md#x"}, w) == 1.0  # a record on no story isn't day-to-day
    main(["lenses", "--repo", "medical"])
    assert "milestones [medical]: turning points" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        main(["search", "soreness", "--repo", "medical", "--lens", "nowhere"])


def test_a_timeline_is_a_storys_records_in_time_order_cleaned_for_reading(repo, env, capsys, monkeypatch):
    import json as _json
    from engram import timeline, usage
    from engram.cli import main
    (repo / "events").mkdir(exist_ok=True)
    rows = [{"ref": "logs/example.md#2026-03-05 — Soreness gone", "node": "symptom", "by": "sam", "stories": ["ankle"]},
            {"ref": "logs/example.md#2026-03-01 — First session", "node": "procedure", "milestone": True, "by": "clinician:Dr. A (PT)",
             "stories": ["ankle"]},
            {"ref": "logs/example.md#Background", "node": "interpretation", "by": "with-claude", "stories": ["ankle"]}]
    (repo / "events/_nodes.jsonl").write_text("".join(_json.dumps(r) + "\n" for r in rows))
    Store(repo).add({"title": "led to", "date": "2026-03-05", "recorded": "2026-10-21T12:00:01-07:00", "kind": "link",
                     "about": ["story/ankle"], "from": rows[1]["ref"], "to": rows[0]["ref"], "family": "timeline", "rel": "led-to"}, "")
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    env["set_repo"]("medical", repo)
    main(["ingest", "--repo", "medical"])
    assert timeline.names("medical")["stories"] == ["ankle"]
    header, chain = timeline.chain("medical", "ankle")
    assert [r["_ref"] for r in chain] == [rows[1]["ref"], rows[0]["ref"], rows[2]["ref"]]  # dated first, the standing analysis after
    first = chain[0]
    assert {k: first[k] for k in ("n", "date", "who", "kind", "milestone", "what")} == {
        "n": 1, "date": "2026-03-01", "who": "Dr. A (PT)?", "kind": "procedure", "milestone": 1, "what": "example › First session"}
    assert re.fullmatch(r"[a-z2-9]{6}", first["id"])  # a short name, not the file path and heading
    assert chain[1]["after"] == [1] and chain[1]["who"] == "me"
    assert header["records"] == 3 and header["undated after"] == 2 and "me = Sam" in header["key"]
    capsys.readouterr()
    main(["show", first["id"], "--repo", "medical"])
    out = capsys.readouterr().out
    assert "First session" in out and "by: Dr. A (PT)?" in out and "who: me = Sam" in out  # the timeline's label, with its key
    main(["search", "soreness gone", "--repo", "medical"])
    out = capsys.readouterr().out
    assert "by: me" in out and "Sam" not in out.replace("who: me = Sam", "") and out.count("who: me = Sam") == 1
    monkeypatch.setenv("ENGRAM_TAG", "tl-test")
    main(["timeline", "ankle", "--repo", "medical", "--format", "tsv"])
    out = capsys.readouterr().out.splitlines()
    assert out[1].startswith("n\tdate\twho") and "_ref" not in out[1] and len(out) == 5
    assert {r["ref"] for s in usage.searches("medical", "tl-test") for r in s["results"]} == {r["ref"] for r in rows}
    (repo / ".engram/engram.toml").write_text((repo / ".engram/engram.toml").read_text() + '[people.a]\nname = "Dr. A"\naliases = ["Dr. A (PT)"]\n')
    assert timeline.chain("medical", "ankle")[1][0]["who"] == "Dr. A"  # on the people list: one name everywhere
    from engram import config, labels
    assert labels.who("clinician:Dr. A (sports medicine)", labels.people(config.Record(people={"a": config.Person(name="Dr. A", say=("Dr. A",))}))) == "Dr. A"
    header, merged = timeline.chain("medical", [], "soreness after the first session")  # free text picks the story
    assert header["chain"] == "ankle" and "picked from" in header
    lane = [r for r in merged if r["on"] == "ankle"]
    assert [r["_ref"] for r in lane] == [r["_ref"] for r in chain] and lane[1]["after"] == [lane[0]["n"]]
    assert {r["on"] for r in merged} - {"ankle"} <= {"search match"}  # the search's own hits off the story, marked
    main(["timeline", "why", "is", "my", "ankle", "sore", "--repo", "medical", "--format", "tsv"])
    assert "\ton\t" in capsys.readouterr().out.splitlines()[1]


def test_a_timeline_across_domains_answers_from_each_with_stories_under_its_name(env, tmp_path, capsys, monkeypatch):
    from engram.cli import main

    def record(name: str, story_on: str | None) -> Path:
        root = tmp_path / name
        (root / "logs").mkdir(parents=True)
        (root / "logs/example.md").write_text(LOG)
        (root / ".engram").mkdir()
        (root / ".engram/engram.toml").write_text(f'[domain]\nname = "{name}"\ncommit = "none"\n')
        if story_on:
            (root / "events").mkdir()
            (root / "events/_nodes.jsonl").write_text(json.dumps(
                {"ref": f"logs/example.md#{story_on}", "node": "symptom", "by": "sam", "stories": ["ankle"]}) + "\n")
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        env["set_repo"](name, root)
        main(["ingest", "--repo", name])
        return root

    record("medical", "2026-03-01 — First session")
    record("clinic", "2026-03-05 — Soreness gone")
    monkeypatch.chdir(record("blog", None))
    capsys.readouterr()
    for scope in ("blog,medical", "medical,blog"):  # the one with stories answers, in either order
        main(["timeline", "ankle", "--repo", scope])
        out = capsys.readouterr().out
        assert out.startswith('{"domain":"medical",') and "First session" in out and '"blog"' not in out
    main(["timeline", "ankle", "--repo", "medical,clinic"])  # both with stories: both answer, each under its name
    out = capsys.readouterr().out
    assert out.index('{"domain":"medical",') < out.index("First session") < out.index('{"domain":"clinic",') < out.index("Soreness gone")
    main(["timeline", "ankle", "--repo", "medical,clinic", "--format", "jsonl"])  # still JSON lines, every one
    assert all(json.loads(l) for l in capsys.readouterr().out.splitlines())
    with pytest.raises(SystemExit, match="no stories here"):
        main(["timeline", "ankle", "--repo", "blog"])


@pytest.mark.fast
def test_a_way_in_lights_its_records_and_names_a_chain(repo, env):
    import json as _json
    from engram import timeline
    from engram.cli import main
    from engram.index import open_index
    from engram.paths import index_path
    from engram.sources import waysin
    (repo / "state-events.jsonl").write_text(_json.dumps({"entity": "Zentrafen (zentrazole 0.05%)", "kind": "med"}) + "\n")
    (repo / "logs/example.md").write_text((repo / "logs/example.md").read_text() + "\n## 2026-03-09 — Zentrafen started\nOne tablet twice a day.\n")
    (repo / ".engram/engram.toml").write_text((repo / ".engram/engram.toml").read_text() + '[ways.treatment]\nlists = ["state-events.jsonl"]\n'
                                      '[people.a]\nname = "Dr. A"\naliases = ["Dr. A (PT)"]\nsay = ["Dr. A"]\n')
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    phrases = '[phrases]\nstrip = \'[\\d.]+\\s*(%|mg|mcg)\'\ndrop = ["topical", "cream"]\n'  # what its names lose
    env["set_repo"]("medical", repo, pack=write_pack(env["tmp"] / "pack", phrases))
    main(["ingest", "--repo", "medical"])
    db = open_index(index_path("medical"), readonly=True).db
    assert waysin.named(db, "how did zentrazole go") == [("treatment", "zentrafen", "zentrazole")]  # the generic names it too
    assert waysin.named(db, "a topical cream") == []  # a dosage form names no key
    lit = {r for (r,) in db.execute("SELECT ref FROM way_ref WHERE key = 'zentrafen'")}
    assert "logs/example.md#2026-03-09 — Zentrafen started" in lit and "state-events.jsonl:1" in lit
    header, rows = timeline.chain("medical", "zentrafen")
    assert header["kind"] == "treatment" and "logs/example.md#2026-03-09 — Zentrafen started" in {r["_ref"] for r in rows}
    from datetime import date
    assert timeline._first_date("medical", "since zentrafen") == date(2026, 3, 9)  # the day it started, not 1 January


@pytest.mark.fast
def test_what_sam_said_in_a_session_is_a_row_on_its_story(repo, env):
    import json as _json
    from engram.index import Doc, open_index
    from engram.paths import data_path, index_path
    from engram.sources import said
    (repo / "events").mkdir(exist_ok=True)
    (repo / "events/_nodes.jsonl").write_text(_json.dumps({"ref": "logs/example.md#2026-03-01 — First session", "node": "procedure",
                                                          "stories": ["ankle"]}) + "\n")
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    env["set_repo"]("medical", repo)
    from engram.cli import main
    main(["ingest", "--repo", "medical"])
    idx = open_index(index_path("medical"))
    idx.sync_source("sessions:s1:summary", [Doc(ref="summary:s1", source="sessions:s1:summary", cls="summary", kind="summary",
                                                 title="s1", body="summary", pointer="s1")])
    idx.close()
    (data_path("summaries") / "medical").mkdir(parents=True, exist_ok=True)
    chron = [{"line": 9, "text": "Sam's ankle soreness came back after the first session.", "relayed_from": "own", "act": "report",
              "speaker": "sam", "by": "sam", "evidence": "sore again"},
             {"line": 9, "text": "Claude: likely guarding.", "relayed_from": "own", "act": "analysis", "speaker": "claude", "by": "with-claude"}]
    changed = [{"line": 9, "what": "brace", "before": "nightly", "after": "days only", "evidence": "days only from now", "speaker": "sam"},
               {"line": 9, "what": "cause", "before": "a sprain", "after": "guarding", "evidence": "I was wrong", "speaker": "claude"},
               {"line": 12, "what": "plan", "before": "rest", "after": "walk", "evidence": "walk instead"}]  # its speaker never worked out
    (data_path("summaries") / "medical/s1.json").write_text(_json.dumps({"segments": [{"first_line": 1, "last_line": 20, "start": "2026-03-06T10:00:00-08:00"}],
                                                                     "days": {"9": "2026-03-07", "12": "2026-03-08"},
                                                                     "stitch": {"summary": {"chronology": chron, "updates": changed, "complaints": [
        {"tag": "new:complaint/ankle-ache", "course": [{"line": 4, "intensity": "dull", "direction": "worse"},
                                                         {"line": 12, "intensity": "gone by evening", "direction": "better"}]}]}}}))
    (data_path("summaries") / "medical/s2.json").write_text(_json.dumps({"stitch": {"summary": {"chronology": chron}}}))  # not indexed
    rows = said.docs_for("medical")
    assert [d.ref for d in rows] == ["session:s1:4@said-complaints-1", "session:s1:12@said-complaints-1", "session:s1:9@said-updates-1",
                                     "session:s1:12@said-updates-1", "session:s1:9@said-chronology-1"]  # each time he felt it; his changes; his report
    assert rows[1].kind == "symptom" and rows[1].body == "ankle ache: gone by evening, better"
    assert (rows[2].kind, rows[2].author) == ("change of mind", "sam")  # the change he stated is his
    assert not any("guarding" in r.body for r in rows)  # never Claude's analysis, nor its own second thoughts
    assert rows[3].author == "with-claude"  # one whose speaker was never worked out stays, credited as it was
    assert [r.date for r in rows] == ["2026-03-06", "2026-03-08", "2026-03-07", "2026-03-08", "2026-03-07"]  # the day said; else its segment's first
    d = rows[4]
    assert d.author == "sam" and d.kind == "report" and "“sore again”" in d.body
    assert d.stories == "ankle"  # placed by the stories its words find


@pytest.mark.fast
def test_a_questions_period_is_read_from_its_words_and_a_written_date_spans_its_day_month_or_year():
    from datetime import date
    from engram import periods
    today = date(2026, 10, 21)
    assert periods.period("how was my ankle last spring", today) == (date(2026, 3, 1), date(2026, 5, 31))
    assert periods.period("what did we think in may", today) == (date(2026, 5, 1), date(2026, 5, 31))
    assert periods.period("may I ask about the brace", today) is None  # the verb
    assert periods.period("like the june brace gave relief", today) is None  # a month alone isn't a period
    assert periods.period("since the brace", today, dated=lambda w: date(2026, 6, 4)) == (date(2026, 6, 4), today)
    assert periods.period("soreness after the session", today, dated=lambda w: date(2026, 6, 4)) is None  # a cause
    assert periods.period("before August", today)[1] == date(2026, 8, 1)
    assert periods.span("2024-03-05") == (date(2024, 3, 5), date(2024, 3, 5))
    assert periods.period("what happened in 1998", today) == (date(1998, 1, 1), date(1998, 12, 31))  # before 2000 too
    assert periods.period("the summer of 1998", today) == (date(1998, 6, 1), date(1998, 8, 31))
    assert periods.period("the knee in march 1999", today) == (date(1999, 3, 1), date(1999, 3, 31))
    assert periods.period("anything on 1999-03", today) == (date(1999, 3, 1), date(1999, 3, 31))
    start, end = periods.period("before the brace", today, dated=lambda w: date(1998, 6, 4))
    assert end == date(1998, 6, 4) and start <= end
    assert periods.period("before the brace", today, dated=lambda w: date(1895, 6, 4)) == (date(1895, 6, 4), date(1895, 6, 4))
    assert periods.span("2024-02") == (date(2024, 2, 1), date(2024, 2, 29))
    assert periods.span("2024") == (date(2024, 1, 1), date(2024, 12, 31))
    assert [periods.span(v) for v in ["2024-03 (approx.)", "soon", "2026-02-30", None]] == [None] * 4


@pytest.mark.fast
def test_a_fuzzy_date_is_a_range_anchored_to_when_it_was_said():
    from datetime import date, timedelta
    from engram import periods
    day = date(2026, 1, 14)
    assert periods.of({"date": "2026-01-14"}, "2026-07-15") == (day, day)
    far = timedelta(days=55)  # 0.3 of the 182 days back from when said
    assert periods.of({"date": "2026-01-14", "approx": "true", "reported": "2026-07-15"}, "2026-08-01") == (day - far, day + far)
    assert periods.of({"date": "2026-01-14", "approx": "true"}, "2026-07-15") == (day - far, day + far)  # no reported: the id day
    assert periods.of({"date": "2026-01-14", "approx": "True"}, "2026-07-15") == (day - far, day + far)
    same = periods.of({"date": "2026-03-05", "approx": "true", "reported": "2026-03-05"}, "2026-03-05")
    assert same == (date(2026, 2, 26), date(2026, 3, 5))  # never after he said it
    assert periods.mark(same, (date(2026, 3, 6), date(2026, 3, 31))) is None
    assert periods.of({"date": "2026-03-08", "approx": "true", "reported": "2026-03-05"}, "2026-03-05") == (
        date(2026, 3, 1), date(2026, 3, 15))  # three days after when said: the floor, both ways
    assert periods.of({"date": "2026-06-05", "approx": "true", "reported": "2026-03-05"}, "2026-03-05") == (
        date(2026, 5, 8), date(2026, 7, 3))  # three months after: 0.3 of 92 days, both ways
    assert periods.of({"date": "2026-03-05", "approx": "true", "range_from": "2026-02-20", "range_to": "2026-03-12"},
                      "2026-03-20") == (date(2026, 2, 20), date(2026, 3, 12))  # his own ends
    assert periods.of({"date": "not-sure", "approx": "true"}, "2026-03-20") is None


@pytest.mark.fast
def test_a_period_question_marks_each_row_by_how_much_of_its_date_falls_inside(tmp_path, env):
    from engram import timeline
    june = "20260612-090000-report-a1a1"
    link = {"title": "led to", "date": "2026-06-10", "kind": "link", "about": ["story/ankle"], "from": june,
            "to": f"{june}#Detail", "family": "timeline", "rel": "led-to"}
    _searchable(tmp_path, env, "", {}, [
        ({"id": june, "title": "Ankle sore after the run", "date": "2026-06-10", "kind": "report", "about": ["story/ankle"]},
         "- sore\n\n### Detail\nSwelling by the evening.\n"),
        ({"id": "20260710-090000-report-b2b2", "title": "Ankle gave way", "date": "2026-06-28", "approx": "true",
          "reported": "2026-07-10", "kind": "report", "about": ["story/ankle"]}, "- gave way on stairs\n"),
        ({"id": "20260805-090000-report-c3c3", "title": "Ankle fine on a hike", "date": "2026-08-05", "kind": "report",
          "about": ["story/ankle"]}, "- fine\n"),
        (link, "- the swelling followed")])
    header, rows = timeline.chain("medical", ["ankle"], "how was my ankle in june 2026")
    marks = {r["_ref"]: r.get("period") for r in rows}
    assert list(marks) == [june, "20260710-090000-report-b2b2", "20260805-090000-report-c3c3", f"{june}#Detail"]
    assert list(marks.values()) == ["in", "probably", None, None]  # 10 of its 15 days in June; August; undated
    assert header["period"] == ("2026-06-01 to 2026-06-30 (the question's; nothing is cut); rows marked in, probably or possibly "
                                "by how much of their date falls inside")
    assert timeline.render(header, rows, "tsv").splitlines()[1].startswith("n\tdate\tperiod\t")
    header, rows = timeline.chain("medical", ["ankle"])
    assert "period" not in header and not any("period" in r for r in rows)
    header, rows = timeline.chain("medical", ["ankle"], "how was my ankle in january 2026")
    assert header["period"] == "2026-01-01 to 2026-01-31 (the question's; nothing is cut)"
    assert not any("period" in r for r in rows) and "\tperiod" not in timeline.render(header, rows, "tsv")


@pytest.mark.fast
def test_a_not_sure_entry_its_title_dates_is_marked_by_the_date_it_prints(tmp_path, env):
    from engram import timeline
    ref = "20260701-090000-report-d4d4"
    _searchable(tmp_path, env, "", {}, [
        ({"id": ref, "title": "Ankle checked 2026-06-15", "date": "not-sure", "kind": "report", "about": ["story/ankle"]},
         "- ankle checked\n")])
    header, rows = timeline.chain("medical", ["ankle"], "how was my ankle in june 2026")
    assert [(r["_ref"], r.get("period")) for r in rows] == [(ref, "in")]


@pytest.mark.fast
def test_an_entry_ending_on_its_closing_dashes_keeps_its_hedges_on_the_timeline(tmp_path, env):
    from engram import timeline
    ref = "20260710-090000-report-b2b2"
    _searchable(tmp_path, env, "", {f"events/2026/07/{ref}.md": f"---\nid: {ref}\ntitle: Ankle gave way\ndate: 2026-06-28\n"
                                    "approx: true\nreported: 2026-07-10\nkind: report\nabout: [story/ankle]\n---"})
    header, rows = timeline.chain("medical", ["ankle"], "how was my ankle in june 2026")
    assert [(r["_ref"], r.get("period")) for r in rows] == [(ref, "probably")]  # about the 28th: some of it in July


@pytest.mark.fast
def test_a_record_as_it_stood_comes_from_git(tmp_path):
    import os
    from engram import asof
    repo = tmp_path / "r"
    (repo / "evidence").mkdir(parents=True)
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    for day, text in (("2026-04-25", "## Mechanism\nGuarding.\n"), ("2026-07-20", "## Mechanism\nNerve, not guarding.\n")):
        (repo / "evidence/D01-x.md").write_text(text)
        stamp = {**env, "GIT_AUTHOR_DATE": f"{day}T12:00:00", "GIT_COMMITTER_DATE": f"{day}T12:00:00"}
        subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, env=stamp)
        subprocess.run(["git", "-C", str(repo), "commit", "-qm", day], check=True, env=stamp)
    assert asof.revised(repo, "evidence/D01-x.md") == ["2026-04-25", "2026-07-20"]
    assert asof.section(repo, "evidence/D01-x.md", "Mechanism", "2026-05-01") == ("2026-04-25", "## Mechanism\nGuarding.")
    assert asof.section(repo, "evidence/D01-x.md", "Mechanism", "2026-03-01") is None  # the file didn't exist yet




@pytest.mark.fast
def test_as_of_reads_one_date_the_commits_own_and_follows_a_rename(tmp_path):
    import os
    from engram import asof
    repo = tmp_path / "r"
    repo.mkdir()
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    subprocess.run(["git", "init", "-q", str(repo)], check=True)

    def commit(day, written=None):  # `written`: an older author date, as a rebase or cherry-pick keeps
        stamp = {**env, "GIT_AUTHOR_DATE": f"{written or day}T12:00:00", "GIT_COMMITTER_DATE": f"{day}T12:00:00"}
        subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, env=stamp)
        subprocess.run(["git", "-C", str(repo), "commit", "-qm", day], check=True, env=stamp)
    (repo / "plan.md").write_text("## Plan\nRest.\n")
    commit("2026-01-05")
    (repo / "plan.md").rename(repo / "care-plan.md")
    commit("2026-01-10")
    (repo / "care-plan.md").write_text("## Plan\nRest, then walk.\n")
    commit("2026-01-20", written="2025-12-01")
    assert asof.revised(repo, "care-plan.md") == ["2026-01-05", "2026-01-10", "2026-01-20"]
    assert asof.section(repo, "care-plan.md", "Plan", "2026-01-07") == ("2026-01-05", "## Plan\nRest.")  # under its old name
    assert asof.section(repo, "care-plan.md", "Plan", "2026-01-15") == ("2026-01-10", "## Plan\nRest.")
    assert asof.section(repo, "care-plan.md", "Plan", "2026-01-21") == ("2026-01-20", "## Plan\nRest, then walk.")
    assert asof.section(repo, "care-plan.md", "Plan", "2026-01-01") is None
    (repo / "care-plan.md").rename(repo / "plan de soins – été.md")  # a name git would quote
    commit("2026-01-25")
    assert asof.section(repo, "plan de soins – été.md", "Plan", "2026-01-07") == ("2026-01-05", "## Plan\nRest.")
    assert asof.section(repo, "plan de soins – été.md", "Plan", "2026-01-26") == ("2026-01-25", "## Plan\nRest, then walk.")

@pytest.mark.fast
def test_as_of_lists_and_cuts_on_the_owners_day_and_reads_a_merge_as_its_own_version(tmp_path):
    import os
    import time
    from engram import asof
    repo = tmp_path / "r"
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}

    def git_(*args, at=None):
        stamp = {**env, "GIT_AUTHOR_DATE": at, "GIT_COMMITTER_DATE": at} if at else env
        subprocess.run(["git", "-C", str(repo), *args], check=False, env=stamp, capture_output=True)

    def commit(text, at):
        (repo / "plan.md").write_text(f"## Plan\n{text}\n")
        git_("add", "-A")
        git_("commit", "-qm", text, at=at)
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    was = os.environ.get("TZ")
    os.environ["TZ"] = "America/Los_Angeles"  # the owner's zone, as config.use_zone sets it
    time.tzset()
    try:
        commit("Rest.", "2026-01-07T23:30:00-10:00")  # recorded on the 7th in another zone: the owner's 8th
        assert asof.revised(repo, "plan.md") == ["2026-01-08"]
        assert asof.section(repo, "plan.md", "Plan", "2026-01-07") is None
        assert asof.section(repo, "plan.md", "Plan", "2026-01-08") == ("2026-01-08", "## Plan\nRest.")
        git_("checkout", "-qb", "side")
        commit("Walk.", "2026-02-03T12:00:00")
        git_("checkout", "-q", "main")
        commit("Swim.", "2026-02-04T12:00:00")
        git_("merge", "-q", "side", "-m", "merge")  # a conflict, resolved by hand into a version of its own
        commit("Walk, then swim.", "2026-02-05T12:00:00")
        git_("mv", "plan.md", "care-plan.md")
        git_("commit", "-qm", "renamed", at="2026-02-06T12:00:00")
        assert asof.revised(repo, "care-plan.md") == ["2026-01-08", "2026-02-04", "2026-02-05", "2026-02-06"]
        assert asof.section(repo, "care-plan.md", "Plan", "2026-02-03") == ("2026-01-08", "## Plan\nRest.")  # not yet merged
        assert asof.section(repo, "care-plan.md", "Plan", "2026-02-05") == ("2026-02-05", "## Plan\nWalk, then swim.")
    finally:
        os.environ.pop("TZ", None) if was is None else os.environ.__setitem__("TZ", was)
        time.tzset()


@pytest.mark.fast
def test_as_of_takes_a_day_and_refuses_anything_else_in_one_line(capsys):
    from engram.cli import main
    for argv in (["show", "x"], ["search", "knee"], ["theory"]):
        with pytest.raises(SystemExit) as e:
            main([*argv, "--as-of", "2026-01"])  # a month, not a day
        assert e.value.code == "engram: --as-of takes a day, YYYY-MM-DD, not '2026-01'"

def test_as_of_follows_a_deleted_or_moved_file_to_its_old_home(tmp_path, monkeypatch):
    import os
    from engram import asof, theory
    monkeypatch.setenv("ENGRAM_DATA", str(tmp_path / "data"))
    repo = tmp_path / "r"
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    subprocess.run(["git", "init", "-q", str(repo)], check=True)

    def commit(day):
        stamp = {**env, "GIT_AUTHOR_DATE": f"{day}T12:00:00", "GIT_COMMITTER_DATE": f"{day}T12:00:00"}
        subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, env=stamp)
        subprocess.run(["git", "-C", str(repo), "commit", "-qm", day], check=True, env=stamp)
    (repo / "logs").mkdir(parents=True)
    (repo / ".engram").mkdir(exist_ok=True)
    (repo / ".engram/engram.toml").write_text('[domain]\nname = "medical"\n')
    (repo / "logs/knee.md").write_text("# Knee\n\n### 2026-03-01 — Stiff\n- stiff, then better\n")
    (repo / "architecture.md").write_text("# Model\n\n## Core nodes\n- A: stiffness\n")
    commit("2026-03-02")
    (repo / "logs/knee.md").write_text("# Knee\n\n### 2026-03-01 — Stiff\n- stiff, then much better\n")
    commit("2026-05-01")
    # the clean house: the log becomes an entry naming its old section, architecture.md a theory file
    (repo / "logs/knee.md").unlink()
    (repo / "architecture.md").unlink()
    (repo / "events/2026/10").mkdir(parents=True)
    eid = "20261022-010000-symptom-abcd"
    (repo / f"events/2026/10/{eid}.md").write_text(
        f"---\nid: {eid}\ntitle: Stiff\ndate: 2026-03-01\nkind: symptom\nref: \"logs/knee.md#2026-03-01 — Stiff\"\n---\n- stiff, then much better\n")
    (repo / "theory").mkdir()
    (repo / "theory/node-A.md").write_text("---\nid: node/A\nkind: node\nshort: stiffness\n---\n# Node A — Stiffness\n\nStiffness.\n")
    commit("2026-10-22")
    (tmp_path / "data/moved").mkdir(parents=True)
    (tmp_path / "data/moved/medical.json").write_text(json.dumps({"architecture.md#Core nodes": ["theory/node-A.md#Node A — Stiffness"]}))

    assert asof.stood(repo, eid, "2026-04-01") == ("2026-03-02", "### 2026-03-01 — Stiff\n- stiff, then better", "logs/knee.md#2026-03-01 — Stiff")
    assert asof.stood(repo, eid, "2026-06-01")[1].endswith("then much better")  # the commit current that day
    assert asof.stood(repo, eid, "2026-10-23")[2] == eid  # once the entry exists, the entry itself
    assert asof.stood(repo, "theory/node-A.md#Node A — Stiffness", "2026-04-01") == ("2026-03-02", "## Core nodes\n- A: stiffness", "architecture.md#Core nodes")
    assert asof.stood(repo, eid, "2026-01-01") is None  # neither existed yet
    g = theory.load(repo, asof="2026-04-01")
    assert "stiffness\tin architecture.md#Core nodes (committed 2026-03-02); its own file began 2026-10-22" in theory.files_then(repo, g, "2026-04-01")
    assert "stiffness\ttheory/node-A.md: as now" in theory.files_then(repo, g, "2026-10-23")

@pytest.mark.fast
def test_a_summary_sentence_must_quote_the_record_and_keep_its_numbers():
    from engram.recsum import check
    body = "2026-04-27 evening — Dose reduced 20mg → 10mg after the dizzy spell."
    assert check({"text": "The dose was cut from 20mg to 10mg.", "quote": "Dose reduced 20mg → 10mg"}, body) is None
    assert check({"text": "The dose was cut to 5mg.", "quote": "Dose reduced"}, body) == "number 5 not in the record"
    assert check({"text": "The dose was cut.", "quote": "dose halved"}, body) == "quote not in the record"
    assert check({"text": "The dose was cut to 0mg.", "quote": "Dose reduced"}, body) == "number 0 not in the record"


@pytest.mark.fast
def test_record_summaries_count_each_dropped_sentence_by_why(env, monkeypatch):
    from engram import recsum
    body = "2026-04-27 evening: dose reduced 20mg to 10mg after the dizzy spell, and the spell did not come back. " * 8
    monkeypatch.setattr(recsum, "wanted", lambda domain: [("log.md#Dose", "Dose", body)])
    said = [{"text": "The dose went to 5mg.", "quote": "dose reduced"}, {"text": "The dose went to 7mg.", "quote": "dose reduced"},
            {"text": "Then 5mg again.", "quote": "dose reduced"}, {"text": "It was halved.", "quote": "dose halved"},
            {"text": "The dose went from 20mg to 10mg.", "quote": "dose reduced 20mg to 10mg"}]
    reply = json.dumps({"summaries": [{"id": "0", "sentences": said}]})
    monkeypatch.setattr(recsum, "_ask", lambda prompt, system: (reply, 0.01))
    stats = recsum.run("notes")
    assert stats["dropped"] == {"number not in the record": 3, "quote not in the record": 1}
    assert stats["sentences"] == 5 and stats["kept"] == 1


@pytest.mark.fast
def test_a_record_summary_reply_that_doesnt_read_caches_nothing_and_a_record_it_leaves_out_is_asked_again(env, monkeypatch):
    from engram import parking, recsum
    body = "2026-04-27 evening: dose reduced 20mg to 10mg after the dizzy spell, and the spell did not come back. " * 8
    monkeypatch.setattr(recsum, "wanted", lambda domain: [("log.md#Dose", "Dose", body)])
    cached = lambda: list(recsum._cache("notes").glob("*.json"))
    for reply in ("{not json} and {more}", "nothing to say", json.dumps({"summaries": "none"}),
                  json.dumps({"summaries": ["no id"]})):  # the last leaves the record out
        asked = []
        monkeypatch.setattr(recsum, "_ask", lambda prompt, system: asked.append(prompt) or (reply, 0.01))
        assert recsum.run("notes")["kept"] == 0 and asked and not cached()  # nothing kept from it: the next run asks again
        parking.retry()  # each its first failure
    monkeypatch.setattr(recsum, "_ask", lambda prompt, system: (json.dumps({"summaries": [{"id": "0", "sentences": ["a bare string"]}]}), 0.01))
    assert recsum.run("notes")["kept"] == 0 and cached()  # answered, every sentence failing its check: cached with none
    for f in cached():
        f.unlink()
    good = {"text": "The dose went from 20mg to 10mg.", "quote": "dose reduced 20mg to 10mg"}
    reply = json.dumps({"summaries": [{"id": "0", "sentences": [good]}]}) + " and {a note} after it"
    monkeypatch.setattr(recsum, "_ask", lambda prompt, system: (reply, 0.01))
    assert recsum.run("notes")["kept"] == 1


@pytest.mark.fast
def test_a_record_summary_write_cut_off_halfway_leaves_the_summary_it_had(env, monkeypatch):
    from pathlib import Path
    from engram import recsum
    body = "2026-04-27 evening: dose reduced 20mg to 10mg after the dizzy spell, and the spell did not come back. " * 8
    monkeypatch.setattr(recsum, "wanted", lambda domain: [("log.md#Dose", "Dose", body)])
    recsum.keep("notes", "log.md#Dose", body, "The dose went from 20mg to 10mg.")
    whole = Path.write_text

    def cut_off(self, text, *a, **k):  # the box goes down halfway through the write
        whole(self, text[:len(text) // 2], *a, **k)
        raise OSError("No space left on device")
    monkeypatch.setattr(Path, "write_text", cut_off)
    with pytest.raises(OSError):
        recsum.keep("notes", "log.md#Dose", body, "The dose was cut to 10mg after a dizzy spell.")
    monkeypatch.setattr(Path, "write_text", whole)
    assert recsum.summaries("notes") == {"log.md#Dose": "The dose went from 20mg to 10mg."}  # every later read still reads
    assert [f.name for f in recsum._cache("notes").iterdir()] == [f"{recsum._key(body)}.json"]  # no half-written file left


@pytest.mark.fast
def test_a_consult_is_one_row_opened_whole(repo, env, capsys):
    import json as _json
    from engram import timeline
    from engram.cli import main
    from engram.evalset import matches
    (repo / "consults/past").mkdir(parents=True)
    (repo / "consults/past/pt-2026-03-04.md").write_text("# Consult: PT — 2026-03-04\n\n## Background\nAnkle sore since February.\n\n"
                                                         "## Visit Outcome\nMild sprain; exercises.\n")
    (repo / "events").mkdir(exist_ok=True)
    rows = [{"ref": "consults/past/pt-2026-03-04.md#Background", "node": "interpretation", "by": "sam", "stories": ["ankle"]},
            {"ref": "consults/past/pt-2026-03-04.md#Visit Outcome", "node": "visit", "milestone": True, "by": "clinician:PT (PT)",
             "stories": ["ankle"]}]
    (repo / "events/_nodes.jsonl").write_text("".join(_json.dumps(r) + "\n" for r in rows))
    (repo / ".engram/engram.toml").write_text((repo / ".engram/engram.toml").read_text() + '[timeline]\nwhole = ["consults/*"]\n')
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    env["set_repo"]("medical", repo)
    main(["ingest", "--repo", "medical"])
    header, chain = timeline.chain("medical", "ankle")
    assert len(chain) == 1  # one visit, one row
    row = chain[0]
    assert row["_ref"] == "consults/past/pt-2026-03-04.md" and row["date"] == "2026-03-04" and row["kind"] == "visit"
    assert row["who"] == "PT?" and row["milestone"] == 1
    assert matches("consults/past/pt-2026-03-04.md#Background", row["_ref"])  # the whole file holds each section
    capsys.readouterr()
    main(["show", row["id"], "--repo", "medical"])
    out = capsys.readouterr().out
    assert "Ankle sore since February" in out and "Mild sprain" in out
    assert "[ref: consults/past/pt-2026-03-04.md#Visit Outcome]" in out  # each part's ref, so it can be cited
    main(["show", "consults/past/pt-2026-03-04.md#Visit", "--repo", "medical"])  # a heading cut short
    assert "Mild sprain" in capsys.readouterr().out



@pytest.mark.fast
def test_a_hidden_session_stays_hidden_in_its_story_rows(monkeypatch):
    from engram.search import _excluded
    monkeypatch.setenv("ENGRAM_EXCLUDE_SOURCES", "sessions:abc")
    assert _excluded("sessions:abc", "session:abc:12")
    assert _excluded("said", "session:abc:12@said-reported-1")  # his passage from that session, filed on a story
    assert not _excluded("said", "session:xyz:12@said-reported-1")


def test_dead_node_rows_are_pruned_in_one_commit_the_lint_allows_and_a_path_can_be_excluded(tmp_path, env):
    from conftest import git, make_repo
    from engram import lint, setup
    from engram.cli import main
    from engram.sources import sections
    rows = [{"ref": "notes/a.md#A", "node": "interpretation"}, {"ref": "logs/gone.md#B", "node": "symptom"}]
    repo = make_repo(tmp_path / "rec", {".engram/engram.toml": '[domain]\nname = "medical"\n[index]\nevents = false\n',
                                        "notes/a.md": "# A\n\nkept\n", "data/readings.csv": "t,pm25\n1,3\n",
                                        "events/_nodes.jsonl": "".join(json.dumps(r) + "\n" for r in rows)})
    git(repo, "config", "core.hooksPath", ".engram/hooks")
    (repo / ".engram/hooks").mkdir(parents=True)
    (repo / ".engram/hooks/pre-commit").write_text(f"#!/bin/sh\nexec {setup.engram_cmd()[0]} lint --staged --repo \"$(git rev-parse --show-toplevel)\"\n")
    (repo / ".engram/hooks/pre-commit").chmod(0o755)
    git(repo, "add", ".engram/hooks")
    git(repo, "commit", "-qm", "hooks")
    assert [json.loads(l)["ref"] for l in sections.prune_nodes(repo)] == ["logs/gone.md#B"]
    assert (repo / "events/_nodes.jsonl").read_text() == json.dumps(rows[0]) + "\n"
    assert git(repo, "status", "--porcelain").strip() == "" and "node list drops 1 rows" in git(repo, "log", "-1", "--format=%s")
    (repo / "events/_nodes.jsonl").write_text(json.dumps({**rows[0], "node": "symptom"}) + "\n")  # an edit, not a drop
    git(repo, "add", "-A")
    assert lint.staged_event_violations(repo) == ["M\tevents/_nodes.jsonl"]
    git(repo, "reset", "-q", "--hard")
    env["set_repo"]("medical", repo)
    assert "data/readings.csv" in [p.as_posix() for p in sections.files(config_domain())]
    assert setup.exclude(Store(repo), "data/readings.csv") and not setup.exclude(Store(repo), "data/readings.csv")
    assert "data/readings.csv" not in [p.as_posix() for p in sections.files(config_domain())]
    assert git(repo, "status", "--porcelain").strip() == "" and "stays out of the index" in git(repo, "log", "-1", "--format=%s")
    assert 'exclude = ["data/readings.csv"]' in (repo / ".engram/engram.toml").read_text()


def config_domain():
    from engram import config
    return config.load()["medical"]


def _searchable(tmp_path, env, toml: str, files: dict[str, str], entries: list[tuple[dict, str]] = ()):
    """A record with an engram.toml, plain files and entries, indexed."""
    from engram.cli import main
    repo = tmp_path / "rec"
    repo.mkdir()
    (repo / ".engram").mkdir(exist_ok=True)
    (repo / ".engram/engram.toml").write_text('[domain]\nname = "medical"\ncommit = "none"\nevents_dir = "events"\n[index]\nevents = true\n' + toml)
    for rel, text in files.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text)
    st = Store(repo)
    with st.transaction() as tx:
        for fm, body in entries:
            tx.add({"domain": "medical", **fm}, body)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    env["set_repo"]("medical", repo, exclude=["events/"])  # entries are indexed as themselves
    main(["ingest", "--repo", "medical"])
    return repo


@pytest.mark.fast
def test_a_role_word_is_a_way_in_to_that_clinicians_records(tmp_path, env):
    from engram import search
    from engram.index import open_index
    from engram.paths import index_path
    from engram.sources import waysin
    _searchable(tmp_path, env, '[people.bw]\nname = "fascial bodyworker"\nsay = ["bodyworker"]\nroles = ["massage therapist"]\n'
                'aliases = ["bodyworker (bodyworker)"]\n',
                {"notes/breathing.md": "# Breathing\n\n## Drills\nDiaphragm drills, diaphragm breathing drills, loose diaphragm.\n",
                 "notes/coach.md": "# Coach\n\n## Ask\nAsk the coach whether a massage therapist could help.\n"},
                [({"title": "Session", "date": "2026-03-27", "kind": "visit", "by": "clinician:bodyworker (bodyworker)"},
                  "### Findings\nDiaphragm tight and tender, right more than left.\n")])
    db = open_index(index_path("medical"), readonly=True).db
    assert waysin.named(db, "did the massage therapist say so") == [("person", "bw", "massage therapist")]
    lit = {r for (r,) in db.execute("SELECT ref FROM way_ref WHERE key = 'bw'")}
    assert not any(r.startswith("notes/coach.md") for r in lit)  # a role in a record's text isn't a mention of them
    def visit(q):
        return next(h for h in search.search(q, ["medical"], limit=5, surround=False) if "-visit-" in h["ref"])
    named, plain = visit("did the massage therapist find my diaphragm tight"), visit("did they find my diaphragm tight")
    assert named["factors"]["person"] == search.PERSON and "person" not in plain["factors"]  # naming nobody weighs nobody


@pytest.mark.fast
def test_an_entrys_sections_are_one_hit_under_its_id(tmp_path, env):
    from engram import search
    _searchable(tmp_path, env, "", {"notes/a.md": "# A\n\n## Other\nunrelated words here\n"},
                [({"title": "Visit", "date": "2026-03-27", "kind": "visit", "by": "clinician:x (y)"},
                  "### Findings\nDiaphragm tight.\n\n### Response\nDiaphragm looser after.\n\n### Flags\nDiaphragm first.\n")])
    refs = [h["ref"] for h in search.search("diaphragm", ["medical"], limit=5, surround=False)]
    assert len(refs) == 1 and "-visit-" in refs[0] and "#" not in refs[0]


@pytest.mark.fast
def test_one_documents_sections_take_at_most_two_places(tmp_path, env):
    from engram import search
    _searchable(tmp_path, env, "", {"consults/brief.md": "# Brief\n\n" + "".join(f"## Part {i}\nNasal valve surgery, part {i}.\n\n" for i in range(5)),
                                    **{f"notes/n{i}.md": f"# Note {i}\n\n## Day\nNasal spray, day {i}.\n" for i in range(4)}})
    refs = [h["ref"] for h in search.search("nasal valve surgery", ["medical"], limit=5, surround=False)]
    assert sum(r.startswith("consults/brief.md#") for r in refs) == search.PER_FILE and len(refs) == 5  # the rest fill in


@pytest.mark.fast
def test_a_link_filed_twice_is_one_link_in_the_index(tmp_path, env):
    from engram.index import open_index
    from engram.paths import index_path
    link = {"title": "disagrees", "date": "2026-01-28", "kind": "link", "about": ["story/knee"], "from": "notes/a.md#One",
            "to": "notes/b.md#Two", "family": "evidence", "rel": "disagrees"}
    _searchable(tmp_path, env, "", {"notes/a.md": "# A\n\n## One\nstarted 01-28\n", "notes/b.md": "# B\n\n## Two\nstarted 03\n"},
                [(link, "- start: 01-28 against 03"), (link, "- start again")])
    rows = open_index(index_path("medical"), readonly=True).db.execute("SELECT note FROM link WHERE rel = 'disagrees'").fetchall()
    assert [r[0] for r in rows] == ["start: 01-28 against 03"]


@pytest.mark.fast
def test_a_folder_word_lifts_that_folders_records_without_filtering(tmp_path, env):
    from engram import search
    _searchable(tmp_path, env, '[folders]\nboost = 1.5\n[folders.words]\njournal = "diary/"\nlab = ["reference/labs/"]\n',
                {"diary/2026-03-29.md": "# Slow going\n\n## On stairs\nKnee aches when I climb stairs feel slow.\n",
                 "consults/brief.md": "# Brief\n\n## Ask\nKnee aches when I climb stairs at work.\n",
                 **{f"notes/n{i}.md": f"# Note {i}\n\n## Day\nWalked {i} miles, slept well.\n" for i in range(8)}})
    q = "whats in my journal about knee aches when i climb stairs"
    assert search.folders_named(search.repo_conf("medical"), q) == ["diary/"]
    assert search.folders_named(search.repo_conf("medical"), "my labs from june") == ["reference/labs/"]  # a plural too
    assert search.folders_named(search.repo_conf("medical"), "a journaling habit") == []  # whole words only
    plain = {h["ref"]: h for h in search.search("knee aches when i climb stairs", ["medical"], limit=5, surround=False)}
    named = search.search(q, ["medical"], limit=5, surround=False)
    assert named[0]["ref"].startswith("diary/") and named[0]["factors"]["folder"] == 1.5
    assert "folder" not in plain[named[0]["ref"]]["factors"]
    assert any(h["ref"].startswith("consults/") for h in named)  # a boost, never a filter


@pytest.mark.fast
def test_what_a_question_asks_for_weighs_kinds_of_record(tmp_path, env):
    from engram import search
    _searchable(tmp_path, env, '[asks.findings]\nwords = ["find", "found"]\n[asks.findings.weights]\n"ref:*-visit-*" = 1.3\n'
                '"node:measurement" = 1.3\n"file:reference/*" = 1.3\n"file:consults/upcoming/*" = 0.7\n',
                {"consults/upcoming/knee.md": "# Knee brief\n\n## Questions to ask\nWhat will the knee consult find?\n",
                 **{f"notes/n{i}.md": f"# Note {i}\n\n## Day\nWalked {i} miles, slept well.\n" for i in range(8)}},
                [({"title": "Knee consult", "date": "2026-10-20", "kind": "visit", "by": "clinician:x (y)"}, "Treadmill normal.\n")])
    conf = search.repo_conf("medical")
    assert search.asks(conf, "what did the knee consult find?") and not search.asks(conf, "when is the knee consult")
    top = search.search("what did the knee consult find?", ["medical"], limit=5, surround=False)
    brief = next(h for h in top if h["ref"].startswith("consults/"))
    visit = next(h for h in top if "-visit-" in h["ref"])
    assert visit["factors"]["ask"] == 1.3 and brief["factors"]["ask"] == 0.7
    assert "ask" not in search.search("when is the knee consult", ["medical"], limit=1, surround=False)[0]["factors"]


@pytest.mark.fast
def test_frontmatter_keeps_text():
    fields, body = frontmatter.split("---\nticker: NO\ndate: 2026-10\nprice: 1.50\nflag: yes\nabout: [a/b, c]\n---\nbody\n")
    assert fields == {"ticker": "NO", "date": "2026-10", "price": "1.50", "flag": "yes", "about": ["a/b", "c"]}
    assert body == "body\n"
    again, _ = frontmatter.split(frontmatter.dump(fields) + "x")
    assert again == fields


@pytest.mark.fast
def test_dates_at_any_precision():
    assert all(dates.valid(v) for v in ("2026", "2026-10", "2026-10-18", "not-sure"))
    assert not any(dates.valid(v) for v in ("~2026-10", "2026-13", "Oct 2026", "2026-10-32", "2026-02-30", "2025-02-29"))
    assert dates.key("2026-02-30") is None
    assert dates.key("2026-10") == "2026-10-01" and dates.key("not-sure") is None


@pytest.mark.fast
def test_append_only_rejects_edits_and_deletes(tmp_path):
    repo = make_repo(tmp_path / "r", {"events/2026/10/a.md": "a\n", "events/2026/10/b.md": "b\n"})
    (repo / "events/2026/10/c.md").write_text("c\n")
    git(repo, "add", "-A")
    assert lint.staged_event_violations(repo) == []
    git(repo, "commit", "-q", "-m", "add c")
    (repo / "events/2026/10/a.md").write_text("changed\n")
    git(repo, "rm", "-q", "events/2026/10/b.md")
    git(repo, "add", "-A")
    bad = lint.staged_event_violations(repo)
    assert any(b.startswith("M") and b.endswith("a.md") for b in bad)
    assert any(b.startswith("D") and b.endswith("b.md") for b in bad)


@pytest.mark.fast
def test_engram_link_joins_two_records_about_the_stories_of_its_ends(tmp_path):
    from engram.cli import main
    from engram.store import Store
    repo = tmp_path / "r"
    repo.mkdir()
    (repo / ".engram").mkdir(exist_ok=True)
    (repo / ".engram/engram.toml").write_text('schema_version = 1\n[domain]\nname = "medical"\nevents_dir = "events"\ncommit = "none"\n'
                                      '[about]\nprefixes = ["story", "node"]\n[links.evidence]\nrels = ["disagrees"]\n')
    a = Store(repo).add({"title": "x", "date": "2026-01-10", "kind": "plan", "about": ["story/knee", "series/x"]}, "plan started 1/10\n")
    main(["link", a.id, "evidence:disagrees", "reference/brace.md#Notes", "--why", "- plan start: 01-10 against 2026-02", "--repo", str(repo)])
    [link] = Store(repo).events(kind="link")
    assert (link.fm["from"], link.fm["to"], link.fm["rel"], link.fm["author"]) == (a.id, "reference/brace.md#Notes", "disagrees", "claude")
    assert link.about == ["story/knee"]  # an entry end's stories; a document section isn't an about value
    main(["link", a.id, "evidence:disagrees", "node/C", "--why", "-", "--repo", str(repo)])
    assert Store(repo).events(kind="link")[-1].about == ["story/knee", "node/C"]
    with pytest.raises(SystemExit, match="already filed"):  # the same link twice is refused
        main(["link", a.id, "evidence:disagrees", "node/C", "--why", "again", "--repo", str(repo)])


def test_links_append_to_one_file_and_lint_allows_only_appends(tmp_path):
    import subprocess
    from engram import lint
    from engram.store import Store
    repo = tmp_path / "r"
    repo.mkdir()
    (repo / ".engram").mkdir(exist_ok=True)
    (repo / ".engram/engram.toml").write_text('schema_version = 1\n[domain]\nname = "medical"\nevents_dir = "events"\n')
    st = Store(repo)
    a = st.add({"title": "x", "date": "2026-03-01", "kind": "symptom", "about": ["story/knee"]}, "sore\n")
    st.add({"title": "led to", "date": "2026-03-02", "kind": "link", "about": ["story/knee"], "from": a.id, "to": "b",
            "family": "timeline", "rel": "led-to"}, "- worse after")
    assert not list((repo / "events").rglob("*link*.md"))  # no file per link
    links = [e for e in Store(repo).events(kind="link")]
    assert len(links) == 1 and links[0].fm["from"] == a.id and links[0].body == "- worse after"
    env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t", "PATH": "/usr/bin:/bin"}
    for c in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "one"]):
        subprocess.run(["git", "-C", str(repo), *c], check=True, env=env)
    Store(repo).add({"title": "led to", "date": "2026-03-03", "kind": "link", "about": [], "from": "b", "to": "c",
                     "family": "timeline", "rel": "led-to"}, "")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, env=env)
    assert lint.staged_event_violations(repo) == []  # an appended line is fine
    p = repo / "events/links.jsonl"
    p.write_text(p.read_text().replace("worse after", "better after"))
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, env=env)
    assert lint.staged_event_violations(repo)  # an edited line isn't


@pytest.mark.fast
def test_a_whole_file_is_its_own_sections_whatever_its_name_holds(tmp_path):
    from engram.index import Doc, open_index
    idx = open_index(tmp_path / "i.sqlite")
    names = ["a_b.md", "aXb.md", "A_B.md", "50%.md", "500.md", "x[1].md", "x1.md"]
    idx.sync_source("s", [Doc(ref=f"{n}#Top", source="s", cls="section", kind="k", title=n, body=f"text of {n}", pointer=n)
                          for n in names])
    for n in names:  # `_` and `%` match only themselves, and case counts, as in a file system's names
        assert idx.whole(n)["body"] == f"[ref: {n}#Top]\ntext of {n}"
        assert [r["ref"] for r in idx.resolve(n)[1]] == [f"{n}#Top"]
    idx.close()


@pytest.mark.fast
def test_a_custom_events_folder_is_where_lint_and_the_document_registry_look(tmp_path, capsys):
    from engram import docreg
    from engram.cli import main
    from engram.sources import sections
    node = json.dumps({"ref": "plans/rehab.md#Plan", "node": "plan"}) + "\n"
    repo = make_repo(tmp_path / "r", {".engram/engram.toml": '[domain]\nname = "medical"\nevents_dir = "log"\n',
                                      "log/2026/10/a.md": "---\nid: a\n---\n- a\n", "plans/rehab.md": "# Plan\n",
                                      "log/_nodes.jsonl": node})
    assert sections.nodes(Store(repo))["plans/rehab.md#Plan"]["node"] == "plan"
    doc = docreg.Registry(repo).doc_id("plans/rehab.md")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "ids")
    assert docreg.Registry.at(repo, "HEAD").path == {doc: "plans/rehab.md"}
    assert docreg.Registry(repo).path == {doc: "plans/rehab.md"}
    (repo / "log/2026/10/a.md").write_text("---\nid: a\n---\n- edited\n")
    (repo / "log/_nodes.jsonl").write_text(node.replace('"plan"', '"symptom"'))  # the node list engram reads: rows only dropped
    git(repo, "add", "-A")
    with pytest.raises(SystemExit):
        main(["lint", "--staged", "--repo", str(repo)])
    err = capsys.readouterr().err
    assert "log/2026/10/a.md" in err and "log/_nodes.jsonl" in err


def test_a_transaction_sees_what_another_writer_added_since_its_store_last_read(tmp_path):
    repo = make_repo(tmp_path / "r", {".engram/engram.toml": '[domain]\nname = "medical"\nevents_dir = "events"\n'})
    link = {"id": "20261001-120000-link-abcd", "title": "led to", "date": "2026-10-01", "kind": "link", "from": "a", "to": "b",
            "family": "timeline", "rel": "led-to"}
    mine = Store(repo)
    mine.events()  # read before the model call, say; another run files the same link meanwhile
    with Store(repo).transaction() as tx:
        tx.add(link, "")
    with pytest.raises(FileExistsError):
        with mine.transaction() as tx:
            tx.add(link, "")
    assert len(Store(repo).events(kind="link")) == 1


TOML = '[domain]\nname = "medical"\nevents_dir = "events"\n'
OBSERVED = {"title": "x", "date": "2026-10-18", "kind": "observation", "about": ["story/knee"]}


def hook(repo: Path, script: str) -> Path:
    """The repo's pre-commit, outside its tree."""
    hooks = repo.parent / f"{repo.name}-hooks"
    hooks.mkdir(exist_ok=True)
    (hooks / "pre-commit").write_text(f"#!/bin/sh\n{script}\n")
    (hooks / "pre-commit").chmod(0o755)
    git(repo, "config", "core.hooksPath", str(hooks))
    return hooks / "pre-commit"


def owners(repo: Path) -> tuple[str, str, str]:
    """What the owner has staged, what they've edited beyond it, and the status."""
    return git(repo, "diff", "--cached"), git(repo, "diff"), git(repo, "status", "--porcelain", "--untracked-files=all")


def test_a_failed_transaction_takes_back_its_own_writes_and_leaves_the_owners_edits_and_staging(tmp_path, env):
    from engram import setup
    repo = make_repo(tmp_path / "r", {".engram/engram.toml": TOML, "notes.md": "# Notes\n", "old.md": "old\n"})
    cfg = repo / ".engram/engram.toml"
    cfg.write_text(TOML + "# staged by hand\n")
    (repo / "notes.md").write_text("# Notes\nstaged\n")
    git(repo, "add", ".engram/engram.toml", "notes.md")
    cfg.write_text(TOML + "# staged by hand\n# and edited again\n")
    (repo / "old.md").write_text("old\nedited by hand\n")
    was, refusing = owners(repo), hook(repo, "exit 1")
    with pytest.raises(RuntimeError, match="commit failed"):
        setup.exclude(Store(repo), "data/x.csv")
    assert owners(repo) == was and cfg.read_text() == TOML + "# staged by hand\n# and edited again\n"
    with pytest.raises(RuntimeError, match="commit failed"):
        with Store(repo).transaction() as tx:
            tx.add(OBSERVED, "- x\n")
            tx.write("wiki/new.md", "# New\n")
            tx.remove("old.md")
    assert owners(repo) == was and (repo / "old.md").read_text() == "old\nedited by hand\n"
    refusing.unlink()
    assert setup.exclude(Store(repo), "data/x.csv")
    assert git(repo, "show", "--name-only", "--format=", "HEAD").split() == [".engram/engram.toml"]
    assert git(repo, "diff", "--cached", "--name-only").split() == ["notes.md"]  # still the owner's to commit


def test_a_filing_waits_for_another_gits_hold_on_the_index_and_one_held_on_past_it_files_nothing(tmp_path, monkeypatch):
    import threading
    from engram import store
    repo = make_repo(tmp_path / "r", {".engram/engram.toml": TOML})
    lock = repo / ".git/index.lock"  # another git's, as an editor's `git status` holds it
    lock.write_text("")
    threading.Timer(1, lock.unlink).start()
    with Store(repo).transaction() as tx:
        tx.add(OBSERVED, "- x\n")
    assert git(repo, "status", "--porcelain") == "" and git(repo, "rev-list", "--count", "HEAD") == "2\n"
    monkeypatch.setattr(store, "INDEX_WAIT", 1)
    lock.write_text("")  # held past the wait
    with pytest.raises(RuntimeError, match="commit failed: .*index.lock"):
        with Store(repo).transaction() as tx:
            tx.add({**OBSERVED, "title": "y"}, "- y\n")
    lock.unlink()
    assert git(repo, "status", "--porcelain") == "" and git(repo, "rev-list", "--count", "HEAD") == "2\n"


def test_a_stop_while_git_commits_waits_for_git_so_no_index_lock_is_left(tmp_path):
    """The stop lands while git holds the index, running the pre-commit. Sent to engram alone (launchd's, through
    caffeinate), the commit lands and stands; sent to git too (Ctrl-C, systemd's), git ends as it does by itself, and
    the transaction takes back what it wrote."""
    from engram import llm
    repo = make_repo(tmp_path / "r", {".engram/engram.toml": TOML})
    for to in ("", "$PPID"):
        hook(repo, f"kill -TERM {os.getpid()} {to}\nsleep 1")
        with pytest.raises(llm.Stopped):
            with llm.stopping():
                with Store(repo).transaction() as tx:
                    tx.add({**OBSERVED, "title": f"x{to}"}, "- x\n")
        assert not (repo / ".git/index.lock").exists()
        assert git(repo, "status", "--porcelain") == ""  # no entry left uncommitted, none marked to be added
        assert git(repo, "rev-list", "--count", "HEAD") == "2\n"  # the first stop's filing, and only it


@pytest.fixture
def two_clones(tmp_path, env):
    """A record that pushes, cloned twice from one hub: `mine` files through engram, `theirs` is another box."""
    from engram import store
    hub = tmp_path / "hub.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(hub))
    make_repo(tmp_path / "seed", {".engram/engram.toml": '[domain]\nname = "medical"\nevents_dir = "events"\npush = true\n',
                                  "notes.md": "# Notes\n"}, origin=str(hub))
    git(tmp_path / "seed", "push", "-q", "-u", "origin", "main")
    out = {}
    for name in ("mine", "theirs"):
        git(tmp_path, "clone", "-q", str(hub), name)
        git(tmp_path / name, "config", "user.email", "t@example.com")
        git(tmp_path / name, "config", "user.name", "t")
        out[name] = tmp_path / name
    def theirs(rel, text):
        (out["theirs"] / rel).write_text(text)
        git(out["theirs"], "commit", "-qam", "theirs")
        git(out["theirs"], "push", "-q")
    def file_one():
        with Store(out["mine"]).transaction() as tx:
            tx.add({"title": "x", "date": "2026-10-18", "kind": "observation", "about": ["story/knee"]}, "- x\n")
    return {**out, "hub": hub, "theirs_commit": theirs, "file": file_one, "failure": lambda: store.push_failure(out["mine"])}


def conflicting(w):
    """Mine and theirs each change notes.md, mine unpushed; then a filing's push is rejected."""
    (w["mine"] / "notes.md").write_text("# Notes\nmine\n")
    git(w["mine"], "commit", "-qam", "mine")
    w["theirs_commit"]("notes.md", "# Notes\ntheirs\n")
    w["file"]()
    return w["failure"]()[1]


def spy_git(monkeypatch, effect=None):
    """Every git call the store makes, in order; `effect(self, args)` runs first and may raise or create files."""
    calls, real = [], Store._git
    def spied(self, *a):
        calls.append(a)
        if effect:
            effect(self, a)
        return real(self, *a)
    monkeypatch.setattr(Store, "_git", spied)
    return calls


def test_a_rejected_push_rebases_onto_the_upstream_and_pushes(two_clones):
    w = two_clones
    w["theirs_commit"]("notes.md", "# Notes\nfrom the other box\n")
    w["file"]()
    assert w["failure"]() is None
    assert git(w["hub"], "log", "--format=%s", "main").split("\n")[1] == "theirs"  # theirs kept, mine on top
    assert (w["mine"] / "notes.md").read_text() == "# Notes\nfrom the other box\n"
    assert git(w["mine"], "status", "--porcelain") == ""


def test_a_rebase_that_cant_apply_leaves_the_repo_as_it_was_and_names_the_file(two_clones):
    w, mine = two_clones, two_clones["mine"]
    said = conflicting(w)
    assert said.startswith("push rejected: notes.md conflicts with the upstream's") and "left as it was" in said
    assert git(mine, "status", "--porcelain") == "" and (mine / "notes.md").read_text() == "# Notes\nmine\n"
    assert not (mine / ".git/rebase-merge").exists() and not (mine / ".git/rebase-apply").exists()
    assert git(mine, "log", "-1", "--format=%s") != "theirs" and git(mine, "rev-list", "--count", "@{u}..HEAD") == "2\n"


def test_a_conflicting_file_is_named_as_it_is_spaces_and_accents_kept(two_clones):
    w, mine = two_clones, two_clones["mine"]
    for side, text in ((mine, "mine\n"), (w["theirs"], "theirs\n")):
        (side / "café plan.md").write_text(text)
        git(side, "add", "café plan.md")
        git(side, "commit", "-qm", "plan")
    git(w["theirs"], "push", "-q")
    w["file"]()
    assert "café plan.md conflicts with the upstream's" in w["failure"]()[1]


def test_uncommitted_changes_stop_the_rebase_and_stay_as_they_were(two_clones):
    w, mine = two_clones, two_clones["mine"]
    w["theirs_commit"]("notes.md", "# Notes\ntheirs\n")
    (mine / ".engram/engram.toml").write_text((mine / ".engram/engram.toml").read_text() + "# a hand edit\n")
    w["file"]()
    assert w["failure"]()[1].startswith("push rejected, the upstream moved on: uncommitted changes")
    assert (mine / ".engram/engram.toml").read_text().endswith("# a hand edit\n")
    assert git(mine, "status", "--porcelain") == " M .engram/engram.toml\n"
    git(mine, "commit", "-qam", "the hand edit")  # once it's committed, the next push rebases and lands
    assert Store(mine).push() and w["failure"]() is None


def test_an_untracked_file_in_the_rebases_way_is_named_as_the_cause(two_clones):
    w, mine = two_clones, two_clones["mine"]
    (w["theirs"] / "plan.md").write_text("theirs\n")
    git(w["theirs"], "add", "plan.md")
    git(w["theirs"], "commit", "-qm", "theirs")
    git(w["theirs"], "push", "-q")
    (mine / "plan.md").write_text("mine, never added\n")
    w["file"]()
    why = w["failure"]()[1]
    assert "untracked plan.md in the way" in why and "conflict" not in why and (mine / "plan.md").read_text() == "mine, never added\n"


def test_two_sides_that_conflicted_are_rebased_again_only_once_one_moves(two_clones, monkeypatch):
    w, mine = two_clones, two_clones["mine"]
    first = conflicting(w)
    calls = spy_git(monkeypatch)
    assert not Store(mine).push() and w["failure"]()[1] == first  # the hourly retry: nothing moved
    assert not [a for a in calls if a[0] == "rebase"]
    w["theirs_commit"]("notes.md", "# Notes\ntheirs, again\n")
    assert not Store(mine).push()
    assert [a for a in calls if a[0] == "rebase"]  # the upstream moved: tried again


def test_a_conflict_already_recorded_isnt_redone_by_the_next_filing(two_clones, monkeypatch):
    w, mine = two_clones, two_clones["mine"]
    first = conflicting(w)
    calls = spy_git(monkeypatch)
    with Store(mine).transaction() as tx:  # HEAD moves; the HEAD the rebase ran from stays and the upstream hasn't moved
        tx.add({"title": "y", "date": "2026-10-19", "kind": "observation", "about": ["story/knee"]}, "- y\n")
    assert w["failure"]()[1] == first and not [a for a in calls if a[0] == "rebase"]


def test_a_recorded_conflict_is_tried_again_once_the_head_it_ran_from_leaves_the_branch(two_clones, monkeypatch):
    w, mine = two_clones, two_clones["mine"]
    conflicting(w)
    git(mine, "reset", "-q", "--hard", "HEAD~2")  # the owner drops their conflicting commit and the filing on it
    (mine / "other.md").write_text("unrelated\n")
    git(mine, "add", "other.md")
    git(mine, "commit", "-qm", "unrelated")
    calls = spy_git(monkeypatch)
    assert Store(mine).push() and w["failure"]() is None  # the upstream hasn't moved, but HEAD left it: rebased, landed
    assert [a for a in calls if a[0] == "rebase"]
    assert git(w["hub"], "log", "--format=%s", "main").split("\n")[:2] == ["unrelated", "theirs"]


def test_a_file_whose_name_isnt_utf8_is_named_when_it_conflicts(two_clones):
    w, mine = two_clones, two_clones["mine"]
    name = os.fsdecode(b"caf\xe9.md")
    try:
        (mine / name).write_text("mine\n")
    except OSError as e:  # APFS, say, refuses a name that isn't UTF-8, so no such name reaches git there
        if e.errno != errno.EILSEQ:
            raise
        pytest.skip(f"this file system refuses a name that isn't UTF-8: {e}")
    for side, text in ((mine, "mine\n"), (w["theirs"], "theirs\n")):
        (side / name).write_text(text)
        git(side, "add", name)
        git(side, "commit", "-qm", "plan")
    git(w["theirs"], "push", "-q")
    w["file"]()  # its commit has landed, so the push must not raise
    assert "caf\\xe9.md conflicts with the upstream's" in w["failure"]()[1]
    assert not (mine / ".git/rebase-merge").exists()


@pytest.mark.parametrize("call", ["status", "fetch", "rebase"])
def test_a_git_call_that_times_out_is_a_failed_push_never_an_exception(two_clones, monkeypatch, call):
    w = two_clones
    def slow(self, a):
        if a[0] == call:
            raise subprocess.TimeoutExpired("git", 1)
    w["theirs_commit"]("notes.md", "# Notes\ntheirs\n")
    spy_git(monkeypatch, slow)
    w["file"]()  # the transaction's push: its commit has landed, so it must not raise
    assert "timed out" in w["failure"]()[1]


def test_a_rebase_whose_answer_is_lost_is_aborted_and_the_repo_left_as_it_was(two_clones, monkeypatch):
    from engram import store
    w, mine, real = two_clones, two_clones["mine"], Store._git
    def lost(self, *a):
        r = real(self, *a)
        if a[:2] == ("rebase", "-q"):  # git stopped on the conflict, and its answer never came
            raise subprocess.TimeoutExpired("git", 1)
        return r
    monkeypatch.setattr(Store, "_git", lost)
    said = conflicting(w)
    assert said == f"push rejected, then a git call timed out after {store.PUSH_TIMEOUT}s; the repo left as it was"
    assert not (mine / ".git/rebase-merge").exists() and git(mine, "status", "--porcelain") == ""
    assert "theirs" not in git(mine, "log", "--format=%s", "HEAD").split("\n")


def session_start_line(mine, monkeypatch) -> str:
    """The session-start line once the hourly job, its file written before, has retried the push and failed FAILS runs
    in a row: each run's retry and its row, as `hourly.run` makes them."""
    from datetime import timedelta
    from engram import capture, hourly, setup
    with contextlib.closing(capture.db()) as c, c:
        c.execute("INSERT INTO repo VALUES (?, ?, ?, ?)", ("medical", str(mine), "{}", None))
    monkeypatch.setattr(setup, "repair", lambda d: [])
    monkeypatch.setattr(setup, "repair_jobs", lambda: [])
    monkeypatch.setattr(setup, "job_written", lambda: capture._now() - timedelta(hours=hourly.FAILS + 1))
    for _ in range(hourly.FAILS):
        out = {"error": None}
        hourly.retry_push(mine, out)
        with contextlib.closing(capture.db()) as c, c:
            c.execute("INSERT INTO run (at, ok, error) VALUES (?, ?, ?)",
                      (capture._now().isoformat(timespec="seconds"), int(out["error"] is None), out["error"]))
    return hourly.needs_fixing(hourly.failing())


def test_the_session_start_line_names_the_file_that_conflicts(two_clones, monkeypatch):
    conflicting(two_clones)
    assert "notes.md conflicts with the upstream's" in session_start_line(two_clones["mine"], monkeypatch)


def stopped_am(mine):
    """The owner's `git am`, stopped on a patch that doesn't apply: HEAD stays on its branch."""
    (mine / "edit.patch").write_text("From 0000000000000000000000000000000000000000 Mon Sep 17 00:00:00 2001\n"
                                     "From: t <t@example.com>\nDate: Thu, 1 Oct 2026 00:00:00 +0000\nSubject: [PATCH] edit\n\n---\n"
                                     "diff --git a/gone.md b/gone.md\n--- a/gone.md\n+++ b/gone.md\n@@ -1 +1 @@\n-old\n+new\n")
    assert subprocess.run(["git", "-C", str(mine), "am", "-q", "edit.patch"], capture_output=True).returncode
    (mine / "edit.patch").unlink()
    assert git(mine, "symbolic-ref", "HEAD") == "refs/heads/main\n"


def test_an_am_under_way_stops_the_rebase_and_is_never_called_a_conflict_nor_a_rebase(two_clones):
    w, mine = two_clones, two_clones["mine"]
    stopped_am(mine)
    w["theirs_commit"]("notes.md", "# Notes\ntheirs\n")
    w["file"]()
    why = w["failure"]()[1]
    assert "an am is under way here, so no rebase onto it; finish it" in why
    assert "conflict" not in why and "abort" not in why  # `git am --abort` would throw the owner's am away
    assert (mine / ".git/rebase-apply").exists()  # the owner's am is still theirs to finish


def test_an_am_stopped_on_a_conflict_is_named_not_taken_for_uncommitted_changes(two_clones):
    w, mine = two_clones, two_clones["mine"]
    git(mine, "checkout", "-q", "-b", "side")
    (mine / "notes.md").write_text("# Notes\nside\n")
    git(mine, "commit", "-qam", "side")
    (mine / "side.patch").write_text(git(mine, "format-patch", "-1", "--stdout"))
    git(mine, "checkout", "-q", "main")
    (mine / "notes.md").write_text("# Notes\nmine\n")
    git(mine, "commit", "-qam", "mine")
    w["theirs_commit"]("notes.md", "# Notes\ntheirs\n")
    assert subprocess.run(["git", "-C", str(mine), "am", "-3", "-q", "side.patch"], capture_output=True).returncode
    assert "UU notes.md" in git(mine, "status", "--porcelain")
    assert not Store(mine).push()
    assert "an am is under way here, so no rebase onto it; finish it" in w["failure"]()[1]
    assert (mine / ".git/rebase-apply").exists()


def test_a_push_that_fails_during_an_am_keeps_gits_own_line(two_clones):
    w, mine = two_clones, two_clones["mine"]
    stopped_am(mine)
    git(mine, "commit", "-q", "--allow-empty", "-m", "mine")
    git(mine, "remote", "set-url", "origin", str(w["hub"]) + "-gone")  # the hub can't be reached
    assert not Store(mine).push()
    why = w["failure"]()[1]
    assert "gone" in why and "under way" not in why


def test_a_rebase_of_the_owners_under_way_is_named_by_every_push_in_one_line(two_clones, monkeypatch):
    w, mine = two_clones, two_clones["mine"]
    (mine / "notes.md").write_text("# Notes\nmine\n")
    git(mine, "commit", "-qam", "mine")
    w["theirs_commit"]("notes.md", "# Notes\ntheirs\n")
    git(mine, "fetch", "-q")
    assert subprocess.run(["git", "-C", str(mine), "rebase", "-q", "origin/main"], capture_output=True).returncode  # stopped
    for _ in range(2):  # the filing's push, then the hourly retry
        assert not Store(mine).push()
        why = w["failure"]()[1]
        assert why == "a rebase is under way here, so the branch can't be pushed; finish or abort it"
    assert (mine / ".git/rebase-merge").exists()  # still the owner's to finish
    line = session_start_line(mine, monkeypatch)
    assert line.count("under way") == 1 and "(push mine: a rebase is under way here, so the branch can't be pushed; finish or abort it)" in line


@pytest.mark.parametrize("off", ["rebase", "checkout"])
def test_a_filing_while_head_is_on_no_branch_stops_before_its_commit(two_clones, off):
    """Mid-rebase (the owner's, or one a SIGKILL cut off) or on a commit checked out, a commit would sit on no branch,
    and the rebase's abort would drop it after the session's mark had moved: the filing is refused and taken back, so
    the mark stays and the next run files it once the branch is back."""
    w, mine = two_clones, two_clones["mine"]
    (mine / "notes.md").write_text("# Notes\nmine\n")
    git(mine, "commit", "-qam", "mine")
    if off == "rebase":
        w["theirs_commit"]("notes.md", "# Notes\ntheirs\n")
        git(mine, "fetch", "-q")
        assert subprocess.run(["git", "-C", str(mine), "rebase", "-q", "origin/main"], capture_output=True).returncode
    else:
        git(mine, "checkout", "-q", "--detach")
    head, was = git(mine, "rev-parse", "HEAD"), git(mine, "status", "--porcelain")
    why = "a rebase is under way here" if off == "rebase" else "HEAD is on no branch here"
    with pytest.raises(RuntimeError, match=f"commit refused: {why}, so nothing is filed until"):
        w["file"]()
    assert git(mine, "rev-parse", "HEAD") == head and git(mine, "status", "--porcelain") == was
    assert not Store(mine).events()


@pytest.mark.parametrize("to", ["engram", "engram and git"])
def test_a_stop_during_the_pushs_rebase_leaves_no_rebase_under_way(two_clones, to):
    """The stop lands as the rebase picks the filing's commit: sent to engram alone, git finishes the rebase first; sent
    to git too, git stops part way, and engram aborts the rebase it started. Either way the branch is back, and the
    hourly retry pushes it."""
    from engram import llm
    w, mine = two_clones, two_clones["mine"]
    w["theirs_commit"]("notes.md", "# Notes\ntheirs\n")  # the filing's push is rejected, and rebased
    once = mine.parent / "stopped"
    hooks = hook(mine, "exit 0").parent
    (hooks / "post-commit").write_text(f'#!/bin/sh\n[ -d "$(git rev-parse --git-path rebase-merge)" ] && [ ! -e {once} ] || exit 0\n'
                                       f"touch {once}\nkill -TERM {os.getpid()} {'$PPID' if to != 'engram' else ''}\nsleep 1\n")
    (hooks / "post-commit").chmod(0o755)
    with pytest.raises(llm.Stopped):
        with llm.stopping():
            w["file"]()
    assert once.exists() and not (mine / ".git/rebase-merge").exists() and not (mine / ".git/index.lock").exists()
    assert git(mine, "symbolic-ref", "HEAD") == "refs/heads/main\n" and git(mine, "status", "--porcelain") == ""
    assert Store(mine).push() and git(w["hub"], "log", "--format=%s", "main").split("\n")[1] == "theirs"


def test_a_repo_git_cant_read_keeps_gits_own_line_and_its_advice(two_clones, monkeypatch):
    w, mine = two_clones, two_clones["mine"]
    git(mine, "commit", "-q", "--allow-empty", "-m", "mine")
    monkeypatch.setenv("GIT_TEST_ASSUME_DIFFERENT_OWNER", "1")  # as a repo owned by another user reads to git
    assert not Store(mine).push()
    why = w["failure"]()[1]
    assert "safe.directory" in why and "under way" not in why


def test_a_check_for_a_rebase_that_times_out_after_a_failed_push_keeps_gits_line(two_clones, monkeypatch):
    w, mine = two_clones, two_clones["mine"]
    git(mine, "commit", "-q", "--allow-empty", "-m", "mine")
    git(mine, "remote", "set-url", "origin", str(w["hub"]) + "-gone")
    def slow(self, a):
        if a[0] in ("symbolic-ref", "rev-parse"):
            raise subprocess.TimeoutExpired("git", 1)
    spy_git(monkeypatch, slow)
    assert not Store(mine).push() and "gone" in w["failure"]()[1]


def test_a_rebase_waits_for_the_repos_write_lock_so_a_commit_made_meanwhile_is_kept(two_clones):
    import fcntl
    import threading
    import time
    from engram import store
    w, mine = two_clones, two_clones["mine"]
    w["theirs_commit"]("notes.md", "# Notes\ntheirs\n")
    (mine / "own.md").write_text("mine\n")
    git(mine, "add", "own.md")
    git(mine, "commit", "-qm", "mine, unpushed")
    head = git(mine, "rev-parse", "HEAD")
    with open(store.lock_file(mine), "w") as fh:  # another engram writer holds the repo
        fcntl.flock(fh, fcntl.LOCK_EX)
        pushing = threading.Thread(target=lambda: Store(mine).push())
        pushing.start()
        time.sleep(1.5)
        assert git(mine, "rev-parse", "HEAD") == head  # no rebase under a writer
        (mine / "filed.md").write_text("filed meanwhile\n")
        git(mine, "add", "filed.md")
        git(mine, "commit", "-qm", "filed meanwhile")
        fcntl.flock(fh, fcntl.LOCK_UN)
    pushing.join(30)
    assert w["failure"]() is None
    assert git(w["hub"], "log", "--format=%s", "main").split("\n")[:3] == ["filed meanwhile", "mine, unpushed", "theirs"]


@pytest.mark.parametrize("why", ["index.lock", "timeout"])
def test_an_abort_that_fails_says_the_repo_is_mid_rebase(two_clones, monkeypatch, why):
    from engram import store
    w, mine = two_clones, two_clones["mine"]
    def blocked(self, a):
        if a[:2] == ("rebase", "--abort"):
            if why == "timeout":
                raise subprocess.TimeoutExpired("git", 1)
            (mine / ".git/index.lock").write_text("")  # another git holds the index, and keeps it
    spy_git(monkeypatch, blocked)
    monkeypatch.setattr(store, "INDEX_WAIT", 1)
    said = conflicting(w)
    assert "notes.md conflicts" in said and "mid-rebase" in said and "left as it was" not in said
    assert (mine / ".git/rebase-merge").exists()
    assert not Store(mine).push()  # the hourly retry, HEAD detached: engram's line, not git's advice on branches
    assert w["failure"]()[1] == "a rebase is under way here, so the branch can't be pushed; finish or abort it"


@pytest.mark.parametrize("held", [0, 1])
def test_an_abort_waits_a_few_seconds_for_another_gits_index_lock(two_clones, monkeypatch, held):
    """Another git holds the index as the abort is first tried: for a second, or only for that moment."""
    import threading
    w, mine, real = two_clones, two_clones["mine"], Store._git
    lock, tried = mine / ".git/index.lock", []
    def git_(self, *a):
        if a[:2] != ("rebase", "--abort") or tried:
            return real(self, *a)
        tried.append(a)
        lock.write_text("")
        if held:
            threading.Timer(held, lock.unlink).start()
            return real(self, *a)
        try:
            return real(self, *a)
        finally:
            lock.unlink()  # gone before engram's next git call
    monkeypatch.setattr(Store, "_git", git_)
    assert "left as it was" in conflicting(w)
    assert not (mine / ".git/rebase-merge").exists() and git(mine, "status", "--porcelain") == ""


def test_an_unpushed_merge_of_the_owners_is_kept_through_the_rebase(two_clones):
    w, mine = two_clones, two_clones["mine"]
    git(mine, "checkout", "-qb", "side")
    (mine / "side.md").write_text("side\n")
    git(mine, "add", "side.md")
    git(mine, "commit", "-qm", "side")
    git(mine, "checkout", "-q", "main")
    git(mine, "merge", "-q", "--no-ff", "-m", "merge side", "side")
    w["theirs_commit"]("notes.md", "# Notes\ntheirs\n")
    w["file"]()
    assert w["failure"]() is None
    assert git(w["hub"], "log", "--merges", "--format=%s", "main").split("\n")[:1] == ["merge side"]
    assert git(w["hub"], "log", "-1", "--format=%P", "main~1").count(" ") == 1  # the filing sits on the merge, kept


@pytest.mark.parametrize("how", ["resolved", "ours", "edited"])
def test_a_merge_made_by_hand_is_never_rebased_and_is_named(two_clones, monkeypatch, how):
    """Resolved conflicts in the rebuilt merge; `ours` (a side thrown away) and `edited` (a clean merge, edited before
    its commit) are rebuilt cleanly, so only the tree comparison keeps a rebase from losing what the owner made."""
    w, mine = two_clones, two_clones["mine"]
    git(mine, "checkout", "-qb", "side")
    side = "notes.md" if how == "resolved" else "side.md"  # side.md: a file main doesn't touch
    (mine / side).write_text("# Notes\nside\n")
    git(mine, "add", side)
    git(mine, "commit", "-qm", "side")
    git(mine, "checkout", "-q", "main")
    (mine / "notes.md").write_text("# Notes\nmain\n")
    git(mine, "commit", "-qam", "main")
    if how == "ours":
        git(mine, "merge", "-q", "-s", "ours", "-m", "merge side", "side")
    else:
        subprocess.run(["git", "-C", str(mine), "merge", "-q", "--no-commit", "side"], capture_output=True)
        (mine / "notes.md").write_text("# Notes\nboth\n")  # the owner's resolution, or an edit inside a clean merge
        git(mine, "commit", "-qam", "merge side")
    merge, tree = git(mine, "rev-parse", "HEAD").strip(), git(mine, "ls-tree", "-r", "HEAD").strip()
    (w["theirs"] / "other.md").write_text("theirs\n")  # the upstream moves elsewhere
    git(w["theirs"], "add", "other.md")
    git(w["theirs"], "commit", "-qm", "theirs")
    git(w["theirs"], "push", "-q")
    upstream = git(w["hub"], "rev-parse", "main")
    calls = spy_git(monkeypatch)
    w["file"]()
    assert git(w["hub"], "rev-parse", "main") == upstream  # the hub never gets a merge made again without the owner's tree
    assert git(mine, "rev-parse", "HEAD~1").strip() == merge and git(mine, "ls-tree", "-r", "HEAD~1").strip() == tree
    assert (mine / "notes.md").read_text() == ("# Notes\nmain\n" if how == "ours" else "# Notes\nboth\n")
    assert (mine / "side.md").exists() == (how == "edited") and git(mine, "status", "--porcelain") == ""
    why = (w["failure"]() or ("", ""))[1]
    assert f"merge {merge[:10]}" in why and "merge the upstream in (git pull --no-rebase) and push" in why and "conflict" not in why
    assert not [a for a in calls if a[0] == "rebase"]
    git(mine, "pull", "-q", "--no-rebase", "--no-edit")  # as the line says, whatever the owner's pull config
    assert Store(mine).push() and git(w["hub"], "rev-parse", "main~2").strip() == merge  # their merge, as they made it
