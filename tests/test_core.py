"""Phase 1 tests: config, store, sources (events, vault, declarative JSONL/SQLite), and hybrid index."""

from __future__ import annotations

import hashlib
import json
import math
import subprocess
from datetime import date
from pathlib import Path

import pytest

from engram.config import (
    BeliefsConfig,
    ConfigError,
    DomainConfig,
    EmbeddingsConfig,
    EntityConfig,
    HostConfig,
    HostDomainEntry,
    NotesConfig,
    NoteSectionConfig,
    SourceConfig,
    StoreConfig,
    TheoryConfig,
    TheoryKindConfig,
    load_domain_config,
    load_host_config,
    resolve_domains,
)
from engram.index import HybridIndex
from engram.sources import collect_domain_snapshot
from engram.store import LinkRecord, RecordStore


class SemanticFakeEmbedder:
    """Deterministic local test embedder mapping semantic concept clusters to nearby unit vectors."""

    CLUSTERS = {
        "burden": [1.0, 0.0, 0.0, 0.0],
        "better off without me": [0.98, 0.15, 0.0, 0.0],
        "eyelid": [0.0, 1.0, 0.0, 0.0],
        "palpebral": [0.0, 0.99, 0.1, 0.0],
        "tomato": [0.0, 0.0, 1.0, 0.0],
        "sungold": [0.0, 0.0, 0.98, 0.15],
    }

    @property
    def dimensions(self) -> int:
        return 4

    @property
    def enabled(self) -> bool:
        return True

    def _vec(self, text: str) -> list[float]:
        low = text.lower()
        acc = [0.01, 0.01, 0.01, 0.01]
        for phrase, v in self.CLUSTERS.items():
            if phrase in low:
                acc = [a + b for a, b in zip(acc, v)]
        # Add tiny deterministic hash component for uniqueness
        h = hashlib.sha256(low.encode()).digest()
        acc[3] += (h[0] / 255.0) * 0.05
        norm = math.sqrt(sum(x * x for x in acc))
        return [x / norm for x in acc]

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [self._vec(t) for t in texts]

    def embed_query(self, text: str) -> list[float]:
        return self._vec(text)


def _init_git_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(path), "init", "-q", "-b", "main"], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "Test User"], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.email", "test@example.com"], check=True)


@pytest.mark.fast
def test_config_strict_validation_and_scope(tmp_path: Path) -> None:
    bad = tmp_path / "bad.toml"
    bad.write_text('owner = "Sam"\nunknown_key = 123\n', encoding="utf-8")
    with pytest.raises(ConfigError):
        load_host_config(bad)

    repo = tmp_path / "garden"
    repo.mkdir()
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(f'owner = "Sam"\nzone = "America/Los_Angeles"\n[domains.garden]\npath = "{repo}"\n', encoding="utf-8")
    host = load_host_config(cfg_path)
    assert host.owner_id == "sam"
    assert resolve_domains(host, cwd=repo) == [("garden", repo.resolve())]
    assert resolve_domains(host, repo_arg="all") == [("garden", repo.resolve())]


@pytest.mark.fast
def test_store_transactions_rollback_lint_and_asof(tmp_path: Path) -> None:
    repo = tmp_path / "notes"
    _init_git_repo(repo)
    cfg = DomainConfig(name="notes", store=StoreConfig(mode="managed", commit=True, push=False))
    store = RecordStore(repo, cfg)

    with store.transaction("add frost entry"):
        e1 = store.add_entry({"kind": "observation", "date": "2026-10-12", "title": "First frost", "about": ["story/frost"]}, "- leaves blackened")
        store.add_link(LinkRecord(from_ref=e1.id, to_ref="story/frost", family="timeline", rel="led-to", date="2026-10-12"))

    entries, issues = store.read_entries()
    assert not issues
    assert len(entries) == 1
    assert entries[0].title == "First frost"

    # Rollback restores untouched state on failure
    with pytest.raises(RuntimeError):
        with store.transaction("should rollback"):
            store.add_entry({"kind": "observation", "date": "2026-10-13", "title": "Temp"}, "temp")
            raise RuntimeError("boom")
    entries_after, _ = store.read_entries()
    assert len(entries_after) == 1

    # Append-only lint catches modification to committed entry
    e1.path.write_text(e1.path.read_text() + "\nmodified\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", e1.rel_path], check=True)
    errs = store.lint_staged()
    assert any("append-only entry modified" in err for err in errs)


@pytest.mark.fast
def test_hybrid_search_vectors_revisions_timeline_and_now(tmp_path: Path) -> None:
    repo = tmp_path / "garden"
    _init_git_repo(repo)
    cfg = DomainConfig(
        name="garden",
        store=StoreConfig(mode="managed", commit=False),
        entities=EntityConfig(
            kind="crop",
            detail_field="variety",
            statuses=["growing", "harvested", "pulled"],
            ongoing=["growing"],
            finished=["pulled"],
            plain=["growing"],
            group="crops",
        ),
    )
    store = RecordStore(repo, cfg)
    e1 = store.add_entry({"kind": "observation", "date": "2026-07-01", "title": "Basil bolted in July", "about": ["story/north-bed"]}, "Basil bolted in July")
    e2 = store.add_entry(
        {"kind": "observation", "date": "2026-06-25", "title": "Basil bolted in late June", "about": ["story/north-bed"], "supersedes": e1.id},
        "Corrected: bolted in late June, before heatwave",
    )
    store.add_entry(
        {"kind": "crop", "date": "2026-04-12", "entity": "Tomatoes", "variety": "Sungold", "status": "growing", "title": "Planted Sungold", "about": ["story/north-bed"]},
        "Six plants in north bed",
    )
    store.add_entry(
        {"kind": "observation", "date": "2026-08-01", "title": "Palpebral note", "about": ["story/misc"]},
        "Palpebral irritation noted",
    )

    host = HostConfig(owner="Sam", data_dir=str(tmp_path / "data"), domains={"garden": HostDomainEntry(path=str(repo))})
    snap = collect_domain_snapshot("garden", repo, cfg, host)
    assert len(snap.standings) == 1
    assert "Tomatoes Sungold since 2026-04-12" in snap.standings[0].line

    with HybridIndex(tmp_path / "data" / "indexes" / "garden.sqlite", SemanticFakeEmbedder()) as idx:
        res = idx.sync(snap)
        assert res["inserted"] == 4
        # Second sync is incremental no-op
        res2 = idx.sync(snap)
        assert res2["inserted"] == 0 and res2["updated"] == 0

        # Semantic query with zero lexical overlap ("eyelid" -> "Palpebral")
        hits = idx.search("eyelid", cfg, limit=5)
        assert hits and hits[0].title == "Palpebral note"
        assert "vec" in hits[0].factors

        # Revision chain collapses e1 + e2 into one hit headed by e2
        basil_hits = idx.search("basil bolted", cfg, limit=5)
        basil_refs = [h.ref for h in basil_hits if "Basil" in h.title]
        assert basil_refs == [e2.id]
        assert len(basil_hits[0].versions) == 1
        assert basil_hits[0].versions[0]["ref"] == e1.id

        # Timeline returns north-bed in chronological order
        tl = idx.timeline("north-bed", cfg, domain_name="garden")
        assert len(tl.rows) >= 2
        assert [r.date for r in tl.rows if r.date] == sorted(r.date for r in tl.rows if r.date)

        # Now picture includes standings
        pic = idx.now(repo, cfg)
        assert "crops" in pic["standings"]


@pytest.mark.fast
def test_declarative_jsonl_zero_schema_drift(tmp_path: Path) -> None:
    repo = tmp_path / "book"
    (repo / "threads").mkdir(parents=True)
    # Row contains brand-new unexpected fields (`pillars`, `posture`, `critic_trap`) — all must be indexed automatically!
    row1 = {
        "id": "uranium",
        "name": "Uranium cycle",
        "state": "active",
        "since": "2026-07-01",
        "tickers": ["CCJ"],
        "pillars": ["supply deficit"],
        "posture": "patient",
        "critic_trap": "utility contracting delay",
    }
    (repo / "threads" / "threads.jsonl").write_text(json.dumps(row1) + "\n", encoding="utf-8")

    cfg = DomainConfig(
        name="book",
        store=StoreConfig(mode="readonly"),
        sources={
            "threads": SourceConfig(
                kind="jsonl",
                path="threads/threads.jsonl",
                way_fields=["name", "tickers"],
                milestone=True,
            )
        },
    )
    host = HostConfig(owner="Sam", data_dir=str(tmp_path / "data"), embeddings=EmbeddingsConfig(mode="off"))
    snap = collect_domain_snapshot("book", repo, cfg, host)
    assert not snap.source_errors
    with HybridIndex(tmp_path / "book.sqlite") as idx:
        idx.sync(snap)
        hits = idx.search("utility contracting delay", cfg)
        assert len(hits) == 1
        assert "uranium" in hits[0].ref


@pytest.mark.fast
def test_obsidian_vault_readonly_and_belief_trail(tmp_path: Path) -> None:
    # 1. Vault auto-detection with zero config files
    vault = tmp_path / "my-vault"
    (vault / ".obsidian").mkdir(parents=True)
    (vault / "Old.md").write_text("# Old idea\nInitial thought #garden\n", encoding="utf-8")
    (vault / "New.md").write_text("---\ndate: 2026-10-10\nsupersedes: \"[[Old]]\"\ntags: [garden]\n---\n# New idea\nRevised thought linking [[Old]]\n", encoding="utf-8")

    vcfg = load_domain_config(vault)
    assert vcfg.store.mode == "vault"
    host = HostConfig(owner="Sam", data_dir=str(tmp_path / "data"), embeddings=EmbeddingsConfig(mode="off"))
    vsnap = collect_domain_snapshot("vault", vault, vcfg, host)
    with HybridIndex(tmp_path / "vault.sqlite") as idx:
        idx.sync(vsnap)
        hits = idx.search("Revised thought", vcfg)
        assert hits and hits[0].ref.startswith("New.md")

    # 2. Inner-work belief trail + notes stopped section
    inner = tmp_path / "inner"
    _init_git_repo(inner)
    icfg = DomainConfig(
        name="inner",
        store=StoreConfig(mode="managed", commit=False),
        theory=TheoryConfig(
            enabled=True,
            kinds={"belief": TheoryKindConfig(folder="theory/beliefs")},
        ),
        notes=NotesConfig(folder="notes", stopped="where it was left", sections=[NoteSectionConfig(name="where it was left", by=["owner"])]),
        beliefs=BeliefsConfig(kind="stated-belief", belief_kind="belief", rel="showed-up", under_rel="under"),
    )
    istore = RecordStore(inner, icfg)
    istore.write_file("theory/beliefs/burden.md", "---\nid: belief/burden\nkind: belief\nshort: I am a burden\nby: owner\n---\n")
    istore.write_file("notes/2026/11/n1.md", "---\nid: n1\ndate: 2026-11-10\nrecorded: 2026-11-10T10:00:00\nabout: [theme/family]\n---\n## where it was left\n- owner: pick up the call thread next time\n")
    sb = istore.add_entry(
        {"kind": "stated-belief", "date": "2026-11-11", "title": "I'm a burden", "said": "I'm a burden", "context": "what went through your mind?"},
        "I'm a burden",
    )
    istore.add_link(LinkRecord(from_ref=sb.id, to_ref="belief/burden", family="moment", rel="showed-up", date="2026-11-11"))
    isnap = collect_domain_snapshot("inner", inner, icfg, host)
    with HybridIndex(tmp_path / "inner.sqlite", SemanticFakeEmbedder()) as idx:
        idx.sync(isnap)
        trail = idx.belief_trail("belief/burden", icfg)
        assert trail["count"] == 1
        assert trail["statements"][0]["said"] == "I'm a burden"
        pic = idx.now(inner, icfg)
        assert "pick up the call thread next time" in pic["last_session"]["stopped"]
