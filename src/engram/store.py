"""Plain-git record store: append-only entries, links, stable doc IDs, atomic commits, lint, and as-of reads."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

import yaml

from engram.config import DomainConfig

SHORT_ALPHABET = "23456789abcdefghjkmnpqrstuvwxyz"
DOC_PREFIX = "doc-"


def short_hash(seed: str, length: int = 6) -> str:
    digest = hashlib.sha256(seed.encode("utf-8")).digest()
    n = int.from_bytes(digest[:8], "big")
    chars = []
    base = len(SHORT_ALPHABET)
    for _ in range(length):
        n, rem = divmod(n, base)
        chars.append(SHORT_ALPHABET[rem])
    return "".join(chars)


# ---------------------------------------------------------------------------
# Frontmatter parsing & formatting (PyYAML BaseLoader preserves raw strings)
# ---------------------------------------------------------------------------


def split_frontmatter(text: str) -> tuple[dict[str, Any] | None, str, str | None]:
    """Parse YAML frontmatter using BaseLoader so dates, 'NO', and decimals stay strings.

    Returns (meta_dict_or_none, body_text, parse_error_or_none).
    """
    if not text.startswith("---\n") and not text.startswith("---\r\n"):
        return None, text, None
    lines = text.splitlines(keepends=True)
    end_idx = None
    for i in range(1, len(lines)):
        if lines[i].rstrip("\r\n") == "---":
            end_idx = i
            break
    if end_idx is None:
        return None, text, None
    raw_yaml = "".join(lines[1:end_idx])
    body = "".join(lines[end_idx + 1 :])
    try:
        parsed = yaml.load(raw_yaml, Loader=yaml.BaseLoader)
    except yaml.YAMLError as exc:
        return None, body, str(exc).splitlines()[0]
    if parsed is None:
        return {}, body, None
    if not isinstance(parsed, dict):
        return None, body, "frontmatter is not a YAML mapping"
    return parsed, body, None


def render_frontmatter(meta: dict[str, Any], body: str) -> str:
    dumped = yaml.safe_dump(meta, sort_keys=False, allow_unicode=True, width=120).strip()
    clean_body = body.lstrip("\n")
    if clean_body:
        return f"---\n{dumped}\n---\n{clean_body.rstrip()}\n"
    return f"---\n{dumped}\n---\n"


def normalize_list(val: Any) -> list[str]:
    if val is None:
        return []
    if isinstance(val, list):
        return [str(x).strip() for x in val if str(x).strip()]
    if isinstance(val, str):
        return [x.strip() for x in val.split(",") if x.strip()]
    return [str(val).strip()]


# ---------------------------------------------------------------------------
# Record models
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Entry:
    id: str
    path: Path
    rel_path: str
    meta: dict[str, Any]
    body: str

    @property
    def kind(self) -> str:
        return str(self.meta.get("kind") or "observation")

    @property
    def title(self) -> str:
        return str(self.meta.get("title") or self.id)

    @property
    def date(self) -> str | None:
        d = self.meta.get("date")
        return str(d) if d not in (None, "", "None") else None

    @property
    def recorded(self) -> str:
        return str(self.meta.get("recorded") or self.date or "")

    @property
    def by(self) -> str:
        return str(self.meta.get("by") or self.meta.get("author") or "owner")

    @property
    def about(self) -> list[str]:
        return normalize_list(self.meta.get("about"))

    @property
    def approx(self) -> bool:
        return str(self.meta.get("approx", "")).lower() in ("true", "yes", "1")


@dataclass(frozen=True)
class LinkRecord:
    from_ref: str
    to_ref: str
    family: str
    rel: str
    date: str = ""
    note: str = ""
    by: str = ""
    author: str = ""
    raw: dict[str, Any] = field(default_factory=dict)

    def to_json_dict(self) -> dict[str, Any]:
        d = dict(self.raw)
        d.update(
            {
                "from": self.from_ref,
                "to": self.to_ref,
                "family": self.family,
                "rel": self.rel,
            }
        )
        if self.date:
            d["date"] = self.date
        if self.note:
            d["note"] = self.note
        if self.by:
            d["by"] = self.by
        if self.author:
            d["author"] = self.author
        return d


@dataclass(frozen=True)
class ParseIssue:
    path: str
    error: str


# ---------------------------------------------------------------------------
# Stable document registry (events/docs.jsonl)
# ---------------------------------------------------------------------------


class DocRegistry:
    """Append-only mapping between stable doc IDs (`doc-xxxxxx`), anchors, and current file paths."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.id_to_path: dict[str, str] = {}
        self.path_to_id: dict[str, str] = {}
        self.historical_paths: dict[str, str] = {}
        self.anchors: dict[tuple[str, str], str] = {}  # (doc_id, anchor) -> heading
        self.thing_to_id: dict[str, str] = {}
        for row in rows:
            doc_id = str(row.get("doc") or "")
            if not doc_id:
                continue
            path = row.get("path")
            if path:
                path_s = str(path)
                self.id_to_path[doc_id] = path_s
                self.path_to_id[path_s] = doc_id
                self.historical_paths[path_s] = doc_id
            anchor = row.get("anchor")
            heading = row.get("heading")
            if anchor and heading is not None:
                self.anchors[(doc_id, str(anchor))] = str(heading)
            thing = row.get("thing")
            if thing:
                self.thing_to_id[str(thing)] = doc_id

    def resolve(self, ref: str) -> str:
        """Resolve `doc-xxxxxx[#anchor]` or historical `path[#Heading]` to current `path[#Heading]`."""
        if "#" in ref:
            base, frag = ref.split("#", 1)
        else:
            base, frag = ref, None
        if base in self.id_to_path:
            cur_path = self.id_to_path[base]
            if frag is None:
                return cur_path
            heading = self.anchors.get((base, frag), frag)
            return f"{cur_path}#{heading}" if heading else cur_path
        if base in self.historical_paths:
            doc_id = self.historical_paths[base]
            cur_path = self.id_to_path.get(doc_id, base)
            return f"{cur_path}#{frag}" if frag is not None else cur_path
        return ref

    def doc_id_for(self, rel_path: str) -> str | None:
        return self.path_to_id.get(rel_path)


# ---------------------------------------------------------------------------
# RecordStore
# ---------------------------------------------------------------------------


def _run_git(repo: Path, args: list[str], env: dict[str, str] | None = None, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    merged_env = {**os.environ, **(env or {})}
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        env=merged_env,
        timeout=timeout,
    )


class RecordStore:
    """Manages plain-git Markdown entries, links, document IDs, and atomic commits for one domain."""

    def __init__(self, repo_path: Path, cfg: DomainConfig) -> None:
        self.repo = repo_path.expanduser().resolve()
        self.cfg = cfg
        self.events_dir = self.repo / cfg.store.events_dir
        self.links_path = self.events_dir / "links.jsonl"
        self.docs_path = self.events_dir / "docs.jsonl"
        self.nodes_meta_path = self.events_dir / "_nodes.jsonl"
        self._in_tx = False
        self._tx_written: list[Path] = []
        self._tx_backups: dict[Path, bytes | None] = {}
        self._tx_commit_msg: str | None = None

    @property
    def is_git(self) -> bool:
        return (self.repo / ".git").exists()

    def _lock_path(self) -> Path:
        if (self.repo / ".git").is_dir():
            return self.repo / ".git" / "engram.lock"
        return self.repo / ".engram.lock"

    # -- Reads ---------------------------------------------------------------

    def read_entries(self) -> tuple[list[Entry], list[ParseIssue]]:
        entries: list[Entry] = []
        issues: list[ParseIssue] = []
        if not self.events_dir.is_dir():
            return entries, issues
        files_dir = self.events_dir / "files"
        for md in sorted(self.events_dir.rglob("*.md")):
            if files_dir in md.parents:
                continue
            rel = md.relative_to(self.repo).as_posix()
            try:
                raw = md.read_text(encoding="utf-8")
            except OSError as exc:
                issues.append(ParseIssue(rel, str(exc)))
                continue
            meta, body, err = split_frontmatter(raw)
            if err or meta is None:
                issues.append(ParseIssue(rel, err or "missing frontmatter"))
                continue
            eid = str(meta.get("id") or md.stem)
            entries.append(Entry(id=eid, path=md, rel_path=rel, meta=meta, body=body))
        return entries, issues

    def read_links(self) -> list[LinkRecord]:
        if not self.links_path.is_file():
            return []
        out: list[LinkRecord] = []
        for line in self.links_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict) or not obj.get("from") or not obj.get("to"):
                continue
            out.append(
                LinkRecord(
                    from_ref=str(obj["from"]),
                    to_ref=str(obj["to"]),
                    family=str(obj.get("family") or "timeline"),
                    rel=str(obj.get("rel") or ""),
                    date=str(obj.get("date") or ""),
                    note=str(obj.get("note") or ""),
                    by=str(obj.get("by") or ""),
                    author=str(obj.get("author") or ""),
                    raw=obj,
                )
            )
        return out

    def read_doc_registry(self) -> DocRegistry:
        if not self.docs_path.is_file():
            return DocRegistry([])
        rows: list[dict[str, Any]] = []
        for line in self.docs_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
                if isinstance(obj, dict):
                    rows.append(obj)
            except json.JSONDecodeError:
                continue
        return DocRegistry(rows)

    def read_nodes_meta(self) -> dict[str, dict[str, Any]]:
        if not self.nodes_meta_path.is_file():
            return {}
        out: dict[str, dict[str, Any]] = {}
        for line in self.nodes_meta_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
                if isinstance(obj, dict) and obj.get("ref"):
                    out[str(obj["ref"])] = obj
            except json.JSONDecodeError:
                continue
        return out

    # -- Atomic writes & transactions ----------------------------------------

    def _record_backup(self, path: Path) -> None:
        if path not in self._tx_backups:
            self._tx_backups[path] = path.read_bytes() if path.exists() else None
            self._tx_written.append(path)

    def write_file(self, rel_path: str | Path, content: str | bytes) -> Path:
        target = (self.repo / rel_path).resolve()
        if self.repo not in target.parents and target != self.repo:
            raise ValueError(f"path escapes repo: {rel_path}")
        if self._in_tx:
            self._record_backup(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        data = content.encode("utf-8") if isinstance(content, str) else content
        fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.engram-")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            os.replace(tmp, target)
        except Exception:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise
        return target

    def append_jsonl(self, path: Path, row: dict[str, Any]) -> None:
        if self._in_tx:
            self._record_backup(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        existing = path.read_bytes() if path.exists() else b""
        sep = b"" if not existing or existing.endswith(b"\n") else b"\n"
        line = json.dumps(row, ensure_ascii=False).encode("utf-8") + b"\n"
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.engram-")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(existing)
                f.write(sep)
                f.write(line)
            os.replace(tmp, path)
        except Exception:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise

    def add_entry(self, meta: dict[str, Any], body: str, *, now: datetime | None = None) -> Entry:
        if self.cfg.store.mode != "managed":
            raise PermissionError(f"domain {self.cfg.name!r} is {self.cfg.store.mode}; writes are disabled")
        ts = now or datetime.now().astimezone()
        kind = re.sub(r"[^a-z0-9-]+", "-", str(meta.get("kind") or "observation").lower()).strip("-") or "entry"
        full_meta = dict(meta)
        full_meta.setdefault("kind", kind)
        full_meta.setdefault("date", ts.date().isoformat())
        full_meta.setdefault("recorded", ts.isoformat(timespec="seconds"))
        if self.cfg.name:
            full_meta.setdefault("domain", self.cfg.name)
        content_hash = short_hash(f"{full_meta.get('title','')}|{body}|{ts.isoformat()}", 4)
        eid = str(full_meta.get("id") or f"{ts.strftime('%Y%m%d-%H%M%S')}-{kind}-{content_hash}")
        full_meta["id"] = eid
        rel = f"{self.cfg.store.events_dir}/{ts.strftime('%Y/%m')}/{eid}.md"
        rendered = render_frontmatter(full_meta, body)
        path = self.write_file(rel, rendered)
        return Entry(id=eid, path=path, rel_path=rel, meta=full_meta, body=body)

    def add_link(self, link: LinkRecord) -> LinkRecord:
        if self.cfg.store.mode != "managed":
            raise PermissionError(f"domain {self.cfg.name!r} is {self.cfg.store.mode}; writes are disabled")
        self.append_jsonl(self.links_path, link.to_json_dict())
        return link

    def sync_doc_ids(self, rel_paths: list[str]) -> list[dict[str, Any]]:
        reg = self.read_doc_registry()
        added: list[dict[str, Any]] = []
        now_s = datetime.now().astimezone().isoformat(timespec="seconds")
        for rel in sorted(set(rel_paths)):
            if reg.doc_id_for(rel):
                continue
            doc_id = f"{DOC_PREFIX}{short_hash(rel, 6)}"
            row = {"doc": doc_id, "path": rel, "at": now_s}
            self.append_jsonl(self.docs_path, row)
            added.append(row)
        return added

    def _rollback(self) -> None:
        for path, old_bytes in self._tx_backups.items():
            if old_bytes is None:
                with contextlib.suppress(OSError):
                    path.unlink()
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(old_bytes)

    @contextlib.contextmanager
    def transaction(
        self,
        message: str | None = None,
        *,
        commit: bool | None = None,
        push: bool | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> Iterator[RecordStore]:
        lock_file = self._lock_path()
        lock_file.parent.mkdir(parents=True, exist_ok=True)
        do_commit = self.cfg.store.commit if commit is None else commit
        do_push = self.cfg.store.push if push is None else push
        should_push = False
        with open(lock_file, "a+") as lf:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
            self._in_tx = True
            self._tx_written = []
            self._tx_backups = {}
            self._tx_commit_msg = message
            try:
                yield self
                if do_commit and self.is_git and self._tx_written:
                    self._commit_tx(message or "engram: update", extra_env=extra_env)
                    should_push = do_push and not os.environ.get("ENGRAM_SANDBOX")
            except Exception:
                self._rollback()
                raise
            finally:
                self._in_tx = False
                self._tx_written = []
                self._tx_backups = {}
                fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
        if should_push:
            self.push()

    def _commit_tx(self, message: str, extra_env: dict[str, str] | None = None) -> None:
        # Refuse committing on detached HEAD (e.g. mid-rebase)
        head = _run_git(self.repo, ["symbolic-ref", "-q", "HEAD"])
        if head.returncode != 0:
            raise RuntimeError("refusing commit: git HEAD is detached")
        rels = [p.relative_to(self.repo).as_posix() for p in self._tx_written]
        # Mark untracked paths with intent-to-add so `git commit --only` includes them cleanly
        add_res = _run_git(self.repo, ["add", "-N", "--", *rels])
        if add_res.returncode != 0:
            raise RuntimeError(f"git add -N failed: {add_res.stderr.strip()}")
        commit_res = _run_git(self.repo, ["commit", "--only", "-m", message, "--", *rels], env=extra_env)
        if commit_res.returncode != 0:
            _run_git(self.repo, ["reset", "--", *rels])
            raise RuntimeError(f"git commit failed: {commit_res.stderr.strip() or commit_res.stdout.strip()}")

    def push(self) -> tuple[bool, str]:
        """Push to origin; on non-fast-forward rejection, fetch, rebase once, and retry."""
        if not self.is_git:
            return True, "not a git repo"
        res = _run_git(self.repo, ["push"], timeout=60)
        if res.returncode == 0:
            return True, "pushed"
        # Retry once via fetch + rebase if rejected
        fetch = _run_git(self.repo, ["fetch", "origin"], timeout=60)
        if fetch.returncode != 0:
            return False, res.stderr.strip() or fetch.stderr.strip()
        branch = _run_git(self.repo, ["rev-parse", "--abbrev-ref", "HEAD"]).stdout.strip()
        reb = _run_git(self.repo, ["rebase", f"origin/{branch}"], timeout=60)
        if reb.returncode != 0:
            _run_git(self.repo, ["rebase", "--abort"])
            return False, f"rebase conflicted: {reb.stderr.strip()}"
        res2 = _run_git(self.repo, ["push"], timeout=60)
        return (res2.returncode == 0), (res2.stderr.strip() or "pushed after rebase")

    # -- Mechanical fix, lint, as-of -----------------------------------------

    def fix(self, rel_files: list[str], why: str, drop_link_indices: list[int] | None = None) -> None:
        """Commit mechanical edits/deletions to append-only files under ENGRAM_FIX."""
        if not why.strip():
            raise ValueError("fix requires a non-empty --why reason")
        if not self.is_git:
            raise RuntimeError("engram fix requires a git repository")
        targets: list[str] = []
        for rf in rel_files:
            p = (self.repo / rf).resolve()
            if self.events_dir not in p.parents:
                raise ValueError(f"fix path must be under {self.cfg.store.events_dir}/: {rf}")
            targets.append(rf)
        if drop_link_indices and self.links_path.is_file():
            lines = self.links_path.read_text(encoding="utf-8").splitlines()
            drop_set = set(drop_link_indices)
            kept = [line for i, line in enumerate(lines, 1) if i not in drop_set]
            self.write_file(self.links_path.relative_to(self.repo), "\n".join(kept) + ("\n" if kept else ""))
            targets.append(self.links_path.relative_to(self.repo).as_posix())
        if not targets:
            raise ValueError("nothing to fix")
        msg = f"engram fix: {why}\n\nEngram-Fix: {why}"
        env = {"ENGRAM_FIX": ",".join(targets)}
        add = _run_git(self.repo, ["add", "--", *targets])
        if add.returncode != 0:
            raise RuntimeError(add.stderr.strip())
        res = _run_git(self.repo, ["commit", "--only", "-m", msg, "--", *targets], env=env)
        if res.returncode != 0:
            raise RuntimeError(res.stderr.strip() or res.stdout.strip())

    def lint_staged(self) -> list[str]:
        """Pre-commit integrity check for append-only records and wiki plain folders."""
        if not self.is_git:
            return []
        errors: list[str] = []
        fix_allowed = set(filter(None, os.environ.get("ENGRAM_FIX", "").split(",")))
        ev_prefix = self.cfg.store.events_dir.rstrip("/") + "/"
        res = _run_git(self.repo, ["diff", "--cached", "--name-status"])
        for line in res.stdout.splitlines():
            parts = line.split("\t")
            if len(parts) < 2:
                continue
            status, rel = parts[0], parts[-1]
            if rel in fix_allowed:
                continue
            # Append-only entry files
            if rel.startswith(ev_prefix) and rel.endswith(".md") and not rel.startswith(f"{ev_prefix}files/"):
                if status.startswith(("M", "D", "R")):
                    errors.append(f"append-only entry modified/deleted: {rel} (use `engram fix` for mechanical errors)")
            # Append-only jsonl files
            if rel in (f"{ev_prefix}links.jsonl", f"{ev_prefix}docs.jsonl") and status.startswith("M"):
                old = _run_git(self.repo, ["show", f"HEAD:{rel}"]).stdout
                new = _run_git(self.repo, ["show", f":{rel}"]).stdout
                if not new.startswith(old):
                    errors.append(f"append-only file edited in place: {rel}")
            # Wiki guard
            if self.cfg.wiki:
                wiki_prefix = self.cfg.wiki.folder.rstrip("/") + "/"
                if rel.startswith(wiki_prefix) and not os.environ.get("ENGRAM_WIKI"):
                    errors.append(f"wiki/ may only be modified by the compiler: {rel}")
                for plain in self.cfg.wiki.plain:
                    plain_p = plain.rstrip("/") + "/"
                    if rel.startswith(plain_p) and rel.endswith(".md") and status != "D":
                        content = _run_git(self.repo, ["show", f":{rel}"]).stdout
                        if "[[" in content or "> [!" in content:
                            errors.append(f"wiki syntax in plain folder {plain_p}: {rel}")
        return errors

    def show_as_of(self, rel_path: str, as_of: str) -> str | None:
        """Read a file's content as committed on or before `as_of` (YYYY-MM-DD)."""
        if not self.is_git:
            p = self.repo / rel_path
            return p.read_text(encoding="utf-8") if p.is_file() else None
        log = _run_git(
            self.repo,
            ["log", "--first-parent", "-n", "1", f"--before={as_of}T23:59:59", "--format=%H", "--follow", "--", rel_path],
        )
        sha = log.stdout.strip()
        if not sha:
            return None
        # Find exact filename at that commit (handles renames)
        name_res = _run_git(
            self.repo,
            ["log", "--first-parent", "-n", "1", "--name-only", "--format=", "--follow", sha, "--", rel_path],
        )
        hist_path = next((ln.strip() for ln in name_res.stdout.splitlines() if ln.strip()), rel_path)
        show = _run_git(self.repo, ["show", f"{sha}:{hist_path}"])
        return show.stdout if show.returncode == 0 else None
