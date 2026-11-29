"""The plugin interface (docs/technical.md, "Plugins")."""
from conftest import health
from engram import cli, hourly, plugin

FOUND = plugin._found  # the real one: core's tests see none found (conftest's `plugins`)


def test_a_plugin_that_doesnt_load_is_one_line_in_health_and_at_every_session_start(tmp_path, monkeypatch, capsys):
    (tmp_path / "broken").mkdir()
    (tmp_path / "broken/__init__.py").write_text("import engram.gone  # a module it needs isn't there\n")
    monkeypatch.setattr("engram.plugins.__path__", [str(tmp_path)])
    monkeypatch.setattr(plugin, "_found", FOUND)
    FOUND.cache_clear()
    try:
        line = "the broken plugin didn't load, so nothing of it runs: ModuleNotFoundError: No module named 'engram.gone'"
        assert hourly.anywhere_start({"cwd": str(tmp_path)}) == hourly.needs_fixing([line])
        assert health(cli.main) == 1 and line in capsys.readouterr().out
    finally:
        FOUND.cache_clear()
