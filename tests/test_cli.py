"""The command line as a whole: its groups, the one way it names a repo, and every engram command engram's own
instruction files quote, spelled as it takes them."""
import io
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from conftest import make_repo
from engram import cli

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.fast
def test_every_command_is_listed_in_exactly_one_group():
    listed = [c for cs in cli.GROUPS.values() for c in cs]
    assert sorted(listed) == sorted(cli.parser()._subparsers._group_actions[0].choices)


@pytest.mark.fast
def test_every_engram_command_engrams_docs_skills_and_examples_quote_is_one_it_takes():
    files = [f for f in subprocess.run(["git", "-C", str(ROOT), "ls-files", "-z", "*.md"], capture_output=True, text=True,
                                       check=True).stdout.split("\0") if f and not f.startswith("tests/")]
    assert {f: bad for f in files if (bad := cli.refused((ROOT / f).read_text()))} == {}


AGENTS_BEFORE = """# Searching the record
- **Which command:** a single fact, `engram search --domain garden "<the question>"`; a history,
  `engram timeline --domain garden,general <thing>`; a record, `engram show <ref> --domain garden`.
- **A pass on request:** `engram refine run --repo garden`.
- **Two areas at once:** add `--domain garden,general` to the search command.
"""


@pytest.mark.fast
def test_a_record_repos_instructions_need_only_the_migrations_rewrite_to_run_on_this_engram():
    """A made-up record repo's AGENTS.md as an older engram had it written, and after docs/migration.md's step for a
    changed command line."""
    assert [c for c, _ in cli.refused(AGENTS_BEFORE)] == ['engram search --domain garden "<the question>"',
                                                          "engram timeline --domain garden,general <thing>",
                                                          "engram show <ref> --domain garden",
                                                          "--domain garden,general"]  # the option quoted on its own
    after = AGENTS_BEFORE.replace("--domain ", "--repo ")  # the step's one rewrite
    assert cli.refused(after) == []


def test_a_repo_is_named_by_its_name_or_its_folder_alike_wherever_a_command_names_one(env, tmp_path, capsys, monkeypatch):
    garden = tmp_path / "garden"
    shutil.copytree(ROOT / "examples/notes", garden)
    make_repo(garden, {})
    env["set_repo"]("garden", garden)
    monkeypatch.chdir(tmp_path)  # in no repo of engram's
    cli.main(["ingest", "--repo", str(garden)])
    capsys.readouterr()
    for name in ("garden", str(garden), str(garden / "garden")):  # its name, its folder, a folder inside it
        cli.main(["search", "basil", "--repo", name, "--json"])
        assert json.loads(capsys.readouterr().out)["scope"] == ["garden"]
    monkeypatch.setattr("sys.stdin", io.StringIO("The peas are up.\n"))
    cli.main(["add", "--repo", "garden", "--kind", "observation", "--date", "2026-10-20", "--title", "Peas up"])
    assert "engram: added" in capsys.readouterr().out
    assert any("Peas up" in p.read_text() for p in (garden / "events").rglob("*.md"))  # written in the repo named
    with pytest.raises(SystemExit, match="shed names no repo engram serves"):
        cli.main(["search", "basil", "--repo", "shed"])


def test_json_is_all_a_command_prints_on_stdout_where_it_takes_json(env, tmp_path, capsys, monkeypatch):
    garden = tmp_path / "garden"
    shutil.copytree(ROOT / "examples/notes", garden)
    make_repo(garden, {})
    env["set_repo"]("garden", garden)
    monkeypatch.chdir(garden)
    cli.main(["ingest"])
    capsys.readouterr()
    for argv in (["search", "basil", "--json"], ["show", "garden/beds.md", "--json"], ["lenses", "--json"],
                 ["capture", "run", "--json"], ["health", "--json"]):
        try:
            cli.main(argv)
        except SystemExit as e:  # health's exit is its problems', said in its JSON
            assert argv[0] == "health" and e.code == 1
        json.loads(capsys.readouterr().out)
    cli.main(["show", "garden/beds.md", "--json"])
    shown = json.loads(capsys.readouterr().out)
    assert shown["ref"] == "garden/beds.md" and "Tomatoes since 2026-04-12" in shown["body"]
    cli.main(["timeline", "--format", "jsonl"])  # the list of what a timeline can name
    listed = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert len(listed) == 1 and listed[0]["domain"] == "garden" and "north-bed" in listed[0]["stories"]
