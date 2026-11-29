"""Every engram command the docs quote is one engram takes, a plugin's included (moved from test_cli.py: it runs with
every plugin loaded)."""
import subprocess

import pytest

from engram import cli
from test_cli import ROOT


@pytest.mark.fast
def test_every_engram_command_engrams_docs_skills_and_examples_quote_is_one_it_takes():
    files = [f for f in subprocess.run(["git", "-C", str(ROOT), "ls-files", "-z", "*.md"], capture_output=True, text=True,
                                       check=True).stdout.split("\0") if f and not f.startswith("tests/")]
    assert {f: bad for f in files if (bad := cli.refused((ROOT / f).read_text()))} == {}
