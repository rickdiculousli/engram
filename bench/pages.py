"""Every page a record repo renders, read twice, under two packs or two engram checkouts, and compared: the picture of
where things stand, the theory, the lenses, each timeline by name (a vault's notes aside), the wiki's index and open
pages, and a vault's session pages. It says "identical", or names each page that differs. No model call: each side runs
with a `claude` that exits 127 first on PATH. Each side reads its own copy of the repo, and of the data folder when one
is given, at one path in a scratch folder, with no other config: the owner, the zone and the domain's settings are the
caller's (its ENGRAM_CONFIG), the pack the side's.

usage: uv run python bench/pages.py <repo> <pack-a> <pack-b> [--code <checkout-a> <checkout-b>] [--data <data folder>]

Without `--code` both sides run on this checkout's engram; with it, each on its own (`uv run --project`), so a pack in
the form the last release reads can be set against its conversion on this one.
"""
import contextlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve()


def render(work: Path, domain: str, out: Path, stamp: float):
    """Run under the side's own engram: the record read, then each page as engram prints or writes it. The wiki's and
    the vault's page builders are core's modules in the release and plugins' from the rebuild on."""
    from engram import cli, config, timeline
    first = lambda *names: next(importlib.import_module(n) for n in names if importlib.util.find_spec(n))
    compile = first("engram.compile", "engram.plugins.compiled_wiki.compile")
    vaultpages = first("engram.vaultpages", "engram.plugins.vault_pages.vaultpages")
    root = work / "repo"
    os.chdir(root)

    def page(*argv: str) -> str:
        said = io.StringIO()
        with contextlib.redirect_stdout(said), contextlib.redirect_stderr(io.StringIO()):
            try:
                cli.main(list(argv))
            except SystemExit:
                pass
        return said.getvalue()
    page("ingest", "--source", "all")
    pages = {name: page(name) for name in ("now", "theory", "lenses")}
    for kind, names in sorted(timeline.names(domain).items()):
        for n in names if kind != "note" else ():  # a vault's every note is a way in: too many to read
            pages[f"timeline {kind}: {n}"] = page("timeline", n)
    if (root / "wiki").is_dir():
        b = compile.book(root)
        pages["wiki/index.md"], pages["wiki/open.md"] = compile.index_page(b), compile.open_page(domain, b, stamp)
    vaultpages.write(domain)
    at, _ = vaultpages.folder(config.load()[domain])
    for f in sorted(at.rglob("*.md")) if at and at.is_dir() else []:
        pages[f.relative_to(root).as_posix()] = f.read_text()
    out.write_text(json.dumps(pages, ensure_ascii=False))


def _clear(p: Path):
    if p.exists():
        for f in [p, *p.rglob("*")]:
            f.chmod(0o755 if f.is_dir() else 0o644)
        shutil.rmtree(p)


def _config(repo: Path, pack: Path, work: Path) -> tuple[str, str]:
    """The domain's name (the record's own, else the one the caller's config gives this repo) and a config for one
    side: the caller's owner, zone and domain settings, the copy and the pack."""
    from engram import config
    box = config.get()
    name = config.record(repo).domain.name or next(n for n, d in box.domains.items() if d.repo and d.repo.resolve() == repo)
    d = box.domains.get(name) or config.Domain()
    lines = [f"{k} = {json.dumps(v)}" for k, v in (("owner", box.owner), ("zone", box.zone)) if v]
    lines += [f"[domains.{name}]", f"repo = {json.dumps(str(work / 'repo'))}", f"pack = {json.dumps(str(pack))}"]
    lines += [f"{k} = {json.dumps(v)}" for k, v in (("exclude", list(d.exclude)), ("sessions_from", list(d.sessions_from)),
                                                    ("summaries", d.summaries), ("show_in", d.show_in)) if v]
    return name, "\n".join(lines) + "\n"


def side(repo: Path, pack: Path, code: Path | None, data: Path | None, work: Path, stamp: float) -> dict[str, str]:
    """One side's pages, read in `work`, which it leaves empty."""
    from engram.paths import vault_map
    _clear(work)
    shutil.copytree(repo, work / "repo", symlinks=True)
    if data:
        shutil.copytree(data, work / "data", symlinks=True)
    name, conf = _config(repo, pack, work)
    (work / "config.toml").write_text(conf)
    (work / "xdg/engram").mkdir(parents=True)
    if vault_map(name).exists():  # how the caller reads its vault
        shutil.copytree(vault_map(name).parent, work / "xdg/engram/vaults")
    (work / "bin").mkdir()
    for tool in ("claude", "gh", "ssh"):
        (work / "bin" / tool).write_text("#!/bin/sh\nexit 127\n")
        (work / "bin" / tool).chmod(0o755)
    cache = subprocess.run(["uv", "cache", "dir"], capture_output=True, text=True).stdout.strip() if code else ""
    env = {**os.environ, "HOME": str(work / "home"), "XDG_CONFIG_HOME": str(work / "xdg"), "CLAUDE_CONFIG_DIR": str(work / "claude"),
           "ENGRAM_DATA": str(work / "data"), "ENGRAM_CONFIG": str(work / "config.toml"), "ENGRAM_SESSIONS_ROOT": str(work / "sessions"),
           "ENGRAM_SANDBOX": "1", "PYTHONDONTWRITEBYTECODE": "1", "PATH": f"{work / 'bin'}{os.pathsep}{os.environ['PATH']}",
           **({"UV_CACHE_DIR": cache} if cache else {})}
    run = ["uv", "run", "--quiet", "--project", str(code), "python"] if code else [sys.executable]
    subprocess.run([*run, str(HERE), "render", str(work), name, str(work / "pages.json"), str(stamp)], env=env, check=True)
    pages = json.loads((work / "pages.json").read_text())
    _clear(work)
    return pages


def compare(repo: Path, packs: tuple[Path, Path], codes: tuple[Path | None, Path | None], data: Path | None) -> tuple[list[str], int]:
    """Each page that differs between the two sides, by name (none when every page is the same), and how many pages."""
    stamp = time.time()
    with tempfile.TemporaryDirectory(prefix="pages-") as tmp:
        a, b = (side(repo, p, c, data, Path(tmp) / "side", stamp) for p, c in zip(packs, codes))
    return [k for k in sorted(a.keys() | b.keys()) if a.get(k) != b.get(k)], len(a)


def main(argv: list[str]):
    if argv[:1] == ["render"]:
        return render(Path(argv[1]), argv[2], Path(argv[3]), float(argv[4]))
    args, codes, data = list(argv), (None, None), None
    if "--code" in args:
        i = args.index("--code")
        codes, args = (Path(args[i + 1]).expanduser(), Path(args[i + 2]).expanduser()), args[:i] + args[i + 3:]
    if "--data" in args:
        i = args.index("--data")
        data, args = Path(args[i + 1]).expanduser(), args[:i] + args[i + 2:]
    if len(args) != 3:
        sys.exit(__doc__)
    repo, *packs = (Path(a).expanduser().resolve() for a in args)
    differ, n = compare(repo, tuple(packs), codes, data)
    for k in differ:
        print(f"differs: {k}")
    print(f"{len(differ)} of {n} pages differ" if differ else f"identical: {n} pages")
    sys.exit(1 if differ else 0)


if __name__ == "__main__":
    main(sys.argv[1:])
