"""The pre-commit's check of a compiled wiki: only the compiler changes `wiki/`, and wiki syntax stays out of the folders
the owner's writing is published from."""
import os
import subprocess
from pathlib import Path

WIKI, WIKI_ENV = "wiki/", "ENGRAM_WIKI"  # the compiled wiki, which only the compiler's commits (marked by the env) change
OBSIDIAN = ("[[", "> [!")  # wiki syntax, refused in the owner's commits to the folders `[wiki] plain` names


def _staged(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), "diff", "--cached", *args], capture_output=True, text=True).stdout


def staged_wiki_violations(repo: Path, plain: list[str] = ()) -> tuple[list[str], list[str]]:
    """(paths under `wiki/` a commit changes that isn't the compiler's, added lines carrying wiki syntax in a folder
    kept plain). Only the compiler writes the wiki; the owner's own writing stays free of its syntax."""
    if os.environ.get(WIKI_ENV):
        return [], []
    hand = [l for l in _staged(repo, "--name-only", "--", WIKI).splitlines() if l.strip()]
    pasted = []
    if plain:
        file = ""
        for l in _staged(repo, "-U0", "--", *plain).splitlines():
            if l.startswith("+++ "):
                file = l[6:] if l.startswith("+++ b/") else ""
            elif l.startswith("+") and not l.startswith("+++") and any(x in l for x in OBSIDIAN):
                pasted.append(f"{file}: {l[1:].strip()[:80]}")
    return hand, pasted
