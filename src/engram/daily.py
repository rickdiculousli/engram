"""The daily copy to a second box (docs/operations.md, "The daily copy"): `engram daily run` refreshes the session
index, copies what can't be fetched again to `[daily] box` (the session files, usage logs, summaries, where moved
records lived, the instance notes and each `[daily] copy` folder), has that box archive its mirror with the release it
runs, and pulls the archive's backups back. It never deletes there; `engram health` reads how its last run went."""
import json
import shlex
import subprocess
from datetime import datetime, timedelta
from pathlib import Path

from engram import config, jobs, refine
from engram.paths import data_dir, data_path

LABEL = "engram.daily"
REMOTE = ".local/share/engram/"  # the data folder on the second box, under its home
SESSIONS = REMOTE + "mirror/claude-projects/"  # where the session files land there, for summaries of cleaned-up ones
KEEP = 7  # backups kept here
STALE = timedelta(days=2)  # this long with no run at all since its last one or its job's write is a stopped copy
FAILS = 2  # runs in a row that failed: the first one's retry, the next day's run, failed too
WAKE = timedelta(minutes=10)  # what launchd or systemd takes to start the run missed asleep, once the box is up
AT = [{"Hour": 4, "Minute": 0}]  # when its timed job runs
STEP_TIMEOUT = 4 * 3600  # seconds a step may take, the first full mirror included, before it's stopped as failed
# How every step and the mirror read reach the box: never a prompt, and a link that drops gives up in a couple of minutes.
SSH = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=30", "-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=4"]


def box() -> str:
    """The second box (`[daily] box`): the ssh host that keeps the mirror and archive; empty, there's none."""
    return config.get().daily.box


def _stamp() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def steps() -> list[tuple[str, list[str]]]:
    """Each step's name and command, in order."""
    from engram import setup
    s, data = config.get().daily, data_dir()
    host = s.box
    rsync = ["rsync", "-a", "-e", shlex.join(SSH), "--exclude", "*.lock", "--exclude", "*.log"]
    out = [("index sessions", [*setup.engram_cmd(), "ingest", "--source", "sessions"])]
    out += [(f"copy {src}", [*rsync, str(Path(src).expanduser()), f"{host}:{REMOTE}{dest}"]) for src, dest in s.copy]
    copy = rsync[:4]  # what isn't the box's own output keeps its logs
    out += [("mirror sessions", [*copy, f"{Path.home()}/.claude/projects/", f"{host}:{SESSIONS}"]),
            ("copy usage logs", [*copy, *map(str, sorted(data.glob("usage-*.sqlite"))), f"{host}:{REMOTE}usage-copies/"])]
    out += [(f"copy {what}", [*copy, str(data_path(d)), f"{host}:{REMOTE}"])
            for d, what in (("summaries", "summaries"), ("moved", "moved records")) if data_path(d).is_dir()]
    if (own := refine.own()) and (own / "local").is_dir():
        out.append(("copy instance notes", [*copy, f"{own / 'local'}/", f"{host}:{REMOTE}local-copy/"]))
    out += [("archive on the box", [*SSH, host,  # its own release, never this box's checkout
                                    "export PATH=$HOME/.local/bin:$PATH; engram archive ingest --backup"]),
            ("pull backups", [*copy, f"{host}:{REMOTE}backups/", f"{data_path('backups')}/"])]
    return out


def run() -> dict:
    """Every step in turn, stopping at the first that fails; the outcome is written whole for `engram health`, with
    `since`, when a run last went right (the first run's start while none has), which a failure keeps."""
    started, before = _stamp(), _last() or {}
    if not box():
        raise SystemExit("engram daily: no second box; set `[daily] box` in engram's config")
    jobs.rotate(data_path("logs") / "daily.log")
    state = {"started": started, "ok": True}
    for name, cmd in steps():
        print(f"== {name}", flush=True)
        try:
            failed = subprocess.run(cmd, timeout=STEP_TIMEOUT).returncode
        except (subprocess.TimeoutExpired, OSError) as e:  # a box that answers but never finishes, or a step that can't start
            print(f"{type(e).__name__}: {e}", flush=True)
            failed = True
        if failed:
            state |= {"ok": False, "failed_step": name}
            break
    if state["ok"]:
        for old in sorted(data_path("backups").glob("archive-*.sqlite"), key=lambda p: p.stat().st_mtime)[:-KEEP]:
            for f in (old, *(Path(f"{old}{side}") for side in ("-shm", "-wal"))):
                f.unlink(missing_ok=True)
    state["finished"] = _stamp()
    # an older engram's file has no `since`: its good run's end, or its failed run's start
    good = before.get("since") or before.get("finished" if before.get("ok") else "started")
    state["since"] = state["finished"] if state["ok"] else good or started
    state["fails"] = 0 if state["ok"] else (0 if before.get("ok", True) else before.get("fails", 1)) + 1
    f = data_path("daily.json")
    tmp = f.with_name(f".{f.name}.tmp")
    tmp.write_text(json.dumps(state))
    tmp.replace(f)
    return state


def _last() -> dict | None:
    """How the last run went; None when there's been none, or its file doesn't read (the next run writes it afresh)."""
    try:
        return json.loads(data_path("daily.json").read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return None


def status() -> str | None:
    if not (s := _last()):
        return f"daily copy to {box()}: never run" if box() else None
    return (f"daily copy to {box() or 'the second box'}: last run {s.get('finished')}, "
            + ("ok" if s.get("ok") else f"FAILED at {s.get('failed_step')}"))


def stalled() -> str | None:
    """While a daily copy is configured, what's wrong, or None: its last FAILS runs all failed, or none has run for
    STALE since the latest of its last run and its job file's write, with the box up past WAKE and none going. Why
    runs: a failed run's retry is the next day's run, so one failure on wake isn't a stopped copy. Why the wake is only
    a grace, and that short: a Mac sleeps most days, so two days counted from it would never pass, and the run missed
    asleep starts on wake, after which `jobs.running` holds until it has written its outcome."""
    if not box():
        return None
    s = _last() or {}
    if not s.get("ok", True) and s.get("fails", 1) >= FAILS:
        return f"has failed since {s.get('since') or s['finished']}, last at {s.get('failed_step')} on {s['finished']}"
    from engram import setup
    d, load = setup.jobs_at() or (None, False)
    f = d and jobs.path(d, LABEL)
    marks = [*([datetime.fromisoformat(s["finished"])] if s else []),
             *([datetime.fromtimestamp(f.stat().st_mtime).astimezone()] if f and f.exists() else [])]
    now = datetime.now().astimezone()
    if marks and now - max(marks) <= STALE or now - jobs.up_since() <= WAKE or load and jobs.running(LABEL):
        return None
    return f"hasn't run since {s['finished']}" if s else "has never run"


def install(agents: Path | None = None, load: bool = True) -> Path:
    """The timed job that runs the copy at 04:00 (AT), or on wake if the box slept through it."""
    from engram import setup
    return setup.timed_job(agents, LABEL, load)
