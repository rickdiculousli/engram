"""engramd: local service exposing HTTP JSON API (for Helm & UIs), MCP server, file watcher, and hourly scheduler."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import platform
import shutil
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from engram import __version__
from engram.config import (
    ConfigError,
    DomainConfig,
    HostConfig,
    load_domain_config,
    load_host_config,
    resolve_domains,
)
from engram.embeddings import Embedder, make_embedder
from engram.index import HybridIndex
from engram.ingest import run_capture_all
from engram.llm import StateDB
from engram.sources import collect_domain_snapshot
from engram.store import LinkRecord, RecordStore
from engram.wiki import add_source, add_spark


# ---------------------------------------------------------------------------
# Core reusable EngramService (shared by HTTP API, MCP server, and standalone CLI)
# ---------------------------------------------------------------------------


class EngramService:
    """Holds warm embedder, open per-domain HybridIndex handles, and host configuration."""

    def __init__(self, host_cfg: HostConfig, *, embedder: Embedder | None = None) -> None:
        self.host_cfg = host_cfg
        self.embedder = embedder if embedder is not None else make_embedder(host_cfg.embeddings)
        self._indexes: dict[str, HybridIndex] = {}
        self._last_issues: dict[str, list[dict[str, str]]] = {}

    def close(self) -> None:
        for idx in self._indexes.values():
            idx.close()
        self._indexes.clear()

    def _index_for(self, domain: str) -> HybridIndex:
        if domain not in self._indexes:
            db_path = self.host_cfg.resolved_data_dir / "indexes" / f"{domain}.sqlite"
            self._indexes[domain] = HybridIndex(db_path, self.embedder)
        return self._indexes[domain]

    def _domain_pair(self, domain: str) -> tuple[Path, DomainConfig]:
        entry = self.host_cfg.domains.get(domain)
        if not entry:
            raise ConfigError(f"unknown domain: {domain!r}")
        rp = entry.resolved_path
        return rp, load_domain_config(rp, name=domain)

    def sync_domain(self, domain: str, *, include_on_request: bool = False) -> dict[str, Any]:
        rp, dcfg = self._domain_pair(domain)
        snap = collect_domain_snapshot(domain, rp, dcfg, self.host_cfg, include_on_request=include_on_request)
        self._last_issues[domain] = [{"path": i.path, "error": i.error} for i in snap.issues]
        idx = self._index_for(domain)
        counts = idx.sync(snap)
        return {"domain": domain, **counts, "issues": len(snap.issues), "source_errors": snap.source_errors}

    def sync_all(self, *, include_on_request: bool = False) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for name, entry in self.host_cfg.domains.items():
            if not entry.enabled or not entry.resolved_path.is_dir():
                continue
            out.append(self.sync_domain(name, include_on_request=include_on_request))
        return out

    def _ensure_synced(self, domain: str) -> tuple[Path, DomainConfig, HybridIndex]:
        rp, dcfg = self._domain_pair(domain)
        idx = self._index_for(domain)
        if idx.stats()["last_sync"] is None:
            self.sync_domain(domain)
        return rp, dcfg, idx

    def search(
        self,
        query: str,
        *,
        domains: list[str] | None = None,
        lens: str | None = None,
        after: str | None = None,
        before: str | None = None,
        kind: str | None = None,
        as_of: str | None = None,
        limit: int = 10,
    ) -> dict[str, Any]:
        targets = domains or [k for k, v in self.host_cfg.domains.items() if v.enabled]
        combined: list[dict[str, Any]] = []
        for d in targets:
            _, dcfg, idx = self._ensure_synced(d)
            hits = idx.search(query, dcfg, lens=lens, after=after, before=before, kind=kind, as_of=as_of, limit=limit)
            for rank, h in enumerate(hits, 1):
                item = asdict(h)
                item["domain"] = d
                item["_rrf"] = 1.0 / (60.0 + rank) if len(targets) > 1 else h.score
                combined.append(item)
        combined.sort(key=lambda x: x["_rrf"], reverse=True)
        for item in combined:
            item.pop("_rrf", None)
        return {"query": query, "domains": targets, "hits": combined[:limit]}

    def timeline(
        self,
        query: str,
        *,
        domains: list[str] | None = None,
        as_of: str | None = None,
        limit: int = 200,
    ) -> dict[str, Any]:
        targets = domains or [k for k, v in self.host_cfg.domains.items() if v.enabled]
        results: list[dict[str, Any]] = []
        for d in targets:
            _, dcfg, idx = self._ensure_synced(d)
            tl = idx.timeline(query, dcfg, domain_name=d, as_of=as_of, limit=limit)
            results.append(
                {
                    "domain": tl.domain,
                    "query": tl.query,
                    "threads": tl.threads,
                    "period": list(tl.period) if tl.period else None,
                    "rows": [asdict(r) for r in tl.rows],
                    "theory": tl.theory,
                }
            )
        return results[0] if len(results) == 1 else {"query": query, "timelines": results}

    def now(self, domain: str) -> dict[str, Any]:
        rp, dcfg, idx = self._ensure_synced(domain)
        return idx.now(rp, dcfg)

    def show(self, ref_or_nid: str, *, domain: str | None = None, as_of: str | None = None) -> dict[str, Any] | None:
        targets = [domain] if domain else [k for k, v in self.host_cfg.domains.items() if v.enabled]
        for d in targets:
            rp, dcfg, idx = self._ensure_synced(d)
            store = RecordStore(rp, dcfg)
            found = idx.show(ref_or_nid, store, as_of=as_of)
            if found:
                found["domain"] = d
                return found
        return None

    def theory(self, domain: str, *, as_of: str | None = None) -> dict[str, Any]:
        rp, dcfg, idx = self._ensure_synced(domain)
        return idx.theory(rp, dcfg, as_of=as_of)

    def trail(self, domain: str, belief_id: str) -> dict[str, Any]:
        _, dcfg, idx = self._ensure_synced(domain)
        return idx.belief_trail(belief_id, dcfg)

    def add_entry(
        self,
        domain: str,
        *,
        title: str,
        body: str,
        kind: str = "observation",
        date_str: str | None = None,
        about: list[str] | None = None,
        supersedes: str | None = None,
    ) -> dict[str, Any]:
        rp, dcfg = self._domain_pair(domain)
        store = RecordStore(rp, dcfg)
        meta: dict[str, Any] = {
            "kind": kind,
            "title": title,
            "by": self.host_cfg.owner_id,
            "author": "engram-cli",
            "about": about or [],
        }
        if date_str:
            meta["date"] = date_str
        if supersedes:
            meta["supersedes"] = supersedes
        with store.transaction(f"engram: {kind} {date_str or 'today'}"):
            entry = store.add_entry(meta, body)
            if supersedes:
                store.add_link(
                    LinkRecord(
                        from_ref=entry.id,
                        to_ref=supersedes,
                        family="evidence",
                        rel="supersedes",
                        date=entry.date or "",
                        note="corrected",
                        by=self.host_cfg.owner_id,
                    )
                )
        self.sync_domain(domain)
        return {"id": entry.id, "path": entry.rel_path, "date": entry.date}

    def add_link(
        self,
        domain: str,
        *,
        from_ref: str,
        rel: str,
        to_ref: str,
        family: str = "timeline",
        note: str = "",
    ) -> dict[str, Any]:
        rp, dcfg = self._domain_pair(domain)
        store = RecordStore(rp, dcfg)
        with store.transaction(f"engram: link {rel}"):
            lk = store.add_link(
                LinkRecord(
                    from_ref=from_ref,
                    to_ref=to_ref,
                    family=family,
                    rel=rel,
                    note=note,
                    by=self.host_cfg.owner_id,
                )
            )
        self.sync_domain(domain)
        return lk.to_json_dict()

    def source_add(
        self,
        domain: str,
        *,
        title: str | None = None,
        url: str | None = None,
        file_path: str | None = None,
        text: str | None = None,
        form: str = "note",
        by: str = "other:unknown",
    ) -> dict[str, Any]:
        rp, dcfg = self._domain_pair(domain)
        store = RecordStore(rp, dcfg)
        entry = add_source(
            store,
            title=title,
            url=url,
            file_path=Path(file_path) if file_path else None,
            text=text,
            form=form,
            by=by,
        )
        self.sync_domain(domain)
        return {"id": entry.id, "path": entry.rel_path, "title": entry.title}

    def spark_add(self, domain: str, text: str, *, sparked_by: str | None = None) -> dict[str, Any]:
        rp, dcfg = self._domain_pair(domain)
        store = RecordStore(rp, dcfg)
        entry = add_spark(store, text, owner_id=self.host_cfg.owner_id, sparked_by=sparked_by)
        self.sync_domain(domain)
        return {"id": entry.id, "path": entry.rel_path, "title": entry.title}

    def health(self) -> dict[str, Any]:
        problems: list[str] = []
        domains_out: list[dict[str, Any]] = []

        with StateDB(self.host_cfg.resolved_data_dir) as state:
            last_run = state.last_run()
            parked_all = state.list_parked()
            spend_rows = state.spend_summary(days=30)

        for name, entry in self.host_cfg.domains.items():
            rp = entry.resolved_path
            available = rp.is_dir()
            d_problems: list[str] = []
            mode = "unknown"
            stats: dict[str, Any] = {"docs": 0, "edges": 0, "vectors": 0, "last_sync": None, "sources": []}
            if not available:
                d_problems.append(f"{name}: directory not found at {rp}")
            else:
                try:
                    dcfg = load_domain_config(rp, name=name)
                    mode = dcfg.store.mode
                    idx = self._index_for(name)
                    stats = idx.stats()
                    for src in stats["sources"]:
                        if src.get("last_error"):
                            d_problems.append(f"{name}: source {src['source']} error: {src['last_error']}")
                except ConfigError as exc:
                    d_problems.append(f"{name}: config error: {exc}")
            for issue in self._last_issues.get(name, []):
                d_problems.append(f"{name}: frontmatter error in {issue['path']}: {issue['error']}")
            d_parked = [p for p in parked_all if p["domain"] == name]
            for p in d_parked:
                d_problems.append(f"{name}: parked {p['stage']} {p['item_key']} ({p['last_error']})")
            problems.extend(d_problems)
            domains_out.append(
                {
                    "id": name,
                    "path": str(rp),
                    "mode": mode,
                    "enabled": entry.enabled,
                    "available": available,
                    "docs": stats["docs"],
                    "edges": stats["edges"],
                    "vectors": stats["vectors"],
                    "last_sync": stats["last_sync"],
                    "sources": stats["sources"],
                    "parked": d_parked,
                    "problems": d_problems,
                }
            )

        if last_run and not last_run["ok"]:
            problems.append(f"last capture run failed: {last_run['error']}")

        return {
            "status": "degraded" if problems else "ok",
            "version": __version__,
            "owner": self.host_cfg.owner,
            "zone": self.host_cfg.zone,
            "embeddings": {
                "mode": self.host_cfg.embeddings.mode,
                "model": self.host_cfg.embeddings.model,
            },
            "domains": domains_out,
            "capture": {
                "last_run": last_run,
                "parked_count": len(parked_all),
                "parked": parked_all,
            },
            "spend_30d_usd": round(sum(float(r["usd"]) for r in spend_rows), 4),
            "problems": problems,
        }

    def capture_run(self, domains: list[str] | None = None) -> dict[str, Any]:
        return run_capture_all(self.host_cfg, domains=domains, embedder=self.embedder)

    def capture_retry(self, domain: str | None = None) -> dict[str, Any]:
        with StateDB(self.host_cfg.resolved_data_dir) as state:
            cleared = state.retry_all_parked(domain=domain)
        return {"cleared": cleared, "domain": domain}

    def spend(self, days: int = 30) -> dict[str, Any]:
        with StateDB(self.host_cfg.resolved_data_dir) as state:
            rows = state.spend_summary(days=days)
        return {"days": days, "total_usd": round(sum(float(r["usd"]) for r in rows), 4), "breakdown": rows}


# ---------------------------------------------------------------------------
# Starlette HTTP JSON API (for Helm, thin CLI, and third-party UIs)
# ---------------------------------------------------------------------------


def create_http_app(service: EngramService, *, enable_background: bool = False) -> Starlette:
    async def get_health(_: Request) -> JSONResponse:
        return JSONResponse(service.health())

    async def get_domains(_: Request) -> JSONResponse:
        return JSONResponse({"domains": service.health()["domains"]})

    async def get_now(request: Request) -> JSONResponse:
        domain = request.path_params["domain"]
        try:
            return JSONResponse(service.now(domain))
        except ConfigError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)

    async def get_theory(request: Request) -> JSONResponse:
        domain = request.path_params["domain"]
        as_of = request.query_params.get("as_of")
        try:
            return JSONResponse(service.theory(domain, as_of=as_of))
        except ConfigError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)

    async def get_trail(request: Request) -> JSONResponse:
        domain = request.path_params["domain"]
        belief_id = request.path_params["belief_id"]
        try:
            return JSONResponse(service.trail(domain, belief_id))
        except ConfigError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)

    async def post_sync(request: Request) -> JSONResponse:
        domain = request.path_params["domain"]
        body = await request.json() if await request.body() else {}
        try:
            res = service.sync_domain(domain, include_on_request=bool(body.get("all_sources")))
            return JSONResponse(res)
        except ConfigError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)

    async def post_search(request: Request) -> JSONResponse:
        body = await request.json()
        q = str(body.get("query") or "").strip()
        if not q:
            return JSONResponse({"error": "query is required"}, status_code=400)
        try:
            res = service.search(
                q,
                domains=body.get("domains"),
                lens=body.get("lens"),
                after=body.get("after"),
                before=body.get("before"),
                kind=body.get("kind"),
                as_of=body.get("as_of"),
                limit=int(body.get("limit") or 10),
            )
            return JSONResponse(res)
        except ConfigError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def post_timeline(request: Request) -> JSONResponse:
        body = await request.json()
        q = str(body.get("query") or "").strip()
        if not q:
            return JSONResponse({"error": "query is required"}, status_code=400)
        try:
            res = service.timeline(
                q,
                domains=body.get("domains"),
                as_of=body.get("as_of"),
                limit=int(body.get("limit") or 200),
            )
            return JSONResponse(res)
        except ConfigError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def get_show(request: Request) -> JSONResponse:
        ref = request.path_params["ref"]
        domain = request.query_params.get("domain")
        as_of = request.query_params.get("as_of")
        doc = service.show(ref, domain=domain, as_of=as_of)
        if not doc:
            return JSONResponse({"error": f"not found: {ref}"}, status_code=404)
        return JSONResponse(doc)

    async def post_capture_run(request: Request) -> JSONResponse:
        body = await request.json() if await request.body() else {}
        res = await asyncio.to_thread(service.capture_run, body.get("domains"))
        return JSONResponse(res)

    async def post_capture_retry(request: Request) -> JSONResponse:
        body = await request.json() if await request.body() else {}
        return JSONResponse(service.capture_retry(body.get("domain")))

    async def get_spend(request: Request) -> JSONResponse:
        days = int(request.query_params.get("days") or 30)
        return JSONResponse(service.spend(days=days))

    @contextlib.asynccontextmanager
    async def lifespan(_app: Starlette):
        tasks: list[asyncio.Task[Any]] = []
        if enable_background:
            tasks.append(asyncio.create_task(_watch_loop(service)))
            tasks.append(asyncio.create_task(_capture_loop(service)))
        try:
            yield
        finally:
            for t in tasks:
                t.cancel()
            for t in tasks:
                with contextlib.suppress(asyncio.CancelledError):
                    await t
            service.close()

    return Starlette(
        routes=[
            Route("/v1/health", get_health, methods=["GET"]),
            Route("/v1/domains", get_domains, methods=["GET"]),
            Route("/v1/domains/{domain}/now", get_now, methods=["GET"]),
            Route("/v1/domains/{domain}/theory", get_theory, methods=["GET"]),
            Route("/v1/domains/{domain}/trail/{belief_id:path}", get_trail, methods=["GET"]),
            Route("/v1/domains/{domain}/sync", post_sync, methods=["POST"]),
            Route("/v1/search", post_search, methods=["POST"]),
            Route("/v1/timeline", post_timeline, methods=["POST"]),
            Route("/v1/show/{ref:path}", get_show, methods=["GET"]),
            Route("/v1/capture/run", post_capture_run, methods=["POST"]),
            Route("/v1/capture/retry", post_capture_retry, methods=["POST"]),
            Route("/v1/spend", get_spend, methods=["GET"]),
        ],
        lifespan=lifespan,
    )


async def _watch_loop(service: EngramService) -> None:
    """Watch enabled domain repos for edits and refresh their SQLite index incrementally."""
    from watchfiles import awatch

    paths = [e.resolved_path for e in service.host_cfg.domains.values() if e.enabled and e.resolved_path.is_dir()]
    if not paths:
        return
    await asyncio.to_thread(service.sync_all)
    async for changes in awatch(*paths, debounce=service.host_cfg.daemon.watch_debounce_ms):
        touched_domains: set[str] = set()
        for _, changed in changes:
            cp = Path(changed).resolve()
            if ".git" in cp.parts:
                continue
            for name, entry in service.host_cfg.domains.items():
                rp = entry.resolved_path
                if cp == rp or rp in cp.parents:
                    touched_domains.add(name)
        for d in sorted(touched_domains):
            with contextlib.suppress(Exception):
                await asyncio.to_thread(service.sync_domain, d)


async def _capture_loop(service: EngramService) -> None:
    interval = max(5, service.host_cfg.daemon.capture_interval_min) * 60
    while True:
        await asyncio.sleep(interval)
        with contextlib.suppress(Exception):
            await asyncio.to_thread(service.capture_run)


# ---------------------------------------------------------------------------
# MCP Server (Claude Code + Gemini/Antigravity native tool interface)
# ---------------------------------------------------------------------------


def create_mcp_server(service: EngramService):
    from mcp.server.mcpserver import MCPServer

    mcp = MCPServer("engram")

    @mcp.tool()
    def engram_search(
        query: str,
        domain: str | None = None,
        lens: str | None = None,
        after: str | None = None,
        before: str | None = None,
        kind: str | None = None,
        as_of: str | None = None,
        limit: int = 8,
    ) -> dict[str, Any]:
        """Hybrid lexical + semantic search across one or more knowledgebase domains."""
        domains = [d.strip() for d in domain.split(",") if d.strip()] if domain else None
        return service.search(query, domains=domains, lens=lens, after=after, before=before, kind=kind, as_of=as_of, limit=limit)

    @mcp.tool()
    def engram_timeline(
        query: str,
        domain: str | None = None,
        as_of: str | None = None,
        limit: int = 120,
    ) -> dict[str, Any]:
        """Return a complete time-ordered history with revision chains and touched theory nodes."""
        domains = [d.strip() for d in domain.split(",") if d.strip()] if domain else None
        return service.timeline(query, domains=domains, as_of=as_of, limit=limit)

    @mcp.tool()
    def engram_now(domain: str) -> dict[str, Any]:
        """Return current standings, active theory, upcoming items, and last working-session handoff."""
        return service.now(domain)

    @mcp.tool()
    def engram_show(ref_or_nid: str, domain: str | None = None, as_of: str | None = None) -> dict[str, Any]:
        """Open a full record by ref, 6-char nid, or doc id (optionally as of a past date)."""
        doc = service.show(ref_or_nid, domain=domain, as_of=as_of)
        return doc or {"error": f"not found: {ref_or_nid}"}

    @mcp.tool()
    def engram_theory(domain: str, as_of: str | None = None) -> dict[str, Any]:
        """Return the domain's theory graph, statuses, stages, and linked moments."""
        return service.theory(domain, as_of=as_of)

    @mcp.tool()
    def engram_trail(domain: str, belief_id: str) -> dict[str, Any]:
        """Return a chronological trail of every statement linked to a belief or its sub-beliefs."""
        return service.trail(domain, belief_id)

    @mcp.tool()
    def engram_add(
        domain: str,
        title: str,
        body: str,
        kind: str = "observation",
        date_str: str | None = None,
        about: list[str] | None = None,
        supersedes: str | None = None,
    ) -> dict[str, Any]:
        """Add an append-only dated entry to a managed record repo."""
        return service.add_entry(domain, title=title, body=body, kind=kind, date_str=date_str, about=about, supersedes=supersedes)

    @mcp.tool()
    def engram_source_add(
        domain: str,
        title: str | None = None,
        url: str | None = None,
        text: str | None = None,
        form: str = "note",
        by: str = "other:unknown",
    ) -> dict[str, Any]:
        """Save an external source (URL, note, quote, transcript) into a wiki domain."""
        return service.source_add(domain, title=title, url=url, text=text, form=form, by=by)

    @mcp.tool()
    def engram_health() -> dict[str, Any]:
        """Return structured health, index counts, capture status, and parked items across all domains."""
        return service.health()

    return mcp


# ---------------------------------------------------------------------------
# System service installer (systemd user unit on Linux, launchd plist on macOS)
# ---------------------------------------------------------------------------


def install_service(host_cfg: HostConfig, *, write_only: bool = False) -> Path:
    bin_path = shutil.which("engramd") or str(Path(sys.executable).parent / "engramd")
    log_path = host_cfg.resolved_data_dir / "engramd.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    system = platform.system()

    if system == "Linux":
        unit_dir = Path.home() / ".config" / "systemd" / "user"
        unit_dir.mkdir(parents=True, exist_ok=True)
        unit = unit_dir / "engramd.service"
        unit.write_text(
            f"""[Unit]
Description=Engram v2 local memory daemon (MCP + HTTP JSON + watcher)
After=network.target

[Service]
Type=simple
ExecStart={bin_path}
Restart=on-failure
RestartSec=5
Environment=PATH={os.environ.get('PATH', '/usr/local/bin:/usr/bin:/bin')}
Environment=HOME={Path.home()}
StandardOutput=append:{log_path}
StandardError=append:{log_path}

[Install]
WantedBy=default.target
""",
            encoding="utf-8",
        )
        if not write_only:
            subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
            subprocess.run(["systemctl", "--user", "enable", "--now", "engramd.service"], check=False)
        return unit

    if system == "Darwin":
        plist_dir = Path.home() / "Library" / "LaunchAgents"
        plist_dir.mkdir(parents=True, exist_ok=True)
        plist = plist_dir / "com.engram.daemon.plist"
        plist.write_text(
            f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>com.engram.daemon</string>
  <key>ProgramArguments</key><array><string>{bin_path}</string></array>
  <key>KeepAlive</key><true/>
  <key>RunAtLoad</key><true/>
  <key>StandardOutPath</key><string>{log_path}</string>
  <key>StandardErrorPath</key><string>{log_path}</string>
</dict>
</plist>
""",
            encoding="utf-8",
        )
        if not write_only:
            subprocess.run(["launchctl", "unload", str(plist)], check=False)
            subprocess.run(["launchctl", "load", "-w", str(plist)], check=False)
        return plist

    raise RuntimeError(f"unsupported OS for service install: {system}")


def main(argv: list[str] | None = None) -> None:
    import uvicorn

    host_cfg = load_host_config()
    service = EngramService(host_cfg)
    app = create_http_app(service, enable_background=True)
    uvicorn.run(app, host=host_cfg.daemon.host, port=host_cfg.daemon.port, log_level="info")
