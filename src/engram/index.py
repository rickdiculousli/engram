"""Per-domain hybrid SQLite index: FTS5 + sqlite-vec + graph, timeline, now, theory, and belief trails."""

from __future__ import annotations

import fcntl
import fnmatch
import json
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import sqlite_vec

from engram.config import DomainConfig, HostConfig
from engram.embeddings import Embedder, NullEmbedder, pack_f32
from engram.sources import DomainSnapshot, EntityStanding, IndexedDoc, IndexedEdge, date_span, extract_date
from engram.store import RecordStore, normalize_list, split_frontmatter

TOKEN_RE = re.compile(r'"([^"]+)"|([A-Za-z0-9_./:-]+)')
PRESENT_CUES = {"now", "currently", "still", "active", "today", "ongoing", "taking", "holding"}
PERIOD_YEAR_RE = re.compile(r"\b(?:in|during|from|since|before|until)\s+(19\d\d|20\d\d)\b", re.I)
PERIOD_MONTH_RE = re.compile(
    r"\b(?:in|during|since|before|until)\s+(january|february|march|april|may|june|july|august|september|october|november|december)(?:\s+(19\d\d|20\d\d))?\b",
    re.I,
)
MONTHS = {
    "january": 1, "february": 2, "march": 3, "april": 4, "may": 5, "june": 6,
    "july": 7, "august": 8, "september": 9, "october": 10, "november": 11, "december": 12,
}


# ---------------------------------------------------------------------------
# Query result models
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SearchHit:
    ref: str
    nid: str
    score: float
    date: str | None
    kind: str
    author: str
    title: str
    snippet: str
    pointer: str
    versions: list[dict[str, Any]] = field(default_factory=list)
    standing: str | None = None
    surroundings: list[dict[str, Any]] = field(default_factory=list)
    factors: dict[str, float] = field(default_factory=dict)


@dataclass(frozen=True)
class TimelineRow:
    n: int
    ref: str
    nid: str
    date: str | None
    period_mark: str
    threads: list[str]
    author: str
    kind: str
    milestone: bool
    title: str
    pointer: str
    versions: list[dict[str, Any]] = field(default_factory=list)
    standing: str | None = None


@dataclass(frozen=True)
class TimelineResult:
    domain: str
    query: str
    threads: list[str]
    period: tuple[str, str] | None
    rows: list[TimelineRow]
    theory: list[dict[str, Any]]


# ---------------------------------------------------------------------------
# Period detection helper
# ---------------------------------------------------------------------------


def parse_period(query: str, *, today: date | None = None) -> tuple[str, str] | None:
    q = query.strip()
    now_d = today or date.today()
    m = PERIOD_MONTH_RE.search(q)
    if m:
        month = MONTHS[m.group(1).lower()]
        year = int(m.group(2)) if m.group(2) else (now_d.year if month <= now_d.month else now_d.year - 1)
        lo = date(year, month, 1)
        hi = date(year + (month == 12), 1 if month == 12 else month + 1, 1) - timedelta(days=1)
        return lo.isoformat(), hi.isoformat()
    m = PERIOD_YEAR_RE.search(q)
    if m:
        y = int(m.group(1))
        return f"{y}-01-01", f"{y}-12-31"
    if re.search(r"\blast month\b", q, re.I):
        first = now_d.replace(day=1)
        hi = first - timedelta(days=1)
        return hi.replace(day=1).isoformat(), hi.isoformat()
    m_past = re.search(r"\bpast\s+(\d+)\s+(day|week|month)s?\b", q, re.I)
    if m_past:
        n, unit = int(m_past.group(1)), m_past.group(2).lower()
        days = n * (1 if unit == "day" else 7 if unit == "week" else 30)
        return (now_d - timedelta(days=days)).isoformat(), now_d.isoformat()
    return None


def overlap_mark(row_from: str | None, row_to: str | None, period: tuple[str, str] | None) -> str:
    if not period or not row_from or not row_to:
        return ""
    try:
        r0, r1 = date.fromisoformat(row_from), date.fromisoformat(row_to)
        p0, p1 = date.fromisoformat(period[0]), date.fromisoformat(period[1])
    except ValueError:
        return ""
    if r1 < p0 or r0 > p1:
        return ""
    ov = (min(r1, p1) - max(r0, p0)).days + 1
    span = max(1, (r1 - r0).days + 1)
    ratio = ov / span
    if ratio >= 0.99:
        return "in"
    if ratio > 0.5:
        return "probably"
    return "possibly"


# ---------------------------------------------------------------------------
# FTS5 query builder
# ---------------------------------------------------------------------------


def build_fts_query(query: str) -> str:
    parts: list[str] = []
    for phrase, tok in TOKEN_RE.findall(query):
        if phrase:
            clean = phrase.replace('"', '""').strip()
            if clean:
                parts.append(f'"{clean}"')
        elif tok:
            clean = tok.replace('"', '""').strip()
            if clean and clean.upper() not in ("AND", "OR", "NOT"):
                parts.append(f'"{clean}"')
    return " OR ".join(parts)


# ---------------------------------------------------------------------------
# HybridIndex
# ---------------------------------------------------------------------------


SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS doc (
    id INTEGER PRIMARY KEY,
    ref TEXT NOT NULL UNIQUE,
    nid TEXT NOT NULL,
    source TEXT NOT NULL,
    cls TEXT NOT NULL,
    kind TEXT NOT NULL,
    date TEXT,
    date_from TEXT,
    date_to TEXT,
    recorded TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    tags TEXT NOT NULL DEFAULT '',
    author TEXT NOT NULL DEFAULT 'owner',
    superseded INTEGER NOT NULL DEFAULT 0,
    pointer TEXT NOT NULL,
    node TEXT NOT NULL DEFAULT '',
    milestone INTEGER NOT NULL DEFAULT 0,
    stories TEXT NOT NULL DEFAULT '',
    meta_json TEXT NOT NULL DEFAULT '{}',
    content_hash TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_doc_nid ON doc(nid);
CREATE INDEX IF NOT EXISTS idx_doc_date ON doc(date);
CREATE INDEX IF NOT EXISTS idx_doc_kind ON doc(kind);
CREATE INDEX IF NOT EXISTS idx_doc_source ON doc(source);

CREATE VIRTUAL TABLE IF NOT EXISTS doc_fts USING fts5(
    title, body, tags,
    content='doc', content_rowid='id',
    tokenize='porter unicode61 remove_diacritics 2'
);

CREATE TRIGGER IF NOT EXISTS doc_ai AFTER INSERT ON doc BEGIN
    INSERT INTO doc_fts(rowid, title, body, tags) VALUES (new.id, new.title, new.body, new.tags);
END;
CREATE TRIGGER IF NOT EXISTS doc_ad AFTER DELETE ON doc BEGIN
    INSERT INTO doc_fts(doc_fts, rowid, title, body, tags) VALUES ('delete', old.id, old.title, old.body, old.tags);
END;
CREATE TRIGGER IF NOT EXISTS doc_au AFTER UPDATE ON doc BEGIN
    INSERT INTO doc_fts(doc_fts, rowid, title, body, tags) VALUES ('delete', old.id, old.title, old.body, old.tags);
    INSERT INTO doc_fts(rowid, title, body, tags) VALUES (new.id, new.title, new.body, new.tags);
END;

CREATE TABLE IF NOT EXISTS edge (
    from_ref TEXT NOT NULL,
    to_ref TEXT NOT NULL,
    family TEXT NOT NULL,
    rel TEXT NOT NULL,
    date TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    author TEXT NOT NULL DEFAULT '',
    meta_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_edge_from ON edge(from_ref, rel);
CREATE INDEX IF NOT EXISTS idx_edge_to ON edge(to_ref, rel);
CREATE INDEX IF NOT EXISTS idx_edge_rel ON edge(rel);

CREATE TABLE IF NOT EXISTS thread_member (
    thread TEXT NOT NULL,
    ref TEXT NOT NULL,
    PRIMARY KEY (thread, ref)
);
CREATE INDEX IF NOT EXISTS idx_tm_ref ON thread_member(ref);

CREATE TABLE IF NOT EXISTS way_in (
    kind TEXT NOT NULL,
    key TEXT NOT NULL,
    phrase TEXT NOT NULL,
    ref TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_way_phrase ON way_in(phrase);
CREATE INDEX IF NOT EXISTS idx_way_key ON way_in(key);

CREATE TABLE IF NOT EXISTS entity_standing (
    entity_key TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    group_name TEXT NOT NULL,
    status TEXT NOT NULL,
    detail TEXT NOT NULL,
    started TEXT,
    last_date TEXT,
    last_mentioned TEXT,
    stopped_date TEXT,
    stopped_reason TEXT NOT NULL,
    entry_refs_json TEXT NOT NULL,
    line TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ingest_state (
    source TEXT PRIMARY KEY,
    rows INTEGER NOT NULL DEFAULT 0,
    last_ok TEXT NOT NULL DEFAULT '',
    last_error TEXT NOT NULL DEFAULT ''
);
"""


class HybridIndex:
    """Per-domain SQLite index combining FTS5, sqlite-vec hybrid search, and graph/timeline queries."""

    def __init__(self, db_path: Path, embedder: Embedder | None = None) -> None:
        self.db_path = db_path.expanduser().resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.embedder: Embedder = embedder if embedder is not None else NullEmbedder()
        self.con = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False)
        self.con.row_factory = sqlite3.Row
        self._vec_loaded = False
        try:
            self.con.enable_load_extension(True)
            sqlite_vec.load(self.con)
            self.con.enable_load_extension(False)
            self._vec_loaded = True
        except sqlite3.OperationalError:
            self._vec_loaded = False
        self.con.executescript(SCHEMA_SQL)
        self._ensure_vec_table()

    def close(self) -> None:
        self.con.close()

    def __enter__(self) -> HybridIndex:
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()

    def _ensure_vec_table(self) -> None:
        if not self._vec_loaded or not self.embedder.enabled or self.embedder.dimensions <= 0:
            return
        dim = self.embedder.dimensions
        row = self.con.execute("SELECT value FROM meta WHERE key = 'vec_dim'").fetchone()
        if row and int(row["value"]) != dim:
            self.con.execute("DROP TABLE IF EXISTS doc_vec")
        self.con.execute(f"CREATE VIRTUAL TABLE IF NOT EXISTS doc_vec USING vec0(doc_id INTEGER PRIMARY KEY, embedding float[{dim}])")
        self.con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('vec_dim', ?)", (str(dim),))
        self.con.commit()

    # -- Incremental Sync ----------------------------------------------------

    def sync(self, snapshot: DomainSnapshot) -> dict[str, int]:
        """Incrementally update docs & embeddings (re-embedding ONLY added/changed rows) and refresh graph tables."""
        lock_path = self.db_path.with_suffix(".lock")
        with open(lock_path, "a+") as lf:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
            try:
                return self._sync_locked(snapshot)
            finally:
                fcntl.flock(lf.fileno(), fcntl.LOCK_UN)

    def _sync_locked(self, snapshot: DomainSnapshot) -> dict[str, int]:
        existing = {
            r["ref"]: (r["id"], r["content_hash"])
            for r in self.con.execute("SELECT id, ref, content_hash FROM doc")
        }
        incoming_refs: set[str] = set()
        to_insert: list[IndexedDoc] = []
        to_update: list[tuple[int, IndexedDoc]] = []

        # Deduplicate refs cleanly (last wins)
        deduped: dict[str, IndexedDoc] = {}
        for d in snapshot.docs:
            deduped[d.ref] = d

        for ref, d in deduped.items():
            incoming_refs.add(ref)
            if ref not in existing:
                to_insert.append(d)
            elif existing[ref][1] != d.content_hash:
                to_update.append((existing[ref][0], d))

        removed_ids = [doc_id for ref, (doc_id, _) in existing.items() if ref not in incoming_refs]

        # Embed only changed/new docs
        embed_targets = [*to_insert, *(d for _, d in to_update)]
        vectors: list[list[float]] = []
        if self._vec_loaded and self.embedder.enabled and embed_targets:
            texts = [f"{d.title}\n{d.body[:1000]}" for d in embed_targets]
            vectors = self.embedder.embed_documents(texts)
            self._ensure_vec_table()

        has_vec = self._vec_loaded and self.embedder.enabled and bool(
            self.con.execute("SELECT 1 FROM sqlite_master WHERE name='doc_vec'").fetchone()
        )
        now_iso = datetime.now().astimezone().isoformat(timespec="seconds")

        with self.con:
            for doc_id in removed_ids:
                self.con.execute("DELETE FROM doc WHERE id = ?", (doc_id,))
                if has_vec:
                    self.con.execute("DELETE FROM doc_vec WHERE doc_id = ?", (doc_id,))

            vec_idx = 0
            for d in to_insert:
                cur = self.con.execute(
                    """INSERT INTO doc(ref, nid, source, cls, kind, date, date_from, date_to, recorded,
                                       title, body, tags, author, superseded, pointer, node, milestone,
                                       stories, meta_json, content_hash)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        d.ref, d.nid, d.source, d.cls, d.kind, d.date, d.date_from, d.date_to, d.recorded,
                        d.title, d.body, d.tags, d.author, d.superseded, d.pointer, d.node, d.milestone,
                        ",".join(d.stories), json.dumps(d.meta, ensure_ascii=False, default=str), d.content_hash,
                    ),
                )
                doc_id = cur.lastrowid
                if has_vec and vectors:
                    self.con.execute("INSERT OR REPLACE INTO doc_vec(doc_id, embedding) VALUES (?, ?)", (doc_id, pack_f32(vectors[vec_idx])))
                vec_idx += 1

            for doc_id, d in to_update:
                self.con.execute(
                    """UPDATE doc SET nid=?, source=?, cls=?, kind=?, date=?, date_from=?, date_to=?, recorded=?,
                                      title=?, body=?, tags=?, author=?, superseded=?, pointer=?, node=?, milestone=?,
                                      stories=?, meta_json=?, content_hash=?
                       WHERE id=?""",
                    (
                        d.nid, d.source, d.cls, d.kind, d.date, d.date_from, d.date_to, d.recorded,
                        d.title, d.body, d.tags, d.author, d.superseded, d.pointer, d.node, d.milestone,
                        ",".join(d.stories), json.dumps(d.meta, ensure_ascii=False, default=str), d.content_hash, doc_id,
                    ),
                )
                if has_vec and vectors:
                    self.con.execute("DELETE FROM doc_vec WHERE doc_id = ?", (doc_id,))
                    self.con.execute("INSERT INTO doc_vec(doc_id, embedding) VALUES (?, ?)", (doc_id, pack_f32(vectors[vec_idx])))
                vec_idx += 1

            # Refresh graph & precomputed tables atomically
            self.con.execute("DELETE FROM edge")
            self.con.executemany(
                "INSERT INTO edge(from_ref, to_ref, family, rel, date, note, author, meta_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (e.from_ref, e.to_ref, e.family, e.rel, e.date, e.note, e.author, json.dumps(e.meta, ensure_ascii=False, default=str))
                    for e in snapshot.edges
                ],
            )

            self.con.execute("DELETE FROM thread_member")
            tm_rows = [(th, d.ref) for d in deduped.values() for th in d.stories]
            self.con.executemany("INSERT OR IGNORE INTO thread_member(thread, ref) VALUES (?, ?)", tm_rows)

            self.con.execute("DELETE FROM way_in")
            way_rows = [(w.kind, w.key, p.lower(), r) for w in snapshot.ways for p in w.phrases for r in w.refs]
            self.con.executemany("INSERT INTO way_in(kind, key, phrase, ref) VALUES (?, ?, ?, ?)", way_rows)

            self.con.execute("DELETE FROM entity_standing")
            self.con.executemany(
                """INSERT INTO entity_standing(entity_key, display_name, group_name, status, detail, started,
                                               last_date, last_mentioned, stopped_date, stopped_reason, entry_refs_json, line)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                [
                    (
                        s.entity_key, s.display_name, s.group_name, s.status, s.detail, s.started,
                        s.last_date, s.last_mentioned, s.stopped_date, s.stopped_reason,
                        json.dumps(list(s.entry_refs)), s.line,
                    )
                    for s in snapshot.standings
                ],
            )

            # Update per-source ingest_state
            counts: dict[str, int] = {}
            for d in deduped.values():
                counts[d.source] = counts.get(d.source, 0) + 1
            self.con.execute("DELETE FROM ingest_state")
            for src_name, cnt in counts.items():
                err = snapshot.source_errors.get(src_name, "")
                self.con.execute(
                    "INSERT INTO ingest_state(source, rows, last_ok, last_error) VALUES (?, ?, ?, ?)",
                    (src_name, cnt, "" if err else now_iso, err),
                )
            for src_name, err in snapshot.source_errors.items():
                if src_name not in counts:
                    self.con.execute(
                        "INSERT INTO ingest_state(source, rows, last_ok, last_error) VALUES (?, 0, '', ?)",
                        (src_name, err),
                    )
            self.con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('last_sync', ?)", (now_iso,))

        return {"total": len(deduped), "inserted": len(to_insert), "updated": len(to_update), "removed": len(removed_ids)}

    # -- Revision Chains & Surroundings --------------------------------------

    def _revision_unit(self, ref: str, *, as_of: str | None = None) -> tuple[str, list[dict[str, Any]]]:
        """Follow revises/supersedes/corrects/disagrees links; return (head_ref, other_versions)."""
        visited: set[str] = {ref}
        queue = [ref]
        # Walk up (what ref revises/supersedes) and down (what revises/supersedes ref)
        forward: dict[str, list[str]] = {}
        backward: dict[str, list[str]] = {}
        while queue:
            cur = queue.pop(0)
            for r in self.con.execute(
                "SELECT from_ref, to_ref, rel FROM edge WHERE (from_ref = ? OR to_ref = ?) AND rel IN ('revises', 'supersedes', 'corrects')",
                (cur, cur),
            ):
                f_r, t_r = r["from_ref"], r["to_ref"]
                forward.setdefault(t_r, []).append(f_r)
                backward.setdefault(f_r, []).append(t_r)
                for nxt in (f_r, t_r):
                    if nxt not in visited:
                        visited.add(nxt)
                        queue.append(nxt)

        # Direct disagreements
        disagrees: set[str] = set()
        for r in self.con.execute(
            "SELECT from_ref, to_ref FROM edge WHERE (from_ref = ? OR to_ref = ?) AND rel = 'disagrees'",
            (ref, ref),
        ):
            disagrees.add(r["from_ref"] if r["to_ref"] == ref else r["to_ref"])

        all_refs = visited | disagrees
        if len(all_refs) <= 1:
            return ref, []

        marks = ",".join("?" * len(all_refs))
        rows = {
            r["ref"]: dict(r)
            for r in self.con.execute(f"SELECT ref, nid, date, author, title, body FROM doc WHERE ref IN ({marks})", list(all_refs))
        }
        # Pick head: latest non-superseded version (respecting as_of if provided)
        candidates = [r for r in visited if r in rows]
        if as_of:
            before_asof = [r for r in candidates if (rows[r]["date"] or "") <= as_of]
            if before_asof:
                candidates = before_asof
        heads = [r for r in candidates if not any(n in candidates for n in forward.get(r, []))]
        head = sorted(heads or candidates, key=lambda r: rows[r]["date"] or "")[-1] if candidates else ref

        others: list[dict[str, Any]] = []
        for r in sorted(all_refs - {head}, key=lambda x: (rows.get(x, {}).get("date") or ""), reverse=True):
            info = rows.get(r)
            if not info:
                continue
            relation = "disagrees" if r in disagrees else ("changed later" if as_of and (info["date"] or "") > as_of else "earlier version")
            others.append(
                {
                    "ref": r,
                    "nid": info["nid"],
                    "date": info["date"],
                    "author": info["author"],
                    "relation": relation,
                    "title": info["title"][:80],
                }
            )
        return head, others[:6]

    def _standing_for(self, ref: str) -> str | None:
        for r in self.con.execute("SELECT entry_refs_json, line FROM entity_standing"):
            refs = json.loads(r["entry_refs_json"])
            if ref in refs:
                return str(r["line"])
        return None

    def _surroundings(self, ref: str, limit: int = 6) -> list[dict[str, Any]]:
        neighbors = self.con.execute(
            """SELECT from_ref, to_ref, rel, note FROM edge
               WHERE (from_ref = ? OR to_ref = ?) AND rel NOT IN ('revises', 'supersedes')
               LIMIT ?""",
            (ref, ref, limit * 2),
        ).fetchall()
        out: list[dict[str, Any]] = []
        seen: set[str] = {ref}
        for n in neighbors:
            other = n["to_ref"] if n["from_ref"] == ref else n["from_ref"]
            if other in seen:
                continue
            seen.add(other)
            doc = self.con.execute("SELECT ref, nid, date, title FROM doc WHERE ref = ?", (other,)).fetchone()
            out.append(
                {
                    "ref": other,
                    "nid": doc["nid"] if doc else "",
                    "rel": n["rel"],
                    "date": doc["date"] if doc else None,
                    "title": (doc["title"] if doc else other)[:80],
                }
            )
            if len(out) >= limit:
                break
        return out

    # -- Hybrid Search (FTS5 + sqlite-vec + RRF) -----------------------------

    def _match_weights(self, row: sqlite3.Row, weights: dict[str, float]) -> float:
        mult = 1.0
        for key, val in weights.items():
            if key == "milestone" and row["milestone"]:
                mult *= val
            elif key == "day-to-day" and not row["milestone"] and row["stories"]:
                mult *= val
            elif key.startswith("node:") and row["node"] == key[5:]:
                mult *= val
            elif key.startswith("by:") and row["author"].lower().startswith(key[3:].lower()):
                mult *= val
            elif key.startswith("class:") and row["cls"] == key[6:]:
                mult *= val
            elif key.startswith("file:") and fnmatch.fnmatch(row["ref"].split("#")[0], key[5:]):
                mult *= val
            elif key.startswith("ref:") and fnmatch.fnmatch(row["ref"], key[4:]):
                mult *= val
            elif key.startswith("tag:") and f"#{key[4:]}" in row["tags"]:
                mult *= val
        return mult

    def search(
        self,
        query: str,
        domain_cfg: DomainConfig,
        *,
        lens: str | None = None,
        after: str | None = None,
        before: str | None = None,
        kind: str | None = None,
        as_of: str | None = None,
        limit: int = 10,
    ) -> list[SearchHit]:
        pool = max(limit * 20, 200)
        filters: list[str] = []
        fparams: list[Any] = []
        if after:
            filters.append("(d.date IS NOT NULL AND d.date >= ?)")
            fparams.append(after)
        if before:
            filters.append("(d.date IS NOT NULL AND d.date <= ?)")
            fparams.append(before)
        if kind:
            filters.append("d.kind = ?")
            fparams.append(kind)
        where_extra = (" AND " + " AND ".join(filters)) if filters else ""

        # 1. Lexical leg (FTS5 BM25)
        fts_ranks: dict[int, int] = {}
        fts_q = build_fts_query(query)
        if fts_q:
            try:
                rows = self.con.execute(
                    f"""SELECT d.id, bm25(doc_fts, 2.0, 1.0, 1.0) AS rank_score
                        FROM doc_fts JOIN doc d ON doc_fts.rowid = d.id
                        WHERE doc_fts MATCH ? {where_extra}
                        ORDER BY rank_score
                        LIMIT ?""",
                    [fts_q, *fparams, pool],
                ).fetchall()
                for idx, r in enumerate(rows, 1):
                    fts_ranks[r["id"]] = idx
            except sqlite3.OperationalError:
                pass

        # 2. Semantic leg (sqlite-vec)
        vec_ranks: dict[int, int] = {}
        has_vec = self._vec_loaded and self.embedder.enabled and bool(
            self.con.execute("SELECT 1 FROM sqlite_master WHERE name='doc_vec'").fetchone()
        )
        if has_vec:
            q_vec = self.embedder.embed_query(query)
            if q_vec:
                try:
                    vrows = self.con.execute(
                        "SELECT doc_id, distance FROM doc_vec WHERE embedding MATCH ? AND k = ? ORDER BY distance",
                        (pack_f32(q_vec), min(pool, 100)),
                    ).fetchall()
                    for idx, r in enumerate(vrows, 1):
                        vec_ranks[r["doc_id"]] = idx
                except sqlite3.OperationalError:
                    pass

        # 3. Way-in direct lighting (exact phrase in query)
        q_low = query.lower()
        way_refs: set[str] = set()
        for r in self.con.execute("SELECT DISTINCT phrase, ref FROM way_in"):
            ph = r["phrase"]
            if len(ph) >= 3 and re.search(rf"(?<!\w){re.escape(ph)}(?!\w)", q_low):
                way_refs.add(r["ref"])

        cand_ids = set(fts_ranks) | set(vec_ranks)
        if way_refs:
            marks = ",".join("?" * len(way_refs))
            for r in self.con.execute(f"SELECT id FROM doc WHERE ref IN ({marks})", list(way_refs)):
                cand_ids.add(r["id"])

        if not cand_ids:
            return []

        # 4. RRF fusion + domain/lens weighting
        marks = ",".join("?" * len(cand_ids))
        docs = {
            r["id"]: r
            for r in self.con.execute(f"SELECT * FROM doc WHERE id IN ({marks})", list(cand_ids))
        }

        lens_weights = dict(domain_cfg.retrieval.weights)
        if lens and lens in domain_cfg.retrieval.lenses:
            lens_weights.update(domain_cfg.retrieval.lenses[lens].weights)

        # Folder boost cues
        boosted_folders: list[str] = []
        for word, folders in domain_cfg.retrieval.folder_words.items():
            if re.search(rf"(?<!\w){re.escape(word.lower())}s?(?!\w)", q_low):
                boosted_folders.extend([folders] if isinstance(folders, str) else list(folders))

        is_present_q = bool(set(re.findall(r"[a-z]+", q_low)) & PRESENT_CUES)

        scored: list[tuple[float, sqlite3.Row, dict[str, float]]] = []
        for doc_id, row in docs.items():
            if after and (not row["date"] or row["date"] < after):
                continue
            if before and (not row["date"] or row["date"] > before):
                continue
            if kind and row["kind"] != kind:
                continue

            rrf = 0.0
            factors: dict[str, float] = {}
            if doc_id in fts_ranks:
                s = 1.0 / (60.0 + fts_ranks[doc_id])
                rrf += s
                factors["fts"] = round(s, 5)
            if doc_id in vec_ranks:
                s = 1.0 / (60.0 + vec_ranks[doc_id])
                rrf += s
                factors["vec"] = round(s, 5)
            if row["ref"] in way_refs:
                rrf += 1.0 / 65.0
                factors["way_in"] = round(1.0 / 65.0, 5)

            mult = 1.0
            if row["cls"] == "raw":
                mult *= 0.5
            if row["superseded"]:
                mult *= 0.5
            if boosted_folders and any(row["ref"].startswith(bf) for bf in boosted_folders):
                mult *= domain_cfg.retrieval.folder_boost
            if is_present_q and row["cls"] == "entry" and self._standing_for(row["ref"]):
                mult *= 1.3
            w_mult = self._match_weights(row, lens_weights)
            if w_mult == 0.0:
                continue
            mult *= w_mult
            factors["mult"] = round(mult, 3)
            scored.append((rrf * mult, row, factors))

        scored.sort(key=lambda x: x[0], reverse=True)

        # 5. Collapse revision chains + cap 2 sections per document
        hits: list[SearchHit] = []
        seen_units: set[str] = set()
        per_file: dict[str, int] = {}

        for score, row, factors in scored:
            if row["ref"] in seen_units:
                continue
            head_ref, versions = self._revision_unit(row["ref"], as_of=as_of)
            unit_refs = {head_ref, *(v["ref"] for v in versions)}
            if unit_refs & seen_units:
                continue
            seen_units.update(unit_refs)

            head_row = row if head_ref == row["ref"] else self.con.execute("SELECT * FROM doc WHERE ref = ?", (head_ref,)).fetchone()
            if head_row is None:
                head_row = row

            file_key = head_row["ref"].split("#")[0]
            per_file[file_key] = per_file.get(file_key, 0) + 1
            if per_file[file_key] > 2:
                continue

            snippet = " ".join(head_row["body"].split())[:260]
            hits.append(
                SearchHit(
                    ref=head_row["ref"],
                    nid=head_row["nid"],
                    score=round(score, 6),
                    date=head_row["date"],
                    kind=head_row["kind"],
                    author=head_row["author"],
                    title=head_row["title"],
                    snippet=snippet,
                    pointer=head_row["pointer"],
                    versions=versions,
                    standing=self._standing_for(head_row["ref"]),
                    surroundings=self._surroundings(head_row["ref"]),
                    factors=factors,
                )
            )
            if len(hits) >= limit:
                break
        return hits

    # -- One-Call Timeline ---------------------------------------------------

    def timeline(
        self,
        query: str,
        domain_cfg: DomainConfig,
        *,
        domain_name: str = "",
        as_of: str | None = None,
        limit: int = 200,
    ) -> TimelineResult:
        period = parse_period(query)
        q_low = query.strip().lower()

        # Check direct named thread or way-in first
        direct_threads = [
            r["thread"]
            for r in self.con.execute("SELECT DISTINCT thread FROM thread_member WHERE lower(thread) = ?", (q_low,))
        ]
        way_direct = [
            r["ref"]
            for r in self.con.execute("SELECT DISTINCT ref FROM way_in WHERE lower(phrase) = ? OR lower(key) = ?", (q_low, q_low))
        ]

        hits = self.search(query, domain_cfg, as_of=as_of, limit=20)
        picked_threads: list[str] = list(direct_threads)

        if not picked_threads and not way_direct:
            votes: dict[str, float] = {}
            for rank, h in enumerate(hits, 1):
                for r in self.con.execute("SELECT thread FROM thread_member WHERE ref = ?", (h.ref,)):
                    votes[r["thread"]] = votes.get(r["thread"], 0.0) + (1.0 / rank)
            if votes:
                top_v = max(votes.values())
                picked_threads = [t for t, v in sorted(votes.items(), key=lambda x: -x[1]) if v >= top_v * 0.4][:8]

        row_refs: set[str] = set(way_direct) | {h.ref for h in hits}
        if picked_threads:
            marks = ",".join("?" * len(picked_threads))
            for r in self.con.execute(f"SELECT ref FROM thread_member WHERE thread IN ({marks})", picked_threads):
                row_refs.add(r["ref"])

        # 1-hop led-to neighbors
        if row_refs:
            base_list = list(row_refs)
            marks = ",".join("?" * len(base_list))
            for r in self.con.execute(
                f"SELECT from_ref, to_ref FROM edge WHERE rel = 'led-to' AND (from_ref IN ({marks}) OR to_ref IN ({marks}))",
                [*base_list, *base_list],
            ):
                row_refs.add(r["from_ref"])
                row_refs.add(r["to_ref"])

        if not row_refs:
            return TimelineResult(domain=domain_name, query=query, threads=picked_threads, period=period, rows=[], theory=[])

        marks = ",".join("?" * len(row_refs))
        raw_docs = self.con.execute(f"SELECT * FROM doc WHERE ref IN ({marks})", list(row_refs)).fetchall()

        # Collapse whole_docs files into one row per file
        whole_patterns = domain_cfg.retrieval.whole_docs
        collapsed: dict[str, sqlite3.Row] = {}
        final_rows: list[sqlite3.Row] = []
        for r in raw_docs:
            file_part = r["ref"].split("#")[0]
            if any(fnmatch.fnmatch(file_part, pat) for pat in whole_patterns) and "#" in r["ref"]:
                if file_part not in collapsed or (r["date"] and not collapsed[file_part]["date"]):
                    collapsed[file_part] = r
            else:
                final_rows.append(r)
        final_rows.extend(collapsed.values())

        # Deduplicate revision chains & sort chronologically
        seen_units: set[str] = set()
        t_rows: list[TimelineRow] = []
        final_rows.sort(key=lambda r: (r["date"] or "9999-99-99", r["recorded"] or "", r["ref"]))

        for r in final_rows:
            if r["ref"] in seen_units:
                continue
            head_ref, versions = self._revision_unit(r["ref"], as_of=as_of)
            unit_set = {head_ref, *(v["ref"] for v in versions)}
            if unit_set & seen_units:
                continue
            seen_units.update(unit_set)
            hr = r if head_ref == r["ref"] else (self.con.execute("SELECT * FROM doc WHERE ref = ?", (head_ref,)).fetchone() or r)
            threads = [x for x in hr["stories"].split(",") if x]
            pmark = overlap_mark(hr["date_from"], hr["date_to"], period)
            t_rows.append(
                TimelineRow(
                    n=len(t_rows) + 1,
                    ref=hr["ref"],
                    nid=hr["nid"],
                    date=hr["date"],
                    period_mark=pmark,
                    threads=threads,
                    author=hr["author"],
                    kind=hr["kind"],
                    milestone=bool(hr["milestone"]),
                    title=hr["title"],
                    pointer=hr["pointer"],
                    versions=versions,
                    standing=self._standing_for(hr["ref"]),
                )
            )
            if len(t_rows) >= limit:
                break

        # Touched theory nodes
        touched_refs = [row.ref for row in t_rows]
        theory_summary: list[dict[str, Any]] = []
        if touched_refs:
            t_marks = ",".join("?" * len(touched_refs))
            ev_rows = self.con.execute(
                f"""SELECT to_ref, rel, from_ref, date, note FROM edge
                    WHERE from_ref IN ({t_marks}) AND family IN ('evidence', 'moment')""",
                touched_refs,
            ).fetchall()
            grouped: dict[str, dict[str, list[dict[str, Any]]]] = {}
            for er in ev_rows:
                grouped.setdefault(er["to_ref"], {}).setdefault(er["rel"], []).append(
                    {"from": er["from_ref"], "date": er["date"], "note": er["note"][:100]}
                )
            for target, by_rel in sorted(grouped.items(), key=lambda kv: -sum(len(v) for v in kv[1].values())):
                theory_summary.append(
                    {
                        "target": target,
                        "counts": {k: len(v) for k, v in by_rel.items()},
                        "moments": by_rel,
                    }
                )

        return TimelineResult(
            domain=domain_name,
            query=query,
            threads=picked_threads,
            period=period,
            rows=t_rows,
            theory=theory_summary,
        )

    # -- Current Picture (`engram now`) --------------------------------------

    def now(self, repo_path: Path, domain_cfg: DomainConfig) -> dict[str, Any]:
        today_s = date.today().isoformat()
        result: dict[str, Any] = {"domain": domain_cfg.name, "today": today_s}

        # 1. Where the last working session stopped (for notes domains)
        if domain_cfg.notes and domain_cfg.notes.stopped:
            latest_note = self.con.execute(
                "SELECT * FROM doc WHERE cls = 'note' ORDER BY date DESC, recorded DESC LIMIT 1"
            ).fetchone()
            if latest_note:
                sec_name = domain_cfg.notes.stopped.lower()
                stopped_lines: list[str] = []
                in_sec = False
                for line in latest_note["body"].splitlines():
                    if line.startswith("## "):
                        in_sec = line[3:].strip().lower() == sec_name
                        continue
                    if in_sec:
                        stopped_lines.append(line)
                since_rows = self.con.execute(
                    "SELECT date, kind, title, nid FROM doc WHERE cls = 'entry' AND recorded > ? ORDER BY recorded",
                    (latest_note["recorded"],),
                ).fetchall()
                result["last_session"] = {
                    "note_ref": latest_note["ref"],
                    "date": latest_note["date"],
                    "threads": [t for t in latest_note["stories"].split(",") if t],
                    "stopped": "\n".join(stopped_lines).strip(),
                    "since": [dict(r) for r in since_rows],
                }

        # 2. Upcoming items
        if domain_cfg.entities and domain_cfg.entities.ahead_kinds:
            marks = ",".join("?" * len(domain_cfg.entities.ahead_kinds))
            upcoming = self.con.execute(
                f"SELECT ref, nid, date, kind, title FROM doc WHERE kind IN ({marks}) AND date >= ? ORDER BY date",
                [*domain_cfg.entities.ahead_kinds, today_s],
            ).fetchall()
            result["upcoming"] = [dict(r) for r in upcoming]

        # 3. Entity standings grouped by section
        standings = [dict(r) for r in self.con.execute("SELECT * FROM entity_standing ORDER BY group_name, display_name")]
        grouped: dict[str, list[str]] = {}
        cutoff = (date.today() - timedelta(days=domain_cfg.entities.stopped_recent_days if domain_cfg.entities else 30)).isoformat()
        stopped_recent: list[str] = []
        stopped_older: list[str] = []
        for s in standings:
            if s["group_name"] == "stopped":
                if s["stopped_date"] and s["stopped_date"] >= cutoff:
                    stopped_recent.append(s["line"])
                else:
                    stopped_older.append(s["line"])
            else:
                grouped.setdefault(s["group_name"], []).append(s["line"])
        if grouped:
            result["standings"] = grouped
        if stopped_recent:
            result["stopped_recent"] = stopped_recent
        if stopped_older:
            result["stopped_older"] = stopped_older

        # 4. Active theory items (filtering quiet suggestions)
        if domain_cfg.theory.enabled:
            th = self.theory(repo_path, domain_cfg)
            quiet_cutoff = (date.today() - timedelta(days=domain_cfg.theory.suggestions_quiet_days)).isoformat()
            active_theory = []
            for item in th["items"]:
                if item.get("status") in ("ruled out", "replaced", "dropped"):
                    continue
                if item.get("is_suggestion") and item.get("status") == "proposed":
                    if item.get("since") and item["since"] < quiet_cutoff:
                        continue
                active_theory.append(item)
            if active_theory:
                result["theory"] = active_theory

        # 5. People/team
        if domain_cfg.retrieval.people:
            result["people"] = [p.name for p in domain_cfg.retrieval.people.values()]

        return result

    # -- Theory Graph & Belief Trails ----------------------------------------

    def theory(self, repo_path: Path, domain_cfg: DomainConfig, *, as_of: str | None = None) -> dict[str, Any]:
        repo = repo_path.expanduser().resolve()
        items: list[dict[str, Any]] = []
        folders: list[tuple[str, Path]] = []

        if domain_cfg.theory.kinds:
            for kname, kcfg in domain_cfg.theory.kinds.items():
                folders.append((kname, repo / kcfg.folder))
        if (repo / "theory").is_dir():
            folders.append(("theory", repo / "theory"))

        seen_paths: set[Path] = set()
        for kind_name, folder in folders:
            if not folder.is_dir():
                continue
            for md in sorted(folder.rglob("*.md")):
                if md in seen_paths:
                    continue
                seen_paths.add(md)
                raw = md.read_text(encoding="utf-8", errors="replace")
                meta, body, err = split_frontmatter(raw)
                if err or meta is None:
                    continue
                tid = str(meta.get("id") or md.stem)
                tkind = str(meta.get("kind") or kind_name)
                full_id = tid if "/" in tid else f"{tkind}/{tid}"
                by = str(meta.get("by") or "owner")
                is_suggestion = by in ("claude-suggestion", "assistant-suggestion")

                # Latest status/stage from status entries
                status_rows = self.con.execute(
                    """SELECT date, meta_json FROM doc
                       WHERE kind = 'status' AND (stories LIKE ? OR meta_json LIKE ?)
                       ORDER BY date, recorded""",
                    (f"%{full_id}%", f"%{full_id}%"),
                ).fetchall()
                status = str(meta.get("status") or ("proposed" if is_suggestion else "active"))
                stage = str(meta.get("stage") or "")
                for sr in status_rows:
                    if as_of and sr["date"] and sr["date"] > as_of:
                        continue
                    sm = json.loads(sr["meta_json"])
                    if sm.get("status"):
                        status = str(sm["status"])
                    if sm.get("stage"):
                        stage = str(sm["stage"])

                # Linked moments / evidence
                ev = self.con.execute(
                    "SELECT rel, count(*) AS n FROM edge WHERE (to_ref = ? OR to_ref = ?) AND family IN ('evidence', 'moment') GROUP BY rel",
                    (full_id, tid),
                ).fetchall()
                items.append(
                    {
                        "id": full_id,
                        "kind": tkind,
                        "title": str(meta.get("short") or meta.get("title") or md.stem),
                        "status": status,
                        "stage": stage or None,
                        "by": by,
                        "is_suggestion": is_suggestion,
                        "label": "assistant suggestion" if is_suggestion else by,
                        "since": str(meta.get("since") or ""),
                        "quote": str(meta.get("quote") or ""),
                        "evidence": {r["rel"]: r["n"] for r in ev},
                        "path": md.relative_to(repo).as_posix(),
                    }
                )

        theory_edges = [
            dict(r)
            for r in self.con.execute("SELECT from_ref, to_ref, rel, date, note, author FROM edge WHERE family = 'theory'")
            if not as_of or not r["date"] or r["date"] <= as_of
        ]
        return {"items": items, "edges": theory_edges}

    def belief_trail(self, belief_id: str, domain_cfg: DomainConfig) -> dict[str, Any]:
        """Return every stated belief linked to `belief_id` or any sub-belief under it, oldest first."""
        bcfg = domain_cfg.beliefs
        rel = bcfg.rel if bcfg else "showed-up"
        under = bcfg.under_rel if bcfg else "under"

        # Walk hierarchy (`child --under--> parent`) recursively
        target_ids: set[str] = {belief_id}
        queue = [belief_id]
        while queue:
            cur = queue.pop(0)
            for r in self.con.execute("SELECT from_ref FROM edge WHERE to_ref = ? AND rel = ?", (cur, under)):
                if r["from_ref"] not in target_ids:
                    target_ids.add(r["from_ref"])
                    queue.append(r["from_ref"])

        marks = ",".join("?" * len(target_ids))
        links = self.con.execute(
            f"SELECT from_ref, to_ref, date, note, author, meta_json FROM edge WHERE to_ref IN ({marks}) AND rel = ?",
            [*target_ids, rel],
        ).fetchall()

        by_entry: dict[str, dict[str, Any]] = {}
        for lk in links:
            eref = lk["from_ref"]
            doc = self.con.execute("SELECT * FROM doc WHERE ref = ?", (eref,)).fetchone()
            if not doc:
                continue
            dmeta = json.loads(doc["meta_json"])
            lmeta = json.loads(lk["meta_json"])
            rec = by_entry.setdefault(
                eref,
                {
                    "ref": eref,
                    "nid": doc["nid"],
                    "date": doc["date"],
                    "said": dmeta.get("said") or doc["body"],
                    "context": str(dmeta.get("context") or "")[-400:],
                    "chat": dmeta.get("chat") or "",
                    "threads": [t for t in doc["stories"].split(",") if t],
                    "via": [],
                    "loose": True,
                },
            )
            if lk["to_ref"] not in rec["via"]:
                rec["via"].append(lk["to_ref"])
            if not lmeta.get("loose"):
                rec["loose"] = False

        statements = sorted(by_entry.values(), key=lambda x: (x["date"] or "", x["ref"]))
        return {
            "belief": belief_id,
            "sub_beliefs": sorted(target_ids - {belief_id}),
            "count": len(statements),
            "statements": statements,
        }

    # -- Show & Health -------------------------------------------------------

    def show(self, ref_or_nid: str, store: RecordStore | None = None, *, as_of: str | None = None) -> dict[str, Any] | None:
        row = self.con.execute(
            "SELECT * FROM doc WHERE ref = ? OR nid = ? LIMIT 1",
            (ref_or_nid, ref_or_nid),
        ).fetchone()
        if row is None and store is not None:
            resolved = store.read_doc_registry().resolve(ref_or_nid)
            row = self.con.execute("SELECT * FROM doc WHERE ref = ? OR ref LIKE ? LIMIT 1", (resolved, f"{resolved}#%")).fetchone()
        if row is None:
            return None
        body = row["body"]
        if as_of and store is not None:
            rel_path = row["ref"].split("#")[0]
            hist = store.show_as_of(rel_path, as_of)
            if hist is not None:
                body = hist
        return {
            "ref": row["ref"],
            "nid": row["nid"],
            "date": row["date"],
            "kind": row["kind"],
            "author": row["author"],
            "title": row["title"],
            "body": body,
            "pointer": row["pointer"],
            "threads": [t for t in row["stories"].split(",") if t],
            "meta": json.loads(row["meta_json"]),
        }

    def stats(self) -> dict[str, Any]:
        total = self.con.execute("SELECT count(*) FROM doc").fetchone()[0]
        edges = self.con.execute("SELECT count(*) FROM edge").fetchone()[0]
        sources = [dict(r) for r in self.con.execute("SELECT source, rows, last_ok, last_error FROM ingest_state ORDER BY source")]
        last_sync_row = self.con.execute("SELECT value FROM meta WHERE key = 'last_sync'").fetchone()
        has_vec = bool(self.con.execute("SELECT 1 FROM sqlite_master WHERE name='doc_vec'").fetchone())
        vec_rows = self.con.execute("SELECT count(*) FROM doc_vec").fetchone()[0] if has_vec else 0
        return {
            "docs": total,
            "edges": edges,
            "vectors": vec_rows,
            "last_sync": last_sync_row["value"] if last_sync_row else None,
            "sources": sources,
        }
