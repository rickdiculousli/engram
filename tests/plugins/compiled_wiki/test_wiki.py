"""The compiled wiki (docs/data-model.md, "Sources and sparks"; docs/technical.md, "The compiled wiki"), on a made-up
area: a notebook of essays on habits, with its sources, sparks, drafts and a published post."""
import io
import json
import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest

from conftest import PAGE_MD, REWIRE, git, make_repo
from engram import capture, frontmatter, lint, parking, search, store
from engram.plugins.compiled_wiki import intake

TOML = """[domain]
name = "essays"
events_dir = "events"
[index]
events = true
exclude = ["events/"]
[wiki]
posts = {"drafts/" = "draft", "posts/" = "published"}
pillars = ["habits", "health"]
plain = ["drafts/", "posts/"]
""" + REWIRE

PAGE = """<html><head><title>Habits stick by cue</title><style>p {color: red}</style></head>
<body><nav>Home | About</nav><h1>Habits stick by cue</h1>
<p>A study of 96 people found a habit took a median of 66 days to form.</p>
<p>Missing a single day did not reset the habit.</p><script>track()</script></body></html>"""


WORDS = {}
WORDS["file"] = """{owner} talks about essays. File each thought of {owner}'s own after line {upto} as a spark: give "line",
"text", "quote", "date" and "kind" (one of {kinds}).
<conversation>
{conversation}
</conversation>
{already} {record}"""

WORDS["verify"] = """Which of these does a record already state? {candidates}"""

WORDS["compile"] = """Source {title} by {by} ({kind}): {text}
Concepts: {concepts}
Pillars: {pillars}"""

WORDS["compile_post"] = """Post {title} ({path}): {text}
Concepts: {concepts}
Pillars: {pillars}"""

WORDS["compile_spark"] = """Spark: {text}
Concepts: {concepts}"""

WORDS["health"] = """Concepts: {concepts}
Sparks: {sparks}"""

WORDS["record"] = "{entries}"


@pytest.fixture
def area(env, tmp_path):
    (tmp_path / "pack/prompts").mkdir(parents=True)
    (tmp_path / "pack/pack.toml").write_text('kinds = ["spark"]\n')
    for name, text in WORDS.items():
        (tmp_path / f"pack/prompts/{name}.txt").write_text(text)
    repo = make_repo(tmp_path / "essays", {".engram/engram.toml": TOML, ".engram/README.md": PAGE_MD,
                                           "drafts/streaks.md": "title: Streaks\n___\nA streak is a story we tell.\n",
                                           "posts/cues.md": "title: Cues\n___\nCues beat willpower.\n"})
    env["set_repo"]("essays", repo, pack=tmp_path / "pack")
    return repo


def ingest():
    from engram import ingest
    ingest.record("essays")


@pytest.fixture
def served(tmp_path):
    """A web server on this machine serving the test's folder: its address."""
    import functools
    import http.server
    import threading

    class Quiet(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):  # /ftp redirects to ftp; /endless redirects to the page with a body that doesn't end
            if self.path not in ("/ftp", "/endless"):
                return super().do_GET()
            self.send_response(302)
            ftp = self.path == "/ftp"
            self.send_header("Location", "ftp://127.0.0.1:1/page.html" if ftp else "/page.html")
            self.send_header("Content-Length", "0" if ftp else str(10 ** 10))
            self.end_headers()
            try:
                for _ in range(0 if ftp else 500):
                    self.wfile.write(b"x" * 100_000)
            except OSError:  # the client closed it unread
                pass
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Quiet, directory=str(tmp_path)))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()
    srv.server_close()


@pytest.mark.fast
def test_a_page_is_fetched_only_over_http_and_only_up_to_its_size_cap(tmp_path, served, monkeypatch):
    (tmp_path / "page.html").write_text(PAGE)
    for url in ((tmp_path / "page.html").as_uri(), "ftp://127.0.0.1/page.html"):  # a local file is never copied into the record
        with pytest.raises(ValueError, match="http"):
            intake.fetch(url)
    assert intake.fetch(f"{served}/page.html")[0] == "Habits stick by cue"
    with pytest.raises(ValueError, match="http"):  # nor through a redirect
        intake.fetch(f"{served}/ftp")
    monkeypatch.setattr(intake, "MAX_PAGE", 100)
    with pytest.raises(ValueError, match="over"):
        intake.fetch(f"{served}/page.html")
    monkeypatch.setattr(intake, "MAX_PAGE", 1000)
    monkeypatch.setattr(intake, "TIMEOUT", 2)
    assert intake.fetch(f"{served}/endless")[0] == "Habits stick by cue"  # a redirect's own body is never read


@pytest.mark.fast
def test_a_page_an_image_and_a_spark_are_kept_and_found_with_who_and_when(area, tmp_path, served):
    (tmp_path / "page.html").write_text(PAGE)
    (tmp_path / "shot.png").write_bytes(b"\x89PNG made-up pixels")
    st = store.Store(area)
    page = intake.add(st, "page", "", url=f"{served}/page.html", by="Ada Lane")
    shot = intake.add(st, "image", "Willpower is a muscle that tires by evening.", by="Ben Ode", file=tmp_path / "shot.png",
                      transcribed_by="claude-opus-5-5", title="A quote on willpower")
    spark = intake.add(st, "spark", "Maybe the reward matters less than the cue.", sparked_by=page.id)
    assert page.fm["title"] == "Habits stick by cue" and page.fm["form"] == "page" and page.fm["by"] == "other:Ada Lane"
    assert "66 days" in page.body and "track()" not in page.body and "Home | About" not in page.body
    assert shot.fm["file"].startswith("events/files/") and (area / shot.fm["file"]).read_bytes() == b"\x89PNG made-up pixels"
    assert shot.fm["transcribed_by"] == "claude-opus-5-5"
    assert spark.fm["kind"] == "spark" and spark.fm["by"] == "sam"
    assert not git(area, "status", "--porcelain")  # each kept in its own commit, the file with it
    assert spark.fm["sparked_by"] == page.id and not store.Store(area).events(kind="link")
    ingest()
    today = date.today().isoformat()
    for words, e, who in (("median habit days", page, "other:Ada Lane"), ("willpower muscle evening", shot, "other:Ben Ode"),
                          ("reward matters", spark, "sam")):
        hit = search.search(words, ["essays"], limit=3, surround=False)[0]
        assert (hit["ref"], hit["author"], hit["date"]) == (e.id, who, today) and hit["title"].endswith(e.fm["title"])


@pytest.mark.fast
def test_a_kept_file_is_never_edited(area, tmp_path):
    (tmp_path / "shot.png").write_bytes(b"made-up")
    e = intake.add(store.Store(area), "image", "a reading", file=tmp_path / "shot.png")
    (area / e.fm["file"]).write_bytes(b"changed")
    git(area, "add", "-A")
    assert lint.staged_event_violations(area) == [f"M\t{e.fm['file']}"]


@pytest.mark.fast
def test_nothing_to_keep_is_refused(area):
    with pytest.raises(ValueError):
        intake.add(store.Store(area), "note", "  ")


def turn(kind, content, ts="2026-10-18T20:00:00Z"):
    return json.dumps({"type": kind, "timestamp": ts, "cwd": "/x", "message": {"role": kind, "content": content}})


@pytest.mark.fast
def test_the_filer_writes_only_the_kinds_the_pack_offers(area, tmp_path):
    path = tmp_path / "projects/-x-essays/s1.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text("\n".join([turn("user", "Streaks are a story we tell ourselves after the fact."),
                               turn("assistant", [{"type": "text", "text": "Noted."}])]) + "\n")
    facts = [{"line": 1, "text": f"Streaks are a story ({k})", "quote": "Streaks are a story we tell", "date": "2026-10-18",
              "kind": k} for k in ("spark", "claim", "theme")]
    asked = []

    def ask(prompt):
        asked.append(prompt)
        return json.dumps({"facts": facts, "repeats": []}), 0.0
    res = capture.file_session("essays", area, path, ask=ask)
    assert "(one of spark)" in asked[0]
    assert res["filed"] == 3 and [e.kind for e in store.Store(area).events()] == ["spark"] * 3


@pytest.mark.fast
def test_entries_compile_once_drafts_after_a_day_and_a_published_post_at_once(area):
    from engram.plugins.compiled_wiki import compile as cmp
    st = store.Store(area)
    src = intake.add(st, "quote", "Small cues add up.", by="Ada Lane")
    its = cmp.items(area)
    assert {it.path for it in its.values() if it.path} == {"drafts/streaks.md", "posts/cues.md"}
    now = max(it.since for it in its.values() if it.path)
    assert cmp.due("essays", its, now) == [src.id, "posts/cues.md"]  # the draft hasn't stood a day
    assert cmp.due("essays", its, now + cmp.SETTLE) == [src.id, "drafts/streaks.md", "posts/cues.md"]
    s = cmp.state("essays")
    s["items"] = {src.id: {"hash": its[src.id].hash, "ok": True},
                  "posts/cues.md": {"hash": its["posts/cues.md"].hash, "ok": True, "path": "posts/cues.md"}}
    cmp.save("essays", s)
    parking.failed(cmp.JOB, {"essays drafts/streaks.md": its["drafts/streaks.md"].hash}, "no JSON reply", tries=2)
    assert cmp.due("essays", its, now + cmp.SETTLE) == []
    assert [it.path for it in cmp.parked("essays", its)] == ["drafts/streaks.md"]


# compiling, with a fake model
HABITS = "Cues beat willpower. A study of 96 people found a median of 66 days to form a habit."
TALK = "[00:12] Willpower can be trained like a muscle.\n[01:30] Cues fade when life changes."


def head(repo, path):
    return git(repo, "show", f"HEAD:{path}")


def replies(*rs):
    """A fake model answering with these replies in turn, keeping each prompt it was asked."""
    asked, rs = [], list(rs)

    def ask(prompt):
        asked.append(prompt)
        return rs.pop(0), 0.01
    ask.asked = asked
    return ask


FIRST = {"summary": [{"text": "A study found habits took a median of 66 days.", "quote": "a median of 66 days"}],
         "key_quotes": ["Cues beat willpower."],
         "concepts": [{"name": "Cues", "pillar": "habits", "summary": "Cues start habits. They matter more than [[Willpower]].",
                       "quote": "Cues beat willpower.", "position": "Cues matter more than willpower.",
                       "steelmans": [{"argument": "Some people form habits with no cue."}], "related": ["Willpower"]},
                      {"name": "Willpower", "pillar": "habits", "summary": "Willpower is effort. It runs out.",
                       "quote": "A study of 96 people", "position": "Willpower alone is slow.", "related": ["Cues"]}]}


def test_a_source_kept_where_the_pack_compiles_fails_the_test_before_any_model_call(area, no_model, monkeypatch):
    """`engram source add` compiles what it keeps; with no reply faked, the test setup stops that call at the gateway's
    spawn in the test's own process, and an engram run as a subprocess finds the setup's `claude` first on PATH."""
    from engram.cli import main
    monkeypatch.setattr(sys, "stdin", io.StringIO(HABITS))
    with pytest.raises(pytest.fail.Exception, match=r"^a test reached the model: compile\.py:\d+ _ask ran claude -p"):
        main(["source", "add", "--kind", "note", "--title", "A habits study", "--repo", str(area)])
    r = subprocess.run([sys.executable, "-m", "engram.cli", "source", "add", "--kind", "note", "--title", "Cues",
                        "--repo", str(area)], input=HABITS, capture_output=True, text=True)
    assert "not on the wiki yet (didn't start: engram tests: a test reached the model; fake the call)" in r.stdout, r.stdout + r.stderr
    assert no_model.read_text().startswith("claude -p --model claude-opus-5-5")
    no_model.unlink()  # what this test set out to show, so the setup doesn't fail it as it ends


@pytest.fixture
def compiled(area):
    """Two sources compiled from fixed replies: a note, then a transcribed talk."""
    from engram.plugins.compiled_wiki import compile as cmp
    st = store.Store(area)
    s1 = intake.add(st, "note", HABITS, by="Ada Lane", title="A habits study")
    r = cmp.compile_item("essays", s1.id, ask=replies(FIRST))
    assert r["ok"] and not r["parked"], r
    return {"repo": area, "s1": s1.id, "first": head(area, "wiki/concepts/Cues.md")}


def test_a_source_writes_its_page_and_its_concepts_in_one_commit(compiled):
    from engram import recsum
    from engram.plugins.compiled_wiki import compile as cmp
    repo = compiled["repo"]
    assert git(repo, "log", "-1", "--format=%s").strip() == f"engram: the wiki from {compiled['s1']}, 3 pages"
    assert sorted(git(repo, "show", "--name-only", "--format=", "HEAD").split("\n")[:-1]) == [
        "wiki/concepts/Cues.md", "wiki/concepts/Willpower.md", "wiki/sources/A habits study.md"]
    cues = compiled["first"]
    assert "> Cues start habits. They matter more than [[wiki/concepts/Willpower|Willpower]]." in cues
    assert "> [!quote] [[wiki/sources/A habits study|A habits study]]\n> Cues beat willpower.\n\nCues matter more than willpower." in cues
    assert "> [!warning] Steelman (Claude's own)\n> Some people form habits with no cue.\n>\n> Unanswered." in cues
    src = head(repo, "wiki/sources/A habits study.md")
    assert src.startswith('---\nby: "Ada Lane"\nurl: ""\nkind: "note"\n') and "- [[wiki/concepts/Cues|Cues]]" in src
    assert recsum.cached("essays", HABITS + "\n") == "A study found habits took a median of 66 days."
    assert cmp.due("essays", cmp.items(repo), 0) == ["posts/cues.md"]  # the source is compiled once


def test_a_page_whose_properties_dont_read_at_head_is_named_when_the_book_is_read(compiled):
    from engram.plugins.compiled_wiki import compile as cmp, wiki
    repo, page = compiled["repo"], compiled["repo"] / "wiki/concepts/Cues.md"
    page.write_text(page.read_text().replace('pillar: "habits"', "pillar: [habits", 1))
    git(repo, "commit", "-q", "--no-verify", "-am", "an edit made past lint")
    with pytest.raises(wiki.Unreadable, match="^wiki/concepts/Cues.md: properties that don't read") as e:
        cmp.book(repo)
    assert str(e.value).endswith(f": {frontmatter.page(page.read_text())[2]}") and "\n" not in str(e.value)  # health's words


def test_a_second_source_adds_to_a_page_and_leaves_the_rest_byte_for_byte(compiled):
    from engram.plugins.compiled_wiki import compile as cmp
    repo = compiled["repo"]
    s2 = intake.add(store.Store(repo), "video", TALK, by="Ben Ode", transcribed_by="claude-opus-5-5", title="A talk")
    ask = replies({"summary": [{"text": "Willpower can be trained.", "quote": "Willpower can be trained"}],
                   "concepts": [{"name": "cues", "summary": "A rewritten summary. It must not land.",
                                 "quote": "Cues fade when life changes.", "position": "Cues fade.",
                                 "steelmans": [{"argument": "Willpower trains.", "quote": "Willpower can be trained like a muscle."}],
                                 "answers": [{"steelman": "S1", "quote": "Cues fade when life changes"}]}]})
    r = cmp.compile_item("essays", s2.id, ask=ask)
    assert r["ok"] and r["pages"] == ["wiki/concepts/Cues.md", "wiki/sources/A talk.md"]
    assert "S1 [unanswered] Some people form habits with no cue." in ask.asked[0]
    cues = head(repo, "wiki/concepts/Cues.md")
    old = compiled["first"]
    assert cues.split("## What the sources say")[0] == old.split("## What the sources say")[0]  # the summary held
    assert old.split("## The case against")[1].split("> Unanswered.")[0] in cues
    assert "> Cues fade when life changes.\n> (check the original, at 01:30)\n\nCues fade." in cues
    assert "> Answered: “Cues fade when life changes” ([[wiki/sources/A talk|A talk]])" in cues
    assert "> [!warning] Steelman ([[wiki/sources/A talk|A talk]])" in cues


def test_a_draft_sets_its_line_and_may_revise_the_summary(compiled):
    from engram.plugins.compiled_wiki import compile as cmp
    repo = compiled["repo"]
    ask = replies({"concepts": [{"name": "Cues", "summary": "Cues start habits, streaks don't. The owner trusts cues.",
                                 "line": "Says a streak is a story told after the cue did the work.",
                                 "answers": [{"steelman": "S1", "quote": "A streak is a story we tell"}]}]})
    r = cmp.compile_item("essays", "drafts/streaks.md", ask=ask)
    assert r["ok"] and r["item"].startswith("doc-") and "Post Streaks (drafts/streaks.md)" in ask.asked[0]
    assert git(repo, "log", "-1", "--format=%s").strip() == f"engram: the wiki from a new post, 1 pages"
    assert "events/docs.jsonl" in git(repo, "show", "--name-only", "--format=", "HEAD")
    cues = head(repo, "wiki/concepts/Cues.md")
    assert "> Cues start habits, streaks don't. The owner trusts cues." in cues
    assert "## In your writing\n\n- [[drafts/streaks|Streaks]]: Says a streak is a story told after the cue did the work." in cues
    assert "> Answered: “A streak is a story we tell” ([[drafts/streaks|Streaks]])" in cues
    assert r["item"] in cmp.state("essays")["items"]


def test_a_spark_lands_verbatim_under_its_concept_and_on_its_source(compiled):
    from engram.plugins.compiled_wiki import compile as cmp
    repo = compiled["repo"]
    spark = intake.add(store.Store(repo), "spark", "Maybe the reward matters less than the cue.", sparked_by=compiled["s1"])
    r = cmp.compile_item("essays", spark.id, ask=replies({"concept": "Cues", "summary": None}))
    assert r["pages"] == ["wiki/concepts/Cues.md", "wiki/sources/A habits study.md"]
    quote = f"> [!quote] Spark, {date.today().isoformat()}\n> Maybe the reward matters less than the cue."
    assert quote in head(repo, "wiki/concepts/Cues.md")
    assert "## Sparks it set off\n\n" + quote in head(repo, "wiki/sources/A habits study.md")
    before = git(repo, "rev-parse", "HEAD")
    loose = intake.add(store.Store(repo), "spark", "Gardens teach patience.")
    assert cmp.compile_item("essays", loose.id, ask=replies({"concept": None}))["ok"]
    assert git(repo, "rev-parse", "HEAD~1") == before  # only the spark's own entry: it waits on the index


def test_a_failing_page_is_asked_again_once_then_parked_and_the_rest_lands(compiled):
    from engram.plugins.compiled_wiki import compile as cmp
    repo = compiled["repo"]
    s3 = intake.add(store.Store(repo), "note", "Streaks feel good. Breaking one feels worse than it is.", title="On streaks")
    bad = {"name": "Cues", "quote": "Cues are everything.", "position": "Cues win."}
    good = {"name": "Streaks", "pillar": "habits", "summary": "Streaks are counts of days. They feel like progress.",
            "quote": "Streaks feel good.", "position": "Streaks feel good.", "related": ["Cues"]}
    reply = {"summary": [{"text": "Streaks feel good.", "quote": "Streaks feel good."}], "concepts": [bad, good]}
    ask = replies(reply, reply)
    r = cmp.compile_item("essays", s3.id, ask=ask)
    assert len(ask.asked) == 2 and "- Cues: On streaks: its quote isn't in the source word for word" in ask.asked[1]
    assert r["ok"] and r["parked"] == ["Cues"] and r["pages"] == ["wiki/concepts/Streaks.md", "wiki/sources/On streaks.md"]
    assert head(repo, "wiki/concepts/Cues.md") == compiled["first"]
    assert "[[wiki/concepts/Cues|Cues]]" in head(repo, "wiki/concepts/Streaks.md")  # an existing page still links
    assert "Cues" not in head(repo, "wiki/sources/On streaks.md")
    assert cmp.state("essays")["parked"] == [{"item": s3.id, "concept": "Cues",
                                              "why": ["On streaks: its quote isn't in the source word for word"]}]


def test_a_source_page_that_fails_fails_the_item_and_twice_parks_it(compiled):
    from engram.plugins.compiled_wiki import compile as cmp
    repo = compiled["repo"]
    s3 = intake.add(store.Store(repo), "note", "Sleep resets willpower.", title="On sleep")
    before = git(repo, "rev-parse", "HEAD")
    reply = {"summary": [{"text": "Sleep resets it in 8 hours.", "quote": "Sleep resets willpower."}], "concepts": []}
    for n in (1, 2):
        r = cmp.compile_item("essays", s3.id, ask=replies(reply, reply))
        assert not r["ok"] and "number 8 not in the record" in r["error"]
    assert git(repo, "rev-parse", "HEAD") == before
    its = cmp.items(repo)
    assert s3.id not in cmp.due("essays", its, 0) and [it.key for it in cmp.parked("essays", its)] == [s3.id]
    assert f"compile essays {s3.id}: " in parking.line() and parking.retry() == 1 and s3.id in cmp.due("essays", its, 0)


def test_only_the_compiler_changes_the_wiki_and_wiki_syntax_stays_out_of_the_writing(area, tmp_path):
    from engram import setup
    from engram.plugins.compiled_wiki import compile as cmp
    setup.setup(area, tmp_path / "LaunchAgents", load=False)
    s1 = intake.add(store.Store(area), "note", HABITS, by="Ada Lane", title="A habits study")
    assert cmp.compile_item("essays", s1.id, ask=replies(FIRST))["ok"]  # through the pre-commit
    (area / "wiki/concepts/Cues.md").write_text("my own edit\n")
    git(area, "add", "-A")
    r = subprocess.run(["git", "-C", str(area), "commit", "-qm", "edit"], capture_output=True, text=True)
    assert r.returncode and "wiki/concepts/Cues.md" in r.stderr
    assert "git restore --source=HEAD --staged --worktree -- wiki/" in r.stderr
    git(area, "restore", "--source=HEAD", "--staged", "--worktree", "--", "wiki/")
    (area / "drafts/streaks.md").write_text("title: Streaks\n___\nSee [[wiki/concepts/Cues|Cues]].\n")
    git(area, "add", "-A")
    r = subprocess.run(["git", "-C", str(area), "commit", "-qm", "draft"], capture_output=True, text=True)
    assert r.returncode and "drafts/streaks.md: See [[wiki/concepts/Cues|Cues]]." in r.stderr


def test_a_run_compiles_what_is_due_one_run_per_area(area):
    from engram.plugins.compiled_wiki import compile as cmp
    s1 = intake.add(store.Store(area), "note", HABITS, by="Ada Lane", title="A habits study")
    ask = replies(FIRST, {"concepts": [{"name": "Cues", "line": "Cues beat willpower, as the post says."}]})
    with cmp.lock("essays"):
        assert cmp.run("essays", ask=ask)["skipped"] and not ask.asked
    out = cmp.run("essays", ask=ask)
    assert [r["item"] for r in out["compiled"]][0] == s1.id and len(out["compiled"]) == 2 and out["usd"] == 0.02
    assert "- [[posts/cues|Cues]]: Cues beat willpower, as the post says." in head(area, "wiki/concepts/Cues.md")
    assert cmp.run("essays", ask=ask)["compiled"] == []  # nothing twice


def test_the_index_and_open_list_are_written_from_the_pages_and_a_rebuild_is_byte_identical(compiled):
    from engram.plugins.compiled_wiki import compile as cmp
    repo = compiled["repo"]
    cmp.compile_item("essays", "drafts/streaks.md", ask=replies({"concepts": [{"name": "Cues", "line": "Streaks follow cues.",
                                                                               "answers": [{"steelman": "S1", "quote": "A streak is a story we tell"}]}]}))
    st = store.Store(repo)
    placed = intake.add(st, "spark", "Willpower is a story too.")
    cmp.compile_item("essays", placed.id, ask=replies({"concept": "Willpower"}))
    intake.add(st, "spark", "Gardens teach patience.")
    s = cmp.state("essays")
    s["found"] = {"Worth looking up (nothing is fetched until you say go)": ["A study of cues outside the lab"]}
    cmp.save("essays", s)
    assert cmp.refresh("essays") == ["wiki/index.md", "wiki/open.md"]
    index = head(repo, "wiki/index.md")
    assert index.startswith("# Index\n\n## Habits\n\n")
    assert ("- [[wiki/concepts/Cues|Cues]]: Cues start habits. — 1 source, 1 steelman (0 unanswered)\n"
            "- [[wiki/concepts/Willpower|Willpower]]: Willpower is effort. — 1 source; 1 spark, no draft yet\n") in index
    assert "## Sparks no concept has taken yet\n\n> [!quote] Spark, " in index and "Gardens teach patience." in index
    assert "Willpower is a story too." not in index
    assert "## Latest sources\n\n- [[wiki/sources/A habits study|A habits study]] (Ada Lane, " in index
    opened = head(repo, "wiki/open.md")
    assert "## Not compiled yet\n\n- a spark: “Gardens teach patience.”" in opened
    assert "## Worth looking up (nothing is fetched until you say go)\n\n- A study of cues outside the lab" in opened
    assert cmp.refresh("essays") == []  # a rebuild is byte-identical: nothing to commit
    (repo / "drafts/streaks.md").write_text("title: Streaks\n___\nCues matter more than streaks.\n")
    git(repo, "commit", "-qam", "the draft changes")
    assert cmp.refresh("essays") == ["wiki/index.md", "wiki/open.md"]
    assert "1 steelman (1 unanswered)" in head(repo, "wiki/index.md")
    assert "## Answers that no longer check\n\n- [[wiki/concepts/Cues|Cues]]: the answer from Streaks no longer says" in head(repo, "wiki/open.md")


def test_the_health_check_merges_with_the_alias_kept_and_every_link_repointed(compiled):
    from engram.plugins.compiled_wiki import compile as cmp
    repo = compiled["repo"]
    st = store.Store(repo)
    s2 = intake.add(st, "note", "Habit cues are triggers. Triggers make habits automatic.", title="On triggers")
    assert cmp.compile_item("essays", s2.id, ask=replies({
        "summary": [{"text": "Triggers make habits automatic.", "quote": "Triggers make habits automatic."}],
        "concepts": [{"name": "Habit cues", "pillar": "habits", "summary": "Triggers start habits. See [[Willpower]].",
                      "quote": "Habit cues are triggers.", "position": "Cues are triggers.", "related": ["Willpower"]},
                     {"name": "Willpower", "quote": "Triggers make habits automatic.", "position": "Triggers beat effort.",
                      "related": ["Habit cues"]}]}))["ok"]
    for words in ("I skip the gym when tired.", "I skip reading when tired.", "Tired evenings undo plans."):
        intake.add(st, "spark", words)
    asked = []

    def ask(prompt):
        asked.append(prompt)
        n = {t: int(l.split(".")[0]) for l in prompt.split("Sparks: ")[1].splitlines() for t in ("gym", "reading", "evenings") if t in l}
        return {"merges": [{"keep": "Cues", "merge": "Habit cues"}, {"keep": "Nowhere", "merge": "Willpower"}],
                "splits": ["Willpower: effort and self-control are two ideas"],
                "contradictions": ["Cues and Willpower disagree on what starts a habit"],
                "spark_concepts": [{"name": "Tiredness", "sparks": [n["gym"], n["reading"], n["evenings"]]},
                                   {"name": "Too few", "sparks": [n["gym"]]}],
                "gaps": ["A study of cues outside the lab"]}, 0.02
    res = cmp.health("essays", ask=ask)
    assert res["merged"] == 1 and "Habit cues (habits; sources: On triggers)" in asked[0]
    files = git(repo, "ls-files", "wiki").split("\n")
    assert "wiki/concepts/Habit cues.md" not in files and "wiki/concepts/Cues.md" in files
    cues = head(repo, "wiki/concepts/Cues.md")
    assert cues.startswith('---\naliases: ["Habit cues"]\n') and "> Cues start habits." in cues  # the kept page's summary
    assert "[[wiki/sources/On triggers|On triggers]]\n> Habit cues are triggers." in cues
    willpower = head(repo, "wiki/concepts/Willpower.md")
    assert willpower.count("- [[wiki/concepts/Cues|Cues]]") == 1 and "Habit cues" not in willpower
    assert "- [[wiki/concepts/Cues|Cues]]" in head(repo, "wiki/sources/On triggers.md")
    assert "Habit cues" not in head(repo, "wiki/index.md")
    opened = head(repo, "wiki/open.md")
    for line in ("## Concepts that may need splitting\n\n- Willpower: effort and self-control are two ideas",
                 "## Concepts that contradict each other\n\n- Cues and Willpower disagree on what starts a habit",
                 "## A concept these sparks may share\n\n- Tiredness: “I skip the gym when tired.”; “I skip reading when tired.”; “Tired",
                 "## Worth looking up (nothing is fetched until you say go)\n\n- A study of cues outside the lab"):
        assert line in opened
    assert "Too few" not in opened and "## Links that go nowhere" not in opened
    s3 = intake.add(st, "note", "Cues compound.", title="Compounding")
    r = cmp.compile_item("essays", s3.id, ask=replies({"summary": [{"text": "Cues compound.", "quote": "Cues compound."}],
                                                       "concepts": [{"name": "Habit cues", "quote": "Cues compound.",
                                                                     "position": "Cues compound."}]}))
    assert r["pages"] == ["wiki/concepts/Cues.md", "wiki/sources/Compounding.md"]  # the alias finds the kept page


def test_a_published_draft_s_links_follow_its_move_with_no_model_call(area, tmp_path):
    from engram import setup
    from engram.plugins.compiled_wiki import compile as cmp
    setup.setup(area, tmp_path / "LaunchAgents", load=False)
    s1 = intake.add(store.Store(area), "note", HABITS, by="Ada Lane", title="A habits study")
    cmp.compile_item("essays", s1.id, ask=replies(FIRST))
    cmp.compile_item("essays", "drafts/streaks.md", ask=replies({"concepts": [{"name": "Cues", "line": "Streaks follow cues."}]}))
    git(area, "mv", "drafts/streaks.md", "posts/streaks.md")
    (area / "posts/streaks.md").write_text("title: Streaks\n___\nA streak is a story we tell.\n\nPublished.\n")
    git(area, "add", "-A")
    git(area, "commit", "-qm", "publish streaks")  # the pre-commit records the move
    assert '"path": "posts/streaks.md"' in head(area, "events/docs.jsonl")
    out = cmp.run("essays", ask=replies({"concepts": [{"name": "Cues", "line": "Streaks follow cues, now published."}]},
                                        {"concepts": []}))
    log = git(area, "log", "--format=%s", "-4")
    assert "engram: links repointed to moved posts (1)" in log
    cues = head(area, "wiki/concepts/Cues.md")
    assert "- [[posts/streaks|Streaks]]: Streaks follow cues, now published." in cues and "drafts/streaks" not in cues
    assert len(out["compiled"]) == 2  # the published post at once, and the other post


def test_a_parked_new_page_s_links_come_out_of_its_siblings_and_a_missing_concept_s_link_is_its_words(compiled):
    from engram.plugins.compiled_wiki import compile as cmp
    repo = compiled["repo"]
    s3 = intake.add(store.Store(repo), "note", "Streaks feel good. Rewards fade.", title="On streaks")
    bad = {"name": "Rewards", "pillar": "habits", "summary": "Rewards fade. They come after.", "quote": "Rewards never fade.",
           "position": "Rewards fade."}
    good = {"name": "Streaks", "pillar": "habits", "summary": "Streaks feel good, unlike [[Rewards]]. See [[Momentum]].",
            "quote": "Streaks feel good.", "position": "Streaks feel good.", "related": ["Rewards", "Cues"]}
    reply = {"summary": [{"text": "Streaks feel good.", "quote": "Streaks feel good."}], "concepts": [bad, good]}
    r = cmp.compile_item("essays", s3.id, ask=replies(reply, reply))
    assert r["parked"] == ["Rewards"] and "wiki/concepts/Streaks.md" in r["pages"]
    page = head(repo, "wiki/concepts/Streaks.md")
    assert "> Streaks feel good, unlike Rewards. See Momentum." in page and "Rewards|" not in page
    assert "## Related\n\n- [[wiki/concepts/Cues|Cues]]\n" in page


@pytest.mark.fast
def test_a_pure_rename_does_not_restart_a_draft_s_day(area):
    from engram.plugins.compiled_wiki import compile as cmp
    since = cmp.items(area)["drafts/streaks.md"].since
    git(area, "mv", "drafts/streaks.md", "drafts/streaks-renamed.md")
    subprocess.run(["git", "-C", str(area), "commit", "-qm", "rename"], check=True,
                   env={**__import__("os").environ, "GIT_COMMITTER_DATE": "2030-01-01T00:00:00"})
    assert git(area, "log", "-1", "--format=%cd", "--date=short").strip() == "2030-01-01"
    assert cmp.items(area)["drafts/streaks-renamed.md"].since == since
