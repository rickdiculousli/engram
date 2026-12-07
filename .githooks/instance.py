"""Guard that the public tree never leaks this host's owner name, home path, or configured domain repos."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from engram.config import ConfigError, load_host_config

os.environ.pop("ENGRAM_CONFIG", None)

PUBLIC = ["src", "tests", "docs", "skills", "examples", "README.md"]


def git(*args: str) -> str:
    return subprocess.run(["git", *args], capture_output=True, text=True).stdout


try:
    cfg = load_host_config()
except ConfigError:
    # Host config may still be v1 during side-by-side development; check home dir only.
    cfg = None

home = str(Path.home())
fixed = {home, home.replace("/", "-")}
owner = ""
dom_names: list[str] = []

if cfg is not None:
    if cfg.owner and cfg.owner.lower() != "the owner":
        owner = cfg.owner
    for name, dom in cfg.domains.items():
        dom_names.append(name)
        fixed.update(dom.remotes)
        rp = str(dom.resolved_path)
        fixed.add(rp)
        fixed.add(rp.replace(home, "~", 1))

existing_public = [p for p in PUBLIC if Path(p).exists()]
found: list[str] = []
if fixed and existing_public:
    found += git("grep", "--cached", "-n", "-I", "-F", *(a for f in sorted(fixed) for a in ("-e", f)), "--", *existing_public).splitlines()
if owner and existing_public:
    found += git("grep", "--cached", "-n", "-I", "-i", "-w", "-e", owner, "--", *existing_public).splitlines()
if dom_names and Path("src").exists():
    found += git("grep", "--cached", "-n", "-I", "-i", "-w", *(a for n in dom_names for a in ("-e", n)), "--", "src").splitlines()

if found:
    print(
        "pre-commit: public tree references host-specific data (owner, path, remote, or domain name):",
        *found[:20],
        sep="\n  ",
        file=sys.stderr,
    )
    sys.exit(1)
