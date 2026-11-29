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
STALE = timedelta(days=2)  # a copy older than this has stopped running
STEP_TIMEOUT = 4 * 3600  # seconds a step may take, the first full mirror included, before it's stopped as failed
# How every step reaches the box: never a prompt, and a link that drops gives up in a couple of minutes, not never.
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
    """Every step in turn, stopping at the first that fails; the outcome is written for `engram health`."""
    started = _stamp()
    if not box():
        raise SystemExit("engram daily: no second box; set `[daily] box` in engram's config")
    jobs.rotate(data_path("logs") / "daily.log")
    state = {"started": started, "ok": True}
    for name, cmd in steps():
        print(f"== {name}", flush=True)
        try:
            failed = subprocess.run(cmd, timeout=STEP_TIMEOUT).returncode
        except subprocess.TimeoutExpired:  # a box that answers but never finishes
            failed = True
        if failed:
            state |= {"ok": False, "failed_step": name}
            break
    if state["ok"]:
        for old in sorted(data_path("backups").glob("archive-*.sqlite"), key=lambda p: p.stat().st_mtime)[:-KEEP]:
            for f in (old, *(Path(f"{old}{side}") for side in ("-shm", "-wal"))):
                f.unlink(missing_ok=True)
    state["finished"] = _stamp()
    data_path("daily.json").write_text(json.dumps(state))
    return state


def _last() -> dict | None:
    f = data_path("daily.json")
    return json.loads(f.read_text()) if f.exists() else None


def status() -> str | None:
    if not (s := _last()):
        return f"daily copy to {box()}: never run" if box() else None
    return (f"daily copy to {box() or 'the second box'}: last run {s.get('finished')}, "
            + ("ok" if s.get("ok") else f"FAILED at {s.get('failed_step')}"))


def stalled() -> str | None:
    """While a daily copy is configured: what's wrong when it has never run, or its last run failed or is over STALE
    old; None otherwise."""
    if not box():
        return None
    if not (s := _last()):
        return "has never run"
    if not s.get("ok"):
        return f"failed at {s.get('failed_step')} on {s.get('finished')}"
    if datetime.now().astimezone() - datetime.fromisoformat(s["finished"]) > STALE:
        return f"hasn't run since {s['finished']}"
    return None


def install(agents: Path | None = None, load: bool = True) -> Path:
    """The timed job that runs the copy at 04:00, or on wake if the box slept through it."""
    from engram import setup
    data_path("logs").mkdir(exist_ok=True)
    return setup.timed_job(agents, LABEL, [*setup.engram_cmd(), "daily", "run"], data_path("logs") / "daily.log", load,
                           at=[{"Hour": 4, "Minute": 0}])
