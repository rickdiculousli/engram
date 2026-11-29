"""The config files: read again when they change, checked when read, and a file engram can't use is one line naming
the file and the key, at the command line, at session start, in health and in the hourly run's error."""
import json
import re
import types
from dataclasses import fields, is_dataclass
from pathlib import Path
from typing import Union, get_args, get_origin, get_type_hints

import pytest

from conftest import NOTES_PACK, PAGE_MD, REWIRE, make_repo, health
from engram import cli, config, hourly, pack, refine, setup
from engram.sources import storygraph

ROOT = Path(__file__).resolve().parents[1]
TOML = '[domain]\nname = "garden"\n' + REWIRE


def box(env) -> Path:
    return env["tmp"] / "xdg/engram/config.toml"


@pytest.fixture
def plain(tmp_path):
    """A record's folder outside git: reading its engram.toml needs no repo."""
    (tmp_path / "plain/.engram").mkdir(parents=True)
    return tmp_path / "plain"


@pytest.fixture
def garden(env):
    repo = make_repo(env["tmp"] / "garden", {".engram/engram.toml": TOML, ".engram/README.md": PAGE_MD})
    env["set_repo"]("garden", repo)
    return repo


@pytest.mark.fast
def test_a_changed_config_is_read_again(env, plain):
    box(env).write_text('owner = "Sam"\n')
    assert config.owner_id() == "sam"
    box(env).write_text('owner = "Robin Lee"\n')
    assert config.owner_id() == "robin-lee"
    (plain / ".engram/engram.toml").write_text(TOML + '[index]\nexclude = ["data/"]\n')
    assert config.record(plain).index.exclude == ("data/",)
    (plain / ".engram/engram.toml").write_text(TOML + '[index]\nexclude = ["data/", "logs/"]\n')
    assert config.record(plain).index.exclude == ("data/", "logs/")


def test_an_unknown_key_or_a_wrong_type_stops_a_command_at_one_line_naming_the_file_and_each_key(env, garden, monkeypatch):
    toml = garden / ".engram/engram.toml"
    toml.write_text(TOML + '[index]\nevent = true\n[sessions]\npause = "20"\n')
    monkeypatch.chdir(garden)
    with pytest.raises(SystemExit) as e:
        cli.main(["add", "--kind", "observation", "--date", "2026-10-01", "--title", "first frost"])
    said = str(e.value.code)
    assert said.startswith(f"engram: {toml}: ") and "\n" not in said
    assert "[index] event isn't a key engram reads" in said and "[sessions] pause is a number" in said
    assert not list((garden / "events").glob("**/*.md"))  # nothing written

    box(env).write_text(box(env).read_text() + 'colour = "green"\n')
    with pytest.raises(SystemExit, match=re.escape(f"engram: {box(env)}: colour isn't a key engram reads")):
        cli.main(["search", "frost"])


@pytest.mark.parametrize("record, needs", [
    ('[notes]\nfolder = "notes"\nsections = [{name = "what changed", by = ["owner"]}]\n', "[notes] needs [sessions] pause"),
    ('[notes]\nfolder = "notes"\n[sessions]\npause = 20\n', "[notes] needs sections"),
    ('[theory.kinds.belief]\nstages = ["noticed"]\n', "[theory.kinds.belief] needs folder"),
    ('[suggestions]\nquiet_days = 30\n', "[suggestions] quiet_days needs [theory.kinds]"),
    ('[links.moment]\nhourly = true\n', "[links.moment] needs rels"),
    ('[theory.kinds.belief]\nfolder = "theory/beliefs"\n[links.moment.rels.showed-up]\nlabel = "showed up"\n'
     '[beliefs]\nkind = "stated-belief"\nbelief = "belief"\nrel = "set-off-by"\nunder = "under"\n',
     "[beliefs] rel 'set-off-by' isn't one of [links.moment.rels]"),
    ('[asks.visits]\nwords = ["consult"]\n', "[asks.visits] needs weights"),
    ('[domain]\ncommit = "sometimes"\n', "[domain] commit is one of 'per-write', 'none'"),
])
@pytest.mark.fast
def test_a_switch_without_what_it_needs_is_an_error_never_a_feature_left_off(plain, record, needs):
    (plain / ".engram/engram.toml").write_text(TOML.replace('[domain]\nname = "garden"\n', "") + record)
    with pytest.raises(config.ConfigError, match=re.escape(needs)):
        config.record(plain)


@pytest.mark.parametrize("more, needs", [
    ('[daily]\ncopy = [["~/a", "a/"]]\n', "[daily] copy needs box"),
    ('[review]\ngate_sets = ["garden.toml"]\n', "[review] gate_sets needs gate"),
    ('[domains.garden]\nshow_in = "Engram"\n', "[domains.garden] show_in needs summaries = true"),
    ('zone = "America/Los_Angels"\n', "zone 'America/Los_Angels' isn't a time zone"),
])
@pytest.mark.fast
def test_a_box_switch_without_what_it_needs_is_an_error(env, more, needs):
    box(env).write_text(box(env).read_text() + more)
    with pytest.raises(config.ConfigError, match=re.escape(needs)):
        config.get()


def test_a_broken_config_is_the_line_a_session_starts_with(env, garden):
    toml = garden / ".engram/engram.toml"
    toml.write_text(TOML + '[index]\nevent = true\n')
    line = hourly.session_start({"cwd": str(garden)})
    assert "\n" not in line and f"{toml}: [index] event isn't a key engram reads" in line and "tell Sam" in line
    toml.write_text(TOML)
    box(env).write_text('owner = "Sam"\ncolour = "green"\n')
    line = hourly.session_start({"cwd": str(garden)})
    assert f"{box(env)}: colour isn't a key engram reads" in line and "tell the owner" in line
    assert hourly.anywhere_start({"cwd": str(env["tmp"])}) == line  # the owner's own check, in any folder, says it too


def test_health_exits_1_while_anything_is_wrong_and_shows_its_problems_alone_each_saying_where(env, garden, capsys):
    setup.setup(garden, env["tmp"] / "LaunchAgents", load=False)
    assert health(cli.main) == 0  # all well
    assert "garden: rewiring current, no drift" in capsys.readouterr().out
    cli.main(["health", "--problems"])
    assert capsys.readouterr().out == "no problems\n"
    (garden / ".claude/settings.json").unlink()  # the session-start check gone
    with pytest.raises(SystemExit) as e:
        cli.main(["health", "--problems"])
    assert e.value.code == 1
    assert capsys.readouterr().out == f"capture: garden ({garden}): session-start check: the SessionStart hook is missing\n"
    with pytest.raises(SystemExit):
        cli.main(["health", "--json"])
    lines = json.loads(capsys.readouterr().out)  # stdout is the JSON alone
    assert [l["line"] for l in lines if l["problem"]] == [f"capture: garden ({garden}): session-start check: the SessionStart hook is missing"]
    assert {"line": "garden: rewiring current, no drift", "problem": False} in lines


def test_health_names_a_broken_record_once_and_goes_on_with_the_rest(env, garden, capsys):
    other = make_repo(env["tmp"] / "shed", {".engram/engram.toml": '[domain]\nname = "shed"\n' + REWIRE, ".engram/README.md": PAGE_MD})
    env["set_repo"]("shed", other)
    for repo in (garden, other):
        setup.setup(repo, env["tmp"] / "LaunchAgents", load=False)
    toml = garden / ".engram/engram.toml"
    toml.write_text(TOML + '[index]\nevent = true\n')
    hourly.run(ask=lambda p: pytest.fail("nothing is due"), summaries=False)
    assert health(cli.main) == 1
    out = capsys.readouterr().out
    assert out.count("[index] event isn't a key engram reads") == 1
    assert f"garden: {toml}: [index] event isn't a key engram reads" in out
    assert f"{toml} can't be used, so nothing is filed for it" in out  # the run's error and capture status point there
    assert "shed: rewiring current, no drift" in out


def test_the_weekly_pass_skips_a_repo_whose_config_is_broken_and_serves_the_rest(env):
    own = make_repo(env["tmp"] / "engram", {".engram/README.md": "## Jobs\n"})
    med = make_repo(env["tmp"] / "med", {".engram/README.md": "## Jobs\n", ".engram/engram.toml": "[index]\nevent = true\n"})
    books = make_repo(env["tmp"] / "books", {".engram/README.md": "## Jobs\n"})
    env["set_repo"]("med", med, pack="")
    env["set_repo"]("books", books, pack="")
    (env["tmp"] / "config.toml").write_text(f'[refine]\nrepo = "{own}"\n' + (env["tmp"] / "config.toml").read_text())
    lines = refine.run(show=True)
    assert [l.split(":")[0] for l in lines] == ["engram", "med", "books"]
    assert lines[1] == f"med: skipped, {med / '.engram/engram.toml'}: [index] event isn't a key engram reads (it reads exclude, events, spines)"
    assert lines[2].startswith("books: claude -p")


def test_a_search_of_every_area_skips_a_broken_record_in_one_line(env, garden, capsys):
    other = make_repo(env["tmp"] / "shed", {".engram/engram.toml": '[domain]\nname = "shed"\n' + REWIRE, "roof.md": "# Roof\n\nThe shed roof leaks.\n"})
    env["set_repo"]("shed", other, pack=None)
    (garden / ".engram/engram.toml").write_text(TOML + '[index]\nevent = true\n')
    cli.main(["search", "roof leaks", "--repo", "all"])
    out, err = capsys.readouterr()
    assert "roof.md" in out
    assert err.count("\n") == 1 and "[index] event isn't a key engram reads" in err and err.endswith("; searching the rest\n")


def test_an_hourly_run_that_fails_exits_1_and_one_that_doesnt_exits_0(env, garden, capsys):
    setup.setup(garden, env["tmp"] / "LaunchAgents", load=False)
    cli.main(["capture", "run"])  # nothing due, nothing failed
    assert "0 sessions read" in capsys.readouterr().out
    box(env).write_text(box(env).read_text() + 'colour = "green"\n')
    with pytest.raises(SystemExit) as e:
        cli.main(["capture", "run"])
    assert e.value.code == 1 and "colour isn't a key engram reads" in capsys.readouterr().out


def test_the_hourly_run_skips_a_repo_whose_config_is_broken_names_it_and_runs_the_rest(env, garden, monkeypatch):
    other = make_repo(env["tmp"] / "shed", {".engram/engram.toml": '[domain]\nname = "shed"\n' + REWIRE, ".engram/README.md": PAGE_MD})
    env["set_repo"]("shed", other, pack=NOTES_PACK)
    for repo in (garden, other):
        setup.setup(repo, env["tmp"] / "LaunchAgents", load=False)
    root = env["tmp"] / "projects"
    monkeypatch.setattr("engram.sources.sessions.ROOT", root)
    chat = root / "-Users-x-shed" / "s1.jsonl"
    chat.parent.mkdir(parents=True)
    chat.write_text(json.dumps({"type": "user", "timestamp": "2026-10-18T20:00:00Z", "cwd": str(other),
                                "message": {"role": "user", "content": "the shed roof leaks again"}}) + "\n")
    toml = garden / ".engram/engram.toml"
    toml.write_text(TOML + '[index]\nevent = true\n')
    asked = []
    out = hourly.run(ask=lambda p: asked.append(p) or (json.dumps({"facts": []}), 0.0), summaries=False)
    assert f"{toml} can't be used, so nothing is filed for it" in out["error"]
    assert out["sessions"] == 1 and asked  # the other repo's session was read
    assert any("last hourly run:" in l and "failed" in l and f"{toml} can't be used" in l for l in setup.status())

    box(env).write_text(box(env).read_text() + 'colour = "green"\n')
    out = hourly.run(ask=lambda p: pytest.fail("a broken box config spends nothing"), summaries=False)
    assert out["sessions"] == 0 and f"{box(env)}: colour isn't a key engram reads" in out["error"]


def test_a_pack_wording_a_call_engram_never_makes_or_missing_words_a_switch_needs_does_not_load(env, garden, tmp_path):
    for name, prompts in (("typo", ("file", "flie")), ("plain", ("file",))):
        (tmp_path / name / "prompts").mkdir(parents=True)
        (tmp_path / name / "pack.toml").write_text("")
        for p in prompts:
            (tmp_path / name / "prompts" / f"{p}.txt").write_text("x")
    (env["tmp"] / "config.toml").write_text(f'[domains.garden]\nrepo = "{garden}"\npack = "{tmp_path / "typo"}"\n')
    assert "flie" in pack.problem("garden")
    (env["tmp"] / "config.toml").write_text(f'[domains.garden]\nrepo = "{garden}"\npack = "{tmp_path / "plain"}"\n')
    assert pack.problem("garden") is None
    (garden / ".engram/engram.toml").write_text(TOML + '[app]\nkind = "practice-note"\n')
    assert "[app] kind needs a pack reader" in pack.problem("garden")


def test_a_theory_kind_with_several_file_patterns_links_to_each(env, garden):
    from engram.store import Store
    (garden / ".engram/engram.toml").write_text(TOML + '[nodes]\nbed = ["beds/{id}.md#*", "plans/{id}.md#*"]\n')
    st = Store(garden)
    with st.transaction():
        st.add({"title": "bears on", "date": "2026-10-01", "kind": "link", "about": [], "from": "diary.md#Frost", "to": "bed/north",
                "family": "evidence", "rel": "strengthens"}, "")
    refs = ["beds/north.md#Soil", "plans/north.md#Next year", "beds/south.md#Soil"]
    to = {l[1] for l in storygraph.links(config.load()["garden"], st, refs)}
    assert to == {"beds/north.md#Soil", "plans/north.md#Next year"}


@pytest.mark.fast
def test_every_shipped_example_passes_the_checks():
    for toml in sorted((ROOT / "examples").glob("*/.engram/engram.toml")):
        config.parse_record(toml.read_text(), str(toml))
    config._build(config.Config, config._toml((ROOT / "examples/config.toml").read_text(), "examples/config.toml"), "examples")


def _keys(cls, path=()) -> list[str]:
    """Every key a dataclass of the config reads, as docs/config.md writes it."""
    hints, out = get_type_hints(cls, include_extras=True), []
    for f in fields(cls):
        if not f.metadata.get("key", True):
            continue
        t, rest = hints[f.name], bool(f.metadata.get("rest"))
        if get_origin(t) in (Union, types.UnionType):
            t = next(a for a in get_args(t) if a is not type(None))
        sub, args = (*path, "<name>" if rest else f.name.rstrip("_")), get_args(t)
        if is_dataclass(t):
            out += _keys(t, sub)
        elif get_origin(t) is dict and is_dataclass(args[1]):
            out += _keys(args[1], sub if rest else (*sub, "<name>"))
        elif get_origin(t) is tuple and is_dataclass(args[0]):
            out += _keys(args[0], sub)
        elif get_origin(t) is dict:
            out.append(f"[{'.'.join(path if rest else sub)}] <name>")
        else:
            out.append(f"[{'.'.join(path)}] {sub[-1]}" if path else sub[-1])
    return out


@pytest.mark.fast
def test_the_config_page_lists_exactly_the_keys_engram_reads():
    page = (ROOT / "docs/config.md").read_text()
    box_part, record_part = page.split("## A record's engram.toml")
    listed = lambda part: sorted(re.findall(r"^\| `([^`]+)` \|", part, re.M))
    assert listed(box_part) == sorted(_keys(config.Config))
    assert listed(record_part) == sorted(_keys(config.Record))
