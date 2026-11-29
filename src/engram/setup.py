"""Setting a repo up for capture, tearing it down, and keeping it running (.engram/README.md, "Records and where they live":
one command sets a repo up, one tears it down without touching records, one (`engram capture status`, also in `engram health`) shows whether it's running; it heals itself).

Setup installs three pieces, each idempotent and each repairable on its own:
- settings: the repo's .claude/settings.json gets a SessionStart hook (`engram capture check`: the health check and
  self-repair), tagged so teardown finds it, `Bash(engram:*)` in its allow list, and a Bash window that fits engram's
  output (`bashOutputMaxChars`), unless the repo sets its own.
- git: core.hooksPath points at a tracked .engram/hooks/ whose pre-commit runs `engram lint --staged`, after any
  pre-commit the repo already had.
- job: one timed job for every repo set up (`engram.jobs`: launchd on macOS, systemd on Linux), running
  `engram capture run` every hour; the box's (`repair_jobs`), with the daily and weekly ones, not a repo's.

`engram capture install` installs the job on its own, for domains whose summaries are on where no repo is set up
(`install`); `uninstall` undoes it. While the job serves anything, the owner's own Claude Code settings hold a
session-start check run in every folder (`install_user`), so what still fails reaches whichever session opens next.

What setup found before it changed anything is kept in the data folder, so teardown restores it exactly. Every session
start, in any folder, checks the pieces, the box's jobs and the owner's check and re-installs a missing or stale one,
and every hourly run all but the jobs; each repair of a repo's piece or a job is recorded."""
import contextlib
import errno
import fcntl
import functools
import json
import os
import shlex
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime
from pathlib import Path

from engram import commitmsg, config, jobs, llm, parking, paths
from engram.paths import HOOKS as HOOKS_DIR, RECORD_TOML, data_path, record_toml

TAG = "# engram-setup"
LABEL = "engram.capture"
ALLOW = "Bash(engram:*)"
WINDOW_KEY, BASH_BUDGET = "bashOutputMaxChars", 100_000  # Claude Code's Bash window: 30,000 unless set, 4,000 to 128,000
HOOKS = {"SessionStart": "capture check"}
ANYWHERE = "capture check --anywhere"  # the session-start check in the owner's own settings, run in every folder
PRE_COMMIT = ("lint --staged",)  # what every commit in a record repo passes; drift is `engram health`'s to show
GONE = "a set-up repo isn't made again, so `engram setup` it where it is now or `engram teardown` it"
LEFT = "a run of it is going; the next session start repairs it"  # a job `repair_jobs` leaves stale for now
REPAIR = "CREATE TABLE IF NOT EXISTS repair (at TEXT, domain TEXT, what TEXT, ok INTEGER, error TEXT)"


def engram_cmd() -> list[str]:
    """How a hook or job runs engram: the installed command if there is one, else this Python with the module."""
    found = shutil.which("engram")
    return [found] if found else [sys.executable, "-m", "engram.cli"]


@functools.cache
def code_of(launcher: str) -> str | None:
    """The engram package a launcher runs, as a resolved folder, or None when it runs none (an empty file, a Python
    that's gone). A console script runs the Python its first line names, directly or through `env`; where that path
    is too long for a first line, uv and pip write `#!/bin/sh` and `exec` the Python on the second. A Python runs
    itself. Two launchers at different paths (~/.local/bin/engram, the checkout's .venv/bin/engram) can run the same
    code; comparing paths alone called that "an old engram" and rewrote the tracked settings and hook needlessly."""
    try:
        with open(launcher, "rb") as f:
            head = f.read(4096).decode(errors="replace").splitlines()
    except OSError:
        return None
    python = launcher
    if head and head[0].startswith("#!"):
        try:
            words = shlex.split(head[0][2:])
            if words and Path(words[0]).name == "env":  # its options and settings before the program
                words = [w for w in words[1:] if not w.startswith("-") and "=" not in w]
            elif words and Path(words[0]).name == "sh" and len(head) > 1 and head[1].startswith("'''exec' "):
                words = shlex.split(head[1])[1:]
        except ValueError:  # a quote left open: no shell runs it either
            return None
        python = shutil.which(words[0]) if words else None
    try:
        r = subprocess.run([python, "-c", "import engram, os; print(os.path.dirname(os.path.realpath(engram.__file__)))"],
                           capture_output=True, text=True, timeout=30) if python else None
    except (OSError, subprocess.TimeoutExpired):  # not a program this box can run
        return None
    return r.stdout.strip() or None if r and r.returncode == 0 else None


def this_code() -> str:
    import engram
    return os.path.dirname(os.path.realpath(engram.__file__))


def runs_this_engram(launcher: str) -> bool:
    """Whether a launcher runs the same engram code as this process (whatever path it's installed at)."""
    return launcher == engram_cmd()[0] or code_of(launcher) == this_code()


def _launcher(cmd: str) -> tuple[str, str]:
    """(the program, the rest) of a hook command line, its comment dropped."""
    parts = shlex.split(cmd, comments=True)
    if parts[1:3] == ["-m", "engram.cli"]:
        return parts[0], " ".join(parts[3:])
    return (parts[0], " ".join(parts[1:])) if parts else ("", "")


def _git(root: Path, *a: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(root), *a], capture_output=True, text=True)


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _settings_path(root: Path) -> Path:
    return root / ".claude" / "settings.json"


def _hook_cmd(sub: str) -> str:
    return " ".join(map(shlex.quote, engram_cmd())) + f" {sub}  {TAG}"


@contextlib.contextmanager
def _editing(p: Path):
    """One writer of a settings file, or of the box's jobs, at a time on the box, from its read to its write: session
    starts that open at once each repair the same file, and one's write mustn't drop another's, nor two reload the
    same job. The lock is its real folder's."""
    p.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(p.resolve().parent, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _write(p: Path, text: str, mode: int | None = None):
    """The file written whole or not at all: a session starting meanwhile reads the old one or the new, never half.
    A link stays a link, the file it points at written, and the file keeps its mode (or takes `mode`), which the new
    text has from its first byte: a 0600 file's contents never sit beside it readable by others. One the owner made read-only is left
    as it is, as a write in place would: the rename needs only the folder writable."""
    p = p.resolve()
    if p.exists() and not os.access(p, os.W_OK):
        raise PermissionError(errno.EACCES, "read-only", str(p))
    tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
    mode = mode if mode is not None else p.stat().st_mode & 0o7777 if p.exists() else None
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o666 if mode is None else mode)
        with open(fd, "w") as f:
            if mode is not None:  # past the umask, and on a temp file an earlier write left
                os.fchmod(fd, mode)
            f.write(text)
        tmp.replace(p)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _parse(text: str) -> dict:
    """A settings file's text as settings: an empty one (an editor's new file) is none yet. One that doesn't parse
    raises, so its owner's file is never written over."""
    return json.loads(text) if text.strip() else {}


def _ours(entry: dict) -> bool:
    return any(TAG in str(h.get("command", "")) for h in entry.get("hooks", []))


def _checks(conf: dict, event: str = "SessionStart") -> list[tuple[str, str]]:
    """engram's own hooks for the event in a settings file, each as (the program, the rest of its command line)."""
    return [_launcher(h.get("command", "")) for e in (conf.get("hooks") or {}).get(event, []) if _ours(e) for h in e.get("hooks", [])]


def hooked(folder: Path) -> bool:
    """Whether a session started in this folder runs a set-up repo's own session-start check, which says the line
    itself: Claude Code reads a project's settings from the folder a session starts in, never one above it, and a
    check whose engram isn't on this box (a clone's, set up elsewhere) runs none."""
    return any(rest == HOOKS["SessionStart"] and (prog == engram_cmd()[0] or code_of(prog))
               for prog, rest in _checks(_read(_settings_path(folder))))


def _without_ours(conf: dict) -> dict:
    conf = json.loads(json.dumps(conf))
    for event in list((conf.get("hooks") or {})):
        conf["hooks"][event] = [e for e in conf["hooks"][event] if not _ours(e)]
        if not conf["hooks"][event]:
            del conf["hooks"][event]
    if "hooks" in conf and not conf["hooks"]:
        del conf["hooks"]
    return conf


def _norm(conf: dict, man: dict) -> dict:
    """Settings as they'd be without setup: its hooks, allow entry and window gone, and containers left empty dropped."""
    conf = _without_ours(conf)
    if man.get("added_window"):
        conf.pop(WINDOW_KEY, None)
    allow = (conf.get("permissions") or {}).get("allow")
    if man.get("added_allow") and allow and ALLOW in allow:
        allow.remove(ALLOW)
    if conf.get("permissions") == {"allow": []}:
        conf.pop("permissions")
    return conf


# ---- the three pieces --------------------------------------------------------------------------------------------

def _with_hook(conf: dict, event: str, sub: str):
    """engram's hook for the event in settings: ours stays where it was among the others; a new one goes last."""
    entries = (conf.get("hooks") or {}).get(event, [])
    at = next((i for i, e in enumerate(entries) if _ours(e)), len(entries))
    entries = [e for i, e in enumerate(entries) if i == at or not _ours(e)]
    at = min(at, len(entries))
    entries[at:at + 1] = [{"hooks": [{"type": "command", "command": _hook_cmd(sub)}]}]
    conf.setdefault("hooks", {})[event] = entries


def _restore(sp: Path, man: dict):
    """Settings as setup found them: byte for byte when only engram has changed them since, else with engram's taken out."""
    if not sp.exists():
        return
    with _editing(sp):
        conf = _norm(_parse(sp.read_text()), man)
        before = man.get("settings_before")
        if before is not None and _norm(_parse(before), man) == conf:
            _write(sp, before)  # byte for byte what was there
        elif before is None and not conf:
            sp.unlink()
        else:
            _write(sp, json.dumps(conf, indent=2) + "\n")
    if not sp.exists() and not man.get("claude_dir_existed"):
        with contextlib.suppress(OSError):
            sp.parent.rmdir()


def install_settings(root: Path, man: dict):
    p = _settings_path(root)
    with _editing(p):
        conf = _parse(p.read_text()) if p.exists() else {}
        for event, sub in HOOKS.items():
            _with_hook(conf, event, sub)
        allow = conf.setdefault("permissions", {}).setdefault("allow", [])
        if ALLOW not in allow:
            allow.append(ALLOW)
            man["added_allow"] = True
        if WINDOW_KEY not in conf:
            conf[WINDOW_KEY] = BASH_BUDGET
            man["added_window"] = True
        _write(p, json.dumps(conf, indent=2) + "\n")


def install_git(root: Path, man: dict):
    d = root / HOOKS_DIR
    hook = d / "pre-commit"
    before = man.get("hooks_path_before")
    lines = ["#!/bin/sh", f"{TAG}: every commit passes engram lint (append-only events)"]
    bdir = (Path(before) if Path(before).is_absolute() else root / before) if before else None
    if bdir and bdir.resolve() != d.resolve() and (bdir / "pre-commit").exists():  # the hooks it used before keep running
        lines.append(f'"{bdir}/pre-commit" "$@" || exit 1')
    if man.get("kept_hook"):
        lines.append(f'"$(dirname "$0")/{man["kept_hook"]}" "$@" || exit 1')
    cmd, top = " ".join(map(shlex.quote, engram_cmd())), '"$(git rev-parse --show-toplevel)"'
    lines += [f"exec {cmd} lint --staged --repo {top}"]
    d.mkdir(parents=True, exist_ok=True)
    _write(hook, "\n".join(lines) + "\n", 0o755)
    _git(root, "config", "core.hooksPath", HOOKS_DIR)


def timed_jobs() -> dict[str, tuple[str, list[str], Path, dict]]:
    """Every timed job engram installs, by label: how a line names it, the engram command it runs, its log, and when."""
    from engram import daily, refine
    return {LABEL: ("hourly", ["capture", "run"], data_path("capture.log"), {"hourly": True}),
            daily.LABEL: ("daily", ["daily", "run"], data_path("logs") / "daily.log", {"at": daily.AT}),
            refine.LABEL: ("weekly", ["refine", "run"], refine.job_log(), {"at": refine.SCHEDULE})}


def _install(d: Path, label: str, load: bool, keep: bool = False) -> Path:
    """The job installed as this engram writes it; with `keep`, carrying what its file already carries (`repair_jobs`)."""
    _, run, log, when = timed_jobs()[label]
    log.parent.mkdir(parents=True, exist_ok=True)
    env = had[1] if keep and (had := jobs.written(d, label)) else None
    return jobs.install(d, label, [*engram_cmd(), *run], log, load, env=env, **when)


def install_job(man: dict) -> Path:
    return _install(Path(man["launch_agents_dir"]), LABEL, bool(man.get("load")))


def user_settings() -> Path:
    """The owner's own Claude Code settings, read in every folder."""
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "settings.json"


def _installed() -> dict | None:
    """Where `engram capture install` put the hourly job, or None when it wasn't run."""
    p = data_path("capture-install.json")
    return json.loads(p.read_text()) if p.exists() else None


def _user() -> dict | None:
    """Where engram's session-start check in the owner's own settings is, and what that file held before it went in;
    None while it isn't there."""
    p = data_path("user-check.json")
    return json.loads(p.read_text()) if p.exists() else None


def user_problem() -> str | None:
    """What's wrong with the session-start check in the owner's own settings, or None."""
    sp = Path(man["settings"]) if (man := _user()) else user_settings()
    if not (got := _checks(_read(sp))):
        return f"the session-start check in {sp} is missing"
    if not any(rest == ANYWHERE and runs_this_engram(prog) for prog, rest in got):
        return f"the session-start check in {sp} runs an old engram"
    return None


def install_user():
    """engram's session-start check (`engram capture check --anywhere`) in the owner's own Claude Code settings, which
    every folder's session runs: written whole, one writer at a time, as a repo's are. What the file held before is
    kept first, less any hook of engram's, so taking it out puts the file back byte for byte. A file that doesn't
    parse raises, and is left as it is."""
    sp = Path((_user() or {}).get("settings") or user_settings())
    existed = sp.parent.exists()
    with _editing(sp):
        text = sp.read_text() if sp.exists() else None
        conf = json.loads(text) if text and text.strip() else {}
        if _user() is None:  # read under the lock: the first writer's is what the file held
            mine = _without_ours(conf)
            before = text if mine == conf else json.dumps(mine, indent=2) + "\n"
            _write(data_path("user-check.json"), json.dumps({"settings": str(sp), "settings_before": before,
                                                             "claude_dir_existed": existed}))
        _with_hook(conf, "SessionStart", ANYWHERE)
        _write(sp, json.dumps(conf, indent=2) + "\n")


def remove_user() -> list[str]:
    """The session-start check taken out of the owner's own settings, as `install_user` found them."""
    if (man := _user()) is None:
        return []
    _restore(Path(man["settings"]), man)
    data_path("user-check.json").unlink()
    return [f"session-start check removed from {man['settings']}"]


def repair_user() -> list[dict]:
    """The session-start check in the owner's own settings put back where it's missing or stale, while the box's jobs
    serve anything (`jobs_at`) and `refused()` lets it be. What it is now is `status`'s to show."""
    if not jobs_at() or "user" in refused() or not (why := user_problem()):
        return []
    try:
        install_user()
        err = f"still: {still}" if (still := user_problem()) else None
    except Exception as e:
        err = f"{type(e).__name__}: {e}"[:300]
    return [{"what": why, "ok": err is None, "error": err}]


def install(agents: Path | None = None, load: bool = True) -> list[str]:
    """`engram capture install`: the hourly job on its own, for the domains whose summaries are on (a remembering vault,
    on a box with no repo set up too), with the session-start check in the owner's own settings that keeps it running."""
    if why := refused().get("job"):
        raise SystemExit(f"engram: the hourly job isn't installed from here: {why}")
    man = _installed() or {"launch_agents_dir": str(agents or jobs.default_dir()), "load": load}
    job = install_job(man)
    data_path("capture-install.json").write_text(json.dumps(man))
    bad = [f"  {r['what']}, and putting it in failed: {r['error']}" for r in repair_user() if not r["ok"]]
    return [f"hourly job: {job}", f"session-start check: {(_user() or {}).get('settings', user_settings())}", *bad]


def uninstall() -> list[str]:
    """Undo `install`: the hourly job and the check in the owner's settings removed, once no repo set up runs on them."""
    from engram import capture
    if (man := _installed()) is None:
        return ["engram capture install wasn't run here; nothing to undo"]
    data_path("capture-install.json").unlink()
    with contextlib.closing(capture.db()) as c:
        repos = c.execute("SELECT count(*) FROM repo").fetchone()[0]
    if repos:
        return ["hourly job and session-start check kept: a repo set up runs on them"]
    jobs.remove(Path(man["launch_agents_dir"]), LABEL, bool(man["load"]))
    return [*remove_user(), "hourly job removed"]


def jobs_at() -> tuple[Path, bool] | None:
    """Where the box's timed jobs are and whether they're loaded, as setup or `install` put the hourly job in; None
    when neither has."""
    from engram import capture
    with contextlib.closing(capture.db()) as c:
        row = c.execute("SELECT setup FROM repo LIMIT 1").fetchone()
    man = json.loads(row[0]) if row else _installed()
    return (Path(man["launch_agents_dir"]), bool(man.get("load"))) if man else None


def job_written() -> datetime | None:
    """When the hourly job's file was last written (by setup, `install` or a repair), to the second as a run's row has
    its time, or None when there's none."""
    p = jobs.path(at[0], LABEL) if (at := jobs_at()) else None
    return datetime.fromtimestamp(int(p.stat().st_mtime)).astimezone() if p and p.exists() else None


def timed_job(agents: Path | None, label: str, load: bool) -> Path:
    """A job no repo owns (the daily copy, the weekly pass), installed only where `refused()` lets the hourly job be."""
    if why := refused().get("job"):
        raise SystemExit(f"engram: {label} isn't installed from here: {why}")
    return _install(agents or jobs.default_dir(), label, load)


def repair_jobs() -> list[dict]:
    """Re-install each of the box's timed jobs that's stale (`job_problem`): the hourly one while it serves anything,
    missing or not, the daily and weekly ones where they're installed (a missing one was never installed, or removed).
    None `refused()` leaves alone. A repair keeps what the job carries (PATH, HOME and `jobs.CARRIED`), set when it was
    installed, and puts only the rest right: a session start's environment depends on what started it, and a job that
    followed it would be rewritten and reloaded each time two of them alternate. Left, its `ok` None: on a Mac, one
    whose run is going, which the reload would stop (systemd's reload leaves a running oneshot be). Failed, it stays
    broken: one with nothing to keep (missing or unreadable) under another `ENGRAM_CONFIG` than the box's jobs carry
    (`other_config`), or whose install raises. Each attempt is recorded under the job's label."""
    from engram import capture
    if not (at := jobs_at()) or "job" in refused():
        return []
    d, load = at
    done, stamp = [], _now()
    with _editing(jobs.path(d, LABEL)):  # one session start at a time, from the check to the reload
        for label in timed_jobs():
            if label != LABEL and not jobs.path(d, label).exists() or not (why := job_problem(d, load, label)):
                continue
            if load and jobs.KIND == "launchd" and jobs.running(label):  # its run ends first: left, so a release can tell
                ok, err = None, LEFT
            elif (not (had := jobs.written(d, label)) or not had[0]) and (other := other_config(d)):
                ok, err = False, other  # a scratch config's shell would put it back carrying that config
            else:
                try:
                    _install(d, label, load, keep=True)
                    err = f"still: {still}" if (still := job_problem(d, load, label)) else None
                except Exception as e:
                    err = f"{type(e).__name__}: {e}"[:300]
                ok = err is None
            done.append({"what": why, "ok": ok, "error": err})
            with contextlib.closing(capture.db()) as c, c:
                c.execute(REPAIR)
                c.execute("INSERT INTO repair VALUES (?, ?, ?, ?, ?)", (stamp, label, why, None if ok is None else int(ok), err))
    return done


def settings(root: Path) -> dict:
    """The repo's .claude/settings.json; empty when it's missing or won't parse."""
    return _read(_settings_path(root))


def _read(p: Path) -> dict:
    """A settings file; empty when it's missing or isn't one that reads as settings."""
    try:
        conf = _parse(p.read_text()) if p.is_file() else {}
    except (json.JSONDecodeError, UnicodeDecodeError, OSError):
        return {}
    return conf if isinstance(conf, dict) else {}


def missing(root: Path, man: dict) -> dict[str, str]:
    """piece -> what's wrong with it; empty when every piece is in place and current."""
    out = {}
    conf = settings(root)
    for event, sub in HOOKS.items():
        got = _checks(conf, event)
        if not any(rest == sub and runs_this_engram(prog) for prog, rest in got):
            out["settings"] = f"the {event} hook is missing" if not got else f"the {event} hook runs an old engram"
            break
    if "settings" not in out and ALLOW not in (conf.get("permissions") or {}).get("allow", []):
        out["settings"] = f"{ALLOW} isn't allowed"
    if "settings" not in out and WINDOW_KEY not in conf:  # any value: the repo's own is kept
        out["settings"] = "Claude's Bash window isn't widened"
    hook = root / HOOKS_DIR / "pre-commit"
    if _git(root, "config", "core.hooksPath").stdout.strip() != HOOKS_DIR:
        out["git"] = f"core.hooksPath doesn't point at {HOOKS_DIR}"
    elif not hook.exists() or TAG not in (text := hook.read_text()) or len(ours := [  # exactly its checks: a dropped one is stale
            rest for prog, rest in (_launcher(l.removeprefix("exec ")) for l in text.splitlines()[2:]) if runs_this_engram(prog)]
            ) != len(PRE_COMMIT) or not all(rest.startswith(check) for rest, check in zip(ours, PRE_COMMIT)):
        out["git"] = "the pre-commit hook is missing, runs other checks than engram's own, or runs an old engram"
    return out


def job_problem(agents: Path, load: bool, label: str = LABEL) -> str | None:
    """What's wrong with one of the box's timed jobs (`timed_jobs`), or None: it's current when it runs this engram,
    from any launcher, and its file is otherwise what `jobs.install` writes now, with what it already carries."""
    name, run, log, when = timed_jobs()[label]
    if (had := jobs.written(agents, label)) is None:
        return f"the {name} job is missing"
    args = had[0]
    prog = args[:-len(run)] if args[-len(run):] == run else []
    if not prog or prog[1:] not in ([], ["-m", "engram.cli"]) or not runs_this_engram(prog[0]):
        return f"the {name} job runs an old engram"
    if not jobs.current(agents, label, args, log, **when):
        return f"the {name} job isn't the one this engram writes"
    if load and not jobs.loaded(label):
        return f"the {name} job isn't loaded"
    return None


def real_install() -> dict[str, dict]:
    """The box's real install: each repo root its own data folder has set up, with its manifest; empty unless one is
    loaded (a test's setup never is)."""
    f = paths.default_data_dir() / "capture.sqlite"
    if not f.exists():
        return {}
    with contextlib.closing(sqlite3.connect(f"file:{f}?mode=ro", uri=True)) as c:
        try:
            mans = {r: json.loads(m) for r, m in c.execute("SELECT root, setup FROM repo")}
        except sqlite3.OperationalError:
            return {}
    return mans if any(m.get("load") for m in mans.values()) else {}


def refused(root: Path | None = None) -> dict[str, str]:
    """piece -> why this engram leaves it alone, so only the release repairs the box's real install. Under another data
    folder (a scratch copy holding the real rows): the job, whose file would carry that folder, the check in the
    owner's own settings, and a real repo's settings and hooks. From any engram but the release clone's, when there is
    one: every piece, or a worktree's `engram capture check` would call the release's hooks old and repoint the real
    repos, job and owner's settings at itself. With no root, the box's own pieces (`timed_job`, `repair_user`)."""
    if not (real := real_install()):
        return {}
    if paths.data_dir().resolve() != paths.default_data_dir().resolve():
        why = f"{paths.data_dir()} is a scratch data folder; the box's install is the release's"
        return {p: why for p in ("settings", "git", "job", "user") if p in ("job", "user") or root and str(Path(root).resolve()) in real}
    from engram import release
    rel = release.clone()
    if rel.exists() and not Path(this_code()).is_relative_to(rel.resolve()):
        return dict.fromkeys(("settings", "git", "job", "user"), f"this engram runs from {this_code()}, not the release clone {rel}")
    return {}


def other_config(d: Path) -> str | None:
    """Why a repair here puts no missing job back: this engram reads another `ENGRAM_CONFIG` than the box's other jobs
    carry (a scratch one, say), and the job it wrote would carry this one. None when they match or no job is left to
    say. An install is the owner's own choice of what the jobs carry, so it's never stopped by this."""
    had = next((w for label in timed_jobs() if (w := jobs.written(d, label)) and w[0]), None)
    mine, theirs = jobs.carried().get("ENGRAM_CONFIG"), had and had[1].get("ENGRAM_CONFIG")
    if had and mine != theirs:
        return (f"this engram reads ENGRAM_CONFIG {mine or 'unset'} and the box's jobs {theirs or 'unset'}, "
                "and an install from the shell the jobs should follow puts it in")
    return None


# ---- the commands --------------------------------------------------------------------------------------------------

def setup(root: Path, launch_agents_dir: Path | None = None, load: bool = True) -> list[str]:
    from engram import capture
    root = root.resolve()
    found = capture.repo_of(root)
    if not found or found[1] != root:
        raise SystemExit(f"engram: {root} has no {RECORD_TOML} with a [domain] name")
    domain = found[0]
    from engram import pack, rewire
    if not pack.load(domain).prompts.get("file"):
        raise SystemExit(f"engram: {domain}'s pack doesn't say what to write down (its `file` words), so engram can't file "
                         f"for it; " + (pack.problem(domain) or "set [domains.<name>] pack in the config"))
    if why := rewire.drift(root):
        raise SystemExit(f"engram: {domain} has no current rewiring, so it isn't set up: " + "; ".join(why))
    skip = refused(root)
    if "settings" in skip:
        raise SystemExit(f"engram: {domain} isn't set up from here: {skip['settings']}")
    c = capture.db()
    row = c.execute("SELECT setup FROM repo WHERE domain = ?", (domain,)).fetchone()
    if row:
        man = json.loads(row[0])
    else:
        sp = _settings_path(root)
        hook = root / HOOKS_DIR / "pre-commit"
        man = {"root": str(root), "launch_agents_dir": str(launch_agents_dir or jobs.default_dir()),
               "load": load, "settings_existed": sp.exists(), "settings_before": sp.read_text() if sp.exists() else None,
               "claude_dir_existed": sp.parent.exists(), "added_allow": False, "added_window": False,
               "hooks_path_before": _git(root, "config", "core.hooksPath").stdout.strip() or None,
               "hooks_dir_existed": (root / HOOKS_DIR).exists(), "kept_hook": None}
        if hook.exists() and TAG not in hook.read_text():  # the repo's own pre-commit keeps running, first
            hook.rename(hook.with_name("pre-commit.before-engram"))
            man["kept_hook"] = "pre-commit.before-engram"
    install_settings(root, man)
    install_git(root, man)
    if "job" not in skip:
        install_job(man)
    with c:
        c.execute("INSERT OR REPLACE INTO repo (domain, root, setup, at) VALUES (?, ?, ?, coalesce((SELECT at FROM repo WHERE domain = ?), ?))",
                  (domain, str(root), json.dumps(man), domain, _now()))
    c.close()
    user = [f"  {r['what']}, and putting it in failed: {r['error']}" for r in repair_user() if not r["ok"]]
    return [f"{domain}: set up ({root})", *(f"  {k}: {v}" for k, v in (missing(root, man) | skip).items()), *user]


def teardown(root: Path) -> list[str]:
    """Remove exactly what setup added; records are never touched. A filing run in progress is waited for, and none
    starts until it's done."""
    from engram import hourly
    with hourly.lock(wait=True) as got:
        return (["waited for the filing run in progress"] if got == "waited" else []) + _teardown(root.resolve())


def _teardown(root: Path) -> list[str]:
    from engram import capture
    c = capture.db()
    row = c.execute("SELECT domain, setup FROM repo WHERE root = ?", (str(root),)).fetchone()
    if not row:
        c.close()
        return [f"engram: {root} isn't set up"]
    domain, man = row[0], json.loads(row[1])
    _restore(_settings_path(root), man)
    hook = root / HOOKS_DIR / "pre-commit"
    if hook.exists() and TAG in hook.read_text():
        hook.unlink()
    if man.get("kept_hook"):
        (root / HOOKS_DIR / man["kept_hook"]).rename(hook)
    if not man.get("hooks_dir_existed"):
        with contextlib.suppress(OSError):
            (root / HOOKS_DIR).rmdir()
    if man.get("hooks_path_before"):
        _git(root, "config", "core.hooksPath", man["hooks_path_before"])
    else:
        _git(root, "config", "--unset", "core.hooksPath")
    with c:
        c.execute("DELETE FROM repo WHERE domain = ?", (domain,))
        others = c.execute("SELECT count(*) FROM repo").fetchone()[0]
    c.close()
    if not others and not any(d.summaries for d in config.load().values()):  # the hourly job goes with the last thing it serves
        jobs.remove(Path(man["launch_agents_dir"]), LABEL, bool(man.get("load")))
    return [f"{domain}: torn down ({root}); records untouched", *([] if others or _installed() else remove_user())]


def repair(domain: str) -> list[dict]:
    """Re-install each missing or stale piece of a repo set up (its settings and its hook; the jobs are the box's,
    `repair_jobs`), but none `refused()` leaves alone; every attempt is recorded, and a piece left alone isn't an
    attempt. A repo whose folder is gone is left gone, and comes back as a piece that failed, so a session start says
    so."""
    from engram import capture
    c = capture.db()
    c.execute(REPAIR)
    row = c.execute("SELECT root, setup FROM repo WHERE domain = ?", (domain,)).fetchone()
    if not row or not Path(row[0]).is_dir():
        c.close()
        return [{"what": f"folder {row[0]} is gone", "ok": False, "error": GONE}] if row else []
    root, man = Path(row[0]), json.loads(row[1])
    done, at = [], _now()  # one stamp per run, so status lists every repair it made
    skip = refused(root)
    for piece, why in missing(root, man).items():
        if piece in skip:
            continue
        try:
            (install_settings if piece == "settings" else install_git)(root, man)
            still = missing(root, man).get(piece)
            err = f"still: {still}" if still else None
        except Exception as e:
            err = f"{type(e).__name__}: {e}"[:300]
        done.append({"what": f"{piece}: {why}", "ok": err is None, "error": err})
        with c:
            c.execute("INSERT INTO repair VALUES (?, ?, ?, ?, ?)", (at, domain, f"{piece}: {why}", int(err is None), err))
            c.execute("UPDATE repo SET setup = ? WHERE domain = ?", (json.dumps(man), domain))
    c.close()
    return done


def status(root: Path | None = None) -> list[str]:
    return [text for text, _ in checked(root)]


def checked(root: Path | None = None) -> list[tuple[str, bool]]:
    """`engram capture status`, each line with whether it's a problem (`engram health --problems`): a piece missing or
    stale, a repair that failed, a record left uncommitted, unpushed or unusable, a job that isn't as this engram writes
    it, the last hourly run failed, or anything set aside."""
    from engram import capture, hourly, store
    c = capture.db()
    c.execute(REPAIR)
    rows = c.execute("SELECT domain, root, setup FROM repo" + (" WHERE root = ?" if root else ""),
                     (str(root.resolve()),) if root else ()).fetchall()
    last = c.execute("SELECT at, ok, sessions, filed, dropped, error, run FROM run ORDER BY rowid DESC LIMIT 1").fetchone()
    out = []
    say = lambda text, problem=False: out.append((text, bool(problem)))
    if not rows:
        say("no repo is set up for capture" + (f" at {root}" if root else "") + " (engram setup <repo>)")
    for domain, r, man in rows:
        say(f"{domain} ({r})")
        if not Path(r).is_dir():  # nothing of it to check, and a repair leaves it gone
            say(f"  folder: gone ({GONE})", True)
            continue
        bad = missing(Path(r), json.loads(man))
        say(f"  session-start check: {bad.get('settings', 'in place')}", "settings" in bad)
        say(f"  git pre-commit: {bad.get('git', 'in place')}", "git" in bad)
        at = c.execute("SELECT max(at) FROM repair WHERE domain = ?", (domain,)).fetchone()[0]
        reps = c.execute("SELECT what, ok, error FROM repair WHERE domain = ? AND at = ?", (domain, at)).fetchall()
        say(f"  last repair: {at}" if reps else "  last repair: none")
        for w, ok, err in reps:
            say(f"    {w} — {'fixed' if ok else 'failed: ' + str(err)}", not ok)
        try:
            config.record(Path(r))
        except config.ConfigError:
            say(f"  record: {config.unusable(Path(r))}", True)
            continue
        state = hourly.record_state(Path(r))
        say("  record: " + ("all committed and pushed" if not state else state[0]), state)
        for x in state[1:]:
            say(f"  record: {x}", True)
        filed = c.execute("SELECT session, at FROM filed WHERE domain = ? ORDER BY at DESC", (domain,)).fetchall()
        st = store.Store(Path(r))
        n = {sess: len(capture.filed_from(st, sess)) for sess, _ in filed}
        say(f"  sessions filed: {len(filed)}, entries filed: {sum(n.values())}")
        for sess, at in filed[:10]:
            say(f"    {sess[:8]}  last filed {at}  {n[sess]} entries")
        for mark, counts in c.execute("SELECT mark, counts FROM narrow WHERE domain = ?", (domain,)):
            say(f"  narrowing: marked at {mark[:8]}; so far " + (", ".join(f"{v} {k}" for k, v in json.loads(counts).items()) or "nothing"))
    if where := jobs_at():  # the box's timed jobs and the check in the owner's settings, which every repo shares
        labels = [l for l in timed_jobs() if l == LABEL or jobs.path(where[0], l).exists()]
        for l in labels:
            why = job_problem(*where, l)
            say(f"{timed_jobs()[l][0]} job: " + (why or "in place" + (", loaded" if where[1] else ", not loaded (test setup)")), why)
        why = user_problem()
        say(why or f"session-start check in {(_user() or {}).get('settings', user_settings())}: in place", why)
        at = c.execute(f"SELECT max(at) FROM repair WHERE domain IN ({','.join('?' * len(labels))})", labels).fetchone()[0]
        reps = c.execute("SELECT what, ok, error FROM repair WHERE at = ? AND domain IN "
                         f"({','.join('?' * len(labels))})", (at, *labels)).fetchall()
        say(f"last job repair: {at}" if reps else "last job repair: none")
        for w, ok, err in reps:
            say(f"  {w} — {'fixed' if ok else 'left: ' + str(err) if ok is None else 'failed: ' + str(err)}", ok is not None and not ok)
    if last:  # what it spent is the spend ledger's for its run
        say(f"last hourly run: {last[0]} {'ok' if last[1] else 'failed'}; {last[2]} sessions read, {last[3]} filed, "
            f"{last[4]} dropped, ${llm.spent(job='hourly', run=last[6] or ''):.2f}" + (f"; error: {last[5]}" if last[5] else ""),
            not last[1])
    else:
        say("last hourly run: never")
    err = c.execute("SELECT at, error FROM run WHERE ok = 0 ORDER BY rowid DESC LIMIT 1").fetchone()
    if err:  # the last that failed, which may be long past
        say(f"last error: {err[0]} {err[1]}")
    c.close()
    if parked := parking.line():
        say(parked, True)
    return out


def exclude(st, path: str, dry_run: bool = False) -> bool:
    """Add a path to the record's `[index] exclude` in its engram.toml, through the store's write path (one commit,
    pushed when the record pushes). False when it's already there."""
    import re
    cfg = record_toml(st.root)
    text = cfg.read_text()
    have = list(st.config.index.exclude)
    if path in have:
        return False
    if dry_run:
        return True
    line = f"exclude = {json.dumps([*have, path])}  # not record text: data a skill reads"
    if have:
        text = _replace_in_table(text, "index", "exclude", line)
    elif re.search(r"(?m)^\[index\]\s*$", text):
        text = re.sub(r"(?m)^\[index\]\s*$", "[index]\n" + line, text, count=1)
    else:
        text = text.rstrip("\n") + "\n\n[index]\n" + line + "\n"
    config.parse_record(text, str(cfg))  # the file it writes reads back, checked
    with st.transaction(message=commitmsg.message("exclude", path=path)) as tx:
        cfg.write_text(text)
        tx.extra.append(RECORD_TOML)
    return True


def _replace_in_table(text: str, table: str, key: str, line: str) -> str:
    """Replace `key = ...` inside [table] only."""
    import re
    out, inside = [], False
    for l in text.splitlines(keepends=True):
        if re.match(r"^\[", l):
            inside = l.strip() == f"[{table}]"
        if inside and re.match(rf"^{key}\s*=", l):
            l = line + "\n"
        out.append(l)
    return "".join(out)
