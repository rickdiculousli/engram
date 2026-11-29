"""The event store in a domain repo (docs/data-model.md): one markdown file per event under events/,
never edited, and every link as one line of events/links.jsonl, only ever appended to; threads as files.
"""
import contextlib
import fcntl
import hashlib
import json
import os
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import yaml

from engram import commitmsg, config, frontmatter
from engram.paths import data_path

LINKS = "links.jsonl"  # every link, one per line (the owner: one file, not ~2,200 one-line files)
FILES = "files"  # files handed over, kept beside their entries (engram.intake)
DOCS = "docs.jsonl"  # documents' stable ids and their linked headings' anchors (engram.docreg), appended to only
ORDER = ["id", "title", "heading", "date", "date_note", "reported", "approx", "recorded", "domain", "kind", "about", "by",
         "confidence", "section", "source", "author", "supersedes"]
WRITTEN = frozenset(ORDER) | {  # every field engram itself writes on an entry, a link or a note: none a pack's to name
    "entity", "status", "reason", "thing", "edits", "note", "corrects", "as_said", "landmark", "range_from", "range_to",
    "aliases", "from", "to", "rel", "family", "strength", "since", "loop", "step", "chat", "start", "lines", "follows",
    "continues", "origin", "stage", "said", "answering", "quote"}


def lock_file(root: Path) -> Path:
    """The lock every engram commit to a repo takes, in its git dir; in a worktree `.git` is a file naming that dir."""
    g = Path(root) / ".git"
    if g.is_file():
        g = (Path(root) / g.read_text().split("gitdir:", 1)[1].strip()).resolve()
    return g / "engram.lock"


@contextlib.contextmanager
def locked(root: Path):
    """The repo's write lock, held: every engram commit to it takes it."""
    lock = lock_file(root)
    lock.parent.mkdir(exist_ok=True)
    with open(lock, "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        yield


@dataclass
class Event:
    id: str
    path: str
    fm: dict
    body: str

    @property
    def kind(self) -> str:
        return self.fm.get("kind", "")

    @property
    def about(self) -> list[str]:
        a = self.fm.get("about") or []
        return a if isinstance(a, list) else [a]

    @property
    def date(self) -> str:
        return self.fm.get("date", "")


def event_id(recorded: str, kind: str, content: str) -> str:
    """From the exact recording time, the kind and the content: stable across reruns, distinct for concurrent writers."""
    t = datetime.fromisoformat(recorded)
    return f"{t:%Y%m%d-%H%M%S}-{kind}-{hashlib.sha256(content.encode()).hexdigest()[:4]}"


def event_path(eid: str, events_dir: str = "events") -> str:
    return f"{events_dir}/{eid[:4]}/{eid[4:6]}/{eid}.md"


def render_event(fm: dict, body: str) -> str:
    ordered = {k: fm[k] for k in ORDER if k in fm and fm[k] not in (None, "", [])}
    ordered.update({k: v for k, v in fm.items() if k not in ordered and v not in (None, "", [])})
    return frontmatter.dump(ordered) + body.rstrip("\n") + "\n"


class Store:
    def __init__(self, root: Path):
        self.root = Path(root).expanduser()
        self.config = config.record(self.root)
        self.events_dir = self.config.domain.events_dir
        self._events: list[Event] | None = None
        self.extra: list[str] = []  # files a transaction also commits (a thread file a theory revision creates)

    # events
    def events(self, kind: str | None = None, about: str | None = None) -> list[Event]:
        if self._events is None:
            out = []
            for p in sorted((self.root / self.events_dir).rglob("*.md")):
                rel = p.relative_to(self.root).as_posix()
                if rel.startswith(f"{self.events_dir}/{FILES}/"):  # a file handed over, kept beside its entry
                    continue
                try:  # a malformed entry stops the read, naming itself, rather than vanish from the record
                    fm, body = frontmatter.split(p.read_text(), entry=True)
                    if fm is None:
                        raise ValueError("no front matter")
                except (ValueError, yaml.YAMLError) as e:
                    raise ValueError(f"{rel}: {e}") from e
                out.append(Event(fm.get("id", p.stem), rel, fm, body))
            links = self.root / self.events_dir / LINKS
            for n, line in enumerate(links.read_text().splitlines() if links.exists() else [], 1):
                if line.strip():
                    try:
                        fm = json.loads(line)
                        out.append(Event(fm["id"], f"{self.events_dir}/{LINKS}:{n}", fm, fm.pop("note", "")))
                    except (ValueError, KeyError, TypeError) as e:
                        raise ValueError(f"{self.events_dir}/{LINKS}:{n}: {e!r}") from e
            self._events = out
        return [e for e in self._events
                if (kind is None or e.kind == kind) and (about is None or about in e.about)]

    def add(self, fm: dict, body: str) -> Event:
        """Writes one new event file; an existing path is never overwritten (events are append-only)."""
        fm = dict(fm)
        fm.setdefault("recorded", datetime.now().astimezone().isoformat(timespec="seconds"))
        fm["id"] = fm.get("id") or event_id(fm["recorded"], fm["kind"], render_event({**fm, "id": ""}, body))
        if fm["kind"] == "link":
            return self._link(fm, body)
        rel = event_path(fm["id"], self.events_dir)
        p = self.root / rel
        if p.exists():
            raise FileExistsError(f"event {fm['id']} exists; events are never edited")
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(render_event(fm, body))
        tmp.replace(p)
        e = Event(fm["id"], rel, fm, body)
        if self._events is not None:
            self._events.append(e)
        return e

    def _link(self, fm: dict, body: str) -> Event:
        """Appends one link as a line of events/links.jsonl; an existing line is never changed."""
        if any(e.id == fm["id"] for e in self.events(kind="link")):
            raise FileExistsError(f"link {fm['id']} exists; links are never edited")
        row = {k: fm[k] for k in ORDER if k in fm and fm[k] not in (None, "", [])}
        row.update({k: v for k, v in fm.items() if k not in row and v not in (None, "", [])})
        if body.strip():
            row["note"] = body.strip()
        p = self.root / self.events_dir / LINKS
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
        n = p.read_text().count("\n")
        e = Event(fm["id"], f"{self.events_dir}/{LINKS}:{n}", fm, body.strip())
        if self._events is not None:
            self._events.append(e)
        return e

    # writing
    @contextlib.contextmanager
    def transaction(self, message: str | None = None):
        """One lock, the adds, one commit of exactly those paths; then push outside the lock. If anything
        fails before the commit lands, what the transaction wrote is taken back (its event files deleted, the links
        file cut back to its old length, new extra files removed), so no orphan entry is left for a later run to file
        again under a new id. A push that fails is recorded (pushes()); the hourly job retries it."""
        links = self.root / self.events_dir / LINKS
        docs = self.root / self.events_dir / DOCS
        paths: list[str] = []
        if message is not None:  # a message carrying an amount is refused before anything is written
            message = commitmsg.check(message)
        with locked(self.root):
            self._events = None  # another writer may have filed since this store last read
            before = {e.id for e in self.events()}
            links_size = links.stat().st_size if links.exists() else None
            self._docs_size = docs.stat().st_size if docs.exists() else None
            self.extra = []
            try:
                yield self
                added = [e for e in self.events() if e.id not in before]
                grew = [f"{self.events_dir}/{DOCS}"] if docs.exists() and docs.stat().st_size != self._docs_size else []
                paths = list(dict.fromkeys([e.path.split(":", 1)[0] for e in added] + self.extra + grew))  # a link's path is links.jsonl:<line>
                dom = self.config.domain
                if paths and dom.commit != "none":
                    first = added[0] if added else None
                    msg = message or commitmsg.message("write", dom.commit_message,
                                                       kind=first.kind if first else "render", date=first.date if first else "")
                    subprocess.run(["git", "-C", str(self.root), "add", "--", *paths], check=True, capture_output=True)
                    r = subprocess.run(["git", "-C", str(self.root), "commit", "-q", "--only", "-m", msg, "--", *paths],
                                       capture_output=True, text=True)
                    if r.returncode:
                        raise RuntimeError(f"commit failed: {(r.stderr or r.stdout).strip()[:300]}")
            except BaseException:
                self._take_back(before, links_size)
                raise
        if paths and self.config.domain.push and not os.environ.get("ENGRAM_SANDBOX"):
            self.push()

    def _take_back(self, before: set[str], links_size: int | None):
        """Undo an uncommitted transaction's writes: its new event files, the lines it appended to links.jsonl, extra
        files git doesn't know yet (a tracked one it rewrote goes back to HEAD); staged copies are unstaged first."""
        links = self.root / self.events_dir / LINKS
        docs = self.root / self.events_dir / DOCS
        self.extra = [x for x in self.extra if x != f"{self.events_dir}/{DOCS}"]  # cut back below, never checked out
        new_files = [e.path for e in (self._events or []) if e.id not in before and e.kind != "link"]
        known = {x: not subprocess.run(["git", "-C", str(self.root), "ls-files", "--error-unmatch", "--", x],
                                       capture_output=True).returncode for x in self.extra}
        new_files += [x for x, tracked in known.items() if not tracked]
        touched = new_files + [f"{self.events_dir}/{f}" for f, p in ((LINKS, links), (DOCS, docs)) if p.exists()]
        if touched:
            subprocess.run(["git", "-C", str(self.root), "reset", "-q", "--", *touched], capture_output=True)
        if tracked := [x for x, t in known.items() if t]:  # a tracked file the transaction rewrote: back to HEAD
            subprocess.run(["git", "-C", str(self.root), "checkout", "-q", "HEAD", "--", *tracked], capture_output=True)
        for rel in new_files:
            (self.root / rel).unlink(missing_ok=True)
        if links.exists():
            if links_size is None:
                links.unlink()
            elif links.stat().st_size > links_size:
                with links.open("r+b") as f:
                    f.truncate(links_size)
        size = getattr(self, "_docs_size", None)
        if docs.exists():
            if size is None:
                docs.unlink()
            elif docs.stat().st_size > size:
                with docs.open("r+b") as f:
                    f.truncate(size)
        self._events = None
        self.extra = []

    def push(self) -> bool:
        """Push to the upstream; the outcome is recorded either way, so a failure shows until a later push succeeds. A
        push the upstream rejects, having moved on, is rebased onto it once and pushed again (never forced); a rebase
        that can't apply is aborted, and uncommitted changes or a git operation under way stop it before it starts. A
        git call that hasn't answered in PUSH_TIMEOUT seconds (a dead link) is killed and is a failed push, so it can't
        hold the hourly job or the filer's lock. A push during a rebase (HEAD detached) says so, not git's advice on
        pushing a detached HEAD."""
        err = self._push()
        try:
            rebasing = bool(err) and self._detached() and self._underway() == "rebase"
        except subprocess.TimeoutExpired:
            rebasing = False
        if rebasing:
            err = "a rebase is under way here, so the branch can't be pushed; finish or abort it"
        elif err and "[rejected]" in err:
            with locked(self.root):  # a rebase moves HEAD and the files: never under another engram write
                err = self._rebase() or self._push()
        record_push(self.root, err is None, err)
        return err is None

    def _git(self, *a: str) -> subprocess.CompletedProcess:
        return subprocess.run(["git", "-C", str(self.root), *a], capture_output=True, text=True, errors="backslashreplace",
                              timeout=PUSH_TIMEOUT)  # a file name that isn't UTF-8 is named, as git's \xNN bytes

    def _push(self) -> str | None:
        """None once pushed, else why not."""
        try:
            r = self._git("push", "-q")
        except subprocess.TimeoutExpired:
            return f"push timed out after {PUSH_TIMEOUT}s"
        return (r.stderr or r.stdout).strip()[:300] or f"git push exited {r.returncode}" if r.returncode else None

    def _rebase(self) -> str | None:
        """After a rejected push, this repo's commits, merges kept, rebased onto the upstream's: None once done, else why
        not; never over a merge made by hand. A rebase that conflicted is tried again only once the upstream moves or
        the HEAD it ran from leaves the branch, so a conflict left for the owner doesn't reset their working tree
        every hour or at every filing."""
        started = False
        try:
            if busy := self._underway():
                return f"push rejected, the upstream moved on: {'an' if busy == 'am' else 'a'} {busy} is under way here, so no rebase onto it; finish it"
            if self._git("status", "--porcelain", "--untracked-files=no").stdout.strip():
                return "push rejected, the upstream moved on: uncommitted changes stop the rebase onto it; commit them"
            if (r := self._git("fetch", "-q")).returncode:
                return f"push rejected, then the fetch failed: {(r.stderr or r.stdout).strip()[:200]}"
            sides = self._git("rev-parse", "HEAD", "@{u}").stdout.split()
            if (last := rebase_tried(self.root)) and (was := last[0].split())[1:] == sides[1:] \
                    and self._git("merge-base", "--is-ancestor", was[0], "HEAD").returncode == 0:
                return last[1]  # the same commits onto the same upstream stop the same way
            if merge := self._by_hand():
                return f"push rejected, the upstream moved on: merge {merge[:10]} is one a rebase can't make again as it stands; merge the upstream in (git pull --no-rebase) and push"
            started = True
            if (r := self._git("rebase", "-q", "--rebase-merges", "@{u}")).returncode == 0:
                return None
            why, conflict = self._failed(f"{r.stdout}\n{r.stderr}")
            if not self._abort():
                return f"push rejected: {why}; the repo is mid-rebase, the rebase couldn't be aborted; finish or abort it"
            err = f"push rejected: {why}; the rebase was aborted, the repo left as it was"
            if conflict:
                record_rebase_tried(self.root, " ".join(sides), err)
            return err
        except subprocess.TimeoutExpired:
            if started and not self._abort():
                return f"push rejected, then rebasing timed out after {PUSH_TIMEOUT}s and couldn't be aborted: the repo is mid-rebase"
            return f"push rejected, then a git call timed out after {PUSH_TIMEOUT}s; the repo left as it was"

    def _by_hand(self) -> str | None:
        """The first unpushed merge its two sides don't make again as it stands (a resolution or an edit made by hand, a
        side thrown away, or more than two sides), which `--rebase-merges` would make again without; None if none."""
        for line in self._git("log", "--merges", "--format=%H %T %P", "@{u}..HEAD").stdout.splitlines():
            merge, tree, *sides = line.split()
            if len(sides) != 2 or self._git("merge-tree", "--write-tree", *sides).stdout.split("\n", 1)[0] != tree:
                return merge
        return None

    def _abort(self) -> bool:
        """The rebase this push started undone; False when git leaves it under way. While another git holds the index
        (git's refusal names index.lock, the likely cause), the abort is tried again for up to ABORT_WAIT seconds."""
        until = time.monotonic() + ABORT_WAIT
        try:
            while (r := self._git("rebase", "--abort")).returncode:
                if "index.lock" not in r.stderr or time.monotonic() > until:
                    return self._underway() != "rebase"
                time.sleep(0.2)
            return True
        except subprocess.TimeoutExpired:
            return False

    def _underway(self) -> str | None:
        """The git operation stopped part way in this repo, if any: a rebase, an am (git's rebase-apply with HEAD on its
        branch, where a rebase's is detached), a merge, a cherry-pick or a revert. None too when git can't read the
        repo, so its own error stands."""
        r = self._git("rev-parse", *(a for name, _ in UNDERWAY for a in ("--git-path", name)))
        paths = r.stdout.splitlines() if r.returncode == 0 else []
        what = next((w for (name, w), p in zip(UNDERWAY, paths) if p and (self.root / p).exists()), None)
        if what == "rebase or am":
            return "rebase" if self._detached() else "am"
        return what

    def _detached(self) -> bool:
        return self._git("symbolic-ref", "-q", "HEAD").returncode == 1  # 1: not a branch; 128: git can't read HEAD

    def _failed(self, out: str) -> tuple[str, bool]:
        """Why the rebase stopped, its files first, and whether both sides changed them: the files that conflict, an
        untracked one in the upstream's way, or git's own first error."""
        if "untracked working tree files would be overwritten" in out:
            names = [l.strip() for l in out.splitlines() if l.startswith("\t")]
            return f"untracked {', '.join(names) or 'files'} in the way of the upstream's", False
        if names := [n for n in self._git("diff", "--name-only", "-z", "--diff-filter=U").stdout.split("\0") if n]:
            return f"{', '.join(names)} conflict{'s' if len(names) == 1 else ''} with the upstream's", True
        line = next((l.strip() for l in out.splitlines() if l.strip().startswith(("error:", "fatal:"))), out.strip())
        return f"the rebase onto the upstream failed ({line[:160]})", False


PUSH_TIMEOUT = 120  # seconds; a push to a reachable hub takes a few
ABORT_WAIT = 5  # seconds an abort waits for another git's index lock
UNDERWAY = (("rebase-merge", "rebase"), ("rebase-apply", "rebase or am"), ("MERGE_HEAD", "merge"),
            ("CHERRY_PICK_HEAD", "cherry-pick"), ("REVERT_HEAD", "revert"))  # what git leaves in its dir, and whose
PUSH = "CREATE TABLE IF NOT EXISTS push (root TEXT PRIMARY KEY, at TEXT, ok INTEGER, error TEXT, failed_since TEXT)"
REBASE_TRIED = "CREATE TABLE IF NOT EXISTS rebase_tried (root TEXT PRIMARY KEY, sides TEXT, error TEXT)"


def _push_db():
    import sqlite3
    c = sqlite3.connect(data_path("capture.sqlite"), timeout=30)
    c.execute(PUSH)
    c.execute(REBASE_TRIED)
    return c


def record_push(root: Path, ok: bool, error: str | None = None):
    with contextlib.closing(_push_db()) as c, c:
        now = datetime.now().astimezone().isoformat(timespec="seconds")
        prev = c.execute("SELECT ok, failed_since FROM push WHERE root = ?", (str(root),)).fetchone()
        since = None if ok else (prev[1] if prev and not prev[0] and prev[1] else now)
        c.execute("INSERT OR REPLACE INTO push VALUES (?, ?, ?, ?, ?)", (str(root), now, int(ok), error, since))


def rebase_tried(root: Path) -> tuple[str, str] | None:
    """(the two sides, HEAD's commit and the upstream's, and the error) of the repo's last rebase that conflicted."""
    with contextlib.closing(_push_db()) as c:
        return c.execute("SELECT sides, error FROM rebase_tried WHERE root = ?", (str(root),)).fetchone()


def record_rebase_tried(root: Path, sides: str, error: str):
    with contextlib.closing(_push_db()) as c, c:
        c.execute("INSERT OR REPLACE INTO rebase_tried VALUES (?, ?, ?)", (str(root), sides, error))


def push_failure(root: Path) -> tuple[str, str] | None:
    """(failing since, the error) while the repo's last push failed; None once one succeeds."""
    with contextlib.closing(_push_db()) as c:
        row = c.execute("SELECT ok, error, failed_since FROM push WHERE root = ?", (str(root),)).fetchone()
    return (row[2], row[1] or "") if row and not row[0] else None

