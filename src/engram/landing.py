"""How a change the weekly pass makes lands (docs/technical.md, "The weekly refinement"): `review` has a fresh reviewer
read it, up to twice a branch, and `land` takes only a diff a review passed, as one commit on the repo's default branch:
through a pull request where the remote is GitHub, otherwise pushed to the remote straight."""
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import yaml

from engram import claude_env, config, frontmatter, llm, refine
from engram.paths import PAGE, SPECS

ROUNDS = 2  # a review, and one more after the owner's one fix
CAP = 5.0  # what one review may spend
HOSTED = re.compile(r"github\.com[:/]([^/]+/[^/]+?)(?:\.git)?/?$")  # a remote that takes pull requests, and its owner/name
TESTS = ["uv", "run", "--quiet", "python", "-m", "pytest", "-q", "-p", "no:cacheprovider"]  # a repo's full test set
PROMPT = """You review one change before it lands in {repo}. An agent wrote it unattended, and no person reads it before \
it lands, so your verdict is the only check on it. You didn't write it and you have none of its author's reasoning. Read \
only. The checkout it would land from is {worktree}; read the code around the diff, not only the diff.

The repo's jobs and the rules this change has to meet are in {page}, under Jobs and "How the weekly pass may change this \
repo". Its working rules are in its AGENTS.md or CLAUDE.md.
{spec}
What its author will tell the owner it does: {line}

Object if any of these holds, and say where, in what state, and what goes wrong:
- It breaks something, or doesn't do what that line says.
- It fails a rule on that page. Judge what the change does when it runs, not which paths it touches: a change to what gets \
filed into the record, how, or by what is a spec, unless the owner approved one naming it.
- It treats a symptom: the fix isn't at the first place the system went wrong, or a guard, retry or swallowed error hides \
the fault, or the same fault stays elsewhere.
- Its claim isn't proven: nothing it ran or added would fail if the change were wrong.
- It adds what the change doesn't need.

Don't object on taste. A small, clean change passes.
{earlier}
Reply with JSON only: {{"verdict": "pass" or "object", "findings": [{{"where": "...", "what": "..."}}]}}

The diff:

{diff}
"""
APPROVED = """
The owner approved the spec this builds, {spec}, so what its plan names needn't meet that page's rules. Its must-pass \
questions and safety rules outrank its plan: object if a test passes while the concern it stands for still bites.
"""
EARLIER = """
A first review objected, below, and the author fixed it. Check each is fixed at its root, then review the whole change as \
it stands, the fix included, on your own judgment:
{findings}
"""


def _git(cwd: Path, *args: str, stdin: str | None = None, strip: bool = True) -> str:
    r = subprocess.run(["git", "-C", str(cwd), *args], input=stdin, capture_output=True, text=True,
                       errors="surrogateescape")  # a record's bytes needn't be UTF-8
    if r.returncode:
        sys.exit(f"engram refine: git {' '.join(args)}: {(r.stderr or r.stdout).strip()}")
    return r.stdout.strip() if strip else r.stdout


def _new_spec(worktree: Path, name: str) -> bool:
    """Whether a file the branch adds is an idea written down: an open spec, which changes nothing until the owner says yes."""
    if Path(name).parent != Path(SPECS) or not name.endswith(".md"):
        return False
    try:
        return (frontmatter.split(_git(worktree, "show", f"HEAD:{name}", strip=False))[0] or {}).get("status") == "open"
    except (ValueError, yaml.YAMLError):
        return False


def _target(repo: Path) -> str:
    """The repo's default branch: the remote's HEAD, asked of it now and kept as origin/HEAD, with its branches fetched.
    Never the branch the checkout has open."""
    _git(repo, "fetch", "-q", "origin")
    _git(repo, "remote", "set-head", "origin", "--auto")
    return _git(repo, "symbolic-ref", "--short", "refs/remotes/origin/HEAD").removeprefix("origin/")


def _change(worktree: Path) -> dict:
    """What a pass's worktree would land: its repo, branch and target, its one commit and its diff, what the owner would
    be told, and a mark of the two that a review vouches for. Every byte of the diff counts, and its place in the file
    doesn't, so a rebase that leaves it alone keeps the mark. More than one commit, or under a pass a path it may not
    change, is refused here, before a review is paid for."""
    repo = Path(_git(worktree, "rev-parse", "--path-format=absolute", "--git-common-dir")).parent
    branch = _git(worktree, "symbolic-ref", "--short", "HEAD")
    if not branch.startswith("refinement/"):
        sys.exit(f"engram refine: {worktree} is on {branch}, not a refinement branch")
    if _git(worktree, "status", "--porcelain"):
        sys.exit(f"engram refine: {worktree} has uncommitted changes; what lands is what's committed")
    target = _target(repo)
    base = _git(worktree, "merge-base", f"origin/{target}", "HEAD")
    diff = _git(worktree, "diff", "--no-renames", base, "HEAD", strip=False)
    if not diff:
        sys.exit(f"engram refine: {branch} changes nothing")
    if len(commits := _git(worktree, "rev-list", f"{base}..HEAD").split()) != 1:
        sys.exit(f"engram refine: {branch} has {len(commits)} commits; a change lands as one, so one revert undoes it: "
                 f"squash them")
    changes = _git(worktree, "-c", "core.quotepath=off", "diff", "--no-renames", "--name-status", base, "HEAD").splitlines()
    names = [c.split("\t", 1)[1] for c in changes]
    if os.environ.get("ENGRAM_REFINE") and (off := [n for n in names if refine.off_limits(n)]):
        sys.exit(f"engram refine: the weekly pass may not change {', '.join(off)}; write it as a spec, or leave an "
                 f"approved one `blocked:` for a session to build")
    told = [l.split(":", 1)[1].strip() for l in _git(worktree, "log", "--format=%B", f"{base}..HEAD").splitlines()
            if l.startswith(f"{refine.TRAILER}: ")]
    patch = _git(worktree, "patch-id", "--verbatim", stdin=diff).split(" ")[0]
    mark = hashlib.sha256("\n".join([patch, *told]).encode(errors="surrogateescape")).hexdigest()
    return {"repo": repo, "branch": branch, "target": target, "base": base, "commit": commits[0], "changes": changes,
            "diff": diff, "told": told, "patch": mark}


def _only_new_specs(worktree: Path, ch: dict) -> bool:
    return all(c.startswith("A\t") and _new_spec(worktree, c[2:]) for c in ch["changes"])


def _record(row: dict) -> None:
    row = {"week": refine.week(), "started": datetime.now().isoformat(timespec="seconds"), **row}
    with (refine._dir() / "reviews.jsonl").open("a") as f:
        f.write(json.dumps(row) + "\n")


def review(worktree: Path, spec: Path | None = None, runner=subprocess.run) -> tuple[bool, str]:
    """A fresh reviewer's verdict on what the worktree has committed, kept for `land`: (passed, what to tell the pass).
    Anything but a clear pass, a reply that doesn't read included, doesn't pass."""
    ch = _change(worktree)
    past = [r for r in refine.reviews() if r["repo"] == str(ch["repo"]) and r["branch"] == ch["branch"] and "verdict" in r]
    if len(past) >= ROUNDS:
        sys.exit(f"engram refine: {ch['branch']} has had its {ROUNDS} reviews; write it as a spec")
    if spec and not (spec.resolve().is_relative_to((ch["repo"] / SPECS).resolve()) and spec.exists()
                     and (frontmatter.split(spec.read_text())[0] or {}).get("status") == "approved"):
        sys.exit(f"engram refine: {spec} isn't a spec the owner approved, in {ch['repo'] / SPECS}")
    s, weekly = config.get().refine, bool(os.environ.get("ENGRAM_REFINE"))  # set only in the weekly pass's env
    if weekly and s.weekly_cap - refine.spent(refine.week()) < CAP:  # the running pass counted at its whole cap
        sys.exit("engram refine: the week's money can't pay for a review; write it as a spec")
    line = " / ".join(ch["told"]) or "(nothing: it carries no Refinement line, which is itself a fault)"
    objected = [f for r in past if r["verdict"] == "object" for f in r["findings"]]
    prompt = PROMPT.format(repo=ch["repo"].name, worktree=worktree, page=ch["repo"] / PAGE, line=line, diff=ch["diff"],
                           spec=APPROVED.format(spec=spec) if spec else "",
                           earlier=EARLIER.format(findings="\n".join(f"- {f['where']}: {f['what']}" for f in objected))
                           if objected else "")
    cmd = ["claude", "-p", "--model", s.model, "--effort", "high", "--output-format", "json", "--max-budget-usd", f"{CAP:.2f}",
           "--tools", "Read,Grep,Glob", "--strict-mcp-config", "--setting-sources", "project", "--no-session-persistence",
           "--add-dir", str(worktree), "--add-dir", str((ch["repo"] / PAGE).parent)]
    refine._work().mkdir(parents=True, exist_ok=True)
    verdict, findings, res, began = "none", [], None, time.time()
    try:
        try:  # from outside every repo, as the pass runs, so no repo's hooks see it
            res = json.loads(runner(cmd, input=prompt, cwd=refine._work(), env=claude_env.clean(), capture_output=True,
                                    text=True, errors="replace", timeout=refine.REVIEW_TIMEOUT).stdout)
            reply = llm.parse(res.get("result") or "")
            found = reply.get("findings")
            findings = [{"where": str(f.get("where", "")), "what": str(f.get("what", ""))} for f in found
                        if isinstance(f, dict)] if isinstance(found, list) else []
            if not res.get("is_error") and reply.get("verdict") in ("pass", "object"):
                verdict = reply["verdict"]
        except (OSError, ValueError, TypeError, AttributeError, subprocess.SubprocessError, llm.Unreadable):
            pass  # no verdict
    finally:  # one that reported no cost (it failed, timed out or was interrupted) is counted at its whole cap
        res = res if isinstance(res, dict) else None
        area = next((n for n, r in refine.repos().items() if r.resolve() == ch["repo"].resolve()), ch["repo"].name)
        llm.record(res, model=s.model, ok=bool(res) and not res.get("is_error"), began=began, unknown=CAP, area=area,
                   stage="review", **({"job": refine.WEEKLY} if weekly else {}))
    _record({"repo": str(ch["repo"]), "branch": ch["branch"], "patch": ch["patch"], "verdict": verdict, "findings": findings})
    left = ROUNDS - len(past) - 1
    if verdict == "pass":
        return True, f"The review passed {ch['branch']}. Land it with: engram refine land {worktree}"
    told = "\n".join(f"- {f['where']}: {f['what']}" for f in findings) or "(the reviewer gave no verdict)"
    return False, f"{ch['branch']} doesn't land yet.\n{told}\n" + (
        "One more review is left: use it only if the fault is fixable at its root cause." if left else
        "No review is left: drop the change, and mark its approved spec `blocked:` with why." if spec else
        "No review is left: drop the change and write it as a spec, with these findings as its evidence.")


def tests(checkout: Path) -> subprocess.CompletedProcess | None:
    """The checkout's full test set, run in it, where it has one (a pyproject.toml beside a tests/ folder), with none of
    the caller's ENGRAM_ settings, so a pass's fence never reaches a test; None where it has none."""
    if not ((checkout / "pyproject.toml").is_file() and (checkout / "tests").is_dir()):
        return None
    env = {k: v for k, v in os.environ.items() if not k.startswith("ENGRAM_")}
    return subprocess.run(TESTS, cwd=checkout, env=env, capture_output=True, text=True)


def _gh(*args: str) -> str:
    r = subprocess.run(["gh", *args], capture_output=True, text=True)
    if r.returncode:
        sys.exit(f"engram refine: gh {' '.join(args[:2])}: {(r.stderr or r.stdout).strip()}")
    return r.stdout.strip()


def _pull_request(ch: dict, slug: str) -> tuple[str, str]:
    """(the landed commit, the pull request): the branch pushed, its pull request opened (or the one still open from a
    landing cut short taken up again) and merged at once, since the review passed it, by rebase, which keeps it one
    commit with its own message. GitHub gives the commit a new id, so it's read back from the merge."""
    gh = lambda *a: _gh(*a, "-R", slug)
    found = json.loads(gh("pr", "list", "--head", ch["branch"], "--state", "open", "--json", "url") or "[]")
    _git(ch["repo"], "push", "-q", "--force", "origin", f"{ch['commit']}:refs/heads/{ch['branch']}")
    body = "\n".join([*ch["told"], "", "A fresh review passed this diff before this pull request opened: it merges at once."])
    url = found[0]["url"] if found else gh("pr", "create", "--base", ch["target"], "--head", ch["branch"], "--title",
                                            _git(ch["repo"], "log", "-1", "--format=%s", ch["commit"]),
                                            "--body", body).splitlines()[-1]
    gh("pr", "merge", url, "--rebase", "--match-head-commit", ch["commit"])
    pr = json.loads(gh("pr", "view", url, "--json", "state,mergeCommit"))
    if pr.get("state") != "MERGED" or not (pr.get("mergeCommit") or {}).get("oid"):
        sys.exit(f"engram refine: {url} didn't merge ({pr.get('state')}); it isn't landed")
    subprocess.run(["git", "-C", str(ch["repo"]), "push", "-q", "origin", "--delete", ch["branch"]],
                   capture_output=True)  # the host may have deleted it on merge; one left there is clutter, never work
    _git(ch["repo"], "fetch", "-q", "origin", ch["target"])
    return pr["mergeCommit"]["oid"], url


def _catch_up(repo: Path, target: str) -> str:
    """The checkout brought to what landed, only when it has the default branch open, and never over the owner's edits
    or commits: a merge that can't fast-forward is refused whole."""
    if subprocess.run(["git", "-C", str(repo), "symbolic-ref", "-q", "--short", "HEAD"], capture_output=True,
                      text=True).stdout.strip() != target:
        return ""
    if subprocess.run(["git", "-C", str(repo), "merge", "-q", "--ff-only", f"origin/{target}"], capture_output=True).returncode:
        return f"; this checkout's {target} doesn't have it yet, with edits or commits in the way: pull it once they're in"
    return ""


def land(worktree: Path) -> str:
    """Land a worktree's one commit on the repo's default branch, only as a review passed that very diff (a rebase that
    leaves the diff alone needs no second look; a branch that only adds open specs needs none), as a fast-forward, and
    after the repo's full test set passes in the worktree: through a pull request that merges at once where the remote is
    GitHub, otherwise pushed to the remote's default branch. Nothing lands until the remote has it, so a test, push or
    merge that fails leaves the worktree to land again. The landed commit is logged as reviewed for the check at the
    pass's end, and the worktree and branch are cleared."""
    ch = _change(worktree)
    repo, branch, target = ch["repo"], ch["branch"], ch["target"]
    if not _only_new_specs(worktree, ch):
        last = [r for r in refine.reviews() if r["repo"] == str(repo) and r["branch"] == branch and "verdict" in r][-1:]
        if not last or last[0]["verdict"] != "pass" or last[0]["patch"] != ch["patch"]:
            sys.exit(f"engram refine: no review passed this diff on {branch}; run: engram refine review {worktree}")
    if ch["base"] != _git(repo, "rev-parse", f"origin/{target}"):
        sys.exit(f"engram refine: {branch} won't fast-forward; rebase it once on origin/{target}, run the checks and land "
                 f"again, or write it as a spec")
    if (r := tests(worktree)) and r.returncode:
        said = "\n".join((r.stdout + r.stderr).strip().splitlines()[-20:])
        sys.exit(f"engram refine: the tests fail on {branch}; nothing landed\n{said}".rstrip())
    if hosted := HOSTED.search(_git(repo, "config", "--get", "remote.origin.url")):
        landed, url = _pull_request(ch, hosted[1])
    else:
        r = subprocess.run(["git", "-C", str(repo), "push", "-q", "origin", f"{ch['commit']}:refs/heads/{target}"],
                           capture_output=True, text=True)
        if r.returncode:
            sys.exit(f"engram refine: the push of {branch} to {target} failed, so nothing landed; land it again once the "
                     f"remote takes it: {r.stderr.strip()}")
        landed, url = ch["commit"], ""
    _record({"repo": str(repo), "branch": branch, "landed": [landed]})
    _git(repo, "worktree", "remove", "--force", str(worktree))
    _git(repo, "branch", "-D", branch)
    return f"landed {branch} on {target}" + (f" through {url}" if url else "") + _catch_up(repo, target)
