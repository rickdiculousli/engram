import subprocess
import sys
import textwrap
import time

import pytest

from conftest import NOTES_PACK, git, make_repo, health
from engram import config, evalset, ingest, search, usage
from engram.cli import main
from engram.index import cut, open_index
from engram.paths import index_path
from engram.scope import resolve
from engram.sources import sections
from engram.store import Store


RECORD = textwrap.dedent("""\
    # Log

    ## Knee brace
    Knee brace at K5/K6 complete, K2-K3 next.

    ## Supplements
    Zeta-R-XL 600mg daily, zentrafen 20mg at night.

    ## Trade
    ZQXA add on 2026-02-06; ZQX staking yield checked.

    ## Error
    error: ENOENT: no such file or directory, open 'kb.sqlite'

    ## Net A
    the upstream said connection refused by host after retry

    ## Net B
    host refused the connection then retried and said ok

    ## Lab
    HbA1c 5.4% fasting glucose normal
    """)


@pytest.fixture
def medical(env):
    repo = make_repo(env["tmp"] / "med", {"log.md": RECORD, "notes/plan.md": "# Plan\n\nWalk daily.\n",
                                          "rows.jsonl": '{"id": "x1", "date": "2026-07-17", "entity": "Med X"}\n'},
                     origin="git@github.com:example/med.git")
    env["set_repo"]("medical", repo, remotes=["github.com:example/med"])
    main(["ingest", "--repo", "medical"])
    return repo


@pytest.mark.fast
@pytest.mark.parametrize("query, heading", [
    ("K5", "Knee brace"), ("K5/K6", "Knee brace"), ("20mg", "Supplements"), ("Zeta-R-XL", "Supplements"),
    ("2026-02-06", "Trade"), ("HbA1c", "Lab"), ("ENOENT", "Error"),
])
def test_tokens_find_the_right_section(medical, query, heading):
    top = search.search(query, ["medical"], limit=3)
    assert top and top[0]["ref"] == f"log.md#{heading}"


def test_a_question_reads_the_record_again_only_when_it_changed(medical, monkeypatch, capsys):
    import fcntl
    from datetime import timedelta
    from engram import ingest
    from engram.paths import data_path
    reads, real = [], ingest._record
    monkeypatch.setattr(ingest, "_record", lambda d, derived: reads.append((d, derived)) or real(d, derived))
    main(["search", "HbA1c", "--repo", "medical"])
    assert reads == []  # nothing changed since the ingest
    (medical / "notes/plan.md").write_text("# Plan\n\nWalk daily, and stretch the zygomorph.\n")  # saved, not committed
    capsys.readouterr()
    main(["search", "zygomorph", "--repo", "medical"])
    assert "notes/plan.md" in capsys.readouterr().out and reads == [("medical", False)]  # the files only: nothing built by searching
    main(["search", "zygomorph", "--repo", "medical"])
    assert len(reads) == 1
    monkeypatch.setattr(ingest, "STALE", timedelta(0))  # a pack's own sources aren't in git: those are read again by the clock
    main(["search", "zygomorph", "--repo", "medical"])
    assert len(reads) == 1
    monkeypatch.setattr(ingest, "_own_sources", lambda d: True)
    main(["search", "zygomorph", "--repo", "medical"])
    assert len(reads) == 2
    monkeypatch.setattr(ingest, "PATIENCE", 0.2)
    with open(data_path("{domain}.lock", "medical"), "a") as held:  # a read under way: a question waits a little, then answers
        fcntl.flock(held, fcntl.LOCK_EX)
        main(["search", "zygomorph", "--repo", "medical"])
        assert len(reads) == 2
    main(["search", "zygomorph", "--repo", "medical"])
    assert len(reads) == 3
    monkeypatch.undo()


def test_a_record_in_a_subfolder_of_a_bigger_repo_is_read_again_at_each_edit(env, capsys):
    outer = make_repo(env["tmp"] / "outer", {"notes/plan.md": "# Plan\n\nWalk daily.\n", "other/x.md": "# X\n\nElsewhere.\n"})
    env["set_repo"]("notes", outer / "notes")
    main(["ingest", "--repo", "notes"])
    for word in ("zygomorph", "quixotry"):  # a second edit to a file git already calls changed
        (outer / "notes/plan.md").write_text(f"# Plan\n\nWalk daily, and mind the {word}.\n")
        capsys.readouterr()
        main(["search", word, "--repo", "notes"])
        assert "plan.md" in capsys.readouterr().out, word
    (outer / "notes/plan.md").unlink()  # and a file that's gone
    capsys.readouterr()
    main(["search", "quixotry", "--repo", "notes"])
    assert "plan.md" not in capsys.readouterr().out


@pytest.mark.fast
def test_claudes_window_is_the_projects_setting_then_the_users_then_the_default(tmp_path, monkeypatch):
    from pathlib import Path
    from engram import cli
    proj, home = make_repo(tmp_path / "proj", {"a.md": "x\n"}), tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    (proj / ".claude").mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.chdir(proj)
    assert cli._window() == cli.WINDOW
    (home / ".claude/settings.json").write_text('{"bashOutputMaxChars": 50000}')
    assert cli._window() == 50000
    (proj / ".claude/settings.json").write_text('{"bashOutputMaxChars": 100000}')
    assert cli._window() == 100000
    (proj / ".claude/settings.json").write_text("{not json")  # one that won't parse is ignored
    assert cli._window() == 50000


@pytest.mark.fast
def test_exact_phrase_excludes_reordered_words(medical):
    refs = [r["ref"] for r in search.search('"connection refused"', ["medical"])]
    assert refs == ["log.md#Net A"]


@pytest.mark.fast
def test_jsonl_rows_are_records(medical):
    assert search.search("Med X", ["medical"])[0]["ref"] == "rows.jsonl:1"


@pytest.mark.fast
def test_ingest_twice_changes_nothing(medical, env):
    idx = open_index(index_path("medical"))
    again = idx.sync_source(sections.SOURCE, cut(sections.docs_for(config.load()["medical"], Store(medical))[0]))
    idx.close()
    assert again["added"] == again["changed"] == again["removed"] == 0


CURRENT = """
from engram.pack import Current
pack.current = Current(entity_kind="med-change", entity_prefix="med", detail="dose", statuses=("taking", "stopped"),
                       group="medications", sections=("medications", "stopped"))
"""


@pytest.fixture
def entries(env):
    """A record whose entries are indexed as themselves, with where things stand and ways in drawn from them."""
    (env["tmp"] / "pack").mkdir()
    (env["tmp"] / "pack/__init__.py").write_text((NOTES_PACK / "__init__.py").read_text() + CURRENT)
    toml = ('[domain]\nname = "medical"\nevents_dir = "events"\n[index]\nevents = true\nexclude = ["events/"]\n'
            '[about]\nprefixes = ["series", "story"]\n[ways.treatment]\nentities = "med-change"\nseries_about = true\n')
    repo = make_repo(env["tmp"] / "med", {".engram/engram.toml": toml, "notes/plan.md": "# Plan\n\nWalk daily.\n"})
    st = Store(repo)
    with st.transaction():
        a = st.add({"kind": "med-change", "entity": "Med X", "status": "taking", "date": "2026-03-01", "about": ["series/meds"],
                    "title": "Med X", "recorded": "2026-03-01T09:00:00-08:00"}, "- dose: 10mg")
        b = st.add({"kind": "observation", "title": "Knee better on Med X", "date": "2026-03-09",
                    "about": ["story/knee", "series/walks"], "recorded": "2026-03-09T09:00:00-08:00"}, "- the knee is better")
        st.add({"kind": "link", "from": a.id, "to": b.id, "family": "timeline", "rel": "led-to", "about": ["story/knee"]}, "")
    env["set_repo"]("medical", repo, pack=env["tmp"] / "pack")
    return repo


def test_a_refresh_reads_each_entry_and_the_links_once(entries, monkeypatch):
    """Every step of a read (the entries' rows, where things stand, the story links, the ways in) works from one read
    of the record's entries and links."""
    import pathlib
    reads, read_text = [], pathlib.Path.read_text

    def counted(self, *a, **k):
        if self.is_relative_to(entries / "events"):
            reads.append(self.relative_to(entries).as_posix())
        return read_text(self, *a, **k)
    monkeypatch.setattr(pathlib.Path, "read_text", counted)
    out = ingest.record("medical")
    assert "failed" not in out and "where things stand 1" in out and "story links 1" in out
    assert sorted(reads) == sorted(set(reads)) and "events/links.jsonl" in reads and len(reads) == 3  # two entries, the links


def test_a_search_reads_where_a_thing_stands_from_the_index(entries, monkeypatch, capsys):
    """An older entry on a thing's chain comes with where the thing stands now, read from the index the last read of the
    record left, so a search reads none of the record's entries; a dose filed since shows once the record is read."""
    import pathlib
    st = Store(entries)
    with st.transaction():
        st.add({"kind": "med-change", "entity": "Med X", "status": "taking", "date": "2026-04-01", "about": ["series/meds"],
                "title": "Med X up", "recorded": "2026-04-01T09:00:00-07:00"}, "- dose: 20mg")
    main(["ingest", "--repo", "medical"])
    reads, read_text = [], pathlib.Path.read_text
    monkeypatch.setattr(pathlib.Path, "read_text", lambda self, *a, **k: (
        reads.append(self) if self.is_relative_to(entries / "events") else None, read_text(self, *a, **k))[1])
    capsys.readouterr()
    main(["search", "Med X 10mg", "--repo", "medical"])
    assert "now: Med X: taking since 2026-03-01 (dose changed 2026-04-01). 20mg" in capsys.readouterr().out and not reads
    with st.transaction():
        st.add({"kind": "med-change", "entity": "Med X", "status": "taking", "date": "2026-05-01", "about": ["series/meds"],
                "title": "Med X up again", "recorded": "2026-05-01T09:00:00-07:00"}, "- dose: 30mg")
    main(["search", "Med X 10mg", "--repo", "medical"])
    assert "now: Med X: taking since 2026-03-01 (dose changed 2026-05-01). 30mg" in capsys.readouterr().out


def test_a_search_a_timeline_and_an_open_look_rows_up_by_an_index(entries, monkeypatch, capsys):
    """What a question waits on looks its rows up by an index: no statement a search, a timeline or an open runs scans a
    table of the index or the usage log, but for the lists read whole (the sources' state for the header, the ways in a
    question is matched against, the threads and ways a timeline names)."""
    import sqlite3
    main(["ingest", "--repo", "medical"])
    for _ in range(3):
        main(["search", "Med X knee", "--repo", "medical"])
    ran, connect = [], sqlite3.connect

    def traced(*a, **k):
        db = connect(*a, **k)
        db.set_trace_callback(lambda sql: ran.append((str(a[0]), sql)))
        return db
    monkeypatch.setattr(sqlite3, "connect", traced)
    main(["search", "Med X knee", "--repo", "medical"])
    main(["timeline", "knee", "--repo", "medical"])
    main(["timeline", "how is the knee on Med X", "--repo", "medical"])
    main(["show", "notes/plan.md#Plan", "--repo", "medical"])
    monkeypatch.setattr(sqlite3, "connect", connect)
    capsys.readouterr()
    scans = set()
    for path, sql in ran:
        if not sql.startswith("SELECT") or any(w in sql for w in ("sqlite_master", "doc_fts_", "FROM ingest_state",
                                                                   "kind, key, phrase FROM way", "FROM way WHERE kind NOT IN",
                                                                   "DISTINCT story FROM on_story")):
            continue
        with connect(path.removeprefix("file:").split("?")[0]) as db:
            plan = [r[3] for r in db.execute("EXPLAIN QUERY PLAN " + sql)]
        scans |= {f"{p} in: {sql[:90]}" for p in plan if p.startswith("SCAN ") and "VIRTUAL TABLE" not in p}
    assert ran and not scans


def test_a_read_writes_only_the_file_that_changed_and_keeps_its_order(entries, monkeypatch, capsys):
    """A read of the record writes only what changed since the last: nothing when nothing did, and for one file edited,
    its own rows, no story link, thread or way in. A section put above the file's others reads first, as the file has it."""
    import re
    import sqlite3
    main(["ingest", "--repo", "medical"])
    ran, connect = [], sqlite3.connect

    def traced(*a, **k):
        db = connect(*a, **k)
        db.set_trace_callback(lambda sql: ran.append(sql) if str(a[0]).endswith(str(index_path("medical"))) else None)
        return db
    monkeypatch.setattr(sqlite3, "connect", traced)
    writes = lambda: [s for s in ran if re.match(r"(INSERT|UPDATE|DELETE|REPLACE)\b", s) and "ingest_state" not in s]
    main(["ingest", "--repo", "medical"])
    assert ran and writes() == []
    (entries / "notes/plan.md").write_text("# Goal\n\nThe knee strong again.\n\n# Plan\n\nWalk daily, and swim.\n")
    main(["ingest", "--repo", "medical"])
    assert writes() and all(re.match(r"(INSERT INTO doc|DELETE FROM doc)\b.*'notes/plan\.md#", s, re.S) for s in writes())
    capsys.readouterr()
    main(["show", "notes/plan.md", "--repo", "medical"])
    out = capsys.readouterr().out
    assert out.index("[ref: notes/plan.md#Goal]") < out.index("[ref: notes/plan.md#Plan]") and "and swim" in out


@pytest.mark.fast
def test_ingest_tracks_edits_and_removals(medical):
    (medical / "log.md").write_text(RECORD.replace("HbA1c 5.4%", "HbA1c 5.6%"))
    (medical / "notes/plan.md").unlink()
    idx = open_index(index_path("medical"))
    s = idx.sync_source(sections.SOURCE, cut(sections.docs_for(config.load()["medical"], Store(medical))[0]))
    idx.close()
    assert (s["changed"], s["removed"]) == (1, 1)
    assert "5.6%" in search.search("HbA1c", ["medical"])[0]["snip"]


@pytest.mark.fast
def test_a_folder_outside_git_is_searched_and_its_hidden_files_skipped(env, tmp_path):
    notes = tmp_path / "notes"
    (notes / ".obsidian").mkdir(parents=True)
    (notes / ".obsidian/app.md").write_text("# Settings\n\nbasil\n")
    (notes / "beds.md").write_text("# Beds\n\n## South bed\nThe basil bolted.\n")
    env["set_repo"]("notes", notes, pack=None)
    main(["ingest", "--repo", "notes"])
    assert [r["ref"] for r in search.search("basil", ["notes"])] == ["beds.md#South bed"]
    assert resolve(notes, config.load()) == ["notes"]


@pytest.mark.fast
def test_one_page_with_bad_front_matter_is_skipped_by_name_and_the_rest_still_refreshes(env, tmp_path, capsys):
    notes = tmp_path / "vault"
    (notes / ".obsidian").mkdir(parents=True)  # a vault, whose own reading of front matter comes after
    (notes / "beds.md").write_text("---\ntags: [garden]\n---\n# Beds\n\n## South bed\nThe basil bolted.\n")
    (notes / "broken.md").write_text("---\ntitle: [unclosed\n---\n# Broken\n\nbasil here too\n")
    (notes / "odd.md").write_text("---\ntitle: a\x01b\n---\n# Odd\n")  # a control character YAML refuses
    env["set_repo"]("notes", notes, pack=None)
    main(["ingest", "--repo", "notes"])
    assert [r["ref"] for r in search.search("basil", ["notes"])] == ["beds.md#South bed"]
    (notes / "beds.md").write_text("# Beds\n\n## North bed\nThe basil thrived.\n")  # an edit after it is still read
    main(["ingest", "--repo", "notes"])
    assert [r["ref"] for r in search.search("basil", ["notes"])] == ["beds.md#North bed"]
    capsys.readouterr()
    health(main)
    told = capsys.readouterr().out
    named = [l for l in told.splitlines() if "broken.md" in l]
    assert len(named) == 1 and "skipped" in named[0] and "broken.md (line 2: " in named[0]
    assert "odd.md (unacceptable character #x0001" in named[0] and "<unicode string>" not in told  # each in one line
    (notes / "broken.md").write_text("---\ntitle: mended\n---\n# Broken\n\nbasil here too\n")
    main(["ingest", "--repo", "notes"])
    health(main)
    assert "broken.md" not in capsys.readouterr().out and len(search.search("basil", ["notes"])) == 2


@pytest.mark.fast
def test_a_yaml_comment_in_front_matter_is_no_heading():
    page = "---\ntitle: Beds\n# a comment in the properties\n---\n# Beds\nThe basil bolted.\n"
    assert sections.md_sections(page) == [([], "---\ntitle: Beds\n# a comment in the properties\n---"),
                                          (["Beds"], "# Beds\nThe basil bolted.")]


def test_search_works_while_an_ingest_holds_a_write(medical, env, tmp_path):
    flag = tmp_path / "locked"
    holder = subprocess.Popen([sys.executable, "-c", textwrap.dedent(f"""
        import sqlite3, time, pathlib
        db = sqlite3.connect({str(index_path('medical'))!r}, isolation_level=None)
        db.execute("BEGIN IMMEDIATE")
        db.execute("UPDATE doc SET body = body || ' x' WHERE ref = 'log.md#Lab'")
        pathlib.Path({str(flag)!r}).write_text("1")
        time.sleep(5)
        db.execute("ROLLBACK")
    """)])
    for _ in range(100):
        if flag.exists():
            break
        time.sleep(0.05)
    assert flag.exists()
    assert search.search("HbA1c", ["medical"])[0]["ref"] == "log.md#Lab"
    holder.kill()


def test_scope_follows_the_repo_including_worktrees(medical, env, tmp_path):
    doms = config.load()
    assert resolve(medical, doms) == ["medical"]
    wt = tmp_path / "wt"
    git(medical, "worktree", "add", "-q", str(wt), "-b", "side")
    assert resolve(wt, doms) == ["medical"]
    with pytest.raises(SystemExit, match="not in a repo engram serves; known: medical, general; pass --repo"):
        resolve(tmp_path, doms)
    assert resolve(tmp_path, doms, "all") == list(config.load())
    assert resolve(medical, doms, "medical,general") == ["medical", "general"]


def test_scope_is_the_deepest_configured_folder_holding_cwd_then_the_repo_then_the_remote(env, tmp_path):
    from pathlib import Path
    outer = make_repo(tmp_path / "outer", {"inner/a.md": "# A\n", "inner/deep/b.md": "# B\n"})
    other = make_repo(tmp_path / "other", {"a.md": "# A\n"}, origin="git@github.com:example/notes-archive.git")
    clone = make_repo(tmp_path / "clone", {"a.md": "# A\n"}, origin="git@github.com:example/notes.git")
    theirs = make_repo(tmp_path / "theirs", {"a.md": "# A\n"}, origin="https://github.com/myexample/notes")
    hosted = make_repo(tmp_path / "hosted", {"a.md": "# A\n"}, origin="ssh://box/srv/git/papers.git")
    example = Path(__file__).resolve().parents[1] / "examples/notes"  # a folder inside engram's own checkout
    env["set_repo"]("outer", outer)
    env["set_repo"]("inner", outer / "inner")
    env["set_repo"]("notes", tmp_path / "elsewhere", remotes=["github.com:example/notes", "example/notes"])
    env["set_repo"]("garden", example)
    env["set_repo"]("papers", tmp_path / "away", remotes=["/srv/git/papers.git"])
    doms = config.load()
    assert resolve(outer / "inner/deep", doms) == ["inner"]  # a folder inside another git repo, the deepest match
    assert resolve(outer, doms) == ["outer"]
    assert resolve(example / "garden", doms) == ["garden"]
    assert resolve(clone, doms) == ["notes"]  # by its remote
    assert resolve(hosted, doms) == ["papers"]  # a remote that starts at a slash
    with pytest.raises(SystemExit):
        resolve(other, doms)  # notes-archive isn't notes
    with pytest.raises(SystemExit):
        resolve(theirs, doms)  # myexample/notes isn't example/notes


@pytest.mark.fast
@pytest.mark.parametrize("call", [["search", "HbA1c"], ["timeline"], ["now"], ["theory"], ["lenses"]])
def test_outside_every_repo_a_scope_wide_read_says_so(medical, tmp_path, monkeypatch, capsys, call):
    (tmp_path / "elsewhere").mkdir()
    monkeypatch.chdir(tmp_path / "elsewhere")
    with pytest.raises(SystemExit, match="not in a repo engram serves; known: medical, general; pass --repo"):
        main(call)


@pytest.mark.fast
def test_outside_every_repo_general_is_asked_for_by_name_and_a_ref_still_opens(medical, tmp_path, monkeypatch, capsys):
    (tmp_path / "elsewhere").mkdir()
    monkeypatch.chdir(tmp_path / "elsewhere")
    main(["search", "HbA1c", "--repo", "general"])
    assert "HbA1c" not in capsys.readouterr().out  # the general pile, not the medical record
    main(["show", "log.md#Lab"])
    assert "HbA1c 5.4%" in capsys.readouterr().out


def test_show_opens_its_own_repos_record_first_and_anothers_when_only_there(medical, env, tmp_path, monkeypatch, capsys):
    blog = make_repo(tmp_path / "blog", {"log.md": "# Log\n\n## Lab\nA post about the lab visit.\n"})
    env["set_repo"]("blog", blog)  # listed after medical
    main(["ingest", "--repo", "blog"])
    monkeypatch.chdir(blog)
    main(["show", "log.md#Lab"])
    assert "A post about the lab visit" in capsys.readouterr().out
    main(["show", "log.md#Supplements"])  # only in the medical record, which the blog draws on
    assert "Zeta-R-XL" in capsys.readouterr().out
    main(["show", "log.md#Lab", "--repo", "medical"])
    assert "HbA1c 5.4%" in capsys.readouterr().out


def test_search_and_open_are_logged(medical, monkeypatch, capsys):
    monkeypatch.setenv("ENGRAM_TAG", "t1")
    main(["search", "HbA1c", "--repo", "medical"])
    main(["show", "log.md#Lab", "--repo", "medical"])
    runs = usage.searches("medical", "t1")
    assert runs and runs[0]["results"][0]["ref"] == "log.md#Lab"
    assert "HbA1c 5.4%" in capsys.readouterr().out


@pytest.mark.fast
def test_a_session_question_cannot_find_its_own_session(medical, monkeypatch):
    assert evalset.own_source({"origin": "session", "source": "047de7c4 2026-09-23"}) == "sessions:047de7c4"
    assert evalset.own_source({"origin": "synthetic"}) == ""
    refs = [r["ref"] for r in search.search("HbA1c", ["medical"], limit=5)]
    assert refs
    src = open_index(index_path("medical"), readonly=True).db.execute("SELECT source FROM doc WHERE ref = ?", (refs[0],)).fetchone()[0]
    monkeypatch.setenv("ENGRAM_EXCLUDE_SOURCES", src)
    assert refs[0] not in [r["ref"] for r in search.search("HbA1c", ["medical"], limit=5)]


@pytest.mark.fast
def test_synonyms_expand_one_way_and_skip_words_the_question_uses():
    conf = config.Record(synonyms=config.Synonyms(weight=0.5, same={"pt": ("physical therapy",)},
                                                  words={"restart": ("renew", "resume"), "stop": ("quit", "drop")}))
    assert search.synonyms(conf, "when did i restart pt") == [('"physical therapy"', 1.0), ('"renew" OR "resume"', 0.5)]
    assert search.synonyms(conf, "which drops am i on") == []  # one way: "drops" never reads as "stop"
    assert search.synonyms(conf, "when was it stopped, or did i quit") == [('"drop"', 0.5)]  # -ed allowed; quit already asked
    assert search.synonyms(config.Record(), "restart") == []


@pytest.mark.fast
def test_a_synonym_adds_to_the_score_and_never_filters(medical, env):
    (medical / ".engram").mkdir(exist_ok=True)
    (medical / ".engram/engram.toml").write_text('schema_version = 1\n[domain]\nname = "medical"\n[synonyms]\nweight = 0.5\n'
                                         '[synonyms.words]\nwalking = ["walk"]\n')
    refs = [r["ref"] for r in search.search("walking plan", ["medical"])]
    assert refs[0] == "notes/plan.md#Plan"  # "Walk daily." found through the synonym; "plan" alone found it before too
    assert search.search("glucose", ["medical"])[0]["ref"] == "log.md#Lab"


@pytest.mark.parametrize("opens", [
    "from engram.index import Index\nIndex(Path(path))",
    "from engram import usage\nos.environ['ENGRAM_DATA'] = str(Path(path).parent)\n"
    "usage.log_search(Path(path).stem, 'q', [], 'p', [])",
    "from engram import archive\narchive.connect(Path(path))",
], ids=["index", "usage log", "archive"])
def test_a_fresh_file_opened_by_several_at_once_opens_for_each(tmp_path, opens):
    """Eight processes open each of twelve fresh SQLite files in the same instant (two searches logging at once, a
    question's read beside the hourly job's): each opens and writes, none stops on "database is locked", since the
    switch to WAL that one of them makes can't wait its turn as a write does."""
    script = ("import os, sys, time\nfrom pathlib import Path\n"
              "for n, at in enumerate(sys.argv[2:]):\n"
              "    path = f'{sys.argv[1]}/f{n}/d{n}.sqlite'\n"
              "    Path(path).parent.mkdir(exist_ok=True)\n"
              "    time.sleep(max(0, float(at) - time.time()))\n"
              + textwrap.indent(opens, "    ") + "\n")
    start = time.time() + 3
    ats = [str(start + n * 0.25) for n in range(12)]
    ps = [subprocess.Popen([sys.executable, "-c", script, str(tmp_path), *ats], stderr=subprocess.PIPE, text=True)
          for _ in range(8)]
    assert [(p.wait(), p.stderr.read()[-300:]) for p in ps] == [(0, "")] * 8


LONG = "".join(f"Line {n} of the long exam's findings, written out in full.\n" for n in range(200))  # past one chunk


def test_a_long_json_line_stays_one_row(env):
    """A line of a JSON lines file is one row however long, as a section past the cut's size isn't."""
    repo = make_repo(env["tmp"] / "med", {"rows.jsonl": '{"id": "x1", "note": "' + "word " * 1200 + '"}\n'})
    env["set_repo"]("medical", repo)
    main(["ingest", "--repo", "medical"])
    idx = open_index(index_path("medical"), readonly=True)
    assert [r[0] for r in idx.db.execute("SELECT ref FROM doc WHERE source = 'repo-sections'")] == ["rows.jsonl:1"]


@pytest.mark.parametrize("ref", ["log.md#2026-09-17 eye exam", "../log.md#2026-09-17-eye-exam", "log.md#2026-09-17 eye",
                                 "log.md#2026-09-17"])
def test_a_long_section_opened_by_its_heading_or_its_date_comes_back_whole(env, capsys, ref):
    """A section past the size search cuts records at, opened by its heading, as a page links it, by the heading cut
    short or by its date alone, comes back whole: every line once, in order."""
    repo = make_repo(env["tmp"] / "med", {"log.md": f"# Log\n\n## 2026-09-17 eye exam\n{LONG}\n## 2026-09-20 follow-up\nfine\n"})
    env["set_repo"]("medical", repo)
    main(["ingest", "--repo", "medical"])
    capsys.readouterr()
    main(["show", ref, "--repo", "medical"])
    assert "ref: log.md#2026-09-17 eye exam\n" in (out := capsys.readouterr().out)
    assert out.split("\n\n", 1)[1].strip() == f"## 2026-09-17 eye exam\n{LONG}".strip()
