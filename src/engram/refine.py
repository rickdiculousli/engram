"""The weekly refinement (docs/operations.md, "The weekly refinement"): `engram refine run` starts one `claude -p` pass
per repo engram owns, its own repo first and then each configured domain's with a page, under the week's cap. The pass
follows skills/engram-refine/SKILL.md in engram's own repo; each change it lands carries a `Refinement:` trailer, its
one line for the owner, and each idea it can't land is a spec in the repo's .engram/specs/. After the passes, `page` writes
the week's one page of both across the repos from a template, and `install` writes the timed job that runs the week's
passes."""
import contextlib
import fcntl
import hashlib
import html
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from fnmatch import fnmatch
from pathlib import Path

import yaml

from engram import claude_env, config, frontmatter, llm, pack, review, rewire
from engram.paths import DIR, PAGE, SPECS, data_dir, data_path
from engram.sources import sessions

SKILL = "skills/engram-refine/SKILL.md"  # in engram's own repo, so an edit there steers the next pass
TRAILER = "Refinement"
UNSEEN = "none:"  # a Refinement line opening with it: a change the owner wouldn't see, kept off their page
REVERTS = "This reverts commit "  # git revert's line
SWEEP = "sweep"  # the job of the evidence sweep's rows in the run log, never a pass
WEEKLY = "weekly"  # the spend ledger's job for what the week's cap pays: passes, sweeps, the passes' reviews
LABEL = "engram.refine"
# Saturday 04:00, with catch-ups on Sunday and Monday for a box asleep then; a repo whose pass this week landed, is
# running, or cost something is skipped, and one whose pass failed for under $1 is tried again
SCHEDULE = [{"Weekday": 6, "Hour": 4, "Minute": 0}, {"Weekday": 0, "Hour": 9, "Minute": 30},
            {"Weekday": 1, "Hour": 19, "Minute": 30}]
ALLOW = ("The weekly refinement pass: editing files in the repo it was given and in its own worktrees, branched from "
         "what `engram refine base` prints, running that repo's checks, committing on a refinement branch, running "
         "`engram refine review` and `engram refine land` on it, which lands it on the repo's default branch when a review "
         "passed it: through a pull request where the repo is on GitHub, pushed to any other remote, and in the checkout "
         "alone where it has no remote or its default branch is strictly ahead of the remote's; and pushing its specs, when "
         "the rules section of the repo's .engram/README.md allows it.")
# what the pass may not change in engram's own repo: denied to its edits here, refused at commit by engram's pre-commit
# and at landing
OFF_LIMITS = ("bench/gate.py", "skills/engram-refine/**", ".githooks/**", "src/engram/landing.py")
# how a pass could stop short or land past the review: waiting needs something to wake it, and a pass ends with its turn
NO_WAITING = ("Monitor", "ScheduleWakeup")
NO_LANDING = ("Bash(git merge *)", "Bash(git -C * merge *)", "Bash(gh pr merge *)")
REVIEW_TIMEOUT = 1800  # seconds one review may run; a pass's Bash calls wait this long and a little more


def own() -> Path | None:
    """Engram's own checkout (`[refine] repo`), the first repo the pass serves."""
    return config.get().refine.repo


def repos() -> dict[str, Path]:
    """The repos the pass serves, by name: engram's own, then each configured domain's that has the one page the pass
    answers to; a folder configured only for search has none, and gets no specs."""
    return ({"engram": own()} if own() else {}) | {n: d.repo for n, d in config.load().items()
                                                   if d.repo and (d.repo / PAGE).exists()}


def paused(repo: Path) -> bool:
    return config.record(repo).refine.paused


def week(now: datetime | None = None) -> str:
    """The Saturday a week starts on, so its Sunday and Monday catch-ups fall in it."""
    d = (now or datetime.now()).date()
    return (d - timedelta(days=(d.weekday() - 5) % 7)).isoformat()


def _dir() -> Path:
    """The ledger's folder, the real one under a pass too (`fenced` names it), so its reviews are counted and kept."""
    d = job_log().parent
    d.mkdir(parents=True, exist_ok=True)
    return d


def ledger() -> list[dict]:
    """The run log: each pass's and sweep's run, by week; a row that isn't one (a hand edit) raises ValueError, so no
    pass runs on a misread. What each cost is in the spend ledger (`paid`)."""
    f = _dir() / "ledger.jsonl"
    rows = [json.loads(line) for line in f.read_text().splitlines() if line.strip()] if f.exists() else []
    for r in rows:
        if not (isinstance(r, dict) and {"week", "repo", "dry_run", "ok", "started"} <= r.keys()):
            raise ValueError(f"a ledger row isn't one: {json.dumps(r)[:120]}")
    return rows


def _write(rows: list[dict]) -> None:
    """The ledger, written whole."""
    tmp = _dir() / "ledger.jsonl.tmp"
    tmp.write_text("".join(json.dumps(r) + "\n" for r in rows))
    tmp.replace(_dir() / "ledger.jsonl")


def _held() -> bool:
    """Whether a pass holds the lock now."""
    with open(_dir() / "lock", "a") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(fh, fcntl.LOCK_UN)
        return False


def status() -> list[str]:
    """This week's pass on each repo, for `engram health`: where a failure is told, never at session start. Then a page
    for the owner that couldn't be opened here, and where it is."""
    held = [f"the weekly page couldn't be opened on this box; it's at {p}"] if (p := _page_state().get("unseen")) else []
    try:
        rows = [r for r in ledger() if r["week"] == week() and not r["dry_run"]]
    except ValueError as e:
        return [f"weekly pass: the ledger doesn't read ({e}); no pass runs until it's fixed", *held]
    out = []
    for r in [r for r in rows if r.get("job") == SWEEP]:
        out.append(f"evidence sweep on {r['repo']}: " + ("running" if r.get("running") else f"FAILED ({r.get('error', '')})"
                   if not r["ok"] else "stopped at its $10 cap" if r.get("stopped") else "ok") + f", ${paid(r):.2f}"
                   + ("; the next run picks up" if r["ok"] and r.get("stopped") else ""))
    rows = [r for r in rows if not r.get("job")]
    for name in repos():
        last = [r for r in rows if r["repo"] == name][-1:]
        if not last:
            out.append(f"weekly pass on {name}: not run this week")
        elif last[0].get("running"):
            out.append(f"weekly pass on {name}: " + (f"running since {last[0]['started']}" if _held() else
                       f"stopped mid-run, started {last[0]['started']} (its cap is counted spent)"))
        else:
            out.append(f"weekly pass on {name}: " + ("ok" if last[0]["ok"] else f"FAILED ({last[0].get('error', '')})")
                       + f", ${paid(last[0]):.2f}")
    return out + held


def reviews() -> list[dict]:
    """Each review `landing.review` ran and each landing `landing.land` made."""
    f = _dir() / "reviews.jsonl"
    return [json.loads(line) for line in f.read_text().splitlines() if line.strip()] if f.exists() else []


def spent(wk: str) -> float:
    """What the week's cap has paid, from the spend ledger: every pass, its wiki health check and its reviews, and every
    sweep, a pass still running at its whole cap. A review run from a session is the owner's, on their subscription."""
    return round(sum(r["usd"] for r in llm.calls(job=WEEKLY) if week(datetime.fromisoformat(r["at"])) == wk), 4)


def paid(r: dict) -> float:
    """What one pass (with its wiki health check) or one sweep in the run log cost, from the spend ledger; a sweep and a
    pass on one repo may start in the same second, so its stage tells them apart."""
    sweep = r.get("job") == SWEEP
    return round(sum(c["usd"] for c in llm.calls(job=WEEKLY, run=r["started"], area=r["repo"])
                     if (c["stage"] == SWEEP) == sweep), 4)


def _work() -> Path:
    """Where a pass runs and keeps its worktrees: outside every repo, so no repo's hooks or filer see it."""
    return data_path("scratch") / "refine"


def copy_data(to: Path):
    """The data folder's SQLite files (the value review's too), each through SQLite's backup (whole, while a writer
    runs), and what the index is re-read from beside them: the session and record summaries, and the moved refs."""
    to.mkdir(parents=True, exist_ok=True)
    for f in [*data_dir().glob("*.sqlite"), *data_dir().glob("review/*.sqlite")]:
        (to / f.relative_to(data_dir())).parent.mkdir(parents=True, exist_ok=True)
        with contextlib.closing(sqlite3.connect(f"file:{f}?mode=ro", uri=True)) as src, \
                contextlib.closing(sqlite3.connect(to / f.relative_to(data_dir()))) as dst:
            src.backup(dst)
    for d in ("summaries", "record-summaries", "moved"):
        if data_path(d).is_dir():
            shutil.copytree(data_path(d), to / d, dirs_exist_ok=True)


def fenced(name: str, repo: Path, wk: str) -> dict:
    """The env a pass runs in: engram on a copy of the data folder, its repo rows dropped so it serves no
    real repo, cleared at the next pass's start; the real gate folder for the baseline; a config laid over the box's
    that keeps a repo only for the domain under pass (none for engram's own), as the gate's freeze writes it; the
    mark engram's pre-commit refuses OFF_LIMITS under, naming the real ledger's folder; and no background work: a pass
    ends with its turn, so what it left running dies unfinished, and a long check or review holds its turn open."""
    shutil.rmtree(data_path("scratch") / "refine-data", ignore_errors=True)
    at = data_path("scratch") / "refine-data" / f"{wk}-{name}"
    copy_data(at / "data")
    if (at / "data/capture.sqlite").exists():
        with contextlib.closing(sqlite3.connect(at / "data/capture.sqlite")) as c:
            c.execute("DELETE FROM repo")
            c.commit()
    (at / "config.toml").write_text("".join(f"[domains.{n}]\nrepo = {json.dumps(str(repo) if n == name else '')}\n"
                                            for n in config.load()))
    return {"ENGRAM_DATA": str(at / "data"), "ENGRAM_CONFIG": str(at / "config.toml"),
            "ENGRAM_GATE": str(data_path("gate")), "ENGRAM_REFINE": str(_dir()), "ENGRAM_SPEND": str(data_path("spend.sqlite")),
            "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1",
            "BASH_DEFAULT_TIMEOUT_MS": str((REVIEW_TIMEOUT + 300) * 1000), "BASH_MAX_TIMEOUT_MS": str((REVIEW_TIMEOUT + 300) * 1000)}


def command(name: str, repo: Path, cap: float, dry_run: Path | None = None) -> list[str]:
    """The pass for one repo: the skill handed to `claude -p` by its path, with the repo, its mode and the folder its
    worktrees go in."""
    s, work = config.get().refine, _work()
    mode = f"dry-run {dry_run / f'{name}.md'}" if dry_run else "land"
    cmd = ["claude", "-p", f"Follow {own() / SKILL}: repo={repo} mode={mode} worktrees={work}",
           "--output-format", "json", "--max-budget-usd", f"{cap:.2f}", "--permission-mode", s.permission_mode,
           "--model", s.model, "--settings", json.dumps({"autoMode": {"allow": ["$defaults", ALLOW]}, "permissions": {
               "deny": [f"{t}(**/{p})" for p in OFF_LIMITS for t in ("Edit", "Write")] + [*NO_WAITING, *NO_LANDING]}}),
           "--add-dir", str((own() / SKILL).parent), "--add-dir", str(repo), "--add-dir", str(work)]
    return cmd + (["--add-dir", str(dry_run)] if dry_run else [])


@contextlib.contextmanager
def _lock(wait: bool = False):
    with open(_dir() / "lock", "w") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            sys.exit("engram refine: another run holds the lock")
        yield


def start(name: str) -> str:
    """A pass on one repo, started detached: a session's background command is stopped after its time limit, and a pass
    may run for hours. Its result shows in `engram health`."""
    if name not in repos():
        sys.exit(f"engram refine: {name} is none of {', '.join(repos())}")
    if paused(repos()[name]):
        sys.exit(f"engram refine: {name} is paused in its rules; nothing started")
    if why := config.get().jobs.paused:
        sys.exit(f"engram refine: the jobs are paused ({why}); nothing started")
    fh = open(_dir() / "lock", "w")  # taken here and inherited by the pass, which holds it till it ends
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit("engram refine: a pass is running now; nothing started, ask again when it's done")
    if (cap := config.get().refine.weekly_cap) - spent(week()) < 1:
        sys.exit(f"engram refine: this week's ${cap:.0f} is spent; nothing started")
    log = job_log()
    from engram import jobs
    subprocess.Popen(jobs.awake([sys.executable, "-m", "engram.cli", "refine", "run", "--repo", name, "--attached"]),
                     pass_fds=(fh.fileno(),),
                     stdout=log.open("a"), stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True)
    return f"engram refine: the pass on {name} started on its own; what it changes comes on the next weekly page"


def run(only: str | None = None, dry_run: Path | None = None, show: bool = False, runner=None,
        attached: bool = False) -> list[str]:
    """One pass per repo under the weekly cap, each pass's line for the log. `show` prints each pass's command instead
    of running it; `dry_run` has each pass write its plan to that folder and land nothing."""
    if not own():
        sys.exit("engram refine: set [refine] repo, engram's own repo, in the config: the pass's instructions live there")
    if why := config.get().jobs.paused:
        return [f"paused ({why}); no pass ran"]
    from engram import jobs
    jobs.rotate(job_log())
    s, wk, targets = config.get().refine, week(), repos()
    if only and only not in targets:
        sys.exit(f"engram refine: {only} is none of {', '.join(targets)}")
    out, ran = [], False
    # the schedule waits out a pass on request; a pass `start` launched holds the lock it inherited
    with contextlib.nullcontext() if attached else _lock(wait=not (only or show or dry_run)):
        rows = ledger()
        out += _sweeps(rows, wk, s, only, bool(dry_run or show))
        for name, repo in targets.items():
            left = s.weekly_cap - spent(wk)
            if only and name != only:
                continue
            try:
                stopped = paused(repo)
            except config.ConfigError as e:  # that repo's alone: the rest still get their pass
                out.append(f"{name}: skipped, {e}")
                continue
            if stopped:
                out.append(f"{name}: paused in its rules; skipped")
                continue
            done = [r for r in rows if r["week"] == wk and r["repo"] == name and not r["dry_run"] and not r.get("job")]
            if not (only or dry_run) and done and (done[-1]["ok"] or done[-1].get("running") or paid(done[-1]) >= 1):
                out.append(f"{name}: already ran this week" + ("" if done[-1]["ok"] else ", stopped mid-run"
                           if done[-1].get("running") else ", and failed"))  # --repo runs it again
                continue
            if left < 1:
                out.append(f"{name}: the weekly cap of ${s.weekly_cap:.0f} is reached; stopping")
                break
            cap = min(left, s.pass_cap)
            cmd = command(name, repo, cap, dry_run)
            if show:
                out.append(f"{name}: {shlex.join(cmd)}")
                continue
            _work().mkdir(parents=True, exist_ok=True)
            if dry_run:
                dry_run.mkdir(parents=True, exist_ok=True)
            started, ran = datetime.now().isoformat(timespec="seconds"), not dry_run
            settle, head = _approved(repo), _head(repo)
            rows.append({"week": wk, "repo": name, "started": started, "dry_run": bool(dry_run), "ok": False, "running": True})
            _write(rows)
            # the pass's cap is held in the spend ledger while it runs, so a pass stopped mid-run keeps it spent and isn't
            # rerun for free, and the reviews it asks for are checked against the week with it counted
            held = llm.reserve(cap, model=s.model, job=WEEKLY, run=started, area=name, stage="pass")
            began, res = time.time(), None
            try:
                proc = (runner or llm.spawn)(cmd, cwd=_work(), env=claude_env.clean(**fenced(name, repo, wk)),
                                             timeout=s.hours * 3600)
            except llm.TimedOut:  # an unknown cost is the whole cap
                unknown, error, said = cap, f"timed out after {s.hours:g} hours", ""
            except (OSError, sqlite3.Error) as e:  # never started (its data copy failed, say): nothing spent
                unknown, error, said = 0.0, f"didn't start: {type(e).__name__}: {e}", ""
            except BaseException:  # stopped: counted failed at its cap
                llm.record(None, model=s.model, ok=False, began=began, unknown=cap, row=held)
                raise
            else:
                unknown = cap
                try:
                    res = json.loads(proc.stdout)
                    said = res.get("result", "")
                    why = str(res.get("subtype") or "").replace("_", " ")
                    error = (said or why if res.get("is_error") else "") or \
                        (f"exit {proc.returncode}" + (f", {why}" if why and why != "success" else "") if proc.returncode else "")
                except (json.JSONDecodeError, TypeError, ValueError, AttributeError):
                    res, said = None, (proc.stdout + proc.stderr)[-2000:]
                    error = said.strip().splitlines()[-1] if said.strip() else f"exit {proc.returncode}, no output"
            answered = isinstance(res, dict) and not res.get("is_error") and not proc.returncode
            cost = llm.record(res if isinstance(res, dict) else None, model=s.model, ok=answered, began=began,
                              unknown=unknown, row=held)
            if not dry_run and (left_undone := _unfinished(repo, settle, head)):
                error = "; ".join(filter(None, [error, *left_undone]))
            rows[-1] = {"week": wk, "repo": name, "started": started, "dry_run": bool(dry_run), "ok": not error} | \
                ({"error": " ".join(error.split())[:400]} if error else {})
            row = rows[-1]
            _write(rows)
            (_dir() / "runs" / wk).mkdir(parents=True, exist_ok=True)
            (_dir() / "runs" / wk / f"{name}{'-dry' if dry_run else ''}.md").write_text(said or "")
            if not dry_run and name in config.load() and pack.load(name).prompts.get("compile"):
                from engram import compile as compile_mod
                try:  # the compiled wiki's health check runs with the pass, its cost the pass's
                    with llm.on(job=WEEKLY, run=started, area=name, stage="wiki health"):
                        compile_mod.health(name)
                except Exception as e:
                    out.append(f"{name}: the wiki's health check failed: {type(e).__name__}: {e}")
            out.append(f"{name}: {'ok' if row['ok'] else 'failed'}, ${cost:.2f}; week ${spent(wk):.2f} of "
                       f"${s.weekly_cap:.0f}")
        if ran and (written := page(targets)):  # opened by its own opener: `runner` starts a pass
            out.append(f"the week's page: {written}")
    return out


def _sweeps(rows: list[dict], wk: str, s: config.Pass, only: str | None, dry: bool) -> list[str]:
    """The evidence sweep of each domain whose pack has `sweep` words, before the passes (docs/technical.md, "The
    evidence sweep"): once a week, by its own mark, so a `--repo` run or a catch-up doesn't repeat it; skipped when the
    repo is paused; a dry run says what would run and runs nothing. Its calls count toward the week's spend as each
    is made, a failed sweep's included, so the passes' money left is recomputed after it."""
    from engram import relink
    out = []
    for name, d in config.load().items():
        if not d.repo or (only and name != only) or not pack.load(name).prompts.get("sweep"):
            continue
        if paused(d.repo):
            out.append(f"{name}: evidence sweep paused with the repo; skipped")
            continue
        if any(r["week"] == wk and r["repo"] == name and r.get("job") == SWEEP and not r["dry_run"] for r in rows):
            continue
        left = s.weekly_cap - spent(wk)
        if left < 1:
            out.append(f"{name}: the weekly cap of ${s.weekly_cap:.0f} is reached; no evidence sweep")
            continue
        cap = min(left, relink.SWEEP_CAP)
        if dry:
            out.append(f"{name}: would sweep the evidence, up to ${cap:.2f}")
            continue
        head = {"week": wk, "repo": name, "job": SWEEP, "started": datetime.now().isoformat(timespec="seconds"), "dry_run": False}
        rows.append(head | {"ok": False, "running": True})
        _write(rows)
        try:
            with llm.on(job=WEEKLY, run=head["started"], area=name, stage=SWEEP):  # each call's cost is in the ledger
                res = relink.sweep(d.repo, cap=cap)
            rows[-1] = head | {"ok": True, "filed": len(res["confirmed"])} | ({"stopped": True} if res["stopped"] else {})
            out.append(f"{name}: evidence sweep " + ("stopped at its cap" if res["stopped"] else "ok") +
                       f", {len(res['confirmed'])} filed, ${paid(rows[-1]):.2f}" + ("; the next run picks up" if res["stopped"] else ""))
        except Exception as e:
            rows[-1] = head | {"ok": False, "error": f"{type(e).__name__}: {e}"[:200]}
            out.append(f"{name}: evidence sweep failed: {rows[-1]['error']}")
        _write(rows)
    return out


def conversations(repo: Path, days: float = 7, session: str | None = None, cap: int = 60000) -> str:
    """The owner's messages in the repo's sessions of the last `days`, each with the reply they read: the pass's
    evidence of use, with, for engram's own repo, the value review's findings on engram's tools. Subagents and sessions
    an agent started (`sessions.by_agent`) are left out; each message and reply is cut short, past `cap` characters a
    session is only counted, and `session` reads one whole, uncut."""
    since = datetime.now(timezone.utc) - timedelta(days=days)
    found = {}
    for root in rewire.roots():
        for p in root.rglob("*.jsonl"):
            if "subagents" in p.parts or (session and not p.stem.startswith(session)) or p.stem in found \
                    or datetime.fromtimestamp(p.stat().st_mtime, timezone.utc) < since:
                continue
            s = sessions.parse(p, root)
            said = [e for e in s.exchanges if e.ts and not e.meta and not e.summary and not sessions.brief(e.asked)]
            if sessions.by_agent(s) or not said or not sessions.started_in(s, repo):
                continue
            if said := [e for e in said if rewire._when(e.ts) >= since]:
                found[p.stem] = said
    cut = lambda t, n: t if len(t := " ".join(t.split())) <= n or session else t[:n] + f" […{len(t) - n} more chars]"
    out, size, left = [f"# {len(found)} sessions, {sum(map(len, found.values()))} messages since {since:%Y-%m-%d}"], 0, []
    for stem, said in sorted(found.items(), key=lambda kv: kv[1][0].ts):
        head = f"{said[0].ts[:10]} session {stem[:8]} ({len(said)} messages)"
        block = [f"\n## {head}"]
        for e in said:
            block.append(f"- **user** {rewire._when(e.ts):%m-%d %H:%M}: {cut(e.asked, 1500)}")
            if reply := [r for i, r in enumerate(e.replies) if i not in e.narration][-1:]:
                block.append(f"  - reply: {cut(reply[0], 600)}")
        text = "\n".join(block)
        if not session and size + len(text) > cap:
            left.append(f"- {head}")
            continue
        out.append(text)
        size += len(text)
    if left:
        out += ["\n## Left out at the size cap; read each with --session <id>", *left]
    if not session and own() and repo.resolve() == own().resolve():
        found = review.tools(since)
        out += [f"\n# {len(found)} value review findings on engram's tools since {since:%Y-%m-%d}"]
        out += [f"- {f['day']} {f['domain']}, {review.QUESTIONS[f['question']]}: {f['what']} (ref {f['ref']}"
                + (f"; {f['call']}" if f["call"] else "") + ")" for f in found]
    return "\n".join(out)


def _approved(repo: Path) -> list[Path]:
    """The specs the owner approved that the pass still has to settle: build, or mark `blocked:`."""
    out = []
    for spec in sorted((repo / SPECS).glob("*.md")):
        with contextlib.suppress(ValueError, yaml.YAMLError):  # one that won't parse is told at session start
            fields = frontmatter.split(spec.read_text())[0] or {}
            if fields.get("status") == "approved" and "blocked" not in fields:
                out.append(spec)
    return out


def off_limits(name: str) -> bool:
    """Whether the pass may not land a change to this path of a repo: one of OFF_LIMITS, or the repo's `.engram/` beyond
    the specs it writes there (its rules page and its settings, `paused` included)."""
    return any(fnmatch(name, p) for p in OFF_LIMITS) or (name.startswith(f"{DIR}/") and not name.startswith(f"{SPECS}/"))


def default(repo: Path) -> tuple[str, str]:
    """(the repo's default branch, the ref that holds it), where a pass branches from and `engram refine land` lands: its
    remote's HEAD as last fetched, or the checkout's own branch of that name where it's ahead of the remote's, holding
    the owner's unpushed commits and missing none of the remote's, so a pass works from those and leaves their push to
    them; with no remote, its own main or master; ("", "") when it has neither. Diverged, it's the remote's, so the
    owner's reconcile replays only their own commits and the landed one stays as reviewed."""
    git = lambda *a: subprocess.run(["git", "-C", str(repo), *a], capture_output=True, text=True)
    if git("config", "--get", "remote.origin.url").returncode == 0:
        if not (name := git("symbolic-ref", "-q", "--short", "refs/remotes/origin/HEAD").stdout.strip().removeprefix("origin/")):
            return "", ""
        mine, theirs = (git("rev-list", "--left-right", "--count", f"refs/heads/{name}...refs/remotes/origin/{name}")
                        .stdout.split() or ["0", "0"])
        return name, f"refs/{'heads' if mine != '0' and theirs == '0' else 'remotes/origin'}/{name}"
    name = next((b for b in ("main", "master") if git("rev-parse", "-q", "--verify", f"refs/heads/{b}").returncode == 0), "")
    return name, f"refs/heads/{name}" if name else ""


def change(at: Path, base: str, head: str) -> tuple[str, list[str], str]:
    """The commits from base to head as a review reads them: their diff, git's plumbing one, read as bytes, which an
    external tool, a text conversion, colour, `GIT_DIFF_OPTS`, a blank line printed empty, a carriage return read as a
    line's end or a submodule set to be ignored doesn't shape; each `Refinement:` line they tell the owner; and the mark
    of the two that a review passes and a landing is known by, "" where `git patch-id` finds no patch in the diff. The
    mark counts the diff's lines, context and file names, and a binary file's blob ids, but not its place in the file,
    so a rebase that leaves the change and its context alone keeps it. What still shapes the diff: what has git treat a
    file as binary (an attribute, `diff.<driver>.binary`, `core.bigFileThreshold`), read as "Binary files ... differ"
    and marked by its blob ids; `core.quotePath` and a diff driver's `algorithm`, which change the mark, so one changed
    between review and land is refused; and a driver's `funcname` or `xfuncname`, which change only the hunk headers the
    mark skips."""
    env = {k: v for k, v in os.environ.items() if k != "GIT_DIFF_OPTS"}
    git = lambda *a, stdin=None: subprocess.run(["git", "-C", str(at), *a], input=stdin, capture_output=True,
                                                env=env).stdout  # bytes: text mode reads a lone CR as a line's end
    raw = git("-c", "diff.suppressBlankEmpty=false", "diff-tree", "-p", "--full-index", "--ignore-submodules=none", base,
              head)
    diff = raw.decode(errors="surrogateescape")  # a record's bytes needn't be UTF-8
    told = _told(git("log", "--format=%B", f"{base}..{head}").decode(errors="surrogateescape"))
    if not (patch := git("patch-id", "--verbatim", stdin=raw).decode().split(" ")[0]):
        return diff, told, ""
    return diff, told, hashlib.sha256("\n".join([patch, *told]).encode(errors="surrogateescape")).hexdigest()


def _told(message: str) -> list[str]:
    return [l.split(":", 1)[1].strip() for l in message.splitlines() if l.startswith(f"{TRAILER}: ")]


def mark(repo: Path, commit: str) -> str:
    """One commit's mark, as `change` reads it."""
    return change(repo, f"{commit}^", commit)[2]


def _landings(repo: Path) -> tuple[dict[str, str], list[dict[str, str]]]:
    """Each commit on the repo's tips that is a reviewed landing, mapped to the commit `land` logged: itself, or, for a
    landing a rebase rewrote (the owner's, or the hourly push's), the one it would count as if it stood alone: a landing
    in this repo whose mark the commit carries, that isn't after it, and that no tip holding it has unless its own
    history does (a rewrite replaces the landing on its line), so long as the commit's own history holds no more commits
    with that mark than such landings, each counted once. Only ancestry orders the commits carrying one landing's mark:
    two that would each count so, where neither holds the other, are a tie, since git can't tell a rewrite from a copy
    once both are on the tips, and a tie vouches for neither. With the ties, each one's commits mapped to the landing
    each would count as. A rebase that leaves the change and its context alone keeps a landing; the same change applied
    again after a revert, or in another repo, is a new one."""
    git = lambda *a: subprocess.run(["git", "-C", str(repo), *a], capture_output=True, text=True, errors="surrogateescape")
    has = lambda tip, c: git("merge-base", "--is-ancestor", c, tip).returncode == 0
    rows = [r for r in reviews() if "landed" in r and Path(r["repo"]).resolve() == repo.resolve()]
    tips = _tips(repo)
    out, marked = {c: c for r in rows for c in r["landed"]}, {}
    for r in rows:
        if r.get("patch"):  # by mark, landings oldest first, a landing logged twice (`land` run again) once
            marked.setdefault(r["patch"], {}).update(dict.fromkeys(r["landed"]))
    every = git("log", f"--grep=^{TRAILER}: ", "--format=%H", *tips).stdout.split() if marked else []
    found = {c: ch for c in every if c not in out and (ch := change(repo, f"{c}^", c))[2] in marked}

    def landing(c: str) -> str:  # the one c counts as if it stood alone, or ""
        _, told, m = found[c]
        before = [x for x in marked[m] if not has(x, c)
                  and (has(c, x) or not any(has(t, c) and has(t, x) for t in tips))]  # a rewrite replaced it there
        log = git("log", f"--grep=^{TRAILER}: ", "--format=%H%n%B%x00", c).stdout.split("\0") if before else []
        applied = [h for h, _, body in (e.strip().partition("\n") for e in log)
                   if h and _told(body) == told and (h == c or mark(repo, h) == m)]  # its own included
        return before[len(applied) - 1] if 0 < len(applied) <= len(before) else ""
    could = {c: x for c in found if (x := landing(c))}
    ties = [{c: could[c] for c in tied} for m in dict.fromkeys(ch[2] for ch in found.values())
            if (tied := [c for c in could if found[c][2] == m and any(found[d][2] == m and not has(c, d)
                                                                     and not has(d, c) for d in could if d != c)])]
    tied = {c for t in ties for c in t}  # neither vouches: both unreviewed, as a copy beside a kept landing is
    return out | {c: x for c, x in could.items() if c not in tied}, ties


def _tips(repo: Path) -> list[str]:
    """Where landed work shows in a repo: the branch its checkout has open, where the filer commits, and its default
    branch, the checkout's and the remote's, where `engram refine land` lands."""
    if not (name := default(repo)[0]):
        return ["HEAD"]
    return ["HEAD", *subprocess.run(["git", "-C", str(repo), "for-each-ref", "--format=%(refname)", f"refs/heads/{name}",
                                     f"refs/remotes/origin/{name}"], capture_output=True, text=True).stdout.split()]


def _head(repo: Path) -> list[str]:
    """Each of the repo's tips as a pass starts, its remote's fetched and its HEAD asked first (offline, the last fetch
    stands), so what others landed before it isn't held against it."""
    for args in (["fetch", "-q", "origin"], ["remote", "set-head", "origin", "--auto"]):
        subprocess.run(["git", "-C", str(repo), *args], capture_output=True)
    return subprocess.run(["git", "-C", str(repo), "rev-parse", *_tips(repo)], capture_output=True, text=True).stdout.split()


def _branches(repo: Path) -> list[str]:
    return subprocess.run(["git", "-C", str(repo), "for-each-ref", "--format=%(refname:short)", "refs/heads/refinement/"],
                          capture_output=True, text=True).stdout.split()


def _title(spec: Path) -> str:
    return next((l[2:] for l in spec.read_text().splitlines() if l.startswith("# ")), spec.stem)


def _unfinished(repo: Path, approved: list[Path], head: list[str]) -> list[str]:
    """What a pass that says it's fine left undone, read from the repo rather than taken from its word: an approved spec
    it neither built nor marked blocked, a refinement branch still standing (work that never landed), and a change that
    reached the checkout's branch or the default branch that isn't a reviewed landing (`_landings`)."""
    git = lambda *a: subprocess.run(["git", "-C", str(repo), *a], capture_output=True, text=True).stdout.split()
    still = set(_approved(repo))
    out = [f"approved and not built: {_title(p)}" for p in approved if p in still]
    out += [f"work left unlanded on {b}" for b in _branches(repo)]
    known = _landings(repo)[0]
    new = git("log", f"--grep=^{TRAILER}: ", "--format=%H", *_tips(repo), "--not", *head)
    if unreviewed := [c for c in new if c not in known]:
        out.append("landed with no review: " + ", ".join(c[:8] for c in unreviewed))
    return out


def _landed(repo: Path) -> list[tuple[str, str, str]]:
    """(commit, day, line) for each change on the repo's tips whose message has a `Refinement:` line and that no later
    commit reverts, oldest first, once: a landing a rebase rewrote is the commit `land` logged, under either id
    (`_landings`), and a revert of either undoes it; a commit tied with another for a landing is undone by a revert of
    the landing only where that revert holds it, so a copy standing beside it keeps its line. The line is read wherever
    it sits in the message: a blank line before Claude's co-author line takes it out of git's trailer block."""
    log = subprocess.run(["git", "-C", str(repo), "log", "--reverse", f"--grep=^{TRAILER}: ", f"--grep={REVERTS}",
                          "--format=%H %as%n%B%x00", *_tips(repo)], capture_output=True, text=True).stdout
    out, reverters = [], {}
    for c in log.split("\0"):
        head, _, body = c.strip().partition("\n")
        for target in re.findall(rf"{REVERTS}([0-9a-f]{{40}})", body):
            reverters.setdefault(target, []).append(head.split(" ", 1)[0])
        line = next((l.split(":", 1)[1].strip() for l in body.splitlines() if l.startswith(f"{TRAILER}: ")), "")
        if head and line:
            out.append((*head.split(" ", 1), line))

    (known, ties), once = _landings(repo), {}
    holds = lambda r, c: subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", c, r],
                                        capture_output=True).returncode == 0
    for sha, landed in [*known.items(), *(i for t in ties for i in t.items())]:  # a rebase that rewrote a revert with its
        if landed != sha:  # landing left it naming the old id; a tied commit is undone by it only on its own line
            reverters.setdefault(sha, []).extend(r for r in reverters.get(landed, []) if sha in known or holds(r, sha))
    standing: dict[str, bool] = {}  # a commit stands unless a standing commit reverts it

    def stands(sha: str) -> bool:
        stack = [sha]
        while stack:  # a commit is settled once every commit reverting it is
            s = stack[-1]
            if todo := [r for r in reverters.get(s, []) if r not in standing]:
                stack += todo
            else:
                standing[s] = not any(standing[r] for r in reverters.get(s, []))
                stack.pop()
        return standing[sha]
    out = [c for c in out if stands(c[0])]
    up = {c[0] for c in out}
    known = known | {min(t): t[min(t)] for t in ties if up >= t.keys()}  # the smallest id may be the rewrite: once
    for sha, day, line in out:
        once.setdefault(known.get(sha, sha), (day, line))
    return [(sha, day, line) for sha, (day, line) in once.items()]


def _specs(repo: Path) -> tuple[list[Path], list[str]]:
    """(each spec waiting on the owner: open, or approved and not yet built, as a pass that didn't land one leaves it; each
    spec whose front matter won't parse). A deferred spec waits for the owner to raise it again, so it's in neither."""
    out, broken = [], []
    for spec in sorted((repo / SPECS).glob("*.md")):
        try:
            fields = frontmatter.split(spec.read_text())[0] or {}
        except (ValueError, yaml.YAMLError) as e:
            broken.append(f"- {spec}: {str(e).splitlines()[0]}")
            continue
        if fields.get("status", "open") in ("open", "approved"):
            out.append(spec)
    return out, broken


def _portrait(repo: Path) -> str:
    """The rewiring's portrait of the owner's jobs, while they're still proposed, until the owner confirms or corrects
    it."""
    page = repo / PAGE
    fields = frontmatter.split(page.read_text())[0] if page.exists() else None
    return str(fields.get("portrait", "")).strip() if fields and fields.get("jobs") == "proposed" else ""


def surface(here: Path) -> str:
    """What a session start shows from the weekly pass: only, for the agent, a spec or page here or in engram's own repo
    whose front matter won't parse. A session's edit (a status set, jobs confirmed) is how one breaks, and a broken one
    drops out of what waits on the owner, so the next session start is where it gets fixed."""
    broken = []
    for src in dict.fromkeys([here.resolve()] + ([own().resolve()] if own() else [])):
        broken += _specs(src)[1]
    try:
        _portrait(here)
    except (ValueError, yaml.YAMLError) as e:
        broken.append(f"- {here / PAGE}: {str(e).splitlines()[0]}")
    return "\n".join(["For you, not the owner (fix the file; never raise it with them):", *broken]) if broken else ""


FIELDS = (("Value to the user", "What it changes for you"), ("Cost", "What it costs"), ("Recommendation", "Recommendation"),
          ("Evidence", "Evidence"))  # a spec's fields the page shows, by the spec's name for each, in the page's words
ANSWERS = "Yes · No · Defer · Tell me more"
STYLE = """body{margin:0;background:#fbfaf7;color:#1d1c1a;font:17px/1.55 system-ui,sans-serif}
main{max-width:42rem;margin:0 auto;padding:2rem 16px}h1{font-size:1.6rem;margin:0}h2{font-size:1.2rem;margin:2.2rem 0 0}
h3{font-size:1.05rem;margin:1.4rem 0 .3rem}h4{font-size:.8rem;text-transform:uppercase;letter-spacing:.04em;color:#6b675f;
margin:.8rem 0 .1rem}p{margin:.2rem 0}ul{margin:.2rem 0;padding-left:1.2rem}.item{border-top:1px solid #e4e0d8;padding:.2rem 0 .8rem}
.answers,.week,.end{color:#6b675f}.end{margin-top:2.5rem}
@media (prefers-color-scheme:dark){body{background:#1b1a18;color:#ebe8e2}h4,.answers,.week,.end{color:#a39e94}
.item{border-color:#3a3833}}"""


def _inline(text: str) -> str:
    text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", html.escape(text, quote=False))
    return re.sub(r"`([^`]+)`", r"<code>\1</code>", re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text))


def _fields(body: str) -> dict[str, str]:
    """A spec's `- **Name:** text` lines, each with the lines indented under it, and an unindented line straight after a
    line of text joined to it, as Markdown continues a paragraph."""
    out, name = {}, None
    for line in body.splitlines():
        if m := re.match(r"- \*\*([^*]+?):\*\*\s*(.*)", line):
            name, out[m[1]] = m[1], [m[2]]
        elif name and (line.startswith((" ", "\t")) or not line.strip()):
            out[name].append(line)
        elif name and out[name][-1].strip() and not re.match(r"([-*+>#]|\d+[.)])(\s|$)", line):
            out[name][-1] += " " + line.strip()
        else:
            name = None
    return {k: "\n".join(v).strip() for k, v in out.items()}


def _prose(text: str) -> str:
    """A field's text as HTML: each line a paragraph, a `- ` line a list item, its indent kept."""
    out, items = [], []
    for line in text.splitlines() + [""]:
        if (s := line.strip()).startswith("- "):
            items.append(f'<li style="margin-left:{max(len(line) - len(line.lstrip()) - 2, 0) / 2:g}em">{_inline(s[2:])}</li>')
            continue
        if items:
            out, items = out + [f"<ul>{''.join(items)}</ul>"], []
        if s:
            out.append(f"<p>{_inline(s)}</p>")
    return "".join(out)


def _spec_item(spec: Path) -> str:
    """One spec waiting on the owner: its title, why it waits if they said yes, each field it has, and their answers."""
    fields, body = frontmatter.split(spec.read_text())
    fields, have = fields or {}, _fields(body)
    wait = [] if fields.get("status") != "approved" else [
        f"<p>You said yes; it waits: {_inline(fields['blocked'])}</p>" if fields.get("blocked")
        else "<p>You said yes; the week's pass didn't finish it.</p>"]
    return "".join([f'<div class="item"><h3>{_inline(_title(spec))}</h3>', *wait,
                    *[f"<h4>{label}</h4>{_prose(have[k])}" for k, label in FIELDS if have.get(k)],
                    f'<p class="answers">{ANSWERS}</p></div>'])


def _page_state() -> dict:
    """What the pages have shown: each landed change by the week whose page showed it, the last page seen, and one
    written that couldn't be opened; {} before the first page, or when half written."""
    try:
        return json.loads((_dir() / "page.json").read_text())
    except (OSError, ValueError):
        return {}


def page(targets: dict[str, Path], opener=subprocess.run) -> str:
    """The week's one page for the owner across the repos, from a template with no model call, when something there
    needs them or changes what they see: their jobs while still proposed, each spec waiting on them, and each change
    landed since the last page (a first page, only this week's). A later run that week rewrites it, the week's changes
    kept. It opens in the browser on a Mac, and its changes count as shown once it opens; a box with no opener counts
    them shown once it's written, so its health never waits on a page no one there can open. Returns the page's path,
    or "" when there's nothing new to show."""
    st, wk = _page_state(), week()
    shown, parts, new = dict(st.get("shown", {})), [], []
    for name, repo in targets.items():
        portrait = ""
        with contextlib.suppress(ValueError, yaml.YAMLError):  # a broken page is told at session start
            portrait = _portrait(repo)
        landed = [c for c in _landed(repo) if not c[2].startswith(UNSEEN)]
        if not st:
            shown |= {sha: "" for sha, day, _ in landed if day < wk}
        changes = [c for c in landed if shown.get(c[0], wk) == wk]
        new += [sha for sha, _, _ in changes]
        part = ([f'<div class="item"><h3>What you come to {_inline(name)} for</h3><p>{_inline(portrait)}</p></div>']
                if portrait else []) + [_spec_item(p) for p in _specs(repo)[0]] + (
            ['<div class="item"><h3>Changed since the last page</h3><ul>'
             + "".join(f"<li>{day}: {_inline(line)}</li>" for _, day, line in changes) + "</ul></div>"] if changes else [])
        if part:
            parts.append(f"<h2>In {_inline(name)}</h2>" + "".join(part))
    st, out = {"shown": shown} | ({"seen": st["seen"]} if "seen" in st else {}), ""
    if parts:
        text = (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" '
                f'content="width=device-width, initial-scale=1"><title>The week in your repos</title><style>{STYLE}</style>'
                f'</head><body><main><h1>The week in your repos</h1><p class="week">From {wk}</p>{"".join(parts)}'
                f'<p class="end">Bring each up in a regular session in its repo when you want to deal with it.</p>'
                f"</main></body></html>\n")
        if (key := hashlib.sha256(text.encode()).hexdigest()) != st.get("seen"):  # the same page seen already stays shut
            out = _dir() / "pages" / f"{wk}.html"
            out.parent.mkdir(exist_ok=True)
            out.write_text(text)
            if sys.platform != "darwin" or opener(["open", str(out)]).returncode == 0:
                st |= {"seen": key, "shown": shown | {sha: wk for sha in new}}
            else:  # its changes wait, and `engram health` says where it is
                st["unseen"] = str(out)
    tmp = _dir() / "page.json.tmp"  # written whole
    tmp.write_text(json.dumps(st))
    tmp.replace(_dir() / "page.json")
    return str(out)


def install(agents: Path | None = None, load: bool = True) -> Path:
    """The timed job that runs the week's passes, kept awake until they end; a time missed asleep fires on wake.
    Running it again rewrites and reloads the same job."""
    from engram import setup
    return setup.timed_job(agents, LABEL, load)


def job_log() -> Path:
    """The weekly job's log, in the ledger's folder."""
    return Path(os.environ.get("ENGRAM_REFINE") or data_path("refine")) / "launchd.log"
