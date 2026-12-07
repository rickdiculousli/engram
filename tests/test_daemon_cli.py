"""Tests for engramd HTTP JSON API, MCP server tools, and CLI commands."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from engram.cli import main as cli_main
from engram.config import EmbeddingsConfig, HostConfig, HostDomainEntry
from engram.daemon import EngramService, create_http_app, create_mcp_server


def _init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo), "init", "-q", "-b", "main"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Sam"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "sam@example.com"], check=True)
    (repo / ".engram").mkdir()
    (repo / ".engram" / "domain.toml").write_text(
        'name = "garden"\n[store]\nmode = "managed"\ncommit = true\npush = false\n',
        encoding="utf-8",
    )


@pytest.mark.fast
def test_http_api_and_mcp_tools(tmp_path: Path) -> None:
    repo = tmp_path / "garden"
    _init_repo(repo)
    host = HostConfig(
        owner="Sam",
        data_dir=str(tmp_path / "data"),
        embeddings=EmbeddingsConfig(mode="off"),
        domains={"garden": HostDomainEntry(path=str(repo))},
    )
    svc = EngramService(host)
    added = svc.add_entry("garden", title="First frost", body="Tomato leaves blackened", date_str="2026-10-12", about=["story/frost"])

    app = create_http_app(svc, enable_background=False)
    with TestClient(app) as client:
        r = client.get("/v1/health")
        assert r.status_code == 200
        h = r.json()
        assert h["status"] == "ok"
        assert h["domains"][0]["docs"] == 1

        sr = client.post("/v1/search", json={"query": "tomato blackened", "domains": ["garden"]})
        assert sr.status_code == 200
        hits = sr.json()["hits"]
        assert len(hits) == 1
        assert hits[0]["ref"] == added["id"]

        tl = client.post("/v1/timeline", json={"query": "frost", "domains": ["garden"]})
        assert tl.status_code == 200
        assert len(tl.json()["rows"]) == 1

        sh = client.get(f"/v1/show/{hits[0]['nid']}")
        assert sh.status_code == 200
        assert "Tomato leaves blackened" in sh.json()["body"]

        nw = client.get("/v1/domains/garden/now")
        assert nw.status_code == 200
        assert nw.json()["domain"] == "garden"

    # Verify MCP server registers all expected tools
    svc2 = EngramService(host)
    try:
        mcp = create_mcp_server(svc2)
        tool_names = {t.name for t in mcp._tool_manager.list_tools()}
        assert {"engram_search", "engram_timeline", "engram_now", "engram_show", "engram_theory", "engram_trail", "engram_add", "engram_source_add", "engram_health"}.issubset(tool_names)
    finally:
        svc2.close()


@pytest.mark.fast
def test_cli_standalone_end_to_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    repo = tmp_path / "garden"
    _init_repo(repo)
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        f'owner = "Sam"\n[daemon]\nport = 19999\n[embeddings]\nmode = "off"\n[domains.garden]\npath = "{repo}"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("ENGRAM_CONFIG", str(cfg))
    monkeypatch.setenv("ENGRAM_DATA", str(tmp_path / "data"))

    assert cli_main(["add", "Planted basil", "--body", "Six seedlings", "--about", "story/herbs", "--repo", "garden"]) == 0
    assert cli_main(["search", "seedlings", "--repo", "garden", "--json"]) == 0
    out = json.loads(capsys.readouterr().out.split("\n", 1)[1])
    assert out["hits"][0]["title"] == "Planted basil"

    assert cli_main(["health", "--json"]) == 0
    h = json.loads(capsys.readouterr().out)
    assert h["status"] == "ok"


@pytest.mark.fast
def test_try_daemon_bypassed_when_env_overrides_set(monkeypatch: pytest.MonkeyPatch) -> None:
    from engram.cli import _try_daemon

    monkeypatch.setenv("ENGRAM_CONFIG", "/nonexistent/config.toml")
    assert _try_daemon(HostConfig(), "GET", "/v1/health") is None

