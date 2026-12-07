"""Source readers: entries, notes, markdown sections, Obsidian vaults, declarative JSONL/SQLite, and summaries.

All readers in this module are strictly pure (read-only). Any external write sync
(e.g. pulling closed talks from a local app into git) is isolated in `run_external_syncs`.
"""

from __future__ import annotations

import fnmatch
import hashlib
import importlib.util
import json
import os
import re
import sqlite3
import sys
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from engram.config import DomainConfig, HostConfig, SourceConfig
from engram.store import DocRegistry, Entry, LinkRecord, ParseIssue, RecordStore, normalize_list, short_hash, split_frontmatter

DAY_RE = re.compile(r"(?<!\d)(\d{4}-\d{2}(?:-\d{2})?)(?!\d)")
YEAR_RE = re.compile(r"(?<!\d)(19\d\d|20\d\d)(?!\d)")
WIKILINK_RE = re.compile(r"\[\[([^\]|#]+)(?:#[^\]|]+)?(?:\|[^\]]+)?\]\]")
INLINE_TAG_RE = re.compile(r"(?:^|[\s(])#([A-Za-z][A-Za-z0-9_/-]*)")
INLINE_FIELD_RE = re.compile(r"^([A-Za-z0-9_-]+)::\s*(.+)$", re.MULTILINE)
HEADING_RE = re.compile(r"^(#{1,3})\s+(.+?)\s*#*\s*$")
VAULT_LINK_RELS = {"supersedes", "revises", "disagrees", "led-to", "corrects"}
VAULT_HUB_CAP = 90


# ---------------------------------------------------------------------------
# Normalized index records
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class IndexedDoc:
    ref: str
    source: str
    cls: str  # entry | note | section | row | summary | said | raw
    kind: str
    title: str
    body: str
    pointer: str
    author: str = "owner"
    date: str | None = None
    date_from: str | None = None
    date_to: str | None = None
    recorded: str = ""
    tags: str = ""
    node: str = ""
    milestone: int = 0
    superseded: int = 0
    stories: tuple[str, ...] = ()
    meta: dict[str, Any] = field(default_factory=dict)

    @property
    def nid(self) -> str:
        seed = str(self.meta.get("id") or self.ref)
        return short_hash(seed, 6)

    @property
    def content_hash(self) -> str:
        payload = json.dumps(
            [
                self.ref,
                self.source,
                self.cls,
                self.kind,
                self.title,
                self.body,
                self.author,
                self.date,
                self.date_from,
                self.date_to,
                self.tags,
                self.node,
                self.milestone,
                self.superseded,
                list(self.stories),
                self.pointer,
            ],
            ensure_ascii=False,
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class IndexedEdge:
    from_ref: str
    to_ref: str
    family: str
    rel: str
    date: str = ""
    note: str = ""
    author: str = ""
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class IndexedWay:
    kind: str
    key: str
    phrases: tuple[str, ...]
    refs: tuple[str, ...]


@dataclass(frozen=True)
class EntityStanding:
    entity_key: str
    display_name: str
    group_name: str
    status: str
    detail: str
    started: str | None
    last_date: str | None
    last_mentioned: str | None
    stopped_date: str | None
    stopped_reason: str
    entry_refs: tuple[str, ...]
    line: str


@dataclass
class DomainSnapshot:
    domain: str
    docs: list[IndexedDoc] = field(default_factory=list)
    edges: list[IndexedEdge] = field(default_factory=list)
    ways: list[IndexedWay] = field(default_factory=list)
    standings: list[EntityStanding] = field(default_factory=list)
    issues: list[ParseIssue] = field(default_factory=list)
    source_errors: dict[str, str] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Date helpers
# ---------------------------------------------------------------------------


def extract_date(text: str | None) -> str | None:
    if not text:
        return None
    m = DAY_RE.search(str(text))
    return m.group(1) if m else None


def date_span(raw_date: str | None, *, date_from: str | None = None, date_to: str | None = None, approx: bool = False, reported: str | None = None) -> tuple[str | None, str | None]:
    if date_from and date_to:
        return date_from, date_to
    if not raw_date or raw_date == "not-sure":
        return None, None
    s = raw_date.strip()
    lo: date | None = None
    hi: date | None = None
    try:
        if len(s) == 10:
            lo = hi = date.fromisoformat(s)
        elif len(s) == 7:
            y, m = int(s[:4]), int(s[5:7])
            lo = date(y, m, 1)
            nxt = date(y + (m == 12), 1 if m == 12 else m + 1, 1)
            hi = nxt - timedelta(days=1)
        elif len(s) == 4 and s.isdigit():
            y = int(s)
            lo, hi = date(y, 1, 1), date(y, 12, 31)
    except ValueError:
        return None, None
    if lo is None or hi is None:
        return None, None
    if approx:
        anchor = date.today()
        if reported:
            rep = extract_date(reported)
            if rep and len(rep) == 10:
                try:
                    anchor = date.fromisoformat(rep)
                except ValueError:
                    pass
        dist = max(0, (anchor - lo).days)
        pad = max(7, int(dist * 0.3))
        lo = max(date(1900, 1, 1), lo - timedelta(days=pad))
        hi = min(anchor, hi + timedelta(days=pad)) if lo <= anchor else hi + timedelta(days=pad)
    return lo.isoformat(), hi.isoformat()


# ---------------------------------------------------------------------------
# Markdown splitting & exclude matching
# ---------------------------------------------------------------------------


def split_markdown_sections(text: str) -> list[tuple[str, str]]:
    """Split markdown at H1-H3 headings outside code fences and YAML frontmatter."""
    meta, body, _ = split_frontmatter(text)
    fm_prefix = text[: len(text) - len(body)] if meta is not None else ""
    out: list[tuple[str, str]] = []
    heading = ""
    buf: list[str] = [fm_prefix.rstrip("\n")] if fm_prefix.strip() else []
    in_fence = False
    for line in body.splitlines():
        if line.startswith(("```", "~~~")):
            in_fence = not in_fence
        m = None if in_fence else HEADING_RE.match(line)
        if m:
            if "\n".join(buf).strip():
                out.append((heading, "\n".join(buf).strip()))
            heading = m.group(2).strip()
            buf = [line]
        else:
            buf.append(line)
    if "\n".join(buf).strip():
        out.append((heading, "\n".join(buf).strip()))
    return out


def _is_excluded(rel: str, excludes: list[str]) -> bool:
    for ex in excludes:
        ex_clean = ex.rstrip("/")
        if rel == ex_clean or rel.startswith(ex_clean + "/") or fnmatch.fnmatch(rel, ex):
            return True
    return False


# ---------------------------------------------------------------------------
# Entity standing computation (generic; replaces medical-only now.py chains)
# ---------------------------------------------------------------------------


def _normalize_entity_name(name: str, cfg: DomainConfig) -> str:
    ent = cfg.entities
    if ent and ent.whole_names:
        return " ".join(name.lower().split())
    s = name.lower()
    if ent and ent.strip_pattern:
        s = re.sub(ent.strip_pattern, " ", s)
    s = re.sub(r"\([^)]*\)", " ", s)
    words = [w for w in re.split(r"[^a-z0-9]+", s) if w]
    if ent and ent.drop_words:
        drop = {w.lower() for w in ent.drop_words}
        words = [w for w in words if w not in drop]
    return " ".join(words) or name.lower().strip()


def compute_entity_standings(entries: list[Entry], cfg: DomainConfig, *, today: date | None = None) -> list[EntityStanding]:
    ent = cfg.entities
    if not ent:
        return []
    now_day = today or date.today()
    ongoing_set = {s.lower() for s in ent.ongoing}
    finished_set = {s.lower() for s in ent.finished}
    plain_set = {s.lower() for s in ent.plain}
    chains: dict[str, list[Entry]] = {}
    renewals: dict[str, list[str]] = {}

    for e in entries:
        if e.kind == "renewal":
            target = str(e.meta.get("entity") or e.meta.get("name") or "")
            if target and e.date:
                renewals.setdefault(_normalize_entity_name(target, cfg), []).append(e.date)
            continue
        if e.kind != ent.kind:
            continue
        raw_name = str(e.meta.get("entity") or e.meta.get("name") or e.title)
        if not raw_name:
            continue
        key = _normalize_entity_name(raw_name, cfg)
        chains.setdefault(key, []).append(e)

    standings: list[EntityStanding] = []
    for key, chain in sorted(chains.items()):
        chain.sort(key=lambda x: (x.date or "", x.recorded, x.id))
        latest = chain[-1]
        display = str(latest.meta.get("entity") or latest.meta.get("name") or latest.title)
        status = str(latest.meta.get("status") or "").strip().lower()
        detail = str(latest.meta.get(ent.detail_field) or "").strip() if ent.detail_field else ""
        # Group assignment
        raw_group = str(latest.meta.get("group") or latest.meta.get("category") or "").lower()
        group_name = ent.groups.get(raw_group, ent.group)
        if status in finished_set:
            group_name = "stopped"
        started = next((x.date for x in chain if str(x.meta.get("status") or "").lower() in ongoing_set and x.date), chain[0].date)
        all_dates = [d for d in ([x.date for x in chain if x.date] + renewals.get(key, [])) if d and d != "not-sure"]
        last_date = max(all_dates) if all_dates else None
        last_mentioned: str | None = None
        if status in ongoing_set and last_date and len(last_date) >= 7:
            try:
                ref_d = date.fromisoformat(last_date if len(last_date) == 10 else f"{last_date}-01")
                if (now_day - ref_d).days >= ent.stale_days:
                    last_mentioned = last_date[:7]
            except ValueError:
                pass
        stopped_date = latest.date if status in finished_set else None
        stopped_reason = str(latest.meta.get("reason") or latest.body.strip().splitlines()[0] if latest.body.strip() else "")[:120]

        parts = [display]
        if detail:
            parts.append(detail)
        if status and status not in plain_set:
            parts.append(f"[{status}]")
        if status in ongoing_set and started:
            parts.append(f"since {started}")
        if last_mentioned:
            parts.append(f"(last mentioned {last_mentioned})")
        if status in finished_set and stopped_date:
            parts.append(f"stopped {stopped_date}")
            if stopped_reason:
                parts.append(f"— {stopped_reason}")
        line = " ".join(parts)

        standings.append(
            EntityStanding(
                entity_key=key,
                display_name=display,
                group_name=group_name,
                status=status,
                detail=detail,
                started=started,
                last_date=last_date,
                last_mentioned=last_mentioned,
                stopped_date=stopped_date,
                stopped_reason=stopped_reason,
                entry_refs=tuple(x.id for x in chain),
                line=line,
            )
        )
    return standings


# ---------------------------------------------------------------------------
# Obsidian Vault reader (read-as-it-stands, zero mutations)
# ---------------------------------------------------------------------------


def _read_vault(repo: Path, excludes: list[str]) -> tuple[list[IndexedDoc], list[IndexedEdge], list[IndexedWay], list[ParseIssue]]:
    docs: list[IndexedDoc] = []
    edges: list[IndexedEdge] = []
    issues: list[ParseIssue] = []

    # Read Obsidian templates folder if configured
    extra_skip = [".obsidian/", ".trash/", ".git/"]
    tpl_cfg = repo / ".obsidian" / "templates.json"
    if tpl_cfg.is_file():
        try:
            folder = json.loads(tpl_cfg.read_text(encoding="utf-8")).get("folder")
            if folder:
                extra_skip.append(str(folder).rstrip("/") + "/")
        except (OSError, json.JSONDecodeError):
            pass

    all_excludes = [*extra_skip, *excludes]
    note_by_name: dict[str, str] = {}  # lowercase stem/alias -> rel_path
    note_sections: dict[str, list[str]] = {}
    backlink_refs: dict[str, list[str]] = {}
    tag_sections: dict[str, list[str]] = {}

    md_files = sorted(repo.rglob("*.md"))
    for f in md_files:
        rel = f.relative_to(repo).as_posix()
        if any(part.startswith(".") for part in f.relative_to(repo).parts) or _is_excluded(rel, all_excludes):
            continue
        raw = f.read_text(encoding="utf-8", errors="replace")
        meta, _, err = split_frontmatter(raw)
        if err:
            issues.append(ParseIssue(rel, err))
            meta = {}
        meta = meta or {}
        stem = f.stem
        note_by_name.setdefault(stem.lower(), rel)
        for alias in normalize_list(meta.get("aliases") or meta.get("alias")):
            note_by_name.setdefault(alias.lower(), rel)

    for f in md_files:
        rel = f.relative_to(repo).as_posix()
        if any(part.startswith(".") for part in f.relative_to(repo).parts) or _is_excluded(rel, all_excludes):
            continue
        raw = f.read_text(encoding="utf-8", errors="replace")
        meta, _, _ = split_frontmatter(raw)
        meta = meta or {}
        note_date = extract_date(str(meta.get("date") or "")) or extract_date(f.stem)
        fm_tags = [t.lstrip("#") for t in normalize_list(meta.get("tags") or meta.get("tag"))]
        author = str(meta.get("by") or meta.get("author") or "owner")

        # Typed frontmatter links (e.g. supersedes: "[[Old note]]")
        for rel_name in VAULT_LINK_RELS:
            vals = normalize_list(meta.get(rel_name))
            for v in vals:
                for target_name in WIKILINK_RE.findall(v) or [v]:
                    resolved = note_by_name.get(target_name.strip().lower(), target_name.strip())
                    edges.append(IndexedEdge(from_ref=rel, to_ref=resolved, family="vault", rel=rel_name, date=note_date or ""))

        used: dict[str, int] = {}
        for head, sec_body in split_markdown_sections(raw):
            base = f"{rel}#{head}" if head else rel
            used[base] = used.get(base, 0) + 1
            ref = base if used[base] == 1 else f"{base}~{used[base]}"
            sec_date = extract_date(head) or note_date
            d_from, d_to = date_span(sec_date)

            # Inline + frontmatter tags (expanding nested tags: a/b -> a, a/b)
            found_tags: set[str] = set()
            for t in [*fm_tags, *INLINE_TAG_RE.findall(sec_body)]:
                parts = t.strip("/").split("/")
                for i in range(1, len(parts) + 1):
                    found_tags.add("/".join(parts[:i]))
            for t in found_tags:
                tag_sections.setdefault(t, []).append(ref)

            # Inline typed links (`key:: [[note]]`)
            for k, val in INLINE_FIELD_RE.findall(sec_body):
                k_low = k.strip().lower()
                if k_low in VAULT_LINK_RELS:
                    for target_name in WIKILINK_RE.findall(val):
                        resolved = note_by_name.get(target_name.strip().lower(), target_name.strip())
                        edges.append(IndexedEdge(from_ref=ref, to_ref=resolved, family="vault", rel=k_low, date=sec_date or ""))

            # Wikilink backlinks
            for target_name in WIKILINK_RE.findall(sec_body):
                resolved = note_by_name.get(target_name.strip().lower())
                if resolved and resolved != rel:
                    backlink_refs.setdefault(resolved, []).append(ref)

            note_sections.setdefault(rel, []).append(ref)
            docs.append(
                IndexedDoc(
                    ref=ref,
                    source="vault",
                    cls="section",
                    kind="note",
                    title=f"{f.stem} › {head}" if head else f.stem,
                    body=sec_body,
                    pointer=str(f),
                    author=author,
                    date=sec_date,
                    date_from=d_from,
                    date_to=d_to,
                    tags=" ".join(f"#{t}" for t in sorted(found_tags)),
                    stories=tuple(sorted(found_tags)),
                )
            )

    # Ways-in: each note (with backlinks up to hub cap) and each tag
    ways: list[IndexedWay] = []
    # Map rel -> aliases
    rel_names: dict[str, set[str]] = {}
    for nm, rel in note_by_name.items():
        rel_names.setdefault(rel, set()).add(nm)
    for rel, sec_refs in note_sections.items():
        bl = backlink_refs.get(rel, [])
        refs = sec_refs if len(bl) > VAULT_HUB_CAP else [*sec_refs, *bl]
        ways.append(IndexedWay("note", rel, tuple(sorted(rel_names.get(rel, {Path(rel).stem.lower()}))), tuple(dict.fromkeys(refs))))
    for tag, refs in tag_sections.items():
        if 2 <= len(refs) <= VAULT_HUB_CAP:
            ways.append(IndexedWay("tag", tag, (tag, f"#{tag}"), tuple(dict.fromkeys(refs))))
    return docs, edges, ways, issues


# ---------------------------------------------------------------------------
# Declarative external sources (JSONL / SQLite / Markdown / Python)
# ---------------------------------------------------------------------------


def _short_text(val: Any, max_len: int = 90) -> str:
    s = " ".join(str(val or "").split())
    return s if len(s) <= max_len else s[: max_len - 1].rsplit(" ", 1)[0] + "…"


def _format_all_fields(row: dict[str, Any]) -> str:
    """Serialize EVERY field in a JSON/SQL row so upstream schema additions never drift."""
    lines: list[str] = []
    for k, v in row.items():
        if v in (None, "", [], {}):
            continue
        if isinstance(v, (dict, list)):
            rendered = json.dumps(v, ensure_ascii=False)
        else:
            rendered = str(v)
        lines.append(f"{k}: {rendered}")
    return "\n".join(lines)


def _read_jsonl_source(
    repo: Path,
    src_name: str,
    src: SourceConfig,
    owner_id: str,
) -> tuple[list[IndexedDoc], list[IndexedEdge], list[IndexedWay]]:
    docs: list[IndexedDoc] = []
    edges: list[IndexedEdge] = []
    ways: list[IndexedWay] = []
    everyday = {w.lower() for w in src.everyday_skip}

    if src.glob:
        files = sorted(repo.glob(src.glob))
    else:
        p = Path(src.path).expanduser()
        target = p if p.is_absolute() else (repo / p)
        files = [target] if target.is_file() else []

    rev_chains: dict[tuple[str, ...], list[tuple[str, int, str, str]]] = {}
    disagree_groups: dict[tuple[str, ...], list[str]] = {}

    for f in files:
        if not f.is_file():
            continue
        rel = f.relative_to(repo).as_posix() if repo in f.resolve().parents else f.as_posix()
        raw_rows: list[tuple[int, dict[str, Any]]] = []
        for lineno, line in enumerate(f.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
                if isinstance(obj, dict):
                    raw_rows.append((lineno, obj))
            except json.JSONDecodeError:
                continue

        # Track last occurrence of each id for append-only overwrite files (like schedule/outcomes)
        last_line: dict[str, int] = {}
        for lineno, row in raw_rows:
            rid = str(row.get(src.id_field) or row.get("sleeve") or lineno)
            last_line[rid] = lineno

        seen_ids: dict[str, int] = {}
        for lineno, row in raw_rows:
            rid = str(row.get(src.id_field) or row.get("sleeve") or lineno)
            seen_ids[rid] = seen_ids.get(rid, 0) + 1
            ref = f"{rel}#{rid}" + (f"~{seen_ids[rid]}" if seen_ids[rid] > 1 else "")

            # Date
            row_date = None
            for df in src.date_fields:
                if row.get(df):
                    row_date = extract_date(str(row[df]))
                    if row_date:
                        break
            d_from, d_to = date_span(row_date)

            # Title
            title_parts = [str(row[tf]) for tf in src.title_fields if row.get(tf)]
            status_prefix = ""
            if row.get("status") and str(row["status"]) not in ("settled", "active"):
                status_prefix = f"[{row['status']}] "
            title = status_prefix + (" · ".join(_short_text(p, 70) for p in title_parts) or f"{src_name}#{rid}")

            # Threads
            stories: list[str] = []
            for tf in src.thread_fields:
                stories.extend(normalize_list(row.get(tf)))
            if not stories and f.stem:
                stories = [f.stem]

            # Author
            author = "repo"
            if src.author_field and row.get(src.author_field):
                raw_who = str(row[src.author_field]).strip()
                if any(a.lower() in raw_who.lower() for a in src.advisor_values):
                    author = "advisor"
                else:
                    author = owner_id

            # Pointer
            if src.pointer_template:
                try:
                    pointer = src.pointer_template.format(repo=str(repo), rel=rel, line=lineno, **row)
                except KeyError:
                    pointer = f"{f}:{lineno}"
            else:
                pointer = f"{f}:{lineno}"

            body = _format_all_fields(row)
            superseded = int(last_line[rid] != lineno) if not src.revision_key else 0

            docs.append(
                IndexedDoc(
                    ref=ref,
                    source=src_name,
                    cls="row",
                    kind=f.stem if src.glob else src_name,
                    title=title,
                    body=body,
                    pointer=pointer,
                    author=author,
                    date=row_date,
                    date_from=d_from,
                    date_to=d_to,
                    node=str(row.get("kind") or src_name),
                    milestone=int(src.milestone),
                    superseded=superseded,
                    stories=tuple(dict.fromkeys(stories)),
                    meta=row,
                )
            )

            # Ways-in (e.g. thread names, tickers, aliases)
            if src.way_fields:
                phrases: list[str] = []
                for wf in src.way_fields:
                    for val in normalize_list(row.get(wf)):
                        if val.lower() not in everyday:
                            phrases.append(val)
                if phrases:
                    ways.append(IndexedWay(src_name, rid, tuple(dict.fromkeys(phrases)), (ref,)))

            # Revision chains
            if src.revision_key:
                rkey = tuple(str(row.get(k) or "") for k in src.revision_key) + (author,)
                rev_chains.setdefault(rkey, []).append((row_date or "", lineno, ref, str(row.get("moved_by") or "")))

    for rkey, chain in rev_chains.items():
        chain.sort()
        for a, b in zip(chain, chain[1:]):
            edges.append(IndexedEdge(from_ref=b[2], to_ref=a[2], family=src_name, rel="revises", date=b[0], note=_short_text(b[3], 60)))
        if src.disagree_key:
            dkey = rkey[: len(src.disagree_key)]
            disagree_groups.setdefault(dkey, []).append(chain[-1][2])

    for refs in disagree_groups.values():
        for i, a in enumerate(refs):
            for b in refs[i + 1 :]:
                edges.append(IndexedEdge(from_ref=a, to_ref=b, family=src_name, rel="disagrees"))

    return docs, edges, ways


def _read_sqlite_source(src_name: str, src: SourceConfig) -> list[IndexedDoc]:
    db_path = Path(os.path.expandvars(src.path)).expanduser()
    if not db_path.is_file() or not src.query:
        return []
    docs: list[IndexedDoc] = []
    con = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        for row in con.execute(src.query):
            d = dict(row)
            # If payload column holds JSON, unpack it into d so every key is indexed
            if isinstance(d.get("payload"), str):
                try:
                    unpacked = json.loads(d["payload"])
                    if isinstance(unpacked, dict):
                        d = {**d, **unpacked}
                except json.JSONDecodeError:
                    pass
            rid = str(d.get(src.id_field) or d.get("id") or short_hash(json.dumps(d, default=str), 8))
            row_date = None
            for df in src.date_fields:
                if d.get(df):
                    row_date = extract_date(str(d[df]))
                    if row_date:
                        break
            d_from, d_to = date_span(row_date)
            title = " · ".join(_short_text(d[tf], 70) for tf in src.title_fields if d.get(tf)) or f"{src_name}#{rid}"
            docs.append(
                IndexedDoc(
                    ref=f"{src_name}#{rid}",
                    source=src_name,
                    cls="raw",
                    kind=str(d.get("kind") or src_name),
                    title=title,
                    body=_format_all_fields(d),
                    pointer=f"{db_path}#{rid}",
                    author="feed",
                    date=row_date,
                    date_from=d_from,
                    date_to=d_to,
                    tags=str(d.get("key") or ""),
                    meta=d,
                )
            )
    finally:
        con.close()
    return docs


def _read_markdown_source(repo: Path, src_name: str, src: SourceConfig) -> list[IndexedDoc]:
    docs: list[IndexedDoc] = []
    files = sorted(repo.glob(src.glob)) if src.glob else []
    for f in files:
        if not f.is_file() or f.name.startswith("_template"):
            continue
        rel = f.relative_to(repo).as_posix()
        used: dict[str, int] = {}
        for head, body in split_markdown_sections(f.read_text(encoding="utf-8", errors="replace")):
            base = f"{rel}#{head}" if head else rel
            used[base] = used.get(base, 0) + 1
            ref = base if used[base] == 1 else f"{base}~{used[base]}"
            sec_date = extract_date(head) or extract_date(f.stem)
            d_from, d_to = date_span(sec_date)
            docs.append(
                IndexedDoc(
                    ref=ref,
                    source=src_name,
                    cls="section",
                    kind=src_name,
                    title=f"{rel} › {head}" if head else rel,
                    body=body,
                    pointer=str(f),
                    date=sec_date,
                    date_from=d_from,
                    date_to=d_to,
                    node=src_name,
                    stories=(f.stem.lower(),),
                )
            )
    return docs


def _load_python_adapter(repo: Path, module_rel: str):
    mod_path = (repo / ".engram" / module_rel).resolve()
    if not mod_path.is_file():
        raise FileNotFoundError(f"adapter module not found: {mod_path}")
    mod_name = f"engram_adapter_{short_hash(str(mod_path), 8)}"
    spec = importlib.util.spec_from_file_location(mod_name, mod_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load adapter: {mod_path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def run_external_syncs(repo: Path, domain_cfg: DomainConfig, store: RecordStore) -> list[dict[str, Any]]:
    """Explicit write-side external sync step (called ONLY during background capture, never during reads)."""
    results: list[dict[str, Any]] = []
    for src_name, src in domain_cfg.sources.items():
        if src.kind != "python" or not src.module or not src.sync_fn:
            continue
        mod = _load_python_adapter(repo, src.module)
        fn = getattr(mod, src.sync_fn)
        res = fn(repo, store)
        results.append({"source": src_name, "result": res})
    return results


# ---------------------------------------------------------------------------
# Summaries reader (<data_dir>/summaries/<domain>/*.json)
# ---------------------------------------------------------------------------


def _read_session_summaries(data_dir: Path, domain_name: str, owner_id: str) -> list[IndexedDoc]:
    sdir = data_dir / "summaries" / domain_name
    if not sdir.is_dir():
        return []
    docs: list[IndexedDoc] = []
    for jf in sorted(sdir.glob("*.json")):
        try:
            obj = json.loads(jf.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        sid = str(obj.get("session_id") or jf.stem)
        day = extract_date(str(obj.get("date") or obj.get("updated_at") or ""))
        d_from, d_to = date_span(day)
        summary_text = str(obj.get("summary") or "")
        topics = normalize_list(obj.get("topics") or obj.get("threads"))
        if summary_text:
            docs.append(
                IndexedDoc(
                    ref=f"session:{sid}",
                    source="sessions",
                    cls="summary",
                    kind="session-summary",
                    title=str(obj.get("title") or f"Session {sid[:8]} ({day or 'undated'})"),
                    body=summary_text,
                    pointer=str(jf),
                    author="session",
                    date=day,
                    date_from=d_from,
                    date_to=d_to,
                    stories=tuple(topics),
                    meta=obj,
                )
            )
        for i, item in enumerate(obj.get("said") or [], 1):
            if not isinstance(item, dict) or not item.get("quote"):
                continue
            item_day = extract_date(str(item.get("date") or day or ""))
            i_from, i_to = date_span(item_day)
            docs.append(
                IndexedDoc(
                    ref=f"session:{sid}@said-{i}",
                    source="said",
                    cls="said",
                    kind=str(item.get("kind") or "said"),
                    title=_short_text(item.get("headline") or item["quote"], 90),
                    body=f"“{item['quote']}”",
                    pointer=str(jf),
                    author=str(item.get("by") or owner_id),
                    date=item_day,
                    date_from=i_from,
                    date_to=i_to,
                    stories=tuple(normalize_list(item.get("threads") or topics)),
                    meta=item,
                )
            )
    return docs


# ---------------------------------------------------------------------------
# Main domain snapshot collector
# ---------------------------------------------------------------------------


def collect_domain_snapshot(
    domain_name: str,
    repo_path: Path,
    domain_cfg: DomainConfig,
    host_cfg: HostConfig,
    *,
    include_on_request: bool = False,
) -> DomainSnapshot:
    repo = repo_path.expanduser().resolve()
    snap = DomainSnapshot(domain=domain_name)
    host_entry = host_cfg.domains.get(domain_name)
    excludes = [
        ".git/",
        ".engram/",
        *(host_entry.exclude if host_entry else []),
        *domain_cfg.retrieval.exclude,
    ]

    # Obsidian vault mode: strictly read-only, zero mutations
    if domain_cfg.store.mode == "vault":
        v_docs, v_edges, v_ways, v_issues = _read_vault(repo, excludes)
        snap.docs.extend(v_docs)
        snap.edges.extend(v_edges)
        snap.ways.extend(v_ways)
        snap.issues.extend(v_issues)
        snap.docs.extend(_read_session_summaries(host_cfg.resolved_data_dir, domain_name, host_cfg.owner_id))
        return snap

    store = RecordStore(repo, domain_cfg)
    doc_reg = store.read_doc_registry()
    nodes_meta = store.read_nodes_meta()

    # 1. Entries (events/)
    entries, entry_issues = store.read_entries()
    snap.issues.extend(entry_issues)
    entry_ids = {e.id for e in entries}

    # Pre-index created thread names (`kind: thread` entries)
    thread_names: dict[str, list[str]] = {}
    for e in entries:
        if e.kind == "thread" and e.meta.get("name"):
            for th in e.about:
                thread_names.setdefault(th, []).append(str(e.meta["name"]))

    # 2. Links (events/links.jsonl)
    links = store.read_links()
    superseded_ids: set[str] = set()
    moved_threads: dict[str, tuple[str, str]] = {}  # entry -> (off, on)
    joined_threads: dict[str, set[str]] = {}
    split_threads: list[tuple[str, str, str]] = []  # (from_thread, to_thread, date)

    for lk in links:
        f_res = lk.from_ref if lk.from_ref in entry_ids else doc_reg.resolve(lk.from_ref)
        t_res = lk.to_ref if lk.to_ref in entry_ids else doc_reg.resolve(lk.to_ref)
        snap.edges.append(
            IndexedEdge(
                from_ref=f_res,
                to_ref=t_res,
                family=lk.family,
                rel=lk.rel,
                date=lk.date,
                note=lk.note,
                author=lk.by or lk.author,
                meta=lk.raw,
            )
        )
        if lk.rel in ("supersedes", "revises"):
            superseded_ids.add(t_res)
        if lk.rel == "placed-on" and lk.raw.get("off"):
            moved_threads[f_res] = (str(lk.raw["off"]), t_res)
        if lk.rel == "joined-into":
            joined_threads.setdefault(f_res, set()).add(t_res)
            joined_threads.setdefault(t_res, set()).add(f_res)
        if lk.rel == "split-into":
            split_threads.append((f_res, t_res, lk.date))

    def expand_threads(base_threads: list[str], item_date: str | None, item_id: str) -> tuple[str, ...]:
        cur = list(base_threads)
        if item_id in moved_threads:
            off_t, on_t = moved_threads[item_id]
            cur = [t for t in cur if t != off_t]
            if on_t not in cur:
                cur.append(on_t)
        out = set(cur)
        for t in list(out):
            out.update(joined_threads.get(t, set()))
            for src_t, dst_t, s_date in split_threads:
                if t == src_t and (not item_date or not s_date or item_date <= s_date):
                    out.add(dst_t)
        return tuple(sorted(out))

    # Index entries
    if domain_cfg.retrieval.index_events:
        for e in entries:
            d_from, d_to = date_span(
                e.date,
                date_from=str(e.meta["range_from"]) if e.meta.get("range_from") else None,
                date_to=str(e.meta["range_to"]) if e.meta.get("range_to") else None,
                approx=e.approx,
                reported=str(e.meta.get("reported") or e.recorded),
            )
            sup = int(e.id in superseded_ids or bool(e.meta.get("superseded")))
            if e.meta.get("supersedes"):
                target = str(e.meta["supersedes"])
                superseded_ids.add(target)
                snap.edges.append(IndexedEdge(from_ref=e.id, to_ref=target, family="evidence", rel="supersedes", date=e.date or ""))
            stories = expand_threads(e.about, e.date, e.id)
            snap.docs.append(
                IndexedDoc(
                    ref=e.id,
                    source="events",
                    cls="entry",
                    kind=e.kind,
                    title=e.title,
                    body=e.body.strip() or e.title,
                    pointer=str(e.path),
                    author=e.by,
                    date=e.date,
                    date_from=d_from,
                    date_to=d_to,
                    recorded=e.recorded,
                    tags=" ".join(stories),
                    node=e.kind,
                    milestone=int(str(e.meta.get("milestone", "")).lower() in ("true", "1", "yes")),
                    superseded=sup,
                    stories=stories,
                    meta=e.meta,
                )
            )

    # 3. Working-session notes (whole documents)
    notes_dir = (repo / domain_cfg.notes.folder) if domain_cfg.notes else None
    if notes_dir and notes_dir.is_dir():
        for nf in sorted(notes_dir.rglob("*.md")):
            rel = nf.relative_to(repo).as_posix()
            raw = nf.read_text(encoding="utf-8", errors="replace")
            meta, body, err = split_frontmatter(raw)
            if err or meta is None:
                snap.issues.append(ParseIssue(rel, err or "missing frontmatter"))
                continue
            nid = str(meta.get("id") or nf.stem)
            ndate = extract_date(str(meta.get("date") or ""))
            d_from, d_to = date_span(ndate)
            stories = expand_threads(normalize_list(meta.get("about")), ndate, nid)
            snap.docs.append(
                IndexedDoc(
                    ref=f"{rel}#",
                    source="notes",
                    cls="note",
                    kind="note",
                    title=str(meta.get("title") or f"Session note {ndate or nid}"),
                    body=body.strip(),
                    pointer=str(nf),
                    author="notes",
                    date=ndate,
                    date_from=d_from,
                    date_to=d_to,
                    recorded=str(meta.get("recorded") or ndate or ""),
                    tags=" ".join(stories),
                    node="note",
                    milestone=1,
                    stories=stories,
                    meta=meta,
                )
            )
            if meta.get("follows"):
                snap.edges.append(IndexedEdge(from_ref=f"{rel}#", to_ref=str(meta["follows"]), family="timeline", rel="follows", date=ndate or ""))
            if meta.get("continues"):
                snap.edges.append(IndexedEdge(from_ref=f"{rel}#", to_ref=str(meta["continues"]), family="timeline", rel="continues", date=ndate or ""))

    # 4. Repo markdown documents (excluding events/ & notes/ already indexed)
    doc_excludes = list(excludes)
    if domain_cfg.retrieval.index_events:
        doc_excludes.append(domain_cfg.store.events_dir.rstrip("/") + "/")
    if domain_cfg.notes:
        doc_excludes.append(domain_cfg.notes.folder.rstrip("/") + "/")

    for f in sorted(repo.rglob("*")):
        if not f.is_file() or f.suffix.lower() not in (".md", ".txt", ".csv"):
            continue
        rel = f.relative_to(repo).as_posix()
        if any(part.startswith(".") for part in f.relative_to(repo).parts) or _is_excluded(rel, doc_excludes):
            continue
        raw = f.read_text(encoding="utf-8", errors="replace")
        meta, _, err = split_frontmatter(raw) if f.suffix.lower() == ".md" else (None, raw, None)
        if err:
            snap.issues.append(ParseIssue(rel, err))
            continue
        meta = meta or {}
        file_date = extract_date(str(meta.get("date") or "")) or extract_date(f.stem)
        # Spine membership
        spine_threads: list[str] = []
        for sp in domain_cfg.retrieval.spines:
            sp_prefix = sp.rstrip("/") + "/"
            if rel.startswith(sp_prefix):
                rest = rel[len(sp_prefix) :]
                if "/" in rest:
                    spine_threads.append(rest.split("/", 1)[0])
        file_about = normalize_list(meta.get("about") or meta.get("stories"))
        sections = split_markdown_sections(raw) if f.suffix.lower() == ".md" else [("", raw)]
        used: dict[str, int] = {}
        for head, body in sections:
            base = f"{rel}#{head}" if head else rel
            used[base] = used.get(base, 0) + 1
            ref = base if used[base] == 1 else f"{base}~{used[base]}"
            nm = nodes_meta.get(ref) or nodes_meta.get(rel) or {}
            sec_date = extract_date(head) or file_date
            d_from, d_to = date_span(sec_date)
            stories = tuple(dict.fromkeys([*spine_threads, *file_about, *normalize_list(nm.get("stories"))]))
            author = str(nm.get("by") or meta.get("by") or "owner")
            node = str(nm.get("node") or meta.get("kind") or "document")
            milestone = int(bool(nm.get("milestone")))
            snap.docs.append(
                IndexedDoc(
                    ref=ref,
                    source="repo-sections",
                    cls="section",
                    kind=str(meta.get("kind") or "document"),
                    title=f"{rel} › {head}" if head else rel,
                    body=body,
                    pointer=str(f),
                    author=author,
                    date=sec_date,
                    date_from=d_from,
                    date_to=d_to,
                    tags=" ".join(normalize_list(meta.get("tags"))),
                    node=node,
                    milestone=milestone,
                    stories=stories,
                    meta=meta,
                )
            )

    # 5. External declarative / Python sources
    for src_name, src in domain_cfg.sources.items():
        if src.on_request and not include_on_request:
            continue
        try:
            if src.kind == "jsonl":
                s_docs, s_edges, s_ways = _read_jsonl_source(repo, src_name, src, host_cfg.owner_id)
                snap.docs.extend(s_docs)
                snap.edges.extend(s_edges)
                snap.ways.extend(s_ways)
            elif src.kind == "sqlite":
                snap.docs.extend(_read_sqlite_source(src_name, src))
            elif src.kind == "markdown":
                snap.docs.extend(_read_markdown_source(repo, src_name, src))
            elif src.kind == "python" and src.module and src.read_fn:
                mod = _load_python_adapter(repo, src.module)
                fn = getattr(mod, src.read_fn)
                out = fn(repo)
                if isinstance(out, dict):
                    snap.docs.extend(out.get("docs", []))
                    snap.edges.extend(out.get("edges", []))
                    snap.ways.extend(out.get("ways", []))
                elif isinstance(out, list):
                    snap.docs.extend(out)
        except Exception as exc:
            snap.source_errors[src_name] = str(exc)

    # 6. Session summaries
    snap.docs.extend(_read_session_summaries(host_cfg.resolved_data_dir, domain_name, host_cfg.owner_id))

    # 7. Entity standings
    snap.standings = compute_entity_standings(entries, domain_cfg)

    # 8. Ways-in: entities, people, created threads
    for st in snap.standings:
        phrases = tuple(dict.fromkeys([st.display_name, st.entity_key]))
        snap.ways.append(IndexedWay("entity", st.entity_key, phrases, st.entry_refs))

    for pid, person in domain_cfg.retrieval.people.items():
        phrases = tuple(dict.fromkeys([person.name, *person.say, *person.roles]))
        matched_refs = [
            d.ref
            for d in snap.docs
            if d.author.lower() in {a.lower() for a in [pid, person.name, *person.aliases]}
            or any(s.lower() in d.body.lower() for s in person.say if s)
        ]
        if matched_refs:
            snap.ways.append(IndexedWay("person", pid, phrases, tuple(dict.fromkeys(matched_refs))))

    for th, names in thread_names.items():
        refs = [d.ref for d in snap.docs if th in d.stories]
        if refs:
            snap.ways.append(IndexedWay("thread", th, tuple(dict.fromkeys([th, *names])), tuple(refs)))

    return snap
