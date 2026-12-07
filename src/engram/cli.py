"""Thin CLI for Engram v2: talks to engramd when running, else runs embedded locally."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

import httpx

from engram import __version__
from engram.config import (
    ConfigError,
    HostConfig,
    default_host_config_path,
    load_domain_config,
    load_host_config,
    resolve_domains,
)
from engram.daemon import EngramService, create_mcp_server, install_service
from engram.store import RecordStore


def _try_daemon(host_cfg: HostConfig, method: str, path: str, *, payload: dict[str, Any] | None = None, params: dict[str, Any] | None = None) -> dict[str, Any] | None:
    if os.environ.get("ENGRAM_CONFIG") or os.environ.get("ENGRAM_DATA"):
        return None
    url = f"http://{host_cfg.daemon.host}:{host_cfg.daemon.port}{path}"
    try:
        with httpx.Client(timeout=5.0) as client:
            if method == "GET":
                r = client.get(url, params=params)
            else:
                r = client.post(url, json=payload or {})
            if r.status_code < 400:
                return r.json()
    except httpx.HTTPError:
        return None
    return None


def _print_json(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def _print_search(res: dict[str, Any]) -> None:
    hits = res.get("hits") or []
    if not hits:
        print("No matches.")
        return
    for i, h in enumerate(hits, 1):
        d = h.get("date") or "undated"
        dom = f"[{h['domain']}] " if len(res.get("domains") or []) > 1 else ""
        print(f"{i}. {dom}{h['title']} ({d}, {h['kind']}, {h['author']}) [{h['nid']}]")
        if h.get("standing"):
            print(f"   now: {h['standing']}")
        print(f"   {h['snippet'][:200]}")
        for v in h.get("versions") or []:
            print(f"   {v['relation']}: {v.get('date') or ''} {v.get('author') or ''} {v['title']} [{v['nid']}]")


def _print_timeline(res: dict[str, Any]) -> None:
    blocks = res.get("timelines") if "timelines" in res else [res]
    for blk in blocks:
        rows = blk.get("rows") or []
        print(f"=== {blk.get('domain', '')} | threads: {', '.join(blk.get('threads') or ['(search)'])}"
              + (f" | period: {blk['period'][0]}..{blk['period'][1]}" if blk.get("period") else "")
              + f" | {len(rows)} rows ===")
        for r in rows:
            mark = f" [{r['period_mark']}]" if r.get("period_mark") else ""
            star = "*" if r.get("milestone") else " "
            th = ",".join(r.get("threads") or []) or "-"
            print(f"{r['n']:>3}{star} {r.get('date') or '          ':10}{mark}  {th[:24]:24}  {r['author'][:12]:12}  {r['title'][:72]}  [{r['nid']}]")
        if blk.get("theory"):
            print("\nTheory touched:")
            for t in blk["theory"]:
                counts = ", ".join(f"{k}:{v}" for k, v in t["counts"].items())
                print(f"  - {t['target']} ({counts})")


def _print_now(pic: dict[str, Any]) -> None:
    print(f"=== {pic.get('domain', '')} (as of {pic.get('today', '')}) ===")
    if ls := pic.get("last_session"):
        print(f"\nWhere last session stopped ({ls.get('date') or ''}):")
        print(ls.get("stopped") or "(none)")
        if ls.get("since"):
            print("Saved since:")
            for s in ls["since"]:
                print(f"  - {s.get('date') or ''} [{s['kind']}] {s['title']} [{s['nid']}]")
    if pic.get("upcoming"):
        print("\nUpcoming:")
        for u in pic["upcoming"]:
            print(f"  - {u['date']} [{u['kind']}] {u['title']} [{u['nid']}]")
    if pic.get("theory"):
        print("\nTheory:")
        for t in pic["theory"]:
            stage = f" / {t['stage']}" if t.get("stage") else ""
            label = f" ({t['label']})" if t.get("is_suggestion") else ""
            print(f"  - {t['id']}: {t['title']} [{t['status']}{stage}]{label}")
    for grp, lines in (pic.get("standings") or {}).items():
        print(f"\n{grp.title()}:")
        for ln in lines:
            print(f"  - {ln}")
    if pic.get("stopped_recent"):
        print("\nRecently stopped:")
        for ln in pic["stopped_recent"]:
            print(f"  - {ln}")
    if pic.get("people"):
        print("\nPeople: " + ", ".join(pic["people"]))


def _cmd_init(args: argparse.Namespace, host_cfg: HostConfig) -> int:
    target = Path(args.path).expanduser().resolve()
    if not target.is_dir():
        print(f"error: directory does not exist: {target}", file=sys.stderr)
        return 1
    name = args.name or target.name.lower().replace(" ", "_")
    cfg_path = default_host_config_path()
    cfg_path.parent.mkdir(parents=True, exist_ok=True)

    existing = cfg_path.read_text(encoding="utf-8") if cfg_path.is_file() else ""
    if f"[domains.{name}]" not in existing:
        block = f'\n[domains.{name}]\npath = "{target}"\n'
        cfg_path.write_text((existing.rstrip() + "\n" if existing.strip() else f'owner = "{host_cfg.owner}"\n') + block, encoding="utf-8")

    if args.managed and not (target / ".engram" / "domain.toml").exists():
        (target / ".engram").mkdir(parents=True, exist_ok=True)
        (target / ".engram" / "domain.toml").write_text(
            f'name = "{name}"\n\n[store]\nmode = "managed"\ncommit = true\npush = false\n\n[filing]\nenabled = true\nkinds = ["observation", "decision", "plan"]\n',
            encoding="utf-8",
        )

    fresh_host = load_host_config(cfg_path)
    svc = EngramService(fresh_host)
    try:
        res = svc.sync_domain(name)
    finally:
        svc.close()
    print(f"Initialized domain {name!r} ({target}): {res['total']} records indexed.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="engram", description="Engram v2: local-first memory & hybrid search engine")
    p.add_argument("--version", action="version", version=f"engram {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init", help="Register a repo or Obsidian vault and build its hybrid index")
    p_init.add_argument("path", help="Folder or git repo path")
    p_init.add_argument("--name", help="Domain name (defaults to folder name)")
    p_init.add_argument("--managed", action="store_true", help="Create a starter .engram/domain.toml for managed filing")

    p_ing = sub.add_parser("ingest", help="Incrementally refresh index(es)")
    p_ing.add_argument("--repo", help="Domain name, comma list, or 'all'")
    p_ing.add_argument("--all-sources", action="store_true", help="Include on_request external sources")
    p_ing.add_argument("--json", action="store_true")

    p_s = sub.add_parser("search", help="Hybrid FTS5 + semantic vector search")
    p_s.add_argument("query")
    p_s.add_argument("--repo")
    p_s.add_argument("--lens")
    p_s.add_argument("--after")
    p_s.add_argument("--before")
    p_s.add_argument("--kind")
    p_s.add_argument("--as-of")
    p_s.add_argument("--limit", type=int, default=10)
    p_s.add_argument("--json", action="store_true")

    p_tl = sub.add_parser("timeline", help="One-call chronological timeline with revision chains and theory")
    p_tl.add_argument("query")
    p_tl.add_argument("--repo")
    p_tl.add_argument("--as-of")
    p_tl.add_argument("--limit", type=int, default=200)
    p_tl.add_argument("--json", action="store_true")

    p_now = sub.add_parser("now", help="Current standings, active theory, upcoming items, and last session handoff")
    p_now.add_argument("--repo")
    p_now.add_argument("--json", action="store_true")

    p_sh = sub.add_parser("show", help="Open a record by ref, 6-char nid, or doc id")
    p_sh.add_argument("ref")
    p_sh.add_argument("--repo")
    p_sh.add_argument("--as-of")
    p_sh.add_argument("--json", action="store_true")

    p_add = sub.add_parser("add", help="Add an append-only dated entry")
    p_add.add_argument("title")
    p_add.add_argument("--body", default="")
    p_add.add_argument("--kind", default="observation")
    p_add.add_argument("--date")
    p_add.add_argument("--about", action="append", default=[])
    p_add.add_argument("--supersedes")
    p_add.add_argument("--repo")

    p_lk = sub.add_parser("link", help="Append a typed link to events/links.jsonl")
    p_lk.add_argument("from_ref")
    p_lk.add_argument("rel")
    p_lk.add_argument("to_ref")
    p_lk.add_argument("--family", default="timeline")
    p_lk.add_argument("--note", default="")
    p_lk.add_argument("--repo")

    p_fix = sub.add_parser("fix", help="Commit a mechanical correction to append-only files")
    p_fix.add_argument("files", nargs="+")
    p_fix.add_argument("--why", required=True)
    p_fix.add_argument("--repo")

    p_lint = sub.add_parser("lint", help="Pre-commit integrity check for staged files")
    p_lint.add_argument("--staged", action="store_true", help="Check staged git changes (default)")
    p_lint.add_argument("--repo")

    p_th = sub.add_parser("theory", help="Show theory graph")
    p_th.add_argument("--repo")
    p_th.add_argument("--as-of")
    p_th.add_argument("--json", action="store_true")

    p_tr = sub.add_parser("trail", help="Show chronological belief trail")
    p_tr.add_argument("belief_id")
    p_tr.add_argument("--repo")
    p_tr.add_argument("--json", action="store_true")

    p_src = sub.add_parser("source", help="Save an external source for compiled wiki domains")
    src_sub = p_src.add_subparsers(dest="source_cmd", required=True)
    p_sa = src_sub.add_parser("add")
    p_sa.add_argument("--title")
    p_sa.add_argument("--url")
    p_sa.add_argument("--file")
    p_sa.add_argument("--text")
    p_sa.add_argument("--form", default="note")
    p_sa.add_argument("--by", default="other:unknown")
    p_sa.add_argument("--repo")

    p_sp = sub.add_parser("spark", help="Record a spark in your own words")
    p_sp.add_argument("text")
    p_sp.add_argument("--sparked-by")
    p_sp.add_argument("--repo")

    p_cap = sub.add_parser("capture", help="Background session capture commands")
    cap_sub = p_cap.add_subparsers(dest="capture_cmd", required=True)
    p_cr = cap_sub.add_parser("run")
    p_cr.add_argument("--repo")
    p_cr.add_argument("--json", action="store_true")
    p_crt = cap_sub.add_parser("retry")
    p_crt.add_argument("--repo")

    p_h = sub.add_parser("health", help="Show domain health, index counts, and capture status")
    p_h.add_argument("--problems", action="store_true")
    p_h.add_argument("--json", action="store_true")

    p_spd = sub.add_parser("spend", help="Show frontier LLM spend breakdown")
    p_spd.add_argument("--days", type=int, default=30)
    p_spd.add_argument("--json", action="store_true")

    p_srv = sub.add_parser("serve", help="Run engramd local HTTP + watcher + scheduler daemon")
    p_srv.add_argument("--host")
    p_srv.add_argument("--port", type=int)

    sub.add_parser("mcp", help="Run MCP server over stdio for Claude Code and Gemini/Antigravity")

    p_inst = sub.add_parser("install-service", help="Install systemd user service (Linux) or launchd plist (macOS)")
    p_inst.add_argument("--write-only", action="store_true")
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        host_cfg = load_host_config()
    except ConfigError as exc:
        print(f"engram: {exc}", file=sys.stderr)
        return 1

    if args.cmd == "init":
        return _cmd_init(args, host_cfg)

    if args.cmd == "serve":
        import uvicorn
        from engram.daemon import create_http_app

        svc = EngramService(host_cfg)
        app = create_http_app(svc, enable_background=True)
        uvicorn.run(app, host=args.host or host_cfg.daemon.host, port=args.port or host_cfg.daemon.port, log_level="info")
        return 0

    if args.cmd == "mcp":
        svc = EngramService(host_cfg)
        try:
            mcp = create_mcp_server(svc)
            mcp.run(transport="stdio")
        finally:
            svc.close()
        return 0

    if args.cmd == "install-service":
        unit = install_service(host_cfg, write_only=args.write_only)
        print(f"Installed service definition: {unit}")
        return 0

    if args.cmd == "health":
        res = _try_daemon(host_cfg, "GET", "/v1/health")
        if res is None:
            svc = EngramService(host_cfg)
            try:
                res = svc.health()
            finally:
                svc.close()
        if args.json:
            _print_json(res)
        elif args.problems:
            probs = res.get("problems") or []
            print("\n".join(probs) if probs else "no problems")
        else:
            print(f"engram {res['version']} | status: {res['status']} | embeddings: {res['embeddings']['mode']} ({res['embeddings']['model']}) | 30d spend: ${res['spend_30d_usd']:.2f}")
            for d in res["domains"]:
                print(f"  {d['id']:18} ({d['mode']:8}) docs={d['docs']} edges={d['edges']} vecs={d['vectors']} sync={d['last_sync'] or 'never'}")
            for p in res.get("problems") or []:
                print(f"  PROBLEM: {p}")
        return 1 if res.get("problems") else 0

    if args.cmd == "spend":
        res = _try_daemon(host_cfg, "GET", "/v1/spend", params={"days": args.days})
        if res is None:
            svc = EngramService(host_cfg)
            try:
                res = svc.spend(days=args.days)
            finally:
                svc.close()
        if args.json:
            _print_json(res)
        else:
            print(f"Total ({res['days']}d): ${res['total_usd']:.4f}")
            for r in res["breakdown"]:
                print(f"  {r['domain']:16} {r['stage']:14} {r['provider']}/{r['model']:12} calls={r['calls']} ${r['usd']:.4f}")
        return 0

    # Domain-scoped commands
    try:
        resolved = resolve_domains(host_cfg, getattr(args, "repo", None)) if args.cmd not in ("show", "capture") else (
            resolve_domains(host_cfg, args.repo) if getattr(args, "repo", None) else []
        )
    except ConfigError as exc:
        print(f"engram: {exc}", file=sys.stderr)
        return 1

    domain_names = [d for d, _ in resolved]

    if args.cmd == "lint":
        dname, rp = resolved[0]
        errs = RecordStore(rp, load_domain_config(rp, name=dname)).lint_staged()
        for e in errs:
            print(f"engram lint: {e}", file=sys.stderr)
        return 1 if errs else 0

    if args.cmd == "fix":
        dname, rp = resolved[0]
        RecordStore(rp, load_domain_config(rp, name=dname)).fix(args.files, args.why)
        print(f"Fixed {len(args.files)} file(s).")
        return 0

    if args.cmd == "search":
        res = _try_daemon(
            host_cfg,
            "POST",
            "/v1/search",
            payload={
                "query": args.query,
                "domains": domain_names,
                "lens": args.lens,
                "after": args.after,
                "before": args.before,
                "kind": args.kind,
                "as_of": args.as_of,
                "limit": args.limit,
            },
        )
        if res is None:
            svc = EngramService(host_cfg)
            try:
                res = svc.search(
                    args.query,
                    domains=domain_names,
                    lens=args.lens,
                    after=args.after,
                    before=args.before,
                    kind=args.kind,
                    as_of=args.as_of,
                    limit=args.limit,
                )
            finally:
                svc.close()
        _print_json(res) if args.json else _print_search(res)
        return 0

    if args.cmd == "timeline":
        res = _try_daemon(host_cfg, "POST", "/v1/timeline", payload={"query": args.query, "domains": domain_names, "as_of": args.as_of, "limit": args.limit})
        if res is None:
            svc = EngramService(host_cfg)
            try:
                res = svc.timeline(args.query, domains=domain_names, as_of=args.as_of, limit=args.limit)
            finally:
                svc.close()
        _print_json(res) if args.json else _print_timeline(res)
        return 0

    if args.cmd == "now":
        dname = domain_names[0]
        res = _try_daemon(host_cfg, "GET", f"/v1/domains/{dname}/now")
        if res is None:
            svc = EngramService(host_cfg)
            try:
                res = svc.now(dname)
            finally:
                svc.close()
        _print_json(res) if args.json else _print_now(res)
        return 0

    if args.cmd == "show":
        d_opt = domain_names[0] if domain_names else None
        params = {k: v for k, v in {"domain": d_opt, "as_of": args.as_of}.items() if v}
        res = _try_daemon(host_cfg, "GET", f"/v1/show/{args.ref}", params=params)
        if res is None:
            svc = EngramService(host_cfg)
            try:
                res = svc.show(args.ref, domain=d_opt, as_of=args.as_of)
            finally:
                svc.close()
        if not res or "error" in res:
            print(f"not found: {args.ref}", file=sys.stderr)
            return 1
        if args.json:
            _print_json(res)
        else:
            print(f"# {res['title']} ({res.get('date') or 'undated'}, {res['kind']}, {res['author']}) [{res['nid']}]\n{res['pointer']}\n\n{res['body']}")
        return 0

    svc = EngramService(host_cfg)
    try:
        if args.cmd == "ingest":
            out = [svc.sync_domain(d, include_on_request=args.all_sources) for d in domain_names]
            if args.json:
                _print_json(out)
            else:
                for item in out:
                    print(f"{item['domain']}: total={item['total']} (+{item['inserted']} ~{item['updated']} -{item['removed']})")
            return 0
        if args.cmd == "add":
            res = svc.add_entry(domain_names[0], title=args.title, body=args.body, kind=args.kind, date_str=args.date, about=args.about, supersedes=args.supersedes)
            print(f"Added {res['id']} ({res['path']})")
            return 0
        if args.cmd == "link":
            svc.add_link(domain_names[0], from_ref=args.from_ref, rel=args.rel, to_ref=args.to_ref, family=args.family, note=args.note)
            print(f"Linked {args.from_ref} --{args.rel}--> {args.to_ref}")
            return 0
        if args.cmd == "theory":
            res = svc.theory(domain_names[0], as_of=args.as_of)
            if args.json:
                _print_json(res)
            else:
                for it in res["items"]:
                    ev = ", ".join(f"{k}:{v}" for k, v in it["evidence"].items())
                    print(f"- {it['id']}: {it['title']} [{it['status']}] ({it['label']})" + (f" [{ev}]" if ev else ""))
            return 0
        if args.cmd == "trail":
            res = svc.trail(domain_names[0], args.belief_id)
            if args.json:
                _print_json(res)
            else:
                print(f"Belief trail: {res['belief']} ({res['count']} statements)")
                for s in res["statements"]:
                    print(f"  {s.get('date') or 'undated'} [{s['nid']}] “{s['said']}”")
            return 0
        if args.cmd == "source" and args.source_cmd == "add":
            res = svc.source_add(domain_names[0], title=args.title, url=args.url, file_path=args.file, text=args.text, form=args.form, by=args.by)
            print(f"Saved source {res['id']}: {res['title']}")
            return 0
        if args.cmd == "spark":
            res = svc.spark_add(domain_names[0], args.text, sparked_by=args.sparked_by)
            print(f"Saved spark {res['id']}: {res['title']}")
            return 0
        if args.cmd == "capture":
            if args.capture_cmd == "run":
                res = svc.capture_run(domain_names or None)
                if args.json:
                    _print_json(res)
                else:
                    print(f"capture {res['run_id']}: ok={res['ok']} sessions={res['sessions_read']} filed={res['filed']} dropped={res['dropped']} ${res['usd']:.4f}")
                return 0 if res["ok"] else 1
            if args.capture_cmd == "retry":
                res = svc.capture_retry(domain_names[0] if domain_names else None)
                print(f"Cleared {res['cleared']} parked item(s).")
                return 0
    finally:
        svc.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
