"""How a change the weekly pass makes lands (docs/technical.md, "The weekly refinement"): `review` has a fresh reviewer
read it, up to twice a branch, and `land` takes only a diff a review passed, as one commit fast-forwarded onto the
repo's default branch: through a pull request where the remote is GitHub, otherwise pushed to the remote straight, or
onto the checkout's own branch where it has no remote or that branch is strictly ahead of the remote's."""
import contextlib
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import yaml

from engram import claude_env, config, frontmatter, llm, refine, release
from engram.paths import PAGE, SPECS

ROUNDS = 2  # a review, and one more after the owner's one fix
CAP = 5.0  # what one review may spend
HOSTED = re.compile(r"github\.com[:/]([^/]+/[^/]+?)(?:\.git)?/?$")  # a remote that takes pull requests, and its owner/name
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


def _git(cwd: Path, *args: str, strip: bool = True) -> str:
    r = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True,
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


def _remote(repo: Path) -> str:
    """The url of the repo's remote, "" where it has none."""
    return subprocess.run(["git", "-C", str(repo), "config", "--get", "remote.origin.url"], capture_output=True,
                          text=True).stdout.strip()


def target(repo: Path) -> tuple[str, str]:
    """(the repo's default branch, the ref a pass branches from and lands on), as `refine.default` has it once the remote's
    branches are fetched and its HEAD asked of it now, kept as origin/HEAD. Never the branch the checkout has open."""
    if _remote(repo):
        _git(repo, "fetch", "-q", "origin")
        _git(repo, "remote", "set-head", "origin", "--auto")
    if not (at := refine.default(repo))[0]:
        sys.exit(f"engram refine: {repo} has no remote and no main or master branch to land on")
    return at


def _change(worktree: Path, landing: bool = False) -> dict:
    """What a pass's worktree would land: its repo, branch and target, its one commit and its diff, what the owner would
    be told, and a mark of the two that a review vouches for, as `refine.change` reads them. More than one commit, a diff
    patch-id finds no patch in, or under a pass a path it may not change, is refused here, before a review is paid for;
    a branch holding commits from a default branch that moved or was rewritten under it is told the `git rebase --onto`
    that replays only its own. For `land`, a commit the default branch has already, the remote's or the checkout's,
    comes back `taken`, from there: a landing cut short after one took it leaves it so."""
    repo = Path(_git(worktree, "rev-parse", "--path-format=absolute", "--git-common-dir")).parent
    branch = _git(worktree, "symbolic-ref", "--short", "HEAD")
    if not branch.startswith("refinement/"):
        sys.exit(f"engram refine: {worktree} is on {branch}, not a refinement branch")
    if _git(worktree, "status", "--porcelain"):
        sys.exit(f"engram refine: {worktree} has uncommitted changes; what lands is what's committed")
    name, ref = target(repo)
    commit = _git(worktree, "rev-parse", "HEAD")
    on = [r for r in (f"refs/remotes/origin/{name}", f"refs/heads/{name}") if landing and subprocess.run(
        ["git", "-C", str(repo), "merge-base", "--is-ancestor", commit, r], capture_output=True).returncode == 0]
    ref = (on or [ref])[0]
    at = {"repo": repo, "worktree": worktree, "remote": _remote(repo), "push": ref.startswith("refs/remotes/"),
          "branch": branch, "target": name, "ref": ref}
    if on:
        return at | {"commit": commit, "taken": True}
    base = _git(worktree, "merge-base", ref, "HEAD")
    diff, told, mark = refine.change(worktree, base, "HEAD")
    if not diff:
        sys.exit(f"engram refine: {branch} changes nothing")
    if len(commits := _git(worktree, "rev-list", f"{base}..HEAD").split()) != 1:
        sys.exit(f"engram refine: {branch} holds commits {(short := ref.split('/', 2)[-1])} doesn't have, from the default "
                 f"branch it left, which moved or was rewritten since; replay only its own onto {short} with "
                 f"`git rebase --onto {short} {fork}` and run this again" if (fork := _fork(repo, name, base, commit)) else
                 f"engram refine: {branch} has {len(commits)} commits; a change lands as one, so one revert undoes it: "
                 f"squash them")
    changes = _git(worktree, "-c", "core.quotepath=off", "diff", "--no-renames", "--ignore-submodules=none", "--name-status",
                   base, "HEAD").splitlines()
    names = [c.split("\t", 1)[1] for c in changes]
    if os.environ.get("ENGRAM_REFINE") and (off := [n for n in names if refine.off_limits(n)]):
        sys.exit(f"engram refine: the weekly pass may not change {', '.join(off)}; write it as a spec, or leave an "
                 f"approved one `blocked:` for a session to build")
    if not mark:
        sys.exit(f"engram refine: git patch-id finds no patch in {branch}'s diff, so no review can vouch for it; "
                 f"write it as a spec")
    return at | {"base": base, "commit": commits[0], "changes": changes, "diff": diff, "told": told, "patch": mark}


def _fork(repo: Path, name: str, base: str, commit: str) -> str:
    """Where a branch left the default branch, past the base it now shares with it, by the reflogs of both the checkout's
    branch and the remote's, so a route that flipped since (someone else pushed; the owner reset to the remote's) still
    finds it: the newer of the two, "" where neither is past the base."""
    git = lambda *a: subprocess.run(["git", "-C", str(repo), *a], capture_output=True, text=True)
    forks = [f for r in (f"refs/heads/{name}", f"refs/remotes/origin/{name}")
             if (f := git("merge-base", "--fork-point", r, commit).stdout.strip()) and f != base
             and git("merge-base", "--is-ancestor", base, f).returncode == 0]
    return next((f for f in forks if all(git("merge-base", "--is-ancestor", g, f).returncode == 0 for g in forks)), "")


def _only_new_specs(worktree: Path, ch: dict) -> bool:
    return all(c.startswith("A\t") and _new_spec(worktree, c[2:]) for c in ch["changes"])


def _record(row: dict) -> None:
    row = {"week": refine.week(), "started": datetime.now().isoformat(timespec="seconds"), **row}
    with (refine._dir() / "reviews.jsonl").open("a") as f:
        f.write(json.dumps(row) + "\n")


def review(worktree: Path, spec: Path | None = None, runner=None) -> tuple[bool, str]:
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
    area = next((n for n, r in refine.repos().items() if r.resolve() == ch["repo"].resolve()), ch["repo"].name)
    verdict, findings, began = "none", [], time.time()

    def row(r) -> dict | None:  # with no cost reported (failed, timed out, stopped) at its cap; never started, nothing
        res = None
        with contextlib.suppress(AttributeError, TypeError, ValueError):  # what ended it has no stdout
            res = json.loads(r.stdout)
        res = res if isinstance(res, dict) else None
        llm.record(res, model=s.model, ok=bool(res) and not res.get("is_error"), began=began,
                   unknown=0.0 if isinstance(r, OSError) else CAP, area=area, stage="review",
                   **({"job": refine.WEEKLY} if weekly else {}))
        return res
    # from outside every repo, as the pass runs, so no repo's hooks see it
    res = llm.run(cmd, prompt, cwd=refine._work(), env=claude_env.clean(), timeout=refine.REVIEW_TIMEOUT, row=row,
                  runner=runner)
    with contextlib.suppress(ValueError, TypeError, AttributeError, llm.Unreadable):  # no verdict
        reply = llm.parse(res.get("result") or "")
        found = reply.get("findings")
        findings = [{"where": str(f.get("where", "")), "what": str(f.get("what", ""))} for f in found
                    if isinstance(f, dict)] if isinstance(found, list) else []
        if not res.get("is_error") and reply.get("verdict") in ("pass", "object"):
            verdict = reply["verdict"]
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
    return subprocess.run(release.TESTS, cwd=checkout, env=env, capture_output=True, text=True)


def _gh(*args: str) -> str:
    try:
        r = subprocess.run(["gh", *args], capture_output=True, text=True)
    except FileNotFoundError:
        sys.exit("engram refine: gh isn't installed on this box, and a change to a repo on GitHub lands through it; "
                 "nothing landed")
    if r.returncode:
        sys.exit(f"engram refine: gh {' '.join(args[:2])}: {(r.stderr or r.stdout).strip()}")
    return r.stdout.strip()


def _rebase(ch: dict) -> str:
    on = ch["ref"].split("/", 2)[-1]
    return (f"engram refine: {ch['branch']} won't fast-forward onto {on}; rebase it once on {on}, run the checks and land "
            f"again, or write it as a spec")


def _push(ch: dict) -> None:
    """The reviewed commit put on the default branch as a fast-forward, never forced, so it fails whole when the branch
    moved, and what lands is the commit the tests passed: pushed to the remote, or onto the checkout's own branch (merged
    in the checkout when it has that branch open, never over the owner's edits). A push whose answer was lost after the
    remote took it is read back from the remote."""
    repo, commit, target = ch["repo"], ch["commit"], ch["target"]
    git = lambda *a: subprocess.run(["git", "-C", str(repo), *a], capture_output=True, text=True)
    if ch["push"]:
        r = git("push", "-q", "origin", f"{commit}:refs/heads/{target}")
    elif git("symbolic-ref", "-q", "--short", "HEAD").stdout.strip() == target:
        r = git("merge", "-q", "--ff-only", commit)
    else:  # refuses a branch another worktree has open
        r = git("fetch", "-q", ".", f"{commit}:refs/heads/{target}")
    if not r.returncode:
        return
    if ch["push"]:
        git("fetch", "-q", "origin", target)
    if git("merge-base", "--is-ancestor", commit, ch["ref"]).returncode == 0:
        return
    if git("rev-parse", ch["ref"]).stdout.strip() != ch["base"]:
        sys.exit(_rebase(ch))
    sys.exit(f"engram refine: {ch['branch']} didn't reach {target}, so nothing landed; land it again once "
             f"{'the remote takes it' if ch['push'] else 'what is in the way is gone'}: {(r.stderr or r.stdout).strip()}")


def _pull_request(ch: dict, slug: str) -> str:
    """A landing on GitHub, by its pull request's url: the branch pushed and its pull request opened (or one a landing
    cut short left open, taken up), then the reviewed commit pushed onto the default branch, which GitHub marks the pull
    request merged by. One that doesn't land is closed and its branch deleted, so a landing given up leaves neither."""
    repo, branch = ch["repo"], ch["branch"]
    body = "\n".join([*ch["told"], "", "A fresh review passed this diff, and the repo's tests, before this pull request "
                                      "opened: it merges at once."])
    try:
        _git(repo, "push", "-q", "--force", "origin", f"{ch['commit']}:refs/heads/{branch}")
        url = (_open(slug, branch) or [{}])[0].get("url") or _gh(
            "pr", "create", "-R", slug, "--base", ch["target"], "--head", branch, "--title",
            _git(repo, "log", "-1", "--format=%s", ch["commit"]), "--body", body).splitlines()[-1]
        _push(ch)
    except SystemExit:
        _withdraw(repo, slug, branch)
        raise
    return url


def _withdraw(repo: Path, slug: str, branch: str) -> None:
    """Each pull request the branch has open on GitHub closed, and the branch deleted there, which closes one gh can't,
    so none can land the change."""
    with contextlib.suppress(SystemExit):
        for p in _open(slug, branch):
            _gh("pr", "close", p["url"], "-R", slug)
    subprocess.run(["git", "-C", str(repo), "push", "-q", "origin", "--delete", branch], capture_output=True)


def _open(slug: str, branch: str) -> list[dict]:
    """This branch's open pull requests on GitHub."""
    return json.loads(_gh("pr", "list", "-R", slug, "--head", branch, "--state", "open", "--json", "url") or "[]")


def _merged(ch: dict, slug: str) -> tuple[str, str] | None:
    """(the commit, the url) of a pull request of this branch merged on GitHub with the reviewed commit as its head,
    which a landing cut short after it opened leaves, should its owner merge it there."""
    found = json.loads(_gh("pr", "list", "-R", slug, "--head", ch["branch"], "--state", "merged", "--json",
                           "url,headRefOid,mergeCommit") or "[]")
    return next(((p["mergeCommit"]["oid"], p["url"]) for p in found
                 if p.get("headRefOid") == ch["commit"] and (p.get("mergeCommit") or {}).get("oid")), None)


def _tidy(repo: Path, slug: str) -> None:
    """Each `refinement/` branch a landing here left on GitHub, deleted once a pull request with the very commit it holds
    reads merged, and only while it holds that commit: GitHub marks one merged, sometimes a while after the push that
    lands it, and deleting it while it still reads open, or once it's pushed again, would close one unmerged."""
    landed = {r["branch"] for r in refine.reviews() if r["repo"] == str(repo) and "landed" in r}
    for sha, ref in (l.split("\t") for l in _git(repo, "ls-remote", "--heads", "origin", "refinement/*").splitlines()):
        if (b := ref.removeprefix("refs/heads/")) in landed and sha in {p.get("headRefOid") for p in json.loads(_gh(
                "pr", "list", "-R", slug, "--head", b, "--state", "merged", "--json", "headRefOid") or "[]")}:
            subprocess.run(["git", "-C", str(repo), "push", "-q", f"--force-with-lease={b}:{sha}", "origin", "--delete", b],
                           capture_output=True)


def _catch_up(repo: Path, target: str) -> str:
    """The checkout brought to what landed, only when it has the default branch open, and never over the owner's edits
    or commits: a merge that can't fast-forward is refused whole."""
    if subprocess.run(["git", "-C", str(repo), "symbolic-ref", "-q", "--short", "HEAD"], capture_output=True,
                      text=True).stdout.strip() != target:
        return ""
    if subprocess.run(["git", "-C", str(repo), "merge", "-q", "--ff-only", f"origin/{target}"], capture_output=True).returncode:
        return f"; this checkout's {target} stays behind it, with edits or commits in the way, until a pull brings it in: leave it"
    return ""


def land(worktree: Path) -> str:
    """Land a worktree's one commit on the repo's default branch, only as a review passed that very diff (a rebase that
    leaves the diff alone needs no second look; a branch that only adds open specs needs none), and after the repo's full
    test set passes in the worktree, as a fast-forward of that very commit: through a pull request where the remote is
    GitHub, otherwise pushed to the remote's default branch, or with no remote, onto the repo's own. Nothing lands until
    the default branch has it, so a test or push that fails leaves the worktree to land again. A landing cut short after
    the remote took it is found by the next. The landed commit is logged as reviewed for the check at the pass's end, and
    the worktree and branch are cleared. Where the checkout's default branch is strictly ahead of the remote's (the
    owner's commits, unpushed), it lands there alone, with no pull request and no push: pushing theirs is the owner's
    call; a pull request on GitHub that a landing of it cut short left open, before the route flipped, is closed first,
    whether this one lands or not."""
    ch = _change(worktree, landing=True)
    repo, branch, target = ch["repo"], ch["branch"], ch["target"]
    begun = {r["landing"] for r in refine.reviews() if "landing" in r and r["repo"] == str(repo) and r["branch"] == branch}
    started = ch["commit"] in begun
    slug = (m := HOSTED.search(ch["remote"])) and m[1]
    hosted = ch["push"] and slug
    left = slug if hosted or begun else None  # where a landing of it may have left a pull request
    if left and not ch["push"]:  # the checkout's route: merging one on GitHub would land it again
        _withdraw(repo, left, branch)
    if ch.get("taken"):
        if not started:
            sys.exit(f"engram refine: {branch} changes nothing {target} doesn't have")
        return _finish(ch, ch["commit"], "", left)
    if not _only_new_specs(worktree, ch):
        last = [r for r in refine.reviews() if r["repo"] == str(repo) and r["branch"] == branch and "verdict" in r][-1:]
        if not last or last[0]["verdict"] != "pass" or last[0]["patch"] != ch["patch"]:
            sys.exit(f"engram refine: no review passed this diff on {branch}; run: engram refine review {worktree}")
    if hosted and (merged := _merged(ch, hosted)) and started:  # asked first, so a gh that can't answer stops it here
        return _finish(ch, *merged, hosted)
    if ch["base"] != _git(repo, "rev-parse", ch["ref"]):
        sys.exit(_rebase(ch))
    if (r := tests(worktree)) and r.returncode:
        said = "\n".join((r.stdout + r.stderr).strip().splitlines()[-20:])
        sys.exit(f"engram refine: the tests fail on {branch}; nothing landed\n{said}".rstrip())
    _record({"repo": str(repo), "branch": branch, "landing": ch["commit"]})  # so the next finds it, if this is cut short
    if hosted:
        return _finish(ch, ch["commit"], _pull_request(ch, hosted), hosted)
    _push(ch)
    return _finish(ch, ch["commit"], "", left)


def _finish(ch: dict, landed: str, url: str, slug: str | None) -> str:
    """A landing the default branch has, logged as reviewed, then cleared: the worktree and branch, and on GitHub each
    branch a landing left there whose pull request reads merged. The checkout then catches up where it can."""
    repo, branch, target = ch["repo"], ch["branch"], ch["target"]
    _record({"repo": str(repo), "branch": branch, "landed": [landed], "patch": refine.mark(repo, landed)})
    with contextlib.suppress(SystemExit):
        if slug:
            _tidy(repo, slug)
    _git(repo, "worktree", "remove", "--force", str(ch["worktree"]))
    _git(repo, "branch", "-D", branch)
    if not ch["remote"]:
        return f"landed {branch} on {target}, this repo's own branch: it has no remote"
    if not ch["push"]:
        return f"landed {branch} on {target} in this checkout only, beside the owner's unpushed commits: it waits for their push"
    return f"landed {branch} on {target}" + (f" through {url}" if url else "") + _catch_up(repo, target)
