"""The daily copy to a second box (docs/operations.md, "Jobs"): `engram daily` and `engram archive`, its timed job,
the second box's copy of a session gone from this one, the second box moved with a release, and the boxes' traded
word on what fails, at session start and in health."""
import json
import subprocess
import sys
import tomllib
from pathlib import Path

from engram import config, plugin
from engram.paths import data_path
from engram.plugins.daily_copy import archive, daily
from engram.summarize import Unreachable

DAILY_PROBLEM = "FAILED"


def cmd_archive(a):
    mirror = Path(a.mirror).expanduser() if a.mirror else config.get().archive.mirror
    if not mirror:
        sys.exit("engram: no mirror to archive; set `[archive] mirror` in engram's config, or pass --mirror")
    db = Path(a.db).expanduser() if a.db else data_path("archive.sqlite")
    if a.action == "ingest":
        out = archive.ingest(mirror, db)
        if a.backup:
            out["backup"] = str(archive.backup(db, data_path("backups"), a.keep))
    elif a.action == "verify":
        out = archive.verify(mirror, db)
    else:
        out = archive.stats(db)
    print(json.dumps(out))
    if a.action == "verify" and (out["missing_store_lines"] or out["missing_files"]):
        sys.exit(1)


def cmd_daily(a):
    if a.action == "install":
        print(daily.install())
    elif a.action == "word":
        print(json.dumps(daily.answer(sys.stdin.read())))
    elif a.action == "page":
        sys.exit(0 if daily.show_page() else 1)
    elif not daily.run()["ok"]:
        sys.exit(1)


def commands(sub) -> dict[str, str]:
    s = sub.add_parser("archive", help="a versioned archive of a mirrored folder (`[archive] mirror` in engram's config)")
    s.add_argument("action", choices=["ingest", "verify", "stats"])
    s.add_argument("--mirror")
    s.add_argument("--db")
    s.add_argument("--backup", action="store_true", help="after ingest, write a dated backup and keep the newest --keep")
    s.add_argument("--keep", type=int, default=7)
    s.set_defaults(fn=cmd_archive)

    s = sub.add_parser("daily", help="copy what can't be fetched again to the second box (`[daily]` in engram's config); "
                                     "word, on the second box: keep the other box's word on its jobs, from stdin, and print this one's; "
                                     "page: show the second box's weekly page that waits there")
    s.add_argument("action", choices=["run", "install", "word", "page"])
    s.set_defaults(fn=cmd_daily, unchecked=("word",))  # its word says the config is broken
    return {"daily": "set up and run", "archive": "set up and run"}


NONE = 3  # the remote check's exit when the mirror holds no such file


def _fetch(host: str, rel: Path) -> bytes | None:
    """The second box's mirror copy of a session; None when it answered that it has none."""
    f = f"'{daily.SESSIONS}{rel}'"
    try:
        r = subprocess.run([*daily.SSH, host, f"[ -e {f} ] || exit {NONE}; cat {f}"], capture_output=True, timeout=300)
    except subprocess.TimeoutExpired:
        raise Unreachable(f"the second box ({host}) didn't answer in 300 seconds") from None
    said = r.stderr.decode(errors="replace").strip()[:200]
    if r.returncode == 255:  # ssh's own failure
        raise Unreachable(f"the second box ({host}) didn't answer: {said}")
    if r.returncode not in (0, NONE):  # there, but `cat` failed: never remembered as missing
        raise Unreachable(f"the second box ({host}) couldn't read its copy of {rel.name}: {said or f'exit {r.returncode}'}")
    return None if r.returncode else r.stdout


def copies():
    return (lambda rel: _fetch(host, rel)) if (host := daily.box()) else None


def _ssh(host: str, command: str, text: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(["ssh", "-o", "BatchMode=yes", host, command], input=text, capture_output=True, text=True)


BOX_CONFIG = 'f="${XDG_CONFIG_HOME:-$HOME/.config}/engram/config.toml"'  # the box's own config, in its shell
WRITE_CONFIG = f'{BOX_CONFIG}; cat > "$f.tmp" && mv "$f.tmp" "$f"'  # written whole from stdin


def follow(tag: str) -> str:
    """The second box moved to the tag the gated box runs, through its own `engram release <tag>` in its release clone,
    once each pack commit both boxes' configs pin is set in the box's to this box's pin, the one the gate measured
    (`release.repinned`). If it can't be reached, this box's release stands, the box's config as it was, and the same
    command here finishes the second's."""
    from engram import release
    if not (host := daily.box()):
        return tag
    stays = f"engram release: {tag} runs here, but {host} stays on its last release; `engram release {tag}` finishes it"
    was = _ssh(host, f'{BOX_CONFIG}; cat "$f"')
    if was.returncode:
        raise SystemExit(f"{stays}\n{(was.stderr or was.stdout).strip()}")
    try:
        new = release.repinned(was.stdout, release.pins())
    except (ValueError, tomllib.TOMLDecodeError) as e:
        raise SystemExit(f"{stays}; its config's pins can't be set: {e}") from None
    if new != was.stdout and (r := _ssh(host, WRITE_CONFIG, new)).returncode:
        raise SystemExit(f"{stays}; its pins weren't written\n{r.stderr.strip()}")
    r = _ssh(host, f"export PATH=$HOME/.local/bin:$PATH; cd {daily.REMOTE}release && engram release {tag}")
    if r.returncode:
        if new != was.stdout:  # its pins go back with its code
            _ssh(host, WRITE_CONFIG, was.stdout)
        raise SystemExit(f"{stays}\n{(r.stderr or r.stdout).strip()}")
    return tag


def jobs() -> dict:
    return {daily.LABEL: ("daily", ["daily", "run"], data_path("logs") / "daily.log", {"at": daily.AT})}


def failing() -> list[str]:
    return [f"the daily copy {copy}"] if (copy := daily.stalled()) else []


def health() -> list[tuple[str, bool]]:
    out = []
    if line := daily.status():
        out.append((line, DAILY_PROBLEM in line))
    if line := daily.heard_status():  # the other box's word: a problem while it names a failure
        out.append((line, bool(daily.heard())))
    return out


PLUGIN = plugin.Plugin("daily copy", {"commands": commands, "copies": copies, "released": follow, "jobs": jobs,
                                      "failing": failing, "heard": daily.heard, "health": health})
