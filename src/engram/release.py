"""The release (docs/operations.md, "The release"): `engram release` gates a commit of engram's `main`, tags it, pushes
the tag, moves the release clone the hourly job runs to it and logs the tag with the pins, then makes the gate's run
the new baseline. `engram release <tag>` moves the clone to a tag already made: the second box's release, or a
rollback. On the gated box, either ends with the plugins' steps after a release (`_moved`). Every step reads what's there first, so a rerun after a stop finishes the same release under the same tag."""
import copy
import json
import os
import re
import shutil
import subprocess
import tempfile
import tomllib
from datetime import date, datetime
from pathlib import Path

from engram import config as config_mod, plugin
from engram.paths import data_path

PREFIX = "release-"
TESTS = ["uv", "run", "--quiet", "python", "-m", "pytest", "-q", "-p", "no:cacheprovider"]  # a checkout's full test set


def gate() -> tuple[str, Path]:
    """The gate's domain and its baseline (`[review] gate` and `gate_base`, which the config holds together)."""
    r = config_mod.get().review
    return r.gate, r.gate_base or Path()


def pins() -> dict[str, str]:
    """The pack commit each domain's config pins."""
    from engram import pack
    return {n: d.pack for n, d in config_mod.load().items() if pack.SHA.match(d.pack)}


def repinned(text: str, to: dict[str, str]) -> str:
    """Another box's config text with each domain it pins a commit for that `to` also pins set to `to`'s pin, every
    other byte as it was, comments included. ValueError when the text doesn't read back as just that change."""
    from engram import pack
    was = tomllib.loads(text)
    want = {n: to[n] for n, d in was.get("domains", {}).items() if n in to and pack.SHA.match(str(d.get("pack", "")))}
    out, table = [], ""
    for line in text.splitlines(keepends=True):
        if m := re.match(r"\s*\[([^\[\]]+)\]\s*(#.*)?$", line):
            table = m[1].strip()
        elif table.startswith("domains.") and (n := table[8:]) in want and (m := re.match(r"""(\s*pack\s*=\s*)(["'])[0-9a-f]{40}\2""", line)):
            line = f"{m[1]}{m[2]}{want[n]}{m[2]}{line[m.end():]}"
        out.append(line)
    expect = copy.deepcopy(was)
    for n, pin in want.items():
        expect["domains"][n]["pack"] = pin
    if tomllib.loads(new := "".join(out)) != expect:
        raise ValueError(f"its pins of {', '.join(want)} aren't each a `pack = \"<commit>\"` line under [domains.<name>]")
    return new


def _git(repo: Path, *a: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *a], capture_output=True, text=True, check=True).stdout.strip()


def clone() -> Path:
    return config_mod.get().review.release or data_path("release")


def _gate(code: Path, *args: str) -> subprocess.CompletedProcess:
    """`bench/gate.py` run by the code under release, in its own checkout."""
    return subprocess.run(["uv", "run", "--quiet", "python", "bench/gate.py", *args], cwd=code, capture_output=True, text=True)


def _tests(code: Path) -> subprocess.CompletedProcess:
    """Every test of the code under release, in its own checkout: the pre-commit runs only the fast ones. Run as the
    checkout's own Python's module, since `uv run pytest` takes a pytest on PATH when the checkout's has none, and
    tests another checkout."""
    return subprocess.run(TESTS, cwd=code, capture_output=True, text=True)


def _log(tag: str) -> None:
    """The tag and its pins, once: a rerun of the same release adds no second line."""
    log, line = data_path("releases.jsonl"), {"tag": tag, "pins": pins()}
    last = log.read_text().splitlines()[-1:] if log.exists() else []
    if last and {k: v for k, v in json.loads(last[0]).items() if k != "at"} == line:
        return
    with log.open("a") as f:
        f.write(json.dumps(line | {"at": datetime.now().astimezone().isoformat(timespec="seconds")}) + "\n")


def advance(tag: str, source: Path, gated: dict | None = None) -> str:
    """The release clone moved to `tag` (fetched from `source`) and the tag logged with the pins it runs with, so a
    rollback moves both back, then the box's jobs repaired by the code it moved to. Refuses, before moving anything,
    when the gate's run measured another pack than the one pinned."""
    from engram import pack
    dom, _ = gate()
    if gated is not None and dom in pins():
        have = pack.tree(pack.git(config_mod.load()[dom]), pins()[dom])
        if have != gated.get("pack_tree"):
            raise SystemExit(f"engram: {dom}'s pin {pins()[dom][:12]} isn't the pack the gate measured; the release stays")
    if source.resolve() != clone().resolve():
        _git(clone(), "fetch", "-q", str(source), f"refs/tags/{tag}:refs/tags/{tag}")
    _git(clone(), "checkout", "-q", tag)
    _log(tag)
    if (r := _repair_jobs()).returncode:
        print(f"engram release: {tag} runs here, but the box's jobs aren't all as it writes them; the next session start "
              f"tries again\n{(r.stdout + r.stderr).strip()}", flush=True)
    return tag


def _repair_jobs() -> subprocess.CompletedProcess:
    """The box's timed jobs rewritten by the release's own engram (`~/.local/bin/engram`), now at the new tag, in its
    own process: this one still runs the code from before the move. Why here: the runs after a release then run under
    the job files the new code writes, and no job rewrites its own from its run. A tag whose engram has no
    `capture repair` (a rollback past it) has no job files of this shape to put right, so its refusal is skipped."""
    path = f"{Path.home() / '.local/bin'}{os.pathsep}{os.environ.get('PATH', '')}"
    try:
        r = subprocess.run(["engram", "capture", "repair"], env=os.environ | {"PATH": path}, capture_output=True,
                           text=True, timeout=300)
    except (OSError, subprocess.TimeoutExpired) as e:
        return subprocess.CompletedProcess([], 1, "", f"engram capture repair: {e}")
    if r.returncode == 2 and "invalid choice: 'repair'" in r.stderr:  # argparse's own refusal of an unknown action
        return subprocess.CompletedProcess(r.args, 0, "", "")
    return r


def _tag_for(source: Path, sha: str) -> tuple[str, bool]:
    """The release tag for `sha`: one it already has, here or on `origin` (a rerun's), else the day's next name, with a
    letter after the first. And whether it's still to be made here."""
    remote = {}
    for line in _git(source, "ls-remote", "--tags", "origin", f"refs/tags/{PREFIX}*").splitlines():
        at, ref = line.split("\t")
        remote[ref.removeprefix("refs/tags/").removesuffix("^{}")] = at
    local = set(_git(source, "tag", "-l", f"{PREFIX}*").split())
    have = sorted({t for t in local if _git(source, "rev-list", "-n1", t) == sha} | {t for t, at in remote.items() if at == sha})
    if have:
        return have[-1], have[-1] not in local
    day = f"{PREFIX}{date.today().isoformat()}"
    taken = local | remote.keys()
    return next(t for t in [day] + [day + c for c in "bcdefghijklmnopqrstuvwxyz"] if t not in taken), True


def release(source: Path) -> str:
    """The gated release of `main`'s head in `source`, once it's pushed: every test must pass on it and the frozen gate run
    on it with the box's pinned pack must say "same" against the baseline, or nothing moves; then the tag, pushed, the
    clone moved and logged, and the run made the baseline."""
    from engram import pack
    dom, base = gate()
    if not dom:
        raise SystemExit("engram release: this box has no frozen gate ([review] gate); name the tag the gated box released")
    d = config_mod.load().get(dom)
    if not d or not pack.git(d) or not pins().get(dom):
        raise SystemExit(f"engram release: the config pins no {dom} pack commit for the gate to run with")
    _git(source, "fetch", "-q", "origin")
    sha = _git(source, "rev-parse", "main^{commit}")
    if subprocess.run(["git", "-C", str(source), "merge-base", "--is-ancestor", sha, "origin/main"]).returncode:
        raise SystemExit(f"engram release: main ({sha[:12]}) isn't on origin/main yet; push it first")
    scratch = data_path("scratch")
    scratch.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="release-", dir=scratch) as work:
        code, out = Path(work) / "code", Path(work) / "run.json"
        _git(source, "worktree", "add", "-q", "--detach", str(code), sha)
        try:
            print(f"engram release: every test on {sha[:12]}", flush=True)
            r = _tests(code)
            if r.returncode:
                said = "\n".join((r.stdout + r.stderr).strip().splitlines()[-20:])
                raise SystemExit(f"engram release: the tests fail on {sha[:12]}; nothing moved\n{said}".rstrip())
            print(f"engram release: the frozen gate on {sha[:12]} with {dom}'s pack {pins()[dom][:12]}", flush=True)
            r = _gate(code, "run", str(out), "--pack", f"{pack.git(d)}@{pins()[dom]}")
            if r.returncode or not out.exists():
                raise SystemExit(f"engram release: the gate didn't finish; nothing moved\n{r.stdout}{r.stderr}".rstrip())
            r = _gate(code, "compare", str(base), str(out))
            if r.returncode or r.stdout.strip() != "same":
                raise SystemExit(f"engram release: the gate isn't \"same\"; nothing moved. What moved:\n{r.stdout}{r.stderr}".rstrip())
        finally:
            _git(source, "worktree", "remove", "--force", str(code))
        tag, new = _tag_for(source, sha)
        if new:
            _git(source, "tag", tag, sha)
        _git(source, "push", "-q", "origin", f"refs/tags/{tag}")
        advance(tag, source, json.loads(out.read_text()))
        base.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(out, base.with_name(base.name + ".new"))
        base.with_name(base.name + ".new").replace(base)
    return _moved(tag)


def _moved(tag: str) -> str:
    """The tag, once each plugin's step after a release here has run: the daily copy moves the second box to it."""
    for step in plugin.each("released"):
        step(tag)
    return tag


def released(tag: str) -> bool:
    log = data_path("releases.jsonl")
    return log.exists() and any(json.loads(l)["tag"] == tag for l in log.read_text().splitlines() if l.strip())


def to_tag(source: Path, tag: str) -> str:
    """The clone moved to a tag already made, fetched from `origin` when `source` lacks it: on a box with no gate of
    its own, any; on the gated box, a rollback to one it released before, since a new one passes the gate first."""
    dom, _ = gate()
    if dom and not released(tag):
        raise SystemExit(f"engram release: {tag} was never released here; `engram release` gates a new one")
    if subprocess.run(["git", "-C", str(source), "rev-parse", "-q", "--verify", f"refs/tags/{tag}"], capture_output=True).returncode:
        _git(source, "fetch", "-q", "origin", f"refs/tags/{tag}:refs/tags/{tag}")
    advance(tag, source)
    return _moved(tag) if dom else tag
