import importlib.util
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

from conftest import PAGE_MD, NOTES_PACK, REWIRE, git, make_repo, health, write_pack
from engram import config, hourly, pack, search, setup
from engram.cli import main

NOTE_WORDS = [f.stem for f in (NOTES_PACK / "prompts").glob("*.txt")]


def notes_repo(path, name="notes"):
    """A record whose `.engram/` is the notes pack, committed."""
    own = {f".engram/{f.relative_to(NOTES_PACK)}": f.read_text() for f in [NOTES_PACK / "pack.toml", *(NOTES_PACK / "prompts").glob("*")]}
    repo = make_repo(path, {".engram/engram.toml": f'[domain]\nname = "{name}"\nevents_dir = "events"\n' + REWIRE,
                            ".engram/README.md": PAGE_MD, **own})
    return repo, git(repo, "rev-parse", "HEAD").strip()


def test_a_record_on_another_box_loads_its_pack_from_a_mirror_and_health_says_where_without_a_problem(env):
    from engram import health as health_mod
    repo, sha = notes_repo(env["tmp"] / "faraway", "faraway")  # its own name: packs load once per process
    mirror = env["tmp"] / "faraway.git"
    git(env["tmp"], "clone", "-q", "--mirror", str(repo), str(mirror))
    cfg = env["tmp"] / "config.toml"
    cfg.write_text(f'[domains.faraway]\npack = "{sha}"\npack_repo = "{mirror}"\nexclude = ["drafts"]\n')
    env["data"].mkdir(parents=True)
    (env["data"] / "faraway.lock").write_text("")  # its data from when the record lived here
    assert pack.load("faraway").prompts["file"] and pack.where("faraway") == env["data"] / "packs/faraway" / sha
    lines = health_mod.report()
    assert (f"faraway: its record is on another box; its pack is read from {mirror}", False) in lines
    assert not [t for t, problem in lines if problem and "faraway" in t]  # no missing repo, no leftover index


@pytest.mark.fast
def test_a_pack_repo_needs_a_pack_and_refine_serves_only_names_it_knows(env):
    from engram import config
    cfg = env["tmp"] / "config.toml"
    cfg.write_text('[domains.notes]\npack_repo = "/x"\n')
    with pytest.raises(config.ConfigError, match=r"\[domains.notes\] pack_repo needs pack"):
        config.get()
    cfg.write_text('[domains.notes]\nrepo = "/x"\n[refine]\nserves = ["engram", "notes", "garden"]\n')
    with pytest.raises(config.ConfigError, match="serves names garden, neither engram nor a domain here"):
        config.get()


@pytest.mark.fast
def test_a_pinned_commit_loads_read_only_and_the_working_tree_never_runs(env):
    repo, sha = notes_repo(env["tmp"] / "notes")
    (repo / ".engram/prompts/file.txt").write_text("the working tree's words")  # inert until committed and pinned
    env["set_repo"]("notes", repo, pack=sha)
    p = pack.load("notes")
    assert p.prompts["file"].startswith("Below is a conversation") and pack.problem("notes") is None
    dest = env["data"] / "packs/notes" / sha
    assert (dest / "pack.toml").exists() and not (dest / "prompts/file.txt").stat().st_mode & stat.S_IWUSR
    assert pack.extract("notes", repo, sha) == dest  # extracted once


@pytest.mark.fast
def test_a_pack_is_its_settings_and_each_prompt_its_files_bytes(tmp_path):
    from engram import now
    words = {"theory": "How it works, {owner}:\n", "file": "File it\n\nthen stop", "verify": "Déjà vu — “quoted” {owner}"}
    write_pack(tmp_path / "p", 'kinds = ["visit"]\n[current]\nentity_kind = "med-change"\nstatuses = ["on", "off"]\n'
               '[current.repeats]\non = ["on"]\n[current.starts]\nseries = ["visit", ["call", "visit"]]\n'
               '[current.name_forms]\nstrip = \'(?i)\\b\\d+\\s*mg\\b\'\ndrop = ["cream"]\n', words)
    p = pack.load_dir("p", tmp_path / "p")
    assert {k: p.prompts[k] for k in words} == words  # a final newline kept or absent, other characters as written
    assert p.kinds == ("visit",) and p.current.repeats == {"on": {"on"}} and p.current.starts == {"series": ("visit", ("call", "visit"))}
    assert now.name_forms("Zorvane 10 MG (zorvanol) cream", p.current) == [
        {"zorvane 10 mg (zorvanol) cream", "zorvane 10 mg", "zorvanol"}, {"zorvane (zorvanol) cream", "zorvane", "zorvanol"},
        {"zorvane (zorvanol)", "zorvane", "zorvanol"}]


def test_the_pack_tree_covers_the_packs_own_files_and_nothing_else_in_engram(env):
    repo, sha = notes_repo(env["tmp"] / "notes")
    at = lambda rel: git(repo, "rev-parse", f"{sha}:.engram/{rel}").strip()
    own = subprocess.run(["git", "-C", str(repo), "mktree"], input=f"100644 blob {at('pack.toml')}\tpack.toml\n040000 tree {at('prompts')}\tprompts\n",
                         capture_output=True, text=True, check=True).stdout.strip()
    assert pack.tree(repo, sha) == own  # git's own id for the pack's files alone
    for rel, text in {".engram/README.md": "## Jobs\n1. **New.** \"x\"\n", ".engram/specs/a.md": "---\nstatus: open\n---\n# A\n",
                      ".engram/engram.toml": "[index]\nexclude = [\"x\"]\n", ".engram/hooks/pre-commit": "#!/bin/sh\n"}.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text)
        git(repo, "add", rel)
        git(repo, "commit", "-qm", rel)
        assert pack.tree(repo, "HEAD") == own, rel
    (repo / ".engram/tests").mkdir()
    (repo / ".engram/tests/test_x.py").write_text("def test_x():\n    pass\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "a test")
    assert pack.tree(repo, "HEAD") != own  # the pack's tests are its own



def test_a_pin_extracts_inside_another_repos_git_hook(env, monkeypatch):
    repo, sha = notes_repo(env["tmp"] / "notes")
    other = make_repo(env["tmp"] / "other", {"a.txt": "a\n"})
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))  # what git sets while a hook of `other` runs
    monkeypatch.setenv("GIT_INDEX_FILE", str(other / ".git/index"))
    env["set_repo"]("notes", repo, pack=sha)
    assert pack.load("notes").prompts["file"] and pack.problem("notes") is None

def test_a_broken_pack_is_its_domains_alone_and_says_why(env, tmp_path):
    good, sha = notes_repo(tmp_path / "good")
    bad = write_pack(tmp_path / "bad-pack", '[read]\nrows = "rows"\n', readers="from engram import capture\n\n\ndef rows(repo):\n    pass\n")
    env["set_repo"]("notes", good, pack=sha)
    env["set_repo"]("other", make_repo(tmp_path / "other", {".engram/engram.toml": '[domain]\nname = "other"\n'}), pack=bad)
    assert pack.load("other") is pack.NONE and "engram.capture" in pack.problem("other")
    assert pack.load("notes").prompts["file"] and pack.problem("notes") is None


def test_a_pin_the_repo_lacks_stops_only_filing_and_shows_at_session_start(env, monkeypatch):
    repo, sha = notes_repo(env["tmp"] / "repos/notes")
    env["set_repo"]("notes", repo, pack=sha)
    monkeypatch.setattr("engram.capture.repo_of", lambda cwd: ("notes", repo))
    setup.setup(repo, env["tmp"] / "LaunchAgents", load=False)
    cfg = env["tmp"] / "config.toml"
    cfg.write_text(cfg.read_text().replace(sha, "0" * 40))
    assert pack.load("notes") is pack.NONE and "no .engram/" in pack.problem("notes")
    assert "its pack didn't load" in hourly.session_start({"cwd": str(repo)})


ROWS = '''from engram.pack import Doc, Link, Source, Way


def rows(repo):
    a = Doc(ref="views.jsonl#a1", source="views", cls="row", kind="view", title="beds: first view", body="tomatoes need shade",
            pointer=f"{repo}/views.jsonl:1", author="{owner_id}", date="2026-10-01", stories="beds")
    b = Doc(ref="views.jsonl#a2", source="views", cls="row", kind="view", title="beds: second view", body="tomatoes need sun",
            pointer=f"{repo}/views.jsonl:2", author="{owner_id}", date="2026-10-05", stories="beds")
    return Source([a, b], [Link(b.ref, a.ref, "revises", "sun, not shade")], [Way("bed", "beds", ["raised beds", "B1"], [a.ref])])


def loose(repo):
    return Source([Doc(ref="loose:1", source="loose", cls="raw", kind="text", title="loose", body="a loose note on compost " * 400,
                       pointer=str(repo))])


def health(repo):
    return "rows newer than this pack" if (repo / "NEWER").exists() else None
'''
ROWS_TOML = 'on_request = ["loose"]\nsummary_rules = "g1"\nhealth = "health"\n[read]\nviews = "rows"\nloose = "loose"\n'


def test_a_pack_reads_what_core_cant_and_core_indexes_it_like_any_source(env, tmp_path, capsys):
    from engram import cli, search, summarize
    from engram.index import open_index
    from engram.paths import index_path
    repo = make_repo(tmp_path / "garden", {".engram/engram.toml": '[domain]\nname = "garden"\n[index]\nspines = ["beds/"]\n',
                                           "beds/beds/plan.md": "# Plan\nWhere the beds go.\n"})
    write_pack(tmp_path / "rows-pack", ROWS_TOML, {n: None for n in NOTE_WORDS} | {"summary_rules": "\nRULES {owner}\n",
                                                                                  "summary_audit": "AUDIT\n"}, ROWS)
    env["set_repo"]("garden", repo, pack=tmp_path / "rows-pack")
    cli.main(["ingest", "--repo", "garden"])
    idx = open_index(index_path("garden"), readonly=True)
    db = idx.db
    assert tuple(db.execute("SELECT author, date_key FROM doc WHERE ref = 'views.jsonl#a1'").fetchone()) == ("sam", "2026-10-01")
    assert {r for (r,) in db.execute("SELECT ref FROM on_story WHERE story = 'beds'")} == {
        "views.jsonl#a1", "views.jsonl#a2", "beds/beds/plan.md#Plan"}  # a file under a spine folder sits on that spine
    assert [tuple(r) for r in db.execute("SELECT family, rel FROM link")] == [("views", "revises")]
    assert {p for (p,) in db.execute("SELECT phrase FROM way WHERE key = 'beds'")} == {"raised beds"}  # too short to name it: B1
    assert not db.execute("SELECT 1 FROM doc WHERE source = 'loose'").fetchone()  # read on request only
    idx.close()
    [hit] = [h for h in search.search("tomatoes", ["garden"], limit=5) if h["ref"].startswith("views")]
    assert hit["ref"] == "views.jsonl#a2" and hit["unit"]["size"] == 2  # the revision and what it revised: one result
    cli.main(["ingest", "--repo", "garden", "--source", "loose"])
    assert "loose 3" in capsys.readouterr().out  # a long record is cut into chunks
    assert summarize.segment_version("garden") == summarize.SEGMENT_VERSION + "g1"
    assert "\nRULES Sam\n" in summarize._segment_prompt("garden", "turns", set(), "")
    (repo / "NEWER").write_text("")
    health(cli.main)
    out = capsys.readouterr().out
    assert "garden: rows newer than this pack" in out
    assert "garden: rewiring .engram/engram.toml has no [rewire]" in out  # every domain's drift, a repo engram only reads too
    with pytest.raises(SystemExit, match="doesn't say what to write down"):
        setup.setup(repo, env["tmp"] / "LaunchAgents", load=False)  # a pack that only reads is never filed for
    with pytest.raises(SystemExit, match="no pack reads a source called nothing"):
        cli.main(["ingest", "--source", "nothing"])


@pytest.mark.fast
def test_the_example_shop_is_read_through_its_pack_and_never_filed_for(env, tmp_path, capsys):
    shop = tmp_path / "shop"
    shutil.copytree(Path(__file__).resolve().parents[1] / "examples/shop", shop)
    make_repo(shop, {})
    env["set_repo"]("shop", shop, pack=shop / ".engram", summaries=True)
    assert not pack.load("shop").prompts.get("file") and config.load()["shop"].summaries
    main(["ingest", "--repo", "shop"])
    hits = search.search("what's happening with the Hendersons", ["shop"], limit=3)
    assert hits and hits[0]["ref"] == "jobs.jsonl#oak-table"
    with pytest.raises(SystemExit, match="can't file"):
        setup.setup(shop)


def _bench(name):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).parent.parent / f"bench/{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


MEDICAL = r'''import re

from engram.pack import Current, Pack

STRENGTH = re.compile(r"\b\d[\d.,/]*\s*(?:%|mg|mcg|ml)?(?=\s|$|[),;])|%", re.I)
FORMS = {"cream", "drops", "eye", "tablet", "the"}
STOPPED = {"stopped", "paused"}


def _norm(s):
    return " ".join(str(s).lower().replace("’", "'").replace("®", "").replace("™", "").split())


def name_forms(name):
    name = _norm(name)
    parts = {name, name.split("(")[0].strip(), *re.findall(r"\(([^)]*)\)", name)}
    parts = {p.strip(" ,;-") for p in parts if p.strip(" ,;-")}
    bare = {" ".join(STRENGTH.sub(" ", p).split()) for p in parts}
    core = {" ".join(w for w in b.split() if w not in FORMS) for b in bare}
    return [parts, bare - {""}, core - {""}]


THEORY = """How it works for {owner}, after line {upto}:
{graph}
"""

pack = Pack(prompts={"theory": THEORY, "verify": "Which does a record state? {candidates}"},
            current=Current(entity_kind="med-change", entity_prefix="med", names=["brand", "generic"], detail="dose",
                            statuses=("taking", "paused", "stopped"), repeats={"taking": {"taking"}, "stopped": STOPPED | {"done"}},
                            starts={"series": ("visit", ("call", "visit"))}, team=("clinician", "care team"), name_forms=name_forms),
            occurrence_kinds=frozenset({"flare"}), relink_skip=("journal/", r"notes/\d{4}"))
'''
BOOK = r'''"""A made-up book of rows."""
import json
from pathlib import Path

from engram.pack import Doc, Pack, Source

ROWS = "rows.jsonl"
RULES = """Keep {owner}'s own calls — “as said”.
"""
AUDIT = "Check it, {owner}.\n"


def _rows(repo):
    p = repo / ROWS
    return [json.loads(line) for line in p.read_text().splitlines()] if p.exists() else []


def read_rows(repo: Path) -> Source:
    return Source([Doc(ref=f"{ROWS}#{r['id']}", source="rows", cls="row", kind="row", title=r["id"], body=r["text"],
                       pointer=str(repo / ROWS)) for r in _rows(repo)])


def read_more(repo: Path) -> Source:
    return Source([])


def health(repo):
    return None if (repo / ROWS).exists() else f"no {ROWS}"


pack = Pack(read={"rows": read_rows, "more": read_more}, on_request=frozenset({"more"}), summary_rules=("b1", RULES, AUDIT),
            health=health)
'''
BLOG = '''from engram.pack import Pack

COMMON = "Concepts: {concepts}. Pillars: {pillars}.\\n"
pack = Pack(prompts={"file": COMMON + "Source {title}: {text}", "verify": COMMON + "Post {title}: {text}"}, kinds=("spark",))
'''


def test_the_converter_writes_each_live_packs_shape_in_the_new_form_and_proves_it_the_same(tmp_path, capsys):
    """A pack of words, a Current and its name forms; one of readers, a health check and the summarizer's rules; one of
    words sharing a head: each written beside its old form and proved the same, prompt by prompt and field by field."""
    convert = _bench("convert_pack")
    for name, source in (("medical", MEDICAL), ("book", BOOK), ("blog", BLOG)):
        (tmp_path / name).mkdir()
        (tmp_path / name / "__init__.py").write_text(source)
        assert convert.convert(tmp_path / name) == [], name
    out = capsys.readouterr().out
    theory = "How it works for {owner}, after line {upto}:\n{graph}\n"
    assert f"theory {convert.sha(theory)}" in out and (tmp_path / "medical/prompts/theory.txt").read_bytes() == theory.encode()
    assert (tmp_path / "blog/prompts/file.txt").read_text().startswith("Concepts: {concepts}. Pillars: {pillars}.\nSource")
    book = pack.load_dir("book", tmp_path / "book")
    assert book.summary_rules[1] == "Keep {owner}'s own calls — “as said”.\n" and book.health(tmp_path) == "no rows.jsonl"
    readers = (tmp_path / "book/readers.py").read_text()
    assert "def _rows" in readers and "RULES" not in readers and "Pack(" not in readers
    (tmp_path / "skew").mkdir()
    (tmp_path / "skew/__init__.py").write_text(MEDICAL.replace("name = _norm(name)", "name = name.lower()"))
    assert convert.convert(tmp_path / "skew") == ["current.name_forms"]  # the rule in core reads its names otherwise
    (tmp_path / "two").mkdir()
    (tmp_path / "two/__init__.py").write_text(MEDICAL.replace("w not in FORMS", "w not in FORMS and not OTHER.match(w)")
                                             .replace("STOPPED = ", "OTHER = re.compile('x')\nSTOPPED = "))
    with pytest.raises(SystemExit, match="config can't say it"):
        convert.convert(tmp_path / "two")


@pytest.mark.fast
def test_core_says_no_areas_words_and_the_old_core_defaults_go_into_a_converted_pack_that_relied_on_them(tmp_path):
    """Statuses still going, stopped or left unsaid, and the strengths and forms a way in's names lose, are the pack's;
    the converter writes the old core's into a pack when asked."""
    from engram.sources import waysin
    convert = _bench("convert_pack")
    for flag in (False, True):
        (tmp_path / str(flag)).mkdir()
        (tmp_path / str(flag) / "__init__.py").write_text(MEDICAL)
        assert convert.convert(tmp_path / str(flag), flag) == []
    neutral, old = (pack.load_dir("m", tmp_path / str(flag)) for flag in (False, True))
    assert (neutral.current.ongoing, neutral.current.finished, neutral.current.plain) == (set(), set(), set())
    assert old.current.ongoing == {"taking", "prn", "active"} and old.current.plain == {"taking", "active"}
    assert "ruled out" in old.current.finished
    assert waysin.entity_phrases("Zorvane 10mg cream", neutral.phrases) == ["zorvane 10mg cream", "zorvane"]
    assert waysin.entity_phrases("Zorvane 10mg cream", old.phrases) == ["zorvane cream", "zorvane"]
    assert waysin._phrases(neutral.phrases, "cream") == ["cream"] and waysin._phrases(old.phrases, "cream") == []


def test_the_page_script_says_every_page_is_identical_or_names_each_that_differs(env, tmp_path):
    """Two packs over one made-up record: the same pack in two folders renders every page the same; a pack that shows a
    practice's detail from another field changes the picture of where things stand alone."""
    pages = _bench("pages")
    repo = tmp_path / "inner-work"
    shutil.copytree(Path(__file__).resolve().parents[1] / "examples/inner-work", repo, ignore=shutil.ignore_patterns("__pycache__"))
    make_repo(repo, {})
    same, other = (shutil.copytree(repo / ".engram", tmp_path / name) for name in ("same", "other"))
    (other / "pack.toml").write_text((other / "pack.toml").read_text().replace('detail = "routine"', 'detail = "plan"'))
    differ, n = pages.compare(repo, (repo / ".engram", same), (None, None), None)
    assert differ == [] and n > 3
    assert pages.compare(repo, (repo / ".engram", other), (None, None), None)[0] == ["now"]
    named = repo / ".engram/engram.toml"  # a record that leaves its name to the box's config, as one of the owner's does
    named.write_text(named.read_text().replace('name = "inner-work"\n', ""))
    env["set_repo"]("inner-work", repo, pack=None)
    assert pages.compare(repo, (repo / ".engram", same), (None, None), None) == ([], n)
