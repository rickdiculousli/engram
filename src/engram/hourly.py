"""The two jobs around the filer: the hourly job and the install's health.

The hourly job (`engram capture run`, `engram.jobs`), one run at a time: it reads which sessions changed; files each
session started in a repo set up that has grown since it was last filed and has been idle an hour
(`capture.file_session`, then `capture.renew`); saves what the owner typed in his own apps (`capture.app_rows`); for the areas that have them, narrows hedged dates by new dated
documents (`narrow.run`), compiles onto the map, summarizes long records and runs the value review; then, after the
filing, so a session part a note holds is never summarized, indexes the changed sessions (under "DO NOT STORE GARBAGE"
that means their checked summaries, kept current for the repos set up and any domain whose config says `summaries =
true`, which files nothing; raw transcripts are never indexed), each area's apart; re-checks theory
changes whose re-check never ran, syncs each repo's document ids, repairs each repo's settings and hook and the check
in the owner's own settings (never a job's file, which a Mac's reload would stop mid-run: the session start and the release do that), retries a failed push, and
re-reads every domain's record into its index, what's built by searching it included (`ingest.record`), so no question
waits for that, each read followed by the plugins' steps for it (`read`, engram.plugin).

The install's health: the SessionStart hook (a set-up repo's own, and in every other folder the one in the owner's
settings, `anywhere_start`) checks the install and repairs it, the box's jobs included (it's the only thing that
notices a dead job), printing one line only when this box's background jobs still fail after that (`failing`), in any
area, or the other box's did when it last said (`heard`, which the daily copy relays); then, in a set-up repo, where setup widened Claude's Bash window, that engram's output is read
whole; then, in a repo with notes, where the last session stopped and whether the latest chat is saved yet; then where things stand (`engram now`), cut from its end to fit what Claude Code shows whole; then the weekly
refinement's files that won't parse. `engram capture status` shows the record's side of it (`record_state`). State
lives in the data folder, never in the repo.
"""
import contextlib
import fcntl
import os
import re
import sqlite3
import subprocess
from datetime import datetime, timedelta
from pathlib import Path

from engram import capture, config, ingest, jobs, llm, narrow, notes, pack, parking, plugin, recsum, refine, relink, review, setup, store, summarize
from engram import now as now_mod
from engram.paths import data_path
from engram.sources import sessions

IDLE = timedelta(hours=1)  # a session is filed once its last message is this old
# The job runs hourly: three runs in a row that failed is a failing job, and three hours up with none a dead one. Why
# runs and not hours since the last clean one: a box asleep runs none, and one failed run is the next one's to retry.
FAILS, STALE = 3, timedelta(hours=3)
# A run holding the lock longer than this has hung, and the job reads as stopped. Why a day: it's past the longest run,
# the catch-up after a pause, whose calls each stop at ten minutes, and a hung run is still told the next day.
HUNG = timedelta(days=1)
# How one of the run's jobs fails: an error, or an exit, as a job written for the command line refuses (a pack with no
# words for it). Either is that job's, recorded; the run goes on, and logs itself. An outage (`llm.Outage`: signed out,
# a usage limit, or `claude` not starting) is the whole run's instead: no job after it calls a model, in any area, so no
# later mark moves.
FAILED = (Exception, SystemExit)


def due(domain: str, now: datetime | None = None, root: Path | None = None) -> dict[Path, int]:
    """The domain's main sessions that grew since they were last filed and have been idle an hour, or for a repo that
    splits chats into sessions, its pause (`[sessions] pause`), each with its size: a session is saved once it has
    ended. With a second box, so too one Claude Code cleaned up from this box after the repo was set up, at its size
    when last seen: the filer reads the daily copy's mirror of it, unless the second box said it has none. One gone
    before then was never this filer's to read."""
    now, wait = now or capture._now(), notes.pause(root) or IDLE
    with contextlib.closing(sqlite3.connect(data_path("sessions-state.sqlite"), timeout=30)) as st:
        has = st.execute("SELECT 1 FROM sqlite_master WHERE name = 'file'").fetchone()
        rows = st.execute("SELECT path, bytes, gone FROM file WHERE domain = ? AND path NOT LIKE '%/subagents/%'",
                          (domain,)).fetchall() if has else []
    with contextlib.closing(capture.db()) as c:
        done = dict(c.execute("SELECT session, bytes FROM filed WHERE domain = ?", (domain,)).fetchall())
        setup_at = (c.execute("SELECT at FROM repo WHERE domain = ?", (domain,)).fetchone() or (None,))[0]
    copied = bool(summarize.copies()) and setup_at
    out, none = {}, parking.aside(parking.MIRROR)
    for path, size, gone in rows:
        p = Path(path)
        if gone is None and p.exists() and (n := p.stat().st_size) > done.get(p.stem, 0) and now - capture.last_message(p) >= wait:
            out[p] = n
        elif gone and copied and datetime.fromisoformat(gone) >= datetime.fromisoformat(setup_at) and size > done.get(p.stem, 0) \
                and p.stem not in none:
            out[p] = size
    return out


@contextlib.contextmanager
def lock(wait: bool = False):
    """One run at a time; a second one finds the lock taken and skips. Teardown waits for it instead, so a run that
    started before can't file into a repo after it's torn down; it yields whether it had to wait. The lock file's
    time is when its holder took it (`running`), which a start that finds it taken leaves alone."""
    with open(data_path("capture.lock"), "a") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            got = True
        except BlockingIOError:
            if not wait:
                yield False
                return
            fcntl.flock(fh, fcntl.LOCK_EX)
            got = "waited"
        os.utime(fh.fileno())
        yield got
        fcntl.flock(fh, fcntl.LOCK_UN)


def running() -> bool:
    """Whether a run holds the lock now, and took it less than HUNG ago: one holding it longer has hung."""
    with open(data_path("capture.lock"), "a") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return datetime.now().timestamp() - os.fstat(fh.fileno()).st_mtime < HUNG.total_seconds()
        return False


def run(ask=None, dry_run: bool = False, summaries: bool = True, now: datetime | None = None) -> dict:
    """The hourly job: index changed sessions, file every due session of each repo set up, repair the repos. A dry
    run files nothing and moves no mark; with `ask` set to `capture.prompt_only` it also spends nothing. What it spent
    (`usd`) is the spend ledger's for its run: every call it made, written as it was made."""
    out = {"sessions": 0, "filed": 0, "renewed": 0, "dropped": [], "kept": [], "would_file": [], "usd": 0.0, "skipped": False,
           "error": None, "repairs": [], "narrowing": {}}
    with lock() as got:
        if not got:
            out["skipped"] = True
            return out
        jobs.rotate(data_path("capture.log"))
        try:  # a config engram can't use stops the run before anything is read or spent, and is its error
            config.get()
        except config.ConfigError as e:
            _error(out, str(e))
            if not dry_run:
                with contextlib.closing(capture.db()) as c, c:
                    c.execute("INSERT INTO run (at, ok, sessions, filed, dropped, error) VALUES (?, ?, ?, ?, ?, ?)",
                              (capture._now().isoformat(timespec="seconds"), 0, 0, 0, 0, out["error"]))
            return out
        if why := config.get().jobs.paused:  # an ok run that writes nothing to a record, so nothing reads it as stalled
            out["paused"] = why
            for d, dom in config.load().items():  # what searches don't rebuild themselves stays current
                if dom.repo and dom.repo.exists():
                    with contextlib.suppress(*FAILED):
                        ingest.record(d)
            if not dry_run:
                with contextlib.closing(capture.db()) as c, c:
                    c.execute("INSERT INTO run (at, ok, sessions, filed, dropped, error) VALUES (?, ?, ?, ?, ?, ?)",
                              (capture._now().isoformat(timespec="seconds"), 1, 0, 0, 0, None))
            return out
        with llm.on(job="hourly") as at, summarize.once():  # its run id in the spend ledger, kept in its row
            _run(out, ask, dry_run, summaries, now)
        out["usd"] = llm.spent(job="hourly", run=at["run"])
        if not dry_run:  # its row's time is when it ended, which the stalled-job check reads
            with contextlib.closing(capture.db()) as c, c:
                c.execute("INSERT INTO run (at, ok, sessions, filed, dropped, error, run) VALUES (?, ?, ?, ?, ?, ?, ?)",
                          (capture._now().isoformat(timespec="seconds"), int(out["error"] is None), out["sessions"],
                           out["filed"], len(out["dropped"]), out["error"], at["run"]))
    return out


def _step(out: dict, what: str, stage: str, call):
    """One of the run's jobs, its calls that stage's in the ledger: what it returns, or None when it raised or exited,
    which is recorded as `what`'s error, and the run goes on; an outage goes up, to stop the run."""
    try:
        with llm.on(stage=stage):
            return call()
    except llm.Outage:
        raise
    except FAILED as e:
        _error(out, f"{what}: {type(e).__name__}: {e}")
        return None


def _run(out: dict, ask, dry_run: bool, summaries: bool, now: datetime | None):
    with contextlib.closing(capture.db()) as c:  # a repo whose folder is gone is skipped: its repair says so
        repos = {d: Path(r) for d, r in c.execute("SELECT domain, root FROM repo") if Path(r).is_dir()}
    for d, root in list(repos.items()):  # a repo whose engram.toml can't be used is skipped, the rest run
        try:
            config.record(root)
        except config.ConfigError:
            _error(out, config.unusable(root))
            del repos[d]
    summed = set()  # the domains whose summaries went through this run
    try:
        _calls(out, repos, summed, ask, dry_run, summaries, now)
    except llm.Outage as e:  # no call answers until the owner acts or the limit resets: each area waits
        _error(out, f"stopped for every area: {type(e).__name__}: {e}")  # for the next run, from the same marks
        with contextlib.suppress(*FAILED): summarize.index_all()  # what was summarized before it, searchable
    if dry_run:
        return
    from engram import docreg  # what calls no model goes on, so the index stays current
    for d, root in repos.items():
        try:  # a document gets its stable id when first indexed; a new link's heading its anchor
            if docreg.Registry(root):
                docreg.sync(root)
        except FAILED as e:
            _error(out, f"docs sync {d}: {type(e).__name__}: {e}")
        out["repairs"] += setup.repair(d)
        retry_push(root, out)
    out["repairs"] += setup.repair_user()  # a settings file, never a job's: the check that says what a run can't
    for d, dom in config.load().items():  # the index takes in what this run filed and summarized, and what's
        read = None  # built by searching it; a read that fails is the index's to say
        if dom.repo and dom.repo.exists():  # (`engram health`, every search header), never this run's
            with contextlib.suppress(*FAILED):
                read = ingest.record(d)
        for step in plugin.each("read"):
            step(d, dom, d in summed and bool(read) and " failed" not in read)


def _calls(out: dict, repos: dict[str, Path], summed: set, ask, dry_run: bool, summaries: bool, now: datetime | None):
    """The run's jobs that call a model, in order; an outage in any goes up, and none after it runs."""
    _step(out, "indexing sessions", "sessions", lambda: sessions.ingest(config.load()))
    for d, root in repos.items():
        with llm.on(area=d):
            _area(out, d, root, ask, dry_run, now)
    if summaries and not dry_run:  # after the filing, so a session part a note holds is never summarized; without raw
        # transcripts in the index, a session is searchable through its summary
        for d in [*repos, *(n for n, v in config.load().items() if v.summaries and n not in repos)]:
            got = _step(out, f"summaries {d}", "summary", lambda: summarize.run(d, unfiled=_unfiled(d, repos.get(d), now)))
            if got and got["stopped"]:
                _error(out, f"summaries {d} stopped: {got['stopped']}")
            elif got:
                summed.add(d)
    for d in config.load():  # each area's apart: one that can't be read or indexed leaves the others searchable
        if _step(out, f"indexing summaries {d}", "summary", lambda: summarize.index(d)) is None:
            summed.discard(d)
    if not dry_run:
        for cid in relink.pending():  # a theory change whose background re-check never ran
            _step(out, f"relink {cid}", "relink", lambda: relink.run(cid, force=True))


def _unfiled(d: str, root: Path | None, now: datetime | None) -> set[str]:
    """In a repo with notes, the sessions still due once the run's filing is done (a note refused once, held, or a
    filing that failed): their summaries wait for a later run, as their note would take those lines. One whose filing is set aside
    doesn't wait, since no note is coming."""
    idle = due(d, now, root) if root and config.record(root).notes else {}
    return {p.stem for p in idle} - parking.held(capture.FILING, {p.stem: str(n) for p, n in idle.items()})


def _area(out: dict, d: str, root: Path, ask, dry_run: bool, now: datetime | None):
    """One repo's part of the run: its due sessions filed and renewed, then its own jobs after filing. A session that
    failed twice as it is, past a paid call, is set aside (`parking`) until it grows. A repo with HEAD on no branch (a
    rebase under way) waits, every session still due, with no call made for what couldn't be committed."""
    if why := store.Store(root).off_branch():
        _error(out, f"filing {d}: {why}")
        return
    idle, held = due(d, now, root), set()
    aside, none, down = parking.held(capture.FILING, {p.stem: str(n) for p, n in idle.items()}), [], []
    for p, size in idle.items():
        if p.stem in aside:
            continue
        with contextlib.closing(capture.db()) as c:
            upto = (c.execute("SELECT upto FROM filed WHERE session = ?", (p.stem,)).fetchone() or (0,))[0]

        def failed(what: str, e: BaseException, spent: list[float]):  # recorded; the mark stays, so the next run reads
            why = f"{type(e).__name__}: {e}"  # it again, unless this was its second failed read past a paid call
            aside = not dry_run and sum(spent) > 0 and parking.failed(capture.FILING, {p.stem: str(size)}, why)
            _error(out, f"{what}{p.stem[:8]}: {why}" + ("; set aside" if aside else ""))
        try:
            with llm.on(stage="file"), llm.spending() as spent:
                r = capture.file_session(d, root, p, ask, dry_run)
        except llm.Outage:
            raise
        except summarize.NoCopy as e:  # the second box answered: said once, and not fetched again, since it can't come back
            if not dry_run:
                parking.no_copy(p.stem, f"NoCopy: {e}")
            none.append((p.stem, e))
            continue
        except summarize.Unreachable as e:
            if isinstance(e, summarize.Unread):  # this copy alone, read again the next run
                failed("", e, spent)
            else:  # the box, asked once a run: the session is read the next run
                down.append((p.stem, e))
            continue
        except FAILED as e:
            failed("", e, spent)
            continue
        if not r["mark"][3]:  # the filer holds it: neither its renewal past the mark nor the value review reads it this run
            held.add(p)
        try:  # after the filer and apart from it, over only what the filer took
            with llm.on(stage="renew"), llm.spending() as renewing:
                out["renewed"] += capture.renew(d, root, p, upto, ask, dry_run, until=r["mark"][2])["renewed"]
        except llm.Outage:
            raise
        except FAILED as e:
            failed("renew ", e, spent + renewing)
        else:
            if not dry_run:  # one gone from this box can't grow: marked at the size this box last saw, as `due` read it
                *at, n = r["mark"]  # (a refused note's 0 kept)
                capture.mark(*at, n if p.exists() else n and size)
                if r["mark"][3] or sum(spent) > 0:  # a try that went through; a hold made none, so its count stands
                    parking.clear(capture.FILING, [p.stem])
        out["sessions"] += 1
        out["filed"] += r["filed"]
        out["dropped"] += r["dropped"]
        out["kept"] += r["kept"]
        out["would_file"] += r["would_file"]
    if none:  # one clause each, however many: a catch-up can meet many at once
        said = f"{none[0][0][:8]}: NoCopy: {none[0][1]}" if len(none) == 1 else \
            f"{len(none)} sessions gone from this box have no copy on the second box ({_some(none)})"
        _error(out, said + ("" if dry_run else "; not read again"))
    if down:
        who = f"{down[0][0][:8]}" if len(down) == 1 else f"{len(down)} sessions gone from this box weren't read ({_some(down)})"
        _error(out, f"{who}: Unreachable: {down[0][1]}")
    if dry_run:
        return
    out["filed"] += _step(out, f"app rows {d}", "app rows", lambda: capture.app_rows(d, root)) or 0  # before the linking job reads it
    if pack.load(d).prompts.get("narrow"):  # after filing: a dated document narrows a hedged date
        with llm.on(stage="narrow"):
            n = narrow.run(d, root, ask)
        out["narrowing"][d] = {k: n[k] for k in narrow.COUNTS if n[k]}
        if n["error"]:
            _error(out, f"narrow {d}: {n['error']}")
    if relink.kinds(root).hourly:  # after filing: the moments it filed, linked to the theory
        _step(out, f"linking {d}", "link", lambda: relink.hourly(root, ask, now))
    if pack.load(d).prompts.get("compile"):  # what was handed over or filed, onto the map
        from engram import compile as compile_mod
        _step(out, f"compile {d}", "compile", lambda: compile_mod.run(d))
    if pack.load(d).prompts.get("file"):  # an area engram files for: its long records summarized; a failed call stops
        _step(out, f"record summaries {d}", "record summaries", lambda: recsum.run(d))  # it, what's done before it kept
    if review.on(root):  # the value review, behind its switch; off leaves the job as it was
        _step(out, f"review {d}", "review", lambda: review.hourly(d, root, [p for p in idle if p not in held and p.exists()], now))


def _some(found: list[tuple[str, BaseException]]) -> str:
    """The first few sessions of a clause that stands for many, by their short ids."""
    return ", ".join(x[:8] for x, _ in found[:3]) + (", …" if len(found) > 3 else "")


def _error(out: dict, msg: str):
    """Add one error to a run's record, keeping every one (not only the last)."""
    out["error"] = (f"{out['error']}; " if out.get("error") else "") + msg[:300]


def _git(root: Path, *a: str) -> str:
    r = subprocess.run(["git", "-C", str(root), *a], capture_output=True, text=True)
    return r.stdout if r.returncode == 0 else ""


def unpushed(root: Path) -> tuple[int, list[str]]:
    """(commits ahead of the upstream, the entry files they hold); (0, []) when there's no upstream."""
    if not _git(root, "rev-parse", "--abbrev-ref", "@{u}").strip():
        return 0, []
    n = int(_git(root, "rev-list", "--count", "@{u}..HEAD").strip() or 0)
    files = [f for f in _git(root, "diff", "--name-only", "@{u}..HEAD", "--", store.Store(root).events_dir).split("\n") if f]
    return n, files


def retry_push(root: Path, out: dict):
    """The hourly retry: a repo that pushes and whose last push failed, or that is ahead of its upstream, is pushed."""
    st = store.Store(root)
    if not st.config.domain.push or os.environ.get("ENGRAM_SANDBOX"):
        return
    if store.push_failure(root) or unpushed(root)[0]:
        if not st.push():
            _error(out, f"push {root.name}: {(store.push_failure(root) or ('', ''))[1]}")


def record_state(root: Path) -> list[str]:
    """What's off in the repo: entry files written but not committed (a failed transaction's leftovers), commits not
    pushed, and a failing push. Empty when all is committed and pushed."""
    st = store.Store(root)
    out = []
    loose = [l[3:] for l in _git(root, "status", "--porcelain", "--untracked-files=all", "--", st.events_dir).splitlines() if l.strip()]
    if loose:
        out.append(f"{len(loose)} entry files aren't committed: " + ", ".join(loose[:5]) + (" …" if len(loose) > 5 else ""))
    n, files = unpushed(root)
    if n:
        out.append(f"{n} commits aren't pushed ({len(files)} entry files)")
    failed = store.push_failure(root)
    if failed:
        out.append(f"the last push failed (since {failed[0]}): {failed[1]}")
    return out


def failing() -> list[str]:
    """What still fails in this box's background jobs once self-repair has had its go, for every area: a piece of any
    set-up repo, one of the box's timed jobs, or the check in the owner's own settings, that a repair (made here first)
    couldn't put back; a set-up repo's
    engram.toml, in a folder still there, that can't be used, or its pack that doesn't load, either of which leaves its area's hourly work undone
    (with no run error, for a pack); the hourly job's last FAILS runs since its file was last written all failed, with
    what of the last one's error no part before says (a push that keeps failing is one), and unsaid when they say all
    of it; the hourly job with no run at all for STALE since its file was written or the box last came up, and none
    going; a plugin's own (`failing`, the daily copy's); and a plugin that didn't load. Empty when all is well."""
    with contextlib.closing(capture.db()) as c:
        repos = [(d, Path(r)) for d, r in c.execute("SELECT domain, root FROM repo ORDER BY domain")]
        runs = c.execute("SELECT at, ok, error FROM run ORDER BY rowid DESC LIMIT ?", (FAILS,)).fetchall()
    out = []
    for d, root in repos:  # one repo's repair that raises is its own part of the line, and the rest are still repaired
        try:
            out += [f"{d}'s {r['what']}, and repairing it failed: {r['error']}" for r in setup.repair(d) if not r["ok"]]
            if not root.is_dir():  # its repair's part says the folder is gone, and its config and any pack in it with it
                continue
            config.record(root)  # a pack loads with its record's config, so that's said as itself first
            if why := pack.problem(d):
                out.append(f"{d}: its pack didn't load, so nothing is filed: {why}")
        except config.ConfigError:
            out.append(f"{d}: {config.unusable(root)}")
        except Exception as e:
            out.append(f"{d}: its repair stopped at {type(e).__name__}: {e}"[:300])
    for what, repair in (("the jobs'", setup.repair_jobs), ("your settings'", setup.repair_user)):
        try:  # a file it can't read, or a folder it can't lock, raises out of it
            out += [f"{r['what']}, and repairing it failed: {r['error']}" for r in repair() if r["ok"] is False]
        except Exception as e:
            out.append(f"{what} repair stopped at {type(e).__name__}: {e}"[:300])
    if written := setup.job_written():
        ended = [(datetime.fromisoformat(at), ok, error) for at, ok, error in runs]
        mine = [r for r in ended if r[0] >= written]  # a rewritten job's runs start afresh
        if len(mine) == FAILS and not any(ok for _, ok, _ in mine):  # its last error, less what another part says
            if why := [e for e in mine[0][2].split("; ") if not any(e in b for b in out)]:
                out.append(f"the hourly job's last {FAILS} runs failed ({'; '.join(why)[:200]})")
        elif capture._now() - max([written, jobs.up_since(), *(r[0] for r in ended[:1])]) > STALE and not running():
            out.append(f"the hourly job hasn't run since {max([written, *(r[0] for r in ended[:1])]):%Y-%m-%d %H:%M}")
    for theirs in plugin.each("failing"):
        out += theirs()
    return out + plugin.problems()


def heard() -> list[str]:
    """What another box last said fails there, as the daily copy relays it: the session-start line's last parts."""
    return [x for theirs in plugin.each("heard") for x in theirs()]


def needs_fixing(bad: list[str]) -> str:
    """The one line a session starts with when something of engram's is still broken, on this box or, last, the other
    one: each part on one line, so a git error's own lines and blank ones don't split it."""
    return (f"engram's background jobs need fixing: {'; '.join(' '.join(b.split()) for b in bad)}. `engram capture "
            f"status` and `engram health` say more; tell {config.owner()} in one line.") if bad else ""


READ_WHOLE = "Read engram's output whole, one engram command per Bash call."
HOOK_BUDGET = 9_000  # Claude Code shows a SessionStart hook's output whole only up to 10,000 characters
MORE = "… `engram now` for the rest"


def broken(e: config.ConfigError) -> str:
    """The line a session starts with when a config file can't be used: until it's fixed, engram files nothing from it
    and its searches stop at the same error."""
    try:
        who = config.owner()
    except config.ConfigError:  # the box's own config is the one broken
        who = "the owner"
    return f"engram can't use its config, so nothing is filed or searched through it until that's fixed: {e}. Fix it, and tell {who} in one line."


def fit(picture: str, room: int) -> str:
    """The picture whole if it fits in `room` characters, else cut from its end at a line, ending with MORE."""
    if len(picture) <= room:
        return picture
    cut = picture[:max(room - len(MORE), 0)]
    return cut[:cut.rfind("\n") + 1] + MORE


def last_chat(root: Path, current: str) -> Path | None:
    """The repo's most recent chat file but the one starting (or resuming, or being compacted), by when it was last
    written, read off the folder alone; an excluded chat is never it. None when that one is no session of the owner's
    in the repo: one started elsewhere (a sibling folder named like it, `sessions.started_in`), an agent's
    (`sessions.by_agent`, a delegate's or an executor's in the repo or a worktree of it) or one the sessions state
    skips. Why not the one before it: chat start reads one chat file at most."""
    if not sessions.ROOT.is_dir():
        return None
    name = re.compile(rf"-{re.escape(sessions._dashed(root.name))}(-|$)")
    skip = [current, *config.record(root).sessions.exclude]
    chats = [p for d in sessions.ROOT.iterdir() if d.is_dir() and name.search(d.name) for p in d.glob("*.jsonl")
             if p.stem != current and not any(x and p.stem.startswith(x) for x in skip)]
    p = max(chats, key=lambda p: p.stat().st_mtime_ns, default=None)
    if p is None:
        return None
    with contextlib.closing(sessions._state()) as st:
        skipped = (st.execute("SELECT domain FROM file WHERE path = ?", (str(p),)).fetchone() or ("",))[0] == "skipped"
    s = sessions.parse(p, sessions.ROOT)
    return None if skipped or sessions.by_agent(s) or not sessions.started_in(s, root) else p


def last_session(root: Path, current: str) -> list[str]:
    """What a chat starts with in a repo with notes: where the last session stopped (`notes.stopped`), and, when the
    latest chat isn't filed yet, one line saying so with the command that prints it. Only data on this box is read, and
    of the chat files only that latest one."""
    if not notes.stopping(root):
        return []
    out = [t] if (t := notes.stopped(root, store.Store(root).events())) else []
    if (p := last_chat(root, current)) is not None:
        with contextlib.closing(capture.db()) as c:
            filed = (c.execute("SELECT bytes FROM filed WHERE session = ?", (p.stem,)).fetchone() or (0,))[0]
        if p.stat().st_size > filed:
            at = capture.last_message(p)
            out.append(f"The last session ({p.stem}, last message {at:%Y-%m-%d %H:%M}) isn't saved yet: "
                       f"`engram session {p.stem}` prints it.")
    return out


def anywhere_start(payload: dict) -> str:
    """The session-start check in the owner's own settings, run in every folder: every set-up repo's pieces and the
    box's jobs repaired, with one line only when something still fails (`failing`), here or on the other box
    (`heard`). Silent in a folder whose own
    settings run a set-up repo's check (`setup.hooked`), which says that line itself: one line a session, not two."""
    cwd = payload.get("cwd") or os.environ.get("CLAUDE_PROJECT_DIR")
    if cwd and setup.hooked(Path(cwd)):
        return ""
    try:
        config.get()
    except config.ConfigError as e:  # nothing of engram's runs on this box until it's fixed
        return broken(e)
    return needs_fixing(failing() + heard())


def session_start(payload: dict) -> str:
    """The SessionStart hook: check the install and repair it, saying one line only if something on this box, in any
    area, still fails after that (`failing`), or the other box last said something fails there (`heard`); then, where setup's Bash window is in place, that engram's output fits it whole;
    then, for a record whose entries are read straight from events, where things stand (`engram now`); then, for the
    agent, any weekly-refinement file that won't parse (`engram refine surface`). Only the picture is cut, to what
    HOOK_BUDGET leaves it. A config engram can't use is the one line instead."""
    try:
        found = capture.repo_of(payload.get("cwd") or os.environ.get("CLAUDE_PROJECT_DIR"))
        if not found:
            return ""
        config.get()
        config.record(found[1])
    except config.ConfigError as e:
        return broken(e)
    out = [line] if (line := needs_fixing(failing() + heard())) else []
    if isinstance(w := setup.settings(found[1]).get(setup.WINDOW_KEY), int) and w >= setup.BASH_BUDGET:  # only a window that wide holds a long timeline whole
        out.append(READ_WHOLE)
    with contextlib.suppress(Exception):  # where the last session stopped is a help too, never a block
        out += last_session(found[1], str(payload.get("session_id") or ""))
    picture, after = "", []
    if config.record(found[1]).index.events:
        with contextlib.suppress(Exception):  # the picture is a help; a broken record mustn't block the session
            picture = now_mod.text(found[1], mark_shown=True)
    with contextlib.suppress(Exception):
        after = [t] if (t := refine.surface(found[1])) else []
    if picture:
        out.append(fit(picture, HOOK_BUDGET - sum(len(p) + 2 for p in out + after)))  # each other part and its join
    return "\n\n".join(out + after)
