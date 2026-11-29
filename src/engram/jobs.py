"""engram's timed jobs (the hourly filer, the weekly pass, the daily copy): a launchd job on macOS, a systemd user timer
on Linux, WSL2 included once systemd is on there. A job is a label, the command it runs, its log, and when: `hourly`,
at the top of each hour on Linux and every hour from when it's loaded on a Mac, or `at` times in launchd's calendar
keys (`Hour`, `Minute`, and `Weekday`, 0 for Sunday, for a weekly one). A time missed asleep runs on wake on both, and a
Mac stays awake while a job runs. Linux runs user timers only while the user's manager runs, so `loginctl
enable-linger` keeps them going logged out."""
import contextlib
import os
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
import time
from datetime import datetime
from xml.parsers.expat import ExpatError
from pathlib import Path

KIND = "launchd" if sys.platform == "darwin" else "systemd"
DAYS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]


def default_dir() -> Path:
    if KIND == "launchd":
        return Path.home() / "Library/LaunchAgents"
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "systemd/user"


def path(d: Path, label: str) -> Path:
    """The file that holds the job's command: the plist, or the systemd service (its timer sits beside it)."""
    return d / f"{label}.{'plist' if KIND == 'launchd' else 'service'}"


AWAKE = ["/usr/bin/caffeinate", "-i"]
# Run by their paths, as caffeinate is: a job's or a session's PATH may not reach them
LAUNCHCTL, SYSCTL = "/bin/launchctl", "/usr/sbin/sysctl"
# What a job carries from the shell that installs it, beside PATH and HOME: where engram's data and config are and where
# Claude Code keeps its sign-in, each only when set. Never a secret: a unit file is readable, so a job signs in as Claude
# Code's own stored login does.
CARRIED = ("ENGRAM_DATA", "ENGRAM_CONFIG", "XDG_CONFIG_HOME", "CLAUDE_CONFIG_DIR")


def awake(args: list[str]) -> list[str]:
    """A command kept from sleep while it runs: macOS's caffeinate; a Linux box is left to its own power settings."""
    return [*AWAKE, *args] if KIND == "launchd" else args


LOG_CAP, LOGS_KEPT = 1_000_000, 3  # bytes a job's log grows to before it starts afresh, and how many full ones stay


def rotate(log: Path):
    """A job's log started afresh once it's past LOG_CAP, the full ones kept as `<log>.1` (the newest) to
    `<log>.<LOGS_KEPT>`. Each job calls it as it starts; a run writing to the log already carries on into `<log>.1`,
    and a log another start rotated away meanwhile is skipped."""
    try:
        if log.stat().st_size < LOG_CAP:
            return
    except FileNotFoundError:
        return
    for n in range(LOGS_KEPT - 1, -1, -1):  # `.2` to `.3`, `.1` to `.2`, then the log to `.1`
        with contextlib.suppress(FileNotFoundError):
            log.with_name(f"{log.name}.{n}" if n else log.name).replace(log.with_name(f"{log.name}.{n + 1}"))


def _run(*a: str) -> subprocess.CompletedProcess:
    return subprocess.run(list(a), capture_output=True, text=True)


def carried() -> dict[str, str]:
    """What a job installed from here carries of CARRIED, as absolute paths."""
    return {k: str(Path(os.environ[k]).expanduser().absolute()) for k in CARRIED if os.environ.get(k)}


def _env() -> dict:
    return {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(Path.home()), **carried()}


def _files(d: Path, label: str, args: list[str], log: Path, hourly: bool, at: list[dict] | None,
           env: dict) -> dict[Path, bytes]:
    """The job's files and what `install` writes in each."""
    p, args = path(d, label), awake(args)
    if KIND == "launchd":
        when = ({"StartInterval": 3600, "RunAtLoad": True} if hourly else
                {"StartCalendarInterval": at[0] if len(at) == 1 else at})
        return {p: plistlib.dumps({"Label": label, "ProgramArguments": args, **when, "EnvironmentVariables": env,
                                   "StandardOutPath": str(log), "StandardErrorPath": str(log)})}
    env = " ".join(shlex.quote(f"{k}={v}") for k, v in env.items())
    when = ("OnActiveSec=1\nOnCalendar=hourly\n" if hourly else  # calendar time, which Persistent catches up on resume
            "".join(f"OnCalendar={DAYS[t['Weekday']] + ' ' if 'Weekday' in t else ''}*-*-* {t['Hour']:02d}:{t['Minute']:02d}:00\n"
                    for t in at))
    return {p: (f"[Unit]\nDescription=engram: {label}\n\n[Service]\nType=oneshot\nExecStart={shlex.join(args)}\n"
                f"Environment={env}\nStandardOutput=append:{log}\nStandardError=append:{log}\n").encode(),
            p.with_suffix(".timer"): (f"[Unit]\nDescription=engram: {label}\n\n[Timer]\n{when}Persistent=true\n\n"
                                      "[Install]\nWantedBy=timers.target\n").encode()}


def _put(f: Path, data: bytes):
    """The file written whole or not at all: launchd, systemd and a repair meanwhile read the old one or the new."""
    tmp = f.with_name(f".{f.name}.{os.getpid()}.tmp")
    try:
        tmp.write_bytes(data)
        tmp.replace(f)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def install(d: Path, label: str, args: list[str], log: Path, load: bool, hourly: bool = False,
            at: list[dict] | None = None, env: dict | None = None) -> Path:
    """Write the job, kept awake, with `env` (by default this PATH, HOME and what it carries of CARRIED), and (re)load
    it; running it again changes nothing. On a Mac the reload stops a run of the job that's going, so a job is never
    rewritten from its own run."""
    d.mkdir(parents=True, exist_ok=True)
    for f, text in _files(d, label, args, log, hourly, at, env or _env()).items():
        _put(f, text)
    p = path(d, label)
    if load and KIND == "launchd":
        uid = os.getuid()
        _run(LAUNCHCTL, "bootout", f"gui/{uid}/{label}")
        r = _run(LAUNCHCTL, "bootstrap", f"gui/{uid}", str(p))
        if r.returncode:
            raise RuntimeError(f"launchctl bootstrap: {r.stderr.strip()[:200]}")
    elif load:
        _run("systemctl", "--user", "daemon-reload")
        r = _run("systemctl", "--user", "enable", "--now", f"{label}.timer")
        if r.returncode:
            raise RuntimeError(f"systemctl enable: {r.stderr.strip()[:200]}")
    return p


def written(d: Path, label: str) -> tuple[list[str], dict[str, str]] | None:
    """The command the job's file runs, less the wrapper that keeps a Mac awake, and the environment it gives it; None
    when there's no file, and nothing of either from a file that doesn't read as a job."""
    p = path(d, label)
    if not p.exists():
        return None
    try:
        if KIND == "launchd":
            job = plistlib.loads(p.read_bytes())
            args = job.get("ProgramArguments", [])
            return args[len(AWAKE):] if args[:len(AWAKE)] == AWAKE else args, job.get("EnvironmentVariables", {})
        lines = p.read_text().splitlines()
        key = lambda k: next((l.removeprefix(k) for l in lines if l.startswith(k)), "")
        return shlex.split(key("ExecStart=")), dict(kv.split("=", 1) for kv in shlex.split(key("Environment=")))
    except (ValueError, plistlib.InvalidFileException, ExpatError):  # a file cut off partway is a job to put right
        return [], {}


def current(d: Path, label: str, args: list[str], log: Path, hourly: bool = False, at: list[dict] | None = None) -> bool:
    """Whether the job's files are what `install` writes, with the environment the job already carries: on a Mac kept
    awake, on Linux with its timer on the clock. What it carries is never compared: it's set when the job is installed."""
    if not (had := written(d, label)) or not had[0]:
        return False
    return all(f.exists() and f.read_bytes() == text for f, text in _files(d, label, args, log, hourly, at, had[1]).items())


def running(label: str) -> bool:
    """Whether launchd or systemd has a run of the job going now."""
    if KIND == "launchd":
        said = _run(LAUNCHCTL, "print", f"gui/{os.getuid()}/{label}").stdout  # the job's own state, one tab in
        return bool(re.search(r"^\tstate = running$", said, re.M))
    return _run("systemctl", "--user", "is-active", f"{label}.service").stdout.strip() in ("activating", "deactivating")


def up_since() -> datetime:
    """When the box last booted or woke: a run missed asleep starts then, so the time before it isn't a stopped job."""
    if KIND == "launchd":
        try:  # one line each, `{ sec = <epoch>, usec = ... } <date>`
            said = _run(SYSCTL, "-n", "kern.boottime", "kern.waketime").stdout
        except OSError:
            said = ""
        boot = 0.0
    else:  # the last resume is when systemd's sleep.target last stopped
        said = (_run("systemctl", "show", "sleep.target", "-P", "ActiveExitTimestamp", "--timestamp=unix").stdout
                if shutil.which("systemctl") else "")
        boot = time.time() - time.clock_gettime(time.CLOCK_BOOTTIME)
    return datetime.fromtimestamp(max([boot, *map(float, re.findall(r"(?:\bsec = |@)(\d+)", said))])).astimezone()


def loaded(label: str) -> bool:
    if KIND == "launchd":
        return not _run(LAUNCHCTL, "print", f"gui/{os.getuid()}/{label}").returncode
    return not _run("systemctl", "--user", "is-active", "--quiet", f"{label}.timer").returncode


def remove(d: Path, label: str, load: bool):
    if load and KIND == "launchd":
        _run(LAUNCHCTL, "bootout", f"gui/{os.getuid()}/{label}")
    elif load and shutil.which("systemctl"):
        _run("systemctl", "--user", "disable", "--now", f"{label}.timer")
    p = path(d, label)
    p.unlink(missing_ok=True)
    p.with_suffix(".timer").unlink(missing_ok=True)
    if load and KIND == "systemd" and shutil.which("systemctl"):
        _run("systemctl", "--user", "daemon-reload")
