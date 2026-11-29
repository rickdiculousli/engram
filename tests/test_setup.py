import os
import sys
from pathlib import Path

import pytest

from engram import setup


@pytest.fixture(autouse=True)
def fresh_launchers():
    setup.code_of.cache_clear()
    yield
    setup.code_of.cache_clear()


def launcher(d: Path, name: str, text: str) -> str:
    p = d / name
    p.write_text(text)
    p.chmod(0o755)
    return str(p)


@pytest.mark.fast
def test_a_launcher_runs_this_engram_however_its_first_line_names_the_python(tmp_path, monkeypatch):
    python = Path(sys.executable)
    monkeypatch.setenv("PATH", f"{python.parent}{os.pathsep}{os.environ['PATH']}")
    here = setup.this_code()
    assert setup.code_of(launcher(tmp_path, "direct", f"#!{python}\nimport engram\n")) == here
    assert setup.code_of(launcher(tmp_path, "env", f"#!/usr/bin/env {python.name}\nimport engram\n")) == here
    # what uv and pip write when the Python's path is too long for a first line
    long = f"#!/bin/sh\n'''exec' '{python}' \"$0\" \"$@\"\n' '''\n# -*- coding: utf-8 -*-\nimport sys\n"
    assert setup.code_of(launcher(tmp_path, "long", long)) == here
    assert setup.code_of(str(python)) == here  # a Python runs itself


@pytest.mark.fast
def test_a_launcher_that_runs_no_engram_reads_as_none_and_never_stops_a_repair(tmp_path):
    assert setup.code_of(launcher(tmp_path, "empty", "")) is None
    assert setup.code_of(launcher(tmp_path, "gone", "#!/no/such/python\n")) is None
    assert setup.code_of(str(tmp_path / "missing")) is None
    assert not setup.runs_this_engram(launcher(tmp_path, "empty2", ""))


@pytest.mark.fast
def test_a_launcher_whose_first_line_leaves_a_quote_open_runs_no_engram(tmp_path):
    assert setup.code_of(launcher(tmp_path, "open", '#!/usr/bin/env "python3\nimport engram\n')) is None
