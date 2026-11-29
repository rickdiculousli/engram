"""A pass's change lands only through a fresh review, and a pass that stopped short reads as failed."""
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from conftest import git, make_repo
from engram import landing, llm, refine
from test_refine import call


@pytest.fixture
def repo(env):
    tmp = env["tmp"]
    remote = tmp / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
    r = make_repo(tmp / "notes", {".engram/README.md": "## Jobs\n", "a.txt": "one\n"})
    git(r, "branch", "-M", "main")
    git(r, "remote", "add", "origin", str(remote))
    git(r, "push", "-q", "origin", "main")
    cfg = tmp / "config.toml"
    cfg.write_text(f'[refine]\nrepo = "{r}"\nweekly_cap = 50\n' + (cfg.read_text() if cfg.exists() else ""))
    return r


def change(repo, name="tidy", files=None):
    w = repo.parent / f"wt-{name}"
    git(repo, "worktree", "add", "-q", "-b", f"refinement/2026-01-01-{name}", str(w), "main")
    for f, text in (files or {"a.txt": "two\n"}).items():
        (w / f).parent.mkdir(parents=True, exist_ok=True)
        (w / f).write_text(text)
    git(w, "add", "-A")
    git(w, "commit", "-q", "-m", f"{name}\n\nRefinement: the line the owner reads")
    return w


def reviewer(*replies, cost=1.25):
    """A stand-in reviewer: answers in turn, and keeps what it was asked."""
    calls, replies = [], iter(replies)

    def run(cmd, **kw):
        calls.append({"cmd": cmd, "prompt": kw["input"]})
        reply = next(replies)
        return type("P", (), {"stdout": json.dumps({"total_cost_usd": cost, "result": reply})})()
    return run, calls


PASS = '{"verdict": "pass", "findings": []}'
OBJECT = '{"verdict": "object", "findings": [{"where": "a.txt:1", "what": "wrong"}]}'


def test_a_change_with_no_passing_review_doesnt_land_and_one_that_passed_does(repo):
    w = change(repo)
    with pytest.raises(SystemExit, match="no review passed"):
        landing.land(w)
    run, calls = reviewer(PASS)
    assert landing.review(w, runner=run)[0]
    c = calls[0]
    assert "the line the owner reads" in c["prompt"] and "+two" in c["prompt"] and str(w) in c["prompt"]
    assert c["cmd"][c["cmd"].index("--tools") + 1] == "Read,Grep,Glob"  # it can only read
    assert "landed" in landing.land(w)
    assert (repo / "a.txt").read_text() == "two\n" and not w.exists()
    assert git(repo, "rev-parse", "origin/main") == git(repo, "rev-parse", "main")
    assert not git(repo, "branch", "--list", "refinement/*")


def test_one_fix_is_allowed_and_a_second_objection_ends_it(repo):
    w = change(repo)
    run, calls = reviewer(OBJECT, OBJECT, PASS)
    passed, told = landing.review(w, runner=run)
    assert not passed and "a.txt:1" in told and "One more review" in told
    (w / "a.txt").write_text("three\n")
    git(w, "commit", "-qa", "--amend", "--no-edit")
    passed, told = landing.review(w, runner=run)
    assert not passed and "write it as a spec" in told
    assert "a.txt:1: wrong" in calls[1]["prompt"]  # the second checks the first's findings were fixed
    with pytest.raises(SystemExit, match="had its 2 reviews"):
        landing.review(w, runner=run)
    with pytest.raises(SystemExit, match="no review passed"):
        landing.land(w)


def test_a_fix_after_the_pass_needs_its_own_review_and_a_clean_rebase_doesnt(repo):
    w = change(repo)
    assert landing.review(w, runner=reviewer(PASS)[0])[0]
    (repo / "b.txt").write_text("elsewhere\n")
    git(repo, "add", "b.txt")
    git(repo, "commit", "-qm", "the branch moved")
    git(repo, "push", "-q", "origin", "main")
    with pytest.raises(SystemExit, match="won't fast-forward onto origin/main; rebase it once on origin/main"):
        landing.land(w)
    git(w, "rebase", "-q", "origin/main")
    assert "landed" in landing.land(w)
    w = change(repo, "more", {"c.txt": "c\n"})
    assert landing.review(w, runner=reviewer(PASS)[0])[0]
    (w / "c.txt").write_text("changed after its review\n")
    git(w, "commit", "-qa", "--amend", "--no-edit")
    with pytest.raises(SystemExit, match="no review passed"):
        landing.land(w)


@pytest.mark.parametrize("reply", ["no json here", '{"verdict": "maybe"}', '{"findings": []}', ""])
def test_a_reply_that_isnt_a_clear_pass_doesnt_pass(repo, reply):
    w = change(repo)
    assert not landing.review(w, runner=reviewer(reply)[0])[0]
    with pytest.raises(SystemExit, match="no review passed"):
        landing.land(w)


def test_a_reviewer_that_fails_or_times_out_doesnt_pass_and_costs_its_cap(repo):
    w = change(repo)

    def hung(cmd, **kw):
        raise llm.TimedOut("timed out after 1 seconds")
    assert not landing.review(w, runner=hung)[0]
    assert refine.reviews()[-1]["verdict"] == "none" and llm.calls(stage="review")[-1]["usd"] == landing.CAP

    def stopped(cmd, **kw):
        raise llm.Stopped(signal.SIGTERM)  # stopped before it answered: its cost is still counted
    with pytest.raises(llm.Stopped):
        landing.review(change(repo, "next", {"d.txt": "d\n"}), runner=stopped)
    assert [(r["ok"], r["usd"]) for r in llm.calls(stage="review")][-1] == (0, landing.CAP)


def test_the_passs_reviews_count_toward_the_week_and_one_it_cant_pay_for_is_refused(repo, monkeypatch):
    monkeypatch.setenv("ENGRAM_REFINE", str(refine._dir()))
    landing.review(change(repo), runner=reviewer(PASS)[0])
    assert refine.spent(refine.week()) == 1.25
    call(47.0, job=refine.WEEKLY, run="t", area="x", stage="pass")
    with pytest.raises(SystemExit, match="can't pay"):
        landing.review(change(repo, "next", {"d.txt": "d\n"}), runner=reviewer(PASS)[0])


def test_a_review_from_the_owners_session_isnt_stopped_by_the_weeks_cap_nor_spends_it(repo):
    call(50.0, job=refine.WEEKLY, run="t", area="x", stage="pass")
    w = change(repo)
    assert landing.review(w, runner=reviewer(PASS)[0])[0] and "landed" in landing.land(w)
    assert refine.spent(refine.week()) == 50.0 and llm.calls(stage="review")[-1]["usd"] == 1.25


def test_a_branch_of_only_specs_lands_with_no_review(repo):
    w = change(repo, "spec", {".engram/specs/2026-01-01-idea.md": "---\nstatus: open\n---\n# Idea\n"})
    assert "landed" in landing.land(w)


def test_uncommitted_work_is_neither_reviewed_nor_landed(repo):
    w = change(repo)
    (w / "a.txt").write_text("not committed\n")
    with pytest.raises(SystemExit, match="uncommitted"):
        landing.review(w, runner=reviewer(PASS)[0])


def passing(result="All done."):
    return lambda cmd, **kw: type("P", (), {"returncode": 0, "stdout": json.dumps({"total_cost_usd": 2.0, "result": result}), "stderr": ""})()


def spec(repo, status="approved", extra=""):
    p = repo / ".engram/specs/2026-01-01-idea.md"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(f"---\nstatus: {status}\n{extra}---\n# The idea in plain words\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "the spec")
    git(repo, "push", "-q", "origin", "main")
    return p


def test_a_pass_that_reports_fine_with_an_approved_spec_unsettled_is_failed_and_told(repo, env):
    spec(repo)
    run = passing("Holding the commit until the review reports. Running: the review.")
    lines = refine.run("engram", runner=run, attached=True)
    assert any(": failed," in line for line in lines)
    row = [r for r in refine.ledger() if not r.get("job")][-1]
    assert not row["ok"] and "approved and not built: The idea in plain words" in row["error"]
    assert any("FAILED" in line and "The idea" in line for line in refine.status())


def test_a_settled_spec_and_a_clean_end_leave_the_pass_ok(repo):
    spec(repo, "approved", "blocked: >-\n  it needs something\n")
    refine.run("engram", runner=passing(), attached=True)
    assert [r for r in refine.ledger() if not r.get("job")][-1]["ok"]


def test_work_left_on_a_branch_or_landed_past_the_review_fails_the_pass(repo):
    w = change(repo)
    head = refine._head(repo)
    assert refine._unfinished(repo, [], head) == ["work left unlanded on refinement/2026-01-01-tidy"]
    landing.review(w, runner=reviewer(PASS)[0])
    landing.land(w)
    assert refine._unfinished(repo, [], head) == []  # reviewed and landed
    (repo / "e.txt").write_text("e\n")
    git(repo, "add", "e.txt")
    git(repo, "commit", "-qm", "straight in\n\nRefinement: none: slipped past")
    assert refine._unfinished(repo, [], head)[0].startswith("landed with no review: ")


def test_a_commit_put_past_the_review_on_the_checkouts_main_is_seen_while_the_pass_lands_on_the_remote(repo):
    git(repo, "commit", "-q", "--allow-empty", "-m", "the owner's, unpushed")
    git(repo, "checkout", "-q", "-b", "drafts")  # the owner has another branch open
    head = refine._head(repo)
    other = repo.parent / "other"  # someone else pushes, so the checkout's main has diverged: the remote's is the route
    subprocess.run(["git", "clone", "-q", str(repo.parent / "origin.git"), str(other)], check=True)
    git(other, "-c", "user.name=o", "-c", "user.email=o@example.com", "commit", "-q", "--allow-empty", "-m", "theirs")
    git(other, "push", "-q", "origin", "main")
    refine._head(repo)
    assert landing.target(repo)[1] == "refs/remotes/origin/main"
    straight = git(repo, "commit-tree", "main^{tree}", "-p", "main", "-m", "straight in\n\nRefinement: none: slipped past")
    git(repo, "update-ref", "refs/heads/main", straight.strip())  # onto the checkout's main, with no review
    assert refine._unfinished(repo, [], head) == [f"landed with no review: {straight[:8]}"]


def test_a_spec_the_owner_approved_during_the_pass_isnt_held_against_it(repo):
    head = refine._head(repo)
    spec(repo)
    assert refine._unfinished(repo, [], head) == []


def test_a_change_of_only_whitespace_or_of_the_owners_line_after_the_pass_needs_a_review(repo):
    w = change(repo, "indent", {"p.py": "if x:\n    run()\n"})
    assert landing.review(w, runner=reviewer(PASS)[0])[0]
    (w / "p.py").write_text("if x:\nrun()\n")  # out of its `if`, which a whitespace-blind mark wouldn't see
    git(w, "commit", "-qa", "--amend", "--no-edit")
    with pytest.raises(SystemExit, match="no review passed"):
        landing.land(w)
    w = change(repo, "told", {"t.txt": "t\n"})
    assert landing.review(w, runner=reviewer(PASS)[0])[0]
    git(w, "commit", "-q", "--amend", "-m", "told\n\nRefinement: something else entirely")
    with pytest.raises(SystemExit, match="no review passed"):
        landing.land(w)


@pytest.mark.parametrize("files, note", [
    ({".engram/specs/x.md": "---\nstatus: approved\n---\n# Self\n"}, "a new spec it approved itself"),
    ({".engram/specs/x.md": "---\nstatus: built\n---\n# Self\n"}, "a new spec already built"),
    ({".engram/specs/x.md": "no front matter\n"}, "not a spec"),
    ({".engram/specs/x.md": "---\nstatus: [open\n---\n"}, "front matter that won't read"),
    ({".engram/specs/tool.py": "x = 1\n"}, "not markdown"),
    ({".engram/specs/sub/x.md": "---\nstatus: open\n---\n"}, "a folder the page doesn't read"),
    ({".engram/specs/x.md": "---\nstatus: open\n---\n", "a.txt": "two\n"}, "something beside the spec"),
])
def test_only_a_new_open_spec_skips_the_review(repo, files, note):
    with pytest.raises(SystemExit, match="no review passed"):
        landing.land(change(repo, files=files))


def test_any_change_to_a_spec_already_there_is_reviewed(repo):
    p = spec(repo, "open")
    rel, text = ".engram/specs/2026-01-01-idea.md", p.read_text()
    for name, new in (("built", text.replace("open", "built")), ("edit", text + "more\n")):
        with pytest.raises(SystemExit, match="no review passed"):
            landing.land(change(repo, name, {rel: new}))
    w = repo.parent / "wt-gone"
    git(repo, "worktree", "add", "-q", "-b", "refinement/2026-01-01-gone", str(w), "main")
    git(w, "rm", "-q", rel)
    git(w, "commit", "-qm", "gone")
    with pytest.raises(SystemExit, match="no review passed"):
        landing.land(w)
    moved = repo.parent / "wt-moved"
    git(repo, "worktree", "add", "-q", "-b", "refinement/2026-01-01-moved", str(moved), "main")
    git(moved, "mv", "a.txt", ".engram/specs/a.md")
    git(moved, "commit", "-qm", "a rename into specs")
    with pytest.raises(SystemExit, match="no review passed"):
        landing.land(moved)


def test_a_new_spec_with_an_unusual_name_lands(repo):
    assert "landed" in landing.land(change(repo, files={".engram/specs/idée.md": "---\nstatus: open\n---\n# Idée\n"}))


def test_the_review_trusts_only_the_repos_own_copy_of_an_approved_spec(repo):
    p = spec(repo, "open")
    w = change(repo)
    with pytest.raises(SystemExit, match="isn't a spec the owner approved"):
        landing.review(w, p, runner=reviewer(PASS)[0])
    with pytest.raises(SystemExit, match="isn't a spec the owner approved"):
        landing.review(w, w / "a.txt", runner=reviewer(PASS)[0])
    p.write_text("---\nstatus: approved\n---\n# The idea\n")
    run, calls = reviewer(OBJECT, OBJECT)
    landing.review(w, p, runner=run)
    assert str(p) in calls[0]["prompt"]
    assert "`blocked:`" in landing.review(w, p, runner=run)[1]


def test_a_reply_marked_an_error_doesnt_pass_though_it_says_pass(repo):
    w = change(repo)
    run = lambda cmd, **kw: type("P", (), {"stdout": json.dumps({"is_error": True, "total_cost_usd": 1.0, "result": PASS})})()
    assert not landing.review(w, runner=run)[0]


def test_a_running_pass_counts_at_its_cap_so_the_week_never_passes_its_own(repo, monkeypatch):
    monkeypatch.setenv("ENGRAM_REFINE", str(refine._dir()))  # the review is the running pass's
    held = llm.reserve(46.0, model="opus", job=refine.WEEKLY, run="t", area="x", stage="pass")  # of the week's 50
    with pytest.raises(SystemExit, match="can't pay"):  # its cap and a review's would pass the week's
        landing.review(change(repo), runner=reviewer(PASS)[0])
    llm.record({"total_cost_usd": 12.0}, model="opus", ok=True, began=0, row=held)  # it ended: its real spend replaces its cap
    assert refine.spent(refine.week()) == 12.0
    assert landing.review(change(repo, "next", {"d.txt": "d\n"}), runner=reviewer(PASS)[0])[0]
    assert refine.spent(refine.week()) == 13.25


def test_a_push_the_remote_refuses_lands_nothing_and_the_worktree_lands_once_it_takes_it(repo):
    w = change(repo)
    assert landing.review(w, runner=reviewer(PASS)[0])[0]
    remote = repo.parent / "origin.git"
    hook = remote / "hooks/pre-receive"
    hook.write_text("#!/bin/sh\necho the remote is read-only today >&2\nexit 1\n")
    hook.chmod(0o755)
    with pytest.raises(SystemExit, match="tidy didn't reach main, so nothing landed; land it again once the remote takes it"):
        landing.land(w)
    assert (repo / "a.txt").read_text() == "one\n" and w.exists() and "landed" not in json.dumps(refine.reviews())
    hook.unlink()
    assert "landed" in landing.land(w)
    assert git(repo, "rev-parse", "origin/main") == git(repo, "rev-parse", "main") and (repo / "a.txt").read_text() == "two\n"


def test_under_a_pass_the_ledger_and_reviews_are_the_real_folders(repo, monkeypatch, tmp_path):
    real = tmp_path / "real-refine"
    monkeypatch.setenv("ENGRAM_REFINE", str(real))
    assert refine._dir() == real and real.is_dir()
    landing.review(change(repo), runner=reviewer(PASS)[0])
    assert (real / "reviews.jsonl").exists()
    monkeypatch.delenv("ENGRAM_REFINE")
    assert not refine.reviews()


def test_a_landing_never_writes_over_the_owners_edits_in_the_checkout(repo):
    w = change(repo)
    assert landing.review(w, runner=reviewer(PASS)[0])[0]
    (repo / "a.txt").write_text("the owner is editing this\n")
    said = landing.land(w)
    assert said.startswith("landed") and "stays behind it, with edits or commits in the way, until a pull brings it in" in said
    assert (repo / "a.txt").read_text() == "the owner is editing this\n"  # their edit stands
    assert git(repo, "rev-parse", "main") != git(repo, "rev-parse", "origin/main")  # the change is on the remote's main
    git(repo, "checkout", "a.txt")
    git(repo, "merge", "-q", "--ff-only", "origin/main")
    assert (repo / "a.txt").read_text() == "two\n"

def test_a_diff_that_isnt_utf8_is_reviewed_and_lands(repo):
    w = repo.parent / "wt-latin"
    git(repo, "worktree", "add", "-q", "-b", "refinement/2026-01-01-latin", str(w), "main")
    (w / "old.csv").write_bytes("caf\xe9,1\n".encode("latin-1"))
    git(w, "add", "-A")
    git(w, "commit", "-qm", "latin\n\nRefinement: none: a file")
    assert landing.review(w, runner=reviewer(PASS)[0])[0]
    assert "landed" in landing.land(w)


def two_hunks(first="2", last="20"):
    """A file whose lines `first` and `last` fall in hunks of their own, each with a blank line in its context."""
    return "".join(f"{l}\n" for l in ["1", "", first, *map(str, range(3, 11)), "", *map(str, range(11, 20)), last, "", "21"])


@pytest.mark.parametrize("key", ["diff.external", "diff.txt.textconv", "color.ui", "diff.suppressBlankEmpty", "GIT_DIFF_OPTS"])
def test_the_diff_a_review_reads_and_passes_is_the_commits_own_whatever_the_boxs_diff_settings(repo, monkeypatch, key):
    tool = repo.parent / "difftool"  # an owner's diff tool or text conversion: its own output, never a patch
    tool.write_text("#!/bin/sh\necho a tool's own view\n")
    tool.chmod(0o755)
    (repo / ".git/info/attributes").write_text("*.txt diff=txt\n")
    (repo / "a.txt").write_text(two_hunks())
    git(repo, "commit", "-qam", "a longer file")
    git(repo, "push", "-q", "origin", "main")
    if key == "GIT_DIFF_OPTS":  # git's unified option for every diff it prints
        monkeypatch.setenv(key, "--unified=0")
    else:
        git(repo, "config", key, {"color.ui": "always", "diff.suppressBlankEmpty": "true"}.get(key, str(tool)))
    w = change(repo, files={"a.txt": two_hunks("two", "twenty")})
    run, calls = reviewer(PASS)
    assert landing.review(w, runner=run)[0]
    (w / "a.txt").write_text(two_hunks("two", "TWENTY"))
    git(w, "commit", "-qa", "--amend", "--no-edit")  # the same line over another diff past its first hunk: no review saw it
    with pytest.raises(SystemExit, match="no review passed"):
        landing.land(w)
    said = calls[0]["prompt"]  # the change itself, as a patch, with its context
    assert "\n 1\n \n-2\n+two\n 3\n" in said and "\n 19\n-20\n+twenty\n \n 21\n" in said


@pytest.mark.parametrize("cr", ["\r ", "\r+", "\r-"])
def test_a_change_holding_a_lone_carriage_return_is_reviewed_and_marked_as_its_own_bytes(repo, cr):
    (repo / "a.txt").write_text(two_hunks())
    git(repo, "commit", "-qam", "a longer file")
    git(repo, "push", "-q", "origin", "main")
    w = change(repo)
    (w / "a.txt").write_bytes(two_hunks(f"two{cr}x", "twenty").encode())
    git(w, "commit", "-qa", "--amend", "--no-edit")
    run, calls = reviewer(PASS)
    assert landing.review(w, runner=run)[0]
    assert f"\n+two{cr}x\n" in calls[0]["prompt"]  # the reviewer reads the line as the commit holds it
    (w / "a.txt").write_bytes(two_hunks(f"two{cr}x", "TWENTY").encode())
    git(w, "commit", "-qa", "--amend", "--no-edit")  # past the first hunk: no review saw it
    with pytest.raises(SystemExit, match="no review passed"):
        landing.land(w)


def test_a_line_whose_crlf_ending_becomes_lf_is_reviewed_and_marked_as_its_own_bytes(repo):
    (repo / "a.txt").write_bytes(two_hunks("2\r").encode())  # its line ends in CRLF
    git(repo, "commit", "-qam", "a longer file")
    git(repo, "push", "-q", "origin", "main")
    w = change(repo)
    (w / "a.txt").write_bytes(two_hunks("two\r").encode())
    git(w, "commit", "-qa", "--amend", "--no-edit")
    run, calls = reviewer(PASS, PASS)
    assert landing.review(w, runner=run)[0] and "\n-2\r\n+two\r\n" in calls[0]["prompt"]
    (w / "a.txt").write_bytes(two_hunks("two").encode())
    git(w, "commit", "-qa", "--amend", "--no-edit")  # its CR dropped: no review saw that
    with pytest.raises(SystemExit, match="no review passed"):
        landing.land(w)
    assert landing.review(w, runner=run)[0] and "\n-2\r\n+two\n" in calls[1]["prompt"]


def gitlink(at, commit):
    git(at, "update-index", "--add", "--cacheinfo", f"160000,{commit},sub")


@pytest.mark.parametrize("way", ["the repo's config", "a .gitmodules the change writes"])
def test_a_submodule_set_to_be_ignored_is_still_reviewed_and_marked(repo, way):
    sub = make_repo(repo.parent / "sub", {"s.txt": "1\n"})
    for n in "234":
        git(sub, "commit", "-q", "--allow-empty", "-m", n)
    one, two, three, _ = git(sub, "rev-list", "HEAD").split()[::-1]
    modules = '[submodule "sub"]\n\tpath = sub\n\turl = ../sub\n'
    (repo / ".gitmodules").write_text(modules)
    git(repo, "add", ".gitmodules")
    gitlink(repo, one)
    git(repo, "commit", "-qm", "a submodule")
    git(repo, "push", "-q", "origin", "main")
    if way == "the repo's config":
        git(repo, "config", "submodule.sub.ignore", "all")
    w = change(repo, files={".gitmodules": modules + "\tignore = all\n"} if way != "the repo's config" else None)
    gitlink(w, two)
    git(w, "commit", "-q", "--amend", "--no-edit")
    run, calls = reviewer(PASS)
    assert landing.review(w, runner=run)[0]
    assert f"+Subproject commit {two}" in calls[0]["prompt"]
    gitlink(w, three)
    git(w, "commit", "-q", "--amend", "--no-edit")  # another commit of the submodule: no review saw it
    with pytest.raises(SystemExit, match="no review passed"):
        landing.land(w)


def test_a_submodule_set_to_be_ignored_beside_a_new_spec_is_still_reviewed(repo):
    (repo / ".gitmodules").write_text('[submodule "sub"]\n\tpath = sub\n\turl = ../sub\n')
    git(repo, "add", ".gitmodules")
    gitlink(repo, "1" * 40)
    git(repo, "commit", "-qm", "a submodule")
    git(repo, "push", "-q", "origin", "main")
    git(repo, "config", "submodule.sub.ignore", "all")
    w = change(repo, "spec", {".engram/specs/2026-01-01-idea.md": "---\nstatus: open\n---\n# Idea\n"})
    gitlink(w, "2" * 40)
    git(w, "commit", "-q", "--amend", "--no-edit")
    with pytest.raises(SystemExit, match="no review passed"):
        landing.land(w)


def test_a_binary_files_review_holds_as_the_repos_short_ids_grow(repo):
    w = repo.parent / "wt-bin"
    git(repo, "worktree", "add", "-q", "-b", "refinement/2026-01-01-bin", str(w), "main")
    (w / "b.bin").write_bytes(b"\x00\x01")
    git(w, "add", "b.bin")
    git(w, "commit", "-qm", "bin\n\nRefinement: none: a file")
    assert landing.review(w, runner=reviewer(PASS)[0])[0]
    git(repo, "config", "core.abbrev", "16")  # as git abbreviates ids longer once a repo has more objects
    assert "landed" in landing.land(w)


def test_a_diff_git_cant_give_a_patch_id_is_refused_before_a_review_is_paid_for(repo, monkeypatch):
    bin_ = repo.parent / "old-git"  # a git whose patch-id finds no patch in this diff
    bin_.mkdir()
    (bin_ / "git").write_text(f'#!/bin/sh\nfor a; do [ "$a" = patch-id ] && {{ cat >/dev/null; exit 0; }}; done\n'
                              f'exec {shutil.which("git")} "$@"\n')
    (bin_ / "git").chmod(0o755)
    w = change(repo)
    monkeypatch.setenv("PATH", f"{bin_}:{os.environ['PATH']}")
    run, calls = reviewer(PASS)
    with pytest.raises(SystemExit, match="git patch-id finds no patch in refinement/2026-01-01-tidy's diff"):
        landing.review(w, runner=run)
    assert not calls


def test_apply_has_one_route_the_reviewed_build_and_the_weeks_pass_still_builds_approved_first(repo):
    from engram import cli
    with pytest.raises(SystemExit, match="builds the spec in this session"):
        cli.main(["refine", "run", "--repo", "engram", "--approved"])
    assert not refine.ledger()  # nothing started
    assert "mode=approved" not in (Path(__file__).parents[1] / refine.SKILL).read_text()
    spec(repo)  # the pass builds it in its usual mode, and fails if it leaves it unbuilt (the test above)
    assert "mode=land" in refine.run(show=True)[0]


FAKE_GH = r'''#!{python}
"""A stand-in `gh` for one GitHub repo, kept in the bare repo FAKE_GH_REMOTE, as GitHub behaves: a pull request opens on a
pushed branch and follows its head; one whose head commit reaches the base, by a push or a merge, reads merged (with
FAKE_GH_LAG=<n>, only n calls after the first that sees it there, as GitHub marks it a while after), and one whose branch
is deleted unmerged reads closed; a rebase merge replays the head's change onto the base as it is then, under a new id.
FAKE_GH_CUT=create stops whoever called it once the pull request is open."""
import json, os, signal, subprocess, sys, tempfile
remote, log = os.environ["FAKE_GH_REMOTE"], os.environ["FAKE_GH_LOG"]
state = os.path.join(remote, "prs.json")
prs = json.load(open(state)) if os.path.exists(state) else []
a = sys.argv[1:]
with open(log, "a") as f:
    f.write(json.dumps(a) + "\n")
run = lambda *g, **kw: subprocess.run(["git", "--git-dir", remote, *g], capture_output=True, text=True, **kw)
git = lambda *g, **kw: run(*g, check=True, **kw).stdout.strip()
tip = lambda b: run("rev-parse", "-q", "--verify", "refs/heads/" + b).stdout.strip()
arg = lambda name: a[a.index(name) + 1]
for p in prs:
    if p["state"] == "OPEN":
        p["headRefOid"] = tip(p["head"]) or p["headRefOid"]
        if run("merge-base", "--is-ancestor", p["headRefOid"], tip(p["base"])).returncode == 0:
            p["lag"] = p.get("lag", int(os.environ.get("FAKE_GH_LAG", "0"))) - 1
            if p["lag"] < 0:
                p.update(state="MERGED", mergeCommit={{"oid": p["headRefOid"]}})
        elif not tip(p["head"]):
            p["state"] = "CLOSED"
pr = lambda: next(p for p in prs if p["url"] == a[2])
if a[:2] == ["pr", "list"]:
    print(json.dumps([{{k: p.get(k) for k in arg("--json").split(",")}} for p in prs
                      if p["head"] == arg("--head") and p["state"] == arg("--state").upper()]))
elif a[:2] == ["pr", "create"]:
    prs.append({{"url": f"https://github.com/{{arg('-R')}}/pull/{{len(prs) + 1}}", "base": arg("--base"), "head": arg("--head"),
                "headRefOid": git("rev-parse", "--verify", "refs/heads/" + arg("--head")), "title": arg("--title"),
                "body": arg("--body"), "state": "OPEN"}})
    print(prs[-1]["url"])
elif a[:2] == ["pr", "merge"]:
    p = pr()
    head = p["headRefOid"]
    if "--rebase" not in a or head != arg("--match-head-commit") or p["state"] != "OPEN":
        sys.exit("merge refused")
    with tempfile.TemporaryDirectory() as t:  # the head's change replayed onto the base as it is now
        git("worktree", "add", "-q", "--detach", t, tip(p["base"]))
        env = {{**os.environ, "GIT_COMMITTER_NAME": "GitHub", "GIT_COMMITTER_EMAIL": "noreply@github.com"}}
        if subprocess.run(["git", "-C", t, "cherry-pick", head], capture_output=True, env=env).returncode:
            sys.exit("merge refused: it conflicts")
        new = subprocess.run(["git", "-C", t, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
        git("worktree", "remove", "--force", t)
    git("update-ref", "refs/heads/" + p["base"], new)
    p.update(state="MERGED", mergeCommit={{"oid": new}})
elif a[:2] == ["pr", "view"]:
    print(json.dumps({{k: pr().get(k) for k in arg("--json").split(",")}}))
elif a[:2] == ["pr", "close"]:
    pr()["state"] = "CLOSED"
else:
    sys.exit(f"fake gh: {{a}}")
json.dump(prs, open(state, "w"))
if a[:2] == ["pr", "create"] and os.environ.get("FAKE_GH_CUT") == "create":
    os.killpg(os.getpgrp(), signal.SIGKILL)
'''
HEAD = "refinement/2026-01-01-tidy"  # the branch `change` makes by default


@pytest.fixture
def hosted(repo, monkeypatch):
    """The repo's remote is a GitHub repo, which git reaches as the local bare repo and `gh` answers for."""
    remote, url = repo.parent / "origin.git", "https://github.com/someone/notes.git"
    git(repo, "remote", "set-url", "origin", url)
    git(repo, "config", f"url.{remote}.insteadOf", url)
    bin_ = repo.parent / "bin"
    bin_.mkdir()
    (bin_ / "gh").write_text(FAKE_GH.format(python=sys.executable))
    (bin_ / "gh").chmod(0o755)
    log = repo.parent / "gh.jsonl"
    monkeypatch.setenv("PATH", f"{bin_}:{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_GH_REMOTE", str(remote))
    monkeypatch.setenv("FAKE_GH_LOG", str(log))
    prs = lambda state: json.loads(subprocess.run(["gh", "pr", "list", "-R", "someone/notes", "--head", HEAD, "--state", state,
                                                   "--json", "url,headRefOid"], capture_output=True, text=True,
                                                  check=True).stdout)
    return {"repo": repo, "remote": remote, "prs": prs,
            "calls": lambda: [json.loads(l) for l in log.read_text().splitlines()] if log.exists() else []}


def test_a_change_lands_as_one_reviewed_commit_on_the_default_branch_through_a_pull_request(hosted):
    repo, remote = hosted["repo"], hosted["remote"]
    git(repo, "checkout", "-q", "-b", "drafts")  # the owner has another branch open
    (repo / "draft.txt").write_text("mine\n")
    git(repo, "add", "draft.txt")
    git(repo, "commit", "-qm", "a draft")
    drafts, before = git(repo, "rev-parse", "drafts").strip(), git(remote, "rev-parse", "main").strip()
    head = refine._head(repo)
    w = change(repo)
    reviewed = git(w, "rev-parse", "HEAD").strip()
    assert landing.review(w, runner=reviewer(PASS)[0])[0]
    said = landing.land(w)
    assert said == f"landed {HEAD} on main through https://github.com/someone/notes/pull/1"
    assert git(remote, "rev-list", f"{before}..main").split() == [reviewed]  # the very commit reviewed, as a fast-forward
    assert "Refinement: the line the owner reads" in git(remote, "log", "-1", "--format=%B", reviewed)
    create = next(c for c in hosted["calls"]() if c[:2] == ["pr", "create"])
    assert create[create.index("--base") + 1] == "main" and create[create.index("-R") + 1] == "someone/notes"
    assert [p["url"] for p in hosted["prs"]("merged")] == ["https://github.com/someone/notes/pull/1"]
    assert git(repo, "rev-parse", "drafts").strip() == drafts and (repo / "a.txt").read_text() == "one\n"
    assert not git(remote, "branch", "--list", "refinement/*") and not git(repo, "branch", "--list", "refinement/*")
    assert refine._unfinished(repo, [], head) == []  # what landed is logged as the reviewed landing
    assert [line for _, _, line in refine._landed(repo)] == ["the line the owner reads"]  # read from the remote's main


@pytest.mark.parametrize("route", ["bare", "github"])
@pytest.mark.parametrize("case", ["level", "remote ahead", "checkout ahead", "diverged"])
def test_a_pass_lands_beside_unpushed_commits_only_on_a_checkout_ahead_and_the_owners_reconcile_keeps_its_commit(
        repo, route, case, request, capsys):
    from engram import cli
    remote = repo.parent / "origin.git"
    hosted = request.getfixturevalue("hosted") if route == "github" else None
    if case in ("remote ahead", "diverged"):  # someone else's push
        other = repo.parent / "other"
        subprocess.run(["git", "clone", "-q", str(remote), str(other)], check=True)
        (other / "b.txt").write_text("theirs\n")
        git(other, "add", "b.txt")
        git(other, "-c", "user.name=o", "-c", "user.email=o@example.com", "commit", "-qm", "theirs")
        git(other, "push", "-q", "origin", "main")
    if case in ("checkout ahead", "diverged"):  # the owner's own commit, not pushed
        (repo / "mine.txt").write_text("mine\n")
        git(repo, "add", "mine.txt")
        git(repo, "commit", "-qm", "the owner's")
    git(repo, "checkout", "-q", "-b", "drafts")  # the owner has another branch open
    owners, theirs, head = git(repo, "rev-parse", "main").strip(), git(remote, "rev-parse", "main").strip(), refine._head(repo)
    cli.main(["refine", "base", str(repo)])  # where the pass branches from, as the skill has it
    w = repo.parent / "wt-pass"
    git(repo, "worktree", "add", "-q", "-b", HEAD, str(w), capsys.readouterr().out.strip())
    (w / "a.txt").write_text("two\n")
    git(w, "commit", "-qam", "tidy\n\nRefinement: the line the owner reads")
    reviewed = git(w, "rev-parse", "HEAD").strip()
    assert landing.review(w, runner=reviewer(PASS)[0])[0]
    said = landing.land(w)
    if case != "checkout ahead":  # on the remote's main, on top of what's there
        assert said == f"landed {HEAD} on main" + (" through https://github.com/someone/notes/pull/1" if hosted else "")
        assert git(remote, "rev-list", "--first-parent", "main", "-2").split() == [reviewed, theirs]
        assert git(repo, "rev-parse", "main").strip() == owners
    else:  # on the checkout's main alone, on the owner's commit, with the remote as it was and no pull request
        assert said == f"landed {HEAD} on main in this checkout only, beside the owner's unpushed commits: it waits for " \
                       f"their push"
        assert git(repo, "rev-list", "--first-parent", "main", "-2").split() == [reviewed, owners]
        assert git(remote, "rev-parse", "main").strip() == theirs and not git(remote, "branch", "--list", "refinement/*")
        assert not hosted or not hosted["calls"]()
    assert git(repo, "symbolic-ref", "--short", "HEAD").strip() == "drafts" and (repo / "a.txt").read_text() == "one\n"
    assert refine._unfinished(repo, [], head) == []  # logged as the reviewed landing
    assert [line for _, _, line in refine._landed(repo)] == ["the line the owner reads"]  # and on the week's page
    git(repo, "checkout", "-q", "main")  # the owner reconciles as usual, replaying only their own commits, and pushes
    git(repo, "pull", "-q", "--rebase", "origin", "main")
    git(repo, "push", "-q", "origin", "main")
    assert reviewed in git(remote, "rev-list", "main").split()  # the very commit reviewed, under its id
    assert refine._unfinished(repo, [], head) == [] and len(refine._landed(repo)) == 1


def ahead_and_landed(repo):
    """The owner's commit unpushed, so the checkout is ahead, and a reviewed change landed beside it there."""
    (repo / "mine.txt").write_text("mine\n")
    git(repo, "add", "mine.txt")
    git(repo, "commit", "-qm", "the owner's")
    head = refine._head(repo)
    w = repo.parent / "wt-pass"
    git(repo, "worktree", "add", "-q", "-b", HEAD, str(w), landing.target(repo)[1])
    (w / "a.txt").write_text("two\n")
    git(w, "commit", "-qam", "tidy\n\nRefinement: the line the owner reads")
    reviewed = git(w, "rev-parse", "HEAD").strip()
    assert landing.review(w, runner=reviewer(PASS)[0])[0] and "in this checkout only" in landing.land(w)
    return head, reviewed


def push_theirs(remote):
    """Someone else's commit pushed to the remote."""
    other = remote.parent / "other"
    subprocess.run(["git", "clone", "-q", str(remote), str(other)], check=True)
    (other / "b.txt").write_text("theirs\n")
    git(other, "add", "b.txt")
    git(other, "-c", "user.name=o", "-c", "user.email=o@example.com", "commit", "-qm", "theirs")
    git(other, "push", "-q", "origin", "main")


def page_lines(targets):
    """The week's page's lines of what changed, none when it has nothing new to show."""
    out = refine.page(targets)
    return re.findall(r"<li>[^<:]*: (.*?)</li>", Path(out).read_text()) if out else []


def test_a_landing_the_owners_rebase_rewrites_reads_as_reviewed_and_is_on_the_weeks_page_once(repo, monkeypatch):
    monkeypatch.setattr(refine.sys, "platform", "linux")  # no opener: a page counts as seen once written
    head, reviewed = ahead_and_landed(repo)
    assert Path(refine.page({"notes": repo})).read_text().count("the line the owner reads") == 1
    git(repo, "branch", "drafts")  # the owner's next branch, holding the landing as it was
    push_theirs(repo.parent / "origin.git")  # the remote moves before the owner pushes
    git(repo, "pull", "-q", "--rebase", "origin", "main")  # the owner reconciles, rewriting the landing, and pushes
    git(repo, "push", "-q", "origin", "main")
    git(repo, "checkout", "-q", "drafts")
    assert git(repo, "rev-parse", "main").strip() != reviewed
    assert refine._unfinished(repo, [], head) == []  # the diff the review passed, under a new id
    assert [line for _, _, line in refine._landed(repo)] == ["the line the owner reads"]
    assert refine.page({"notes": repo}) == ""  # a later run that week: the same page, seen
    monkeypatch.setattr(refine, "week", lambda now=None: "2099-01-03")
    assert refine.page({"notes": repo}) == ""  # the next week: nothing new
    git(repo, "checkout", "-q", "main")
    (repo / "a.txt").write_text("three\n")
    git(repo, "commit", "-qa", "--amend", "--no-edit")  # rewritten with another diff: no review saw it
    assert refine._unfinished(repo, [], head) == [f"landed with no review: {git(repo, 'rev-parse', 'main')[:8]}"]


@pytest.mark.parametrize("again", ["straight on main", "logged twice, then straight on main", "by the owner's branch"])
def test_the_same_change_again_after_a_revert_is_new_on_the_page_and_put_straight_in_fails_the_pass(repo, monkeypatch,
                                                                                                    again):
    monkeypatch.setattr(refine.sys, "platform", "linux")
    git(repo, "branch", "drafts")  # the owner's branch, from before the landing
    assert landing.review(w := change(repo), runner=reviewer(PASS)[0])[0]
    if again.startswith("logged twice"):  # a landing cut short after its landed row, then run again, as a pass does
        real = landing._git

        def cut(cwd, *a, **kw):
            if a[:2] == ("worktree", "remove"):
                monkeypatch.setattr(landing, "_git", real)
                raise KeyboardInterrupt
            return real(cwd, *a, **kw)
        monkeypatch.setattr(landing, "_git", cut)
        with pytest.raises(KeyboardInterrupt):
            landing.land(w)
    assert "landed" in landing.land(w)
    landed = git(repo, "rev-parse", "main").strip()
    assert [r["landed"] for r in refine.reviews() if "landed" in r] == [[landed]] * (2 if "twice" in again else 1)
    assert page_lines({"notes": repo}) == ["the line the owner reads"]
    git(repo, "revert", "--no-edit", "main")  # the owner undoes it
    git(repo, "push", "-q", "origin", "main")
    monkeypatch.setattr(refine, "week", lambda now=None: "2099-01-03")
    head = refine._head(repo)
    if again == "by the owner's branch":  # the same commit picked onto it, which is then merged
        git(repo, "checkout", "-q", "drafts")
        git(repo, "commit", "-q", "--allow-empty", "-m", "a draft")
        git(repo, "cherry-pick", landed)
        git(repo, "checkout", "-q", "main")
        git(repo, "merge", "-q", "--no-edit", "drafts")
    else:  # the same change comes back, straight on main, with no review
        git(repo, "cherry-pick", landed)
    git(repo, "push", "-q", "origin", "main")
    picked = git(repo, "rev-parse", "drafts" if again == "by the owner's branch" else "main").strip()
    assert refine._unfinished(repo, [], head) == [f"landed with no review: {picked[:8]}"]
    assert page_lines({"notes": repo}) == ["the line the owner reads"]  # a change the owner sees again


@pytest.fixture
def clock(monkeypatch):
    """Each git step the test takes dated a second after the one before, as the owner's steps are."""
    at, real = iter(range(int(time.time()) - 3600, int(time.time()))), git

    def step(repo, *a):
        for k in ("GIT_AUTHOR_DATE", "GIT_COMMITTER_DATE"):
            monkeypatch.setenv(k, f"@{next(at)} +0000")
        return real(repo, *a)
    monkeypatch.setitem(globals(), "git", step)


def pick(repo, commit, onto="drafts"):
    """The commit picked onto one of the owner's branches (drafts, from before the landing); the copy's id."""
    git(repo, "checkout", "-q", onto)
    git(repo, "commit", "-q", "--allow-empty", "-m", "a draft")
    git(repo, "cherry-pick", commit)
    picked = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "checkout", "-q", "main")
    return picked


@pytest.mark.parametrize("rewritten", [True, False])
@pytest.mark.parametrize("copied", ["after the owner's rebase", "before it"])
@pytest.mark.parametrize("end", ["main open", "back on drafts", "main merged into drafts"])
def test_a_copy_of_a_landing_merged_after_its_revert_is_unreviewed_whether_or_not_the_owners_rebase_rewrote_it(
        repo, monkeypatch, clock, rewritten, copied, end):
    monkeypatch.setattr(refine.sys, "platform", "linux")
    git(repo, "branch", "drafts")  # the owner's branch, from before the landing
    _, reviewed = ahead_and_landed(repo)
    assert page_lines({"notes": repo}) == ["the line the owner reads"]
    picked = pick(repo, reviewed) if copied == "before it" else ""
    if rewritten:  # the remote moves, and the owner's reconcile rewrites the landing
        push_theirs(repo.parent / "origin.git")
        git(repo, "pull", "-q", "--rebase", "origin", "main")
        assert git(repo, "rev-parse", "main").strip() != reviewed
    git(repo, "push", "-q", "origin", "main")
    git(repo, "revert", "--no-edit", "main")  # the owner undoes it
    git(repo, "push", "-q", "origin", "main")
    monkeypatch.setattr(refine, "week", lambda now=None: "2099-01-03")
    head = refine._head(repo)
    picked = picked or pick(repo, reviewed)
    if end == "main merged into drafts":  # the owner stays on drafts, the copy never merged into main
        git(repo, "checkout", "-q", "drafts")
        git(repo, "merge", "-q", "--no-edit", "main")
    else:
        git(repo, "merge", "-q", "--no-edit", "drafts")  # the copy merged
        git(repo, "push", "-q", "origin", "main")
        if end == "back on drafts":
            git(repo, "checkout", "-q", "drafts")
    assert refine._unfinished(repo, [], head) == [f"landed with no review: {picked[:8]}"]
    assert page_lines({"notes": repo}) == ["the line the owner reads"]  # a change the owner sees again


@pytest.mark.parametrize("rewritten", [True, False])
def test_a_copy_of_a_landing_is_unreviewed_where_the_owners_rebase_rewrote_it_only_on_their_open_branch(
        repo, monkeypatch, clock, rewritten):
    monkeypatch.setattr(refine.sys, "platform", "linux")
    git(repo, "branch", "drafts")  # the owner's branch, from before the landing
    _, reviewed = ahead_and_landed(repo)
    assert page_lines({"notes": repo}) == ["the line the owner reads"]
    git(repo, "checkout", "-q", "-b", "open")  # the owner's next branch, holding the landing
    if rewritten:  # rewritten there alone: main keeps the landing's id
        push_theirs(repo.parent / "origin.git")
        git(repo, "pull", "-q", "--rebase", "origin", "main")
        assert git(repo, "rev-parse", "open").strip() != reviewed
    git(repo, "checkout", "-q", "main")
    assert git(repo, "rev-parse", "main").strip() == reviewed
    git(repo, "revert", "--no-edit", "main")  # the owner undoes it on main
    monkeypatch.setattr(refine, "week", lambda now=None: "2099-01-03")
    head = refine._head(repo)
    picked = pick(repo, reviewed)
    git(repo, "merge", "-q", "--no-edit", "drafts")  # the copy merged into main
    git(repo, "checkout", "-q", "open")
    assert refine._unfinished(repo, [], head) == [f"landed with no review: {picked[:8]}"]
    assert page_lines({"notes": repo}) == ["the line the owner reads"]  # a change the owner sees again


def named(repo, head):
    """The commits the end of a pass names as landed with no review, by their short ids."""
    said = refine._unfinished(repo, [], head)
    return set(said[0].split(": ", 1)[1].split(", ")) if said else set()


def unreviewed(picked, rewrite=""):
    """What the end of a pass names: the copy, and the landing's rewrite too where it's new and stands beside the copy
    with neither holding the other, since git can't tell the two apart."""
    return {picked[:8], *([rewrite[:8]] if rewrite else [])}


def filed(repo, *names):
    for n in names:  # the filer's commits on main
        (repo / f"filed-{n}.txt").write_text(n)
        git(repo, "add", f"filed-{n}.txt")
        git(repo, "commit", "-qm", f"filed {n}")


def days_back(monkeypatch, repo, *args):
    """A git step on a box whose clock ran days behind."""
    for k in ("GIT_AUTHOR_DATE", "GIT_COMMITTER_DATE"):
        monkeypatch.setenv(k, f"@{int(time.time()) - 3 * 86400} +0000")
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


@pytest.mark.parametrize("rewritten", [True, False])
@pytest.mark.parametrize("copied", ["after the owner's rebase", "before it"])
@pytest.mark.parametrize("reverted", [True, False])
@pytest.mark.parametrize("then", ["main open", "drafts open", "main remade from the remote's",
                                  "the fast-forward dated days back", "main's reflog expired before it"])
def test_a_copy_main_is_fast_forwarded_to_is_unreviewed_beside_the_landings_rewrite(repo, monkeypatch, clock,
                                                                                     rewritten, copied, reverted, then):
    monkeypatch.setattr(refine.sys, "platform", "linux")
    git(repo, "branch", "drafts")  # the owner's branch, from before the landing
    _, reviewed = ahead_and_landed(repo)
    assert page_lines({"notes": repo}) == ["the line the owner reads"]
    picked = pick(repo, reviewed) if copied == "before it" else ""
    if rewritten:
        push_theirs(repo.parent / "origin.git")
        git(repo, "pull", "-q", "--rebase", "origin", "main")
    git(repo, "push", "-q", "origin", "main")
    if reverted:
        git(repo, "revert", "--no-edit", "main")
        git(repo, "push", "-q", "origin", "main")
    monkeypatch.setattr(refine, "week", lambda now=None: "2099-01-03")
    head = refine._head(repo)
    picked = picked or pick(repo, reviewed)
    if then == "main's reflog expired before it":
        git(repo, "reflog", "expire", "--expire=now", "--all")
        filed(repo, "1", "2")
    git(repo, "checkout", "-q", "drafts")  # git's usual way up: main merged into drafts, then main fast-forwarded
    git(repo, "merge", "-q", "--no-edit", "main")
    git(repo, "checkout", "-q", "main")
    if then == "the fast-forward dated days back":
        days_back(monkeypatch, repo, "merge", "-q", "--ff-only", "drafts")
    else:
        git(repo, "merge", "-q", "--ff-only", "drafts")
    git(repo, "push", "-q", "origin", "main")
    if then != "main open":
        git(repo, "checkout", "-q", "drafts")
    if then == "main remade from the remote's":
        git(repo, "branch", "-D", "main")
        git(repo, "checkout", "-q", "main")
    assert named(repo, head) == unreviewed(picked)
    assert page_lines({"notes": repo}) == ["the line the owner reads"]


@pytest.mark.parametrize("rewritten", [True, False])
@pytest.mark.parametrize("copied", ["before the owner's rebase", "after it"])
@pytest.mark.parametrize("merged", ["the copy merged into main after", "the copy in open, merged with --no-ff",
                                    "the copy in open, merged after a filed commit"])
def test_a_copy_is_unreviewed_where_a_reset_brought_the_landings_rewrite_back_only_through_a_merge(
        repo, monkeypatch, clock, rewritten, copied, merged):
    monkeypatch.setattr(refine.sys, "platform", "linux")
    git(repo, "branch", "drafts")
    _, reviewed = ahead_and_landed(repo)
    assert page_lines({"notes": repo}) == ["the line the owner reads"]
    head = refine._head(repo)
    git(repo, "branch", "open")  # the owner's branch holding the landing
    picked = pick(repo, reviewed) if copied == "before the owner's rebase" else ""
    push_theirs(repo.parent / "origin.git")
    git(repo, "fetch", "-q", "origin")
    git(repo, "reset", "-q", "--hard", "origin/main")  # main thrown back to the remote's
    if rewritten:
        git(repo, "checkout", "-q", "open")
        git(repo, "rebase", "-q", "main")
        git(repo, "checkout", "-q", "main")
    rewrite = git(repo, "rev-parse", "open").strip()
    picked = picked or pick(repo, reviewed)
    if merged == "the copy merged into main after":
        git(repo, "merge", "-q", "--no-ff", "--no-edit", "open")
        git(repo, "revert", "--no-edit", "open")  # the owner undoes it
        git(repo, "merge", "-q", "--no-edit", "drafts")
    else:
        git(repo, "checkout", "-q", "open")
        git(repo, "merge", "-q", "--no-edit", "drafts")
        git(repo, "checkout", "-q", "main")
        if merged.endswith("--no-ff"):
            git(repo, "merge", "-q", "--no-ff", "--no-edit", "open")
        else:
            filed(repo, "1")
            git(repo, "merge", "-q", "--no-edit", "open")
    git(repo, "push", "-q", "origin", "main")
    monkeypatch.setattr(refine, "week", lambda now=None: "2099-01-03")
    assert named(repo, head) == unreviewed(picked, rewrite if rewritten else "")  # the rewrite named too
    assert page_lines({"notes": repo}) == ["the line the owner reads"]


def test_a_change_landed_again_through_review_after_a_revert_shows_once_the_owners_rebase_rewrote_both(repo, monkeypatch):
    monkeypatch.setattr(refine.sys, "platform", "linux")
    head, _ = ahead_and_landed(repo)  # in the checkout, beside the owner's unpushed commit
    assert page_lines({"notes": repo}) == ["the line the owner reads"]
    git(repo, "revert", "--no-edit", "main")  # the owner undoes it
    monkeypatch.setattr(refine, "week", lambda now=None: "2099-01-03")
    w = repo.parent / "wt-again"
    git(repo, "worktree", "add", "-q", "-b", "refinement/2026-01-08-again", str(w), landing.target(repo)[1])
    (w / "a.txt").write_text("two\n")
    git(w, "commit", "-qam", "tidy\n\nRefinement: the line the owner reads")
    assert landing.review(w, runner=reviewer(PASS)[0])[0] and "in this checkout only" in landing.land(w)  # landed again
    push_theirs(repo.parent / "origin.git")
    git(repo, "pull", "-q", "--rebase", "origin", "main")  # the owner's reconcile rewrites both landings and the revert
    assert refine._unfinished(repo, [], head) == []  # each rewrite is its own landing
    assert page_lines({"notes": repo}) == ["the line the owner reads"]  # the second landing, not yet shown


def test_a_landing_and_its_revert_both_rewritten_by_the_owners_rebase_stay_off_the_page(repo, monkeypatch):
    monkeypatch.setattr(refine.sys, "platform", "linux")
    ahead_and_landed(repo)  # in the checkout, beside the owner's unpushed commit
    git(repo, "revert", "--no-edit", "main")  # the owner undoes it in the same week
    push_theirs(repo.parent / "origin.git")
    git(repo, "pull", "-q", "--rebase", "origin", "main")  # both rewritten: the revert still names the landing's old id
    assert page_lines({"notes": repo}) == []


@pytest.mark.parametrize("rewritten", [True, False])
@pytest.mark.parametrize("landed", ["once", "twice, undone between"])
@pytest.mark.parametrize("copy", ["undone on drafts", "left standing there"])
def test_a_landing_undone_where_its_rewrite_ties_with_a_copy_is_on_the_page_only_while_the_copy_stands(
        repo, monkeypatch, clock, rewritten, landed, copy):
    monkeypatch.setattr(refine.sys, "platform", "linux")
    git(repo, "branch", "drafts")
    _, reviewed = ahead_and_landed(repo)  # in the checkout, beside the owner's unpushed commit
    assert page_lines({"notes": repo}) == ["the line the owner reads"]
    monkeypatch.setattr(refine, "week", lambda now=None: "2099-01-03")
    pick(repo, reviewed)
    git(repo, "revert", "--no-edit", "main")  # the owner undoes it in the checkout
    if landed.startswith("twice"):
        w = repo.parent / "wt-again"
        git(repo, "worktree", "add", "-q", "-b", "refinement/2026-01-08-again", str(w), landing.target(repo)[1])
        (w / "a.txt").write_text("two\n")
        git(w, "commit", "-qam", "tidy\n\nRefinement: the line the owner reads")
        assert landing.review(w, runner=reviewer(PASS)[0])[0] and "in this checkout only" in landing.land(w)
        git(repo, "checkout", "-q", "drafts")
        git(repo, "revert", "--no-edit", "drafts")  # the first copy undone there, and the second landing copied there
        git(repo, "cherry-pick", git(repo, "rev-parse", "main").strip())
        git(repo, "checkout", "-q", "main")
        git(repo, "revert", "--no-edit", "main")
    if rewritten:  # each landing rewritten with its revert, which still names the landing's old id
        push_theirs(repo.parent / "origin.git")
        git(repo, "pull", "-q", "--rebase", "origin", "main")
    git(repo, "checkout", "-q", "drafts")  # the owner works on with the copy, beside main's rewrite
    if copy.startswith("undone"):
        git(repo, "revert", "--no-edit", "drafts")
    shown = page_lines({"notes": repo})
    git(repo, "checkout", "-q", "main")
    git(repo, "merge", "-q", "--no-edit", "drafts")
    monkeypatch.setattr(refine, "week", lambda now=None: "2099-01-10")
    assert shown + page_lines({"notes": repo}) == ([] if copy.startswith("undone") else ["the line the owner reads"])


def test_a_change_put_straight_on_main_then_reverted_and_landed_through_review_fails_the_pass(repo):
    head = refine._head(repo)
    (repo / "a.txt").write_text("two\n")
    git(repo, "commit", "-qam", "tidy\n\nRefinement: the line the owner reads")  # with no review
    straight = git(repo, "rev-parse", "main").strip()
    git(repo, "revert", "--no-edit", "main")
    git(repo, "push", "-q", "origin", "main")
    assert landing.review(w := change(repo), runner=reviewer(PASS)[0])[0] and "landed" in landing.land(w)  # the same change
    assert refine._unfinished(repo, [], head) == [f"landed with no review: {straight[:8]}"]
    git(repo, "reset", "-q", "--hard", "HEAD~")  # the owner throws the landing away
    git(repo, "push", "-q", "--force", "origin", "main")
    assert refine._unfinished(repo, [], head) == [f"landed with no review: {straight[:8]}"]  # it came before the landing


def test_the_same_change_in_two_repos_is_on_the_page_for_each_and_unreviewed_in_the_one_it_skipped(repo, env, monkeypatch):
    monkeypatch.setattr(refine.sys, "platform", "linux")
    assert landing.review(w := change(repo), runner=reviewer(PASS)[0])[0] and "landed" in landing.land(w)
    other = env["tmp"] / "books"  # another repo, with its own history
    make_repo(other, {".engram/README.md": "## Jobs\n", "a.txt": "one\n", "shelf.txt": "s\n"})
    assert page_lines({"notes": repo, "books": other}) == ["the line the owner reads"]
    monkeypatch.setattr(refine, "week", lambda now=None: "2099-01-03")
    head = refine._head(other)
    (other / "a.txt").write_text("two\n")  # the same diff and line, put straight in, with no review
    git(other, "commit", "-qam", "tidy\n\nRefinement: the line the owner reads")
    assert refine._unfinished(other, [], head) == [f"landed with no review: {git(other, 'rev-parse', 'main')[:8]}"]
    assert page_lines({"notes": repo, "books": other}) == ["the line the owner reads"]  # shown for the second repo


@pytest.mark.parametrize("then", ["the owner amends theirs", "someone else pushes", "the owner resets to the remote's",
                                  "someone else rewrites the remote's", "someone else drops what the owner pushed",
                                  "someone else drops what they and the owner pushed"])
def test_a_pass_whose_default_branch_moved_under_it_is_told_to_replay_only_its_own_commit(repo, then):
    remote = repo.parent / "origin.git"
    if "drops" in then:  # so both reflogs give a fork: the newer is the pass's own, the checkout's or the remote's
        git(repo, "commit", "-q", "--allow-empty", "-m", "the owner's, pushed")
        git(repo, "push", "-q", "origin", "main")
    if then in ("someone else rewrites the remote's", "someone else drops what they and the owner pushed"):
        push_theirs(remote)  # the checkout behind: the pass branches from the remote's main
        landing.target(repo)
        gone = git(remote, "rev-parse", "main").strip()
    else:  # the owner's commit, unpushed: the pass branches from the checkout's main
        (repo / "mine.txt").write_text("mine\n")
        git(repo, "add", "mine.txt")
        git(repo, "commit", "-qm", "the owner's")
        gone = git(repo, "rev-parse", "main").strip()
    w = repo.parent / "wt-pass"
    git(repo, "worktree", "add", "-q", "-b", HEAD, str(w), landing.target(repo)[1])
    (w / "a.txt").write_text("two\n")
    git(w, "commit", "-qam", "tidy\n\nRefinement: the line the owner reads")
    assert landing.review(w, runner=reviewer(PASS)[0])[0]
    if then == "the owner amends theirs":  # still ahead: the change lands in the checkout
        git(repo, "commit", "-q", "--amend", "-m", "the owner's, reworded")
    elif then == "someone else pushes":  # diverged now: the change lands on the remote
        push_theirs(remote)
    elif then == "the owner resets to the remote's":  # level now: the change lands on the remote
        git(repo, "reset", "-q", "--hard", "origin/main")
    elif then == "someone else rewrites the remote's":
        other = repo.parent / "other"
        git(other, "-c", "user.name=o", "-c", "user.email=o@example.com", "commit", "-q", "--amend", "-m", "theirs, reworded")
        git(other, "push", "-q", "--force", "origin", "main")
    else:  # diverged now, what was pushed gone from the remote: the change lands there
        other = repo.parent / "other"
        if not other.exists():
            subprocess.run(["git", "clone", "-q", str(remote), str(other)], check=True)
        git(other, "reset", "-q", "--hard", git(other, "rev-list", "--max-parents=0", "HEAD").strip())
        git(other, "-c", "user.name=o", "-c", "user.email=o@example.com", "commit", "-q", "--allow-empty", "-m", "theirs")
        git(other, "push", "-q", "--force", "origin", "main")
    with pytest.raises(SystemExit, match=f"{HEAD} holds commits .* doesn't have") as told:
        landing.land(w)
    assert "squash" not in str(told.value)  # which would fold the commit left behind into the change
    subprocess.run(shlex.split(re.search(r"`(git rebase [^`]+)`", str(told.value))[1]), cwd=w, check=True,
                   capture_output=True)
    assert landing.land(w).startswith(f"landed {HEAD} on main")  # the diff reviewed, alone
    on = "main" if then == "the owner amends theirs" else "origin/main"
    assert git(repo, "log", "--format=%s", "-1", on).strip() == "tidy" and gone not in git(repo, "rev-list", on).split()


def test_a_branch_left_on_github_while_its_pull_request_read_open_goes_with_a_later_landing(hosted, monkeypatch):
    repo, remote = hosted["repo"], hosted["remote"]
    branches = lambda: git(remote, "branch", "--list", "refinement/*").split()
    sessions = "refinement/a-sessions-own"  # a session's branch, merged on GitHub, with no landing of it logged here
    git(repo, "commit", "-q", "--allow-empty", "-m", "a session's change")
    git(repo, "push", "-q", "origin", f"main:{sessions}")
    subprocess.run(["gh", "pr", "create", "-R", "someone/notes", "--base", "main", "--head", sessions, "--title", "theirs",
                    "--body", ""], check=True, capture_output=True)
    git(repo, "push", "-q", "origin", "main")  # which merges it
    monkeypatch.setenv("FAKE_GH_LAG", "1")  # GitHub marks a pull request merged, sometimes a while after the push
    assert landing.review(w := change(repo), runner=reviewer(PASS)[0])[0] and "pull/2" in landing.land(w)
    assert branches() == [HEAD, sessions]  # still open: deleting it would close it
    assert landing.review(w := change(repo, "more", {"c.txt": "c\n"}), runner=reviewer(PASS)[0])[0]
    assert "pull/3" in landing.land(w)
    assert HEAD not in branches()
    assert [p["url"] for p in hosted["prs"]("merged")] == ["https://github.com/someone/notes/pull/2"]
    reused = git(repo, "commit-tree", "-p", "main", "-m", "another change", "main^{tree}").strip()
    git(repo, "push", "-q", "origin", f"{reused}:refs/heads/{HEAD}")  # the name again, on a commit no pull request merged
    assert landing.review(w := change(repo, "last", {"d.txt": "d\n"}), runner=reviewer(PASS)[0])[0]
    assert "pull/4" in landing.land(w)
    assert "refinement/2026-01-01-more" not in branches() and {sessions, HEAD} <= set(branches())


def test_a_branch_pushed_again_while_the_cleanup_reads_it_stays(hosted, monkeypatch):
    repo, remote = hosted["repo"], hosted["remote"]
    monkeypatch.setenv("FAKE_GH_LAG", "1")  # the first landing's pull request reads merged only at the next landing
    assert landing.review(w := change(repo), runner=reviewer(PASS)[0])[0] and "pull/1" in landing.land(w)
    reused = git(repo, "commit-tree", "-p", "main", "-m", "another change", "main^{tree}").strip()
    real = landing._gh

    def pushed_meanwhile(*a):  # the name pushed again between the cleanup's read of the branch and its delete
        if a[:2] == ("pr", "list") and HEAD in a and "headRefOid" in a:
            git(repo, "push", "-q", "--force", "origin", f"{reused}:refs/heads/{HEAD}")
        return real(*a)
    monkeypatch.setattr(landing, "_gh", pushed_meanwhile)
    assert landing.review(w := change(repo, "more", {"c.txt": "c\n"}), runner=reviewer(PASS)[0])[0]
    assert "pull/2" in landing.land(w)
    assert git(remote, "rev-parse", HEAD).strip() == reused


def a_tested_change(repo, monkeypatch, then="exit 0"):
    """A worktree whose repo has a test set, run by a stand-in `uv` that does `then`, as the tests take minutes."""
    bin_ = repo.parent / "uv-bin"
    bin_.mkdir(exist_ok=True)
    (bin_ / "uv").write_text(f"#!/bin/sh\n{then}\n")
    (bin_ / "uv").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_}:{os.environ['PATH']}")
    return change(repo, files={"pyproject.toml": "[project]\nname = 'x'\n", "tests/test_x.py": "", "a.txt": "two\n"})


@pytest.mark.parametrize("route", ["bare", "github"])
def test_a_default_branch_that_moves_while_the_tests_run_takes_nothing_and_the_rebased_commit_lands(repo, route, request,
                                                                                                    monkeypatch):
    remote = repo.parent / "origin.git"
    hosted = request.getfixturevalue("hosted") if route == "github" else None
    other = repo.parent / "other"  # someone else's checkout, with a change to push meanwhile
    subprocess.run(["git", "clone", "-q", str(remote), str(other)], check=True)
    (other / "b.txt").write_text("theirs\n")
    git(other, "add", "b.txt")
    git(other, "-c", "user.name=o", "-c", "user.email=o@example.com", "commit", "-qm", "theirs")
    w = a_tested_change(repo, monkeypatch, f"git -C {other} push -q origin main 2>/dev/null; exit 0")
    assert landing.review(w, runner=reviewer(PASS)[0])[0]
    with pytest.raises(SystemExit, match=f"{HEAD} won't fast-forward onto origin/main; rebase it once on origin/main"):
        landing.land(w)
    assert git(remote, "rev-parse", "main") == git(other, "rev-parse", "main")  # theirs alone: no tree the tests didn't see
    assert not [r for r in refine.reviews() if "landed" in r] and w.exists()
    if hosted:  # the pull request given up is closed, and its branch gone
        assert not hosted["prs"]("open") and not hosted["prs"]("merged") and not git(remote, "branch", "--list", "refinement/*")
    git(w, "rebase", "-q", "origin/main")
    rebased = git(w, "rev-parse", "HEAD").strip()
    assert landing.land(w).startswith(f"landed {HEAD} on main")  # the diff is the one reviewed
    assert git(remote, "rev-parse", "main").strip() == rebased and git(remote, "show", "main:b.txt") == "theirs\n"
    assert [r["landed"] for r in refine.reviews() if "landed" in r] == [[rebased]]


POST_RECEIVE = '#!/bin/sh\nwhile read old new ref; do [ "$ref" = refs/heads/main ] && kill -9 0; done\nexit 0\n'


@pytest.mark.parametrize("route, cut", [("bare", "pushed"), ("github", "pushed"), ("github", "merged there")])
def test_a_landing_cut_short_after_the_remote_took_it_is_logged_by_the_next(repo, route, cut, request, monkeypatch):
    remote = repo.parent / "origin.git"
    hosted = request.getfixturevalue("hosted") if route == "github" else None
    head = refine._head(repo)
    w = change(repo)
    reviewed = git(w, "rev-parse", "HEAD").strip()
    assert landing.review(w, runner=reviewer(PASS)[0])[0]
    if cut == "pushed":  # the landing stops dead the moment the remote's main takes the commit
        (remote / "hooks/post-receive").write_text(POST_RECEIVE)
        (remote / "hooks/post-receive").chmod(0o755)
    else:  # it stops once its pull request is open, and the repo's owner merges that on GitHub
        monkeypatch.setenv("FAKE_GH_CUT", "create")
    cut_short = subprocess.run([sys.executable, "-m", "engram.cli", "refine", "land", str(w)], capture_output=True,
                               start_new_session=True)
    assert cut_short.returncode == -9 and w.exists() and not [r for r in refine.reviews() if "landed" in r]
    (remote / "hooks/post-receive").unlink(missing_ok=True)
    monkeypatch.delenv("FAKE_GH_CUT", raising=False)
    if cut == "merged there":
        url = hosted["prs"]("open")[0]["url"]
        subprocess.run(["gh", "pr", "merge", url, "--rebase", "--match-head-commit", reviewed, "-R", "someone/notes"],
                       check=True)
    on_main = git(remote, "rev-parse", "main").strip()
    assert "Refinement: the line the owner reads" in git(remote, "log", "-1", "--format=%B", on_main)
    assert landing.land(w).startswith(f"landed {HEAD} on main")
    assert [r["landed"] for r in refine.reviews() if "landed" in r] == [[on_main]] and not w.exists()
    assert refine._unfinished(repo, [], head) == []  # no false "landed with no review"
    assert not git(remote, "branch", "--list", "refinement/*") and not git(repo, "branch", "--list", "refinement/*")
    if hosted:
        assert [p["headRefOid"] for p in hosted["prs"]("merged")] == [reviewed]


def test_a_landing_in_the_checkout_cut_short_is_logged_by_the_next_after_the_remote_moves(repo):
    git(repo, "commit", "-q", "--allow-empty", "-m", "the owner's, unpushed")  # strictly ahead: the change lands here
    git(repo, "checkout", "-q", "-b", "drafts")
    head = refine._head(repo)
    w = repo.parent / "wt-pass"
    git(repo, "worktree", "add", "-q", "-b", HEAD, str(w), landing.target(repo)[1])
    (w / "a.txt").write_text("two\n")
    git(w, "commit", "-qam", "tidy\n\nRefinement: the line the owner reads")
    reviewed = git(w, "rev-parse", "HEAD").strip()
    assert landing.review(w, runner=reviewer(PASS)[0])[0]
    hooks = repo.parent / "hooks"  # the checkout's own, never a hooks folder the box's git config names
    hooks.mkdir()
    git(repo, "config", "core.hooksPath", str(hooks))
    (hook := hooks / "reference-transaction").write_text('#!/bin/sh\n[ "$1" = committed ] && grep -q " refs/heads/main$" && kill -9 0\nexit 0\n')
    hook.chmod(0o755)  # the landing stops dead the moment the checkout's main takes the commit
    cut_short = subprocess.run([sys.executable, "-m", "engram.cli", "refine", "land", str(w)], capture_output=True,
                               start_new_session=True)
    assert cut_short.returncode == -9 and git(repo, "rev-parse", "main").strip() == reviewed and w.exists()
    hook.unlink()
    other = repo.parent / "other"  # then someone else pushes, so the checkout has diverged: the route is the remote's now
    subprocess.run(["git", "clone", "-q", str(repo.parent / "origin.git"), str(other)], check=True)
    git(other, "-c", "user.name=o", "-c", "user.email=o@example.com", "commit", "-q", "--allow-empty", "-m", "theirs")
    git(other, "push", "-q", "origin", "main")
    assert landing.land(w).startswith(f"landed {HEAD} on main in this checkout only")  # found where it landed
    assert [r["landed"] for r in refine.reviews() if "landed" in r] == [[reviewed]] and not w.exists()
    assert refine._unfinished(repo, [], head) == []
    assert reviewed not in git(repo.parent / "origin.git", "rev-list", "main").split()  # still never pushed


def test_a_pull_request_a_landing_cut_short_left_open_is_closed_once_the_route_is_the_checkouts_landed_or_not(hosted,
                                                                                                    monkeypatch):
    repo, remote = hosted["repo"], hosted["remote"]
    head = refine._head(repo)
    w = change(repo)
    assert landing.review(w, runner=reviewer(PASS)[0])[0]
    monkeypatch.setenv("FAKE_GH_CUT", "create")  # the landing stops once its pull request is open
    cut_short = subprocess.run([sys.executable, "-m", "engram.cli", "refine", "land", str(w)], capture_output=True,
                               start_new_session=True)
    assert cut_short.returncode == -9 and len(hosted["prs"]("open")) == 1
    monkeypatch.delenv("FAKE_GH_CUT")
    git(repo, "commit", "-q", "--allow-empty", "-m", "the owner's, unpushed")  # strictly ahead: the route is the checkout's
    with pytest.raises(SystemExit, match=f"{HEAD} won't fast-forward onto main; rebase it once on main"):
        landing.land(w)
    assert not hosted["prs"]("open") and not git(remote, "branch", "--list", "refinement/*")  # so a pass may drop it now
    git(w, "rebase", "-q", "main")
    assert landing.land(w).startswith(f"landed {HEAD} on main in this checkout only")
    assert not hosted["prs"]("open") and not hosted["prs"]("merged")  # so merging it on GitHub can't land it again
    assert not git(remote, "branch", "--list", "refinement/*")
    assert refine._unfinished(repo, [], head) == []


@pytest.mark.parametrize("route", ["bare", "github"])
def test_a_push_whose_answer_is_lost_after_the_remote_took_it_lands(repo, route, request):
    remote = repo.parent / "origin.git"
    if route == "github":
        request.getfixturevalue("hosted")
    hook = remote / "hooks/reference-transaction"  # the remote's main takes it, then the line drops before it answers
    hook.write_text('#!/bin/sh\n[ "$1" = committed ] && grep -q " refs/heads/main$" && kill -9 $PPID\nexit 0\n')
    hook.chmod(0o755)
    w = change(repo)
    reviewed = git(w, "rev-parse", "HEAD").strip()
    assert landing.review(w, runner=reviewer(PASS)[0])[0]
    assert landing.land(w).startswith(f"landed {HEAD} on main")
    assert git(remote, "rev-parse", "main").strip() == reviewed
    assert [r["landed"] for r in refine.reviews() if "landed" in r] == [[reviewed]] and not w.exists()


def test_a_repo_on_github_with_no_gh_here_is_refused_in_one_line_with_nothing_pushed(hosted, monkeypatch):
    repo, remote = hosted["repo"], hosted["remote"]
    w = change(repo)
    assert landing.review(w, runner=reviewer(PASS)[0])[0]
    bin_ = repo.parent / "git-only"
    bin_.mkdir()
    (bin_ / "git").symlink_to(shutil.which("git"))
    monkeypatch.setenv("PATH", str(bin_))
    with pytest.raises(SystemExit, match="^engram refine: gh isn't installed on this box.*nothing landed$"):
        landing.land(w)
    assert git(remote, "rev-parse", "main") == git(repo, "rev-parse", "main") and not git(remote, "branch", "--list", "refinement/*")


def test_a_repo_with_no_remote_lands_on_its_own_default_branch_and_says_so(env):
    r = make_repo(env["tmp"] / "local", {".engram/README.md": "## Jobs\n", "a.txt": "one\n"})
    (env["tmp"] / "config.toml").write_text(f'[refine]\nrepo = "{r}"\nweekly_cap = 50\n')
    git(r, "checkout", "-q", "-b", "drafts")  # the owner has another branch open
    head = refine._head(r)
    w = change(r)
    assert landing.review(w, runner=reviewer(PASS)[0])[0]
    assert landing.land(w) == f"landed {HEAD} on main, this repo's own branch: it has no remote"
    assert git(r, "show", "main:a.txt") == "two\n" and (r / "a.txt").read_text() == "one\n"  # drafts, open, stays as it was
    assert refine._unfinished(r, [], head) == [] and [l for _, _, l in refine._landed(r)] == ["the line the owner reads"]
    git(r, "checkout", "-q", "main")  # with main open, it lands there in the checkout, beside the owner's edits
    (r / "notes.txt").write_text("being written\n")
    w = change(r, "more", {"c.txt": "c\n"})
    assert landing.review(w, runner=reviewer(PASS)[0])[0] and landing.land(w).startswith("landed")
    assert (r / "c.txt").read_text() == "c\n" and (r / "notes.txt").read_text() == "being written\n"


def test_a_pass_on_a_repo_pushed_but_never_cloned_holds_none_of_its_default_branchs_past_against_it(repo):
    git(repo, "config", "remote.origin.followRemoteHEAD", "never")  # as a git before 2.48 fetches: no origin/HEAD made
    git(repo, "branch", "drafts")  # the owner's branch, from before the change below
    git(repo, "commit", "-q", "--allow-empty", "-m", "an old pass's\n\nRefinement: none: logged on another box")
    git(repo, "push", "-q", "origin", "main")
    git(repo, "checkout", "-q", "drafts")
    head = refine._head(repo)
    w = change(repo)
    assert landing.review(w, runner=reviewer(PASS)[0])[0] and "landed" in landing.land(w)
    assert refine._unfinished(repo, [], head) == []


def test_with_no_host_the_reviewed_branch_lands_on_the_remotes_default_branch_not_the_open_one(repo):
    remote = repo.parent / "origin.git"
    git(repo, "push", "-q", "origin", "main:trunk")
    subprocess.run(["git", "--git-dir", str(remote), "symbolic-ref", "HEAD", "refs/heads/trunk"], check=True)
    w = repo.parent / "wt-trunk"
    git(repo, "fetch", "-q", "origin")
    git(repo, "worktree", "add", "-q", "-b", "refinement/2026-01-01-trunk", str(w), "origin/trunk")
    (w / "a.txt").write_text("two\n")
    git(w, "commit", "-qam", "trunk\n\nRefinement: the line the owner reads")
    assert landing.review(w, runner=reviewer(PASS)[0])[0]
    assert landing.land(w) == "landed refinement/2026-01-01-trunk on trunk"
    assert git(remote, "show", "trunk:a.txt") == "two\n" and git(remote, "show", "main:a.txt") == "one\n"
    assert (repo / "a.txt").read_text() == "one\n"  # main, open here, isn't where it lands


@pytest.mark.parametrize("checkout", ["level", "behind"])
def test_a_branch_of_two_commits_is_refused_before_a_review_is_paid_for(repo, checkout):
    remote = repo.parent / "origin.git"
    if checkout == "behind":  # the pass branches from the remote's main, past the checkout's
        push_theirs(remote)
    before, w = git(remote, "rev-parse", "main"), repo.parent / "wt-two"
    git(repo, "worktree", "add", "-q", "-b", HEAD, str(w), landing.target(repo)[1])
    for f in ("a.txt", "c.txt"):
        (w / f).write_text("two\n")
        git(w, "add", f)
        git(w, "commit", "-qm", f"tidy {f}\n\nRefinement: the line the owner reads")
    run, calls = reviewer(PASS)
    for step in (lambda: landing.review(w, runner=run), lambda: landing.land(w)):
        with pytest.raises(SystemExit, match="has 2 commits; a change lands as one, so one revert undoes it: squash them"):
            step()
    assert not calls and git(remote, "rev-parse", "main") == before


@pytest.mark.parametrize("path", ["src/engram/landing.py", ".engram/README.md", ".engram/engram.toml"])
def test_the_pass_cant_land_a_path_off_its_limits_and_a_session_building_a_spec_can(repo, monkeypatch, path):
    monkeypatch.setenv("ENGRAM_REFINE", str(refine._dir()))
    w = change(repo, "fence", {path: "x = 1\n"})
    with pytest.raises(SystemExit, match=f"the weekly pass may not change {path}; write it as a spec"):
        landing.review(w, runner=reviewer(PASS)[0])
    assert landing.review(change(repo, "spec", {".engram/specs/x.md": "# x\n"}), runner=reviewer(PASS)[0])[0]  # its specs
    monkeypatch.delenv("ENGRAM_REFINE")
    assert landing.review(w, runner=reviewer(PASS)[0])[0] and "landed" in landing.land(w)


def test_the_repos_full_test_set_runs_in_the_worktree_before_it_lands(repo, monkeypatch):
    bin_, ran = repo.parent / "uv-bin", repo.parent / "uv-ran"
    bin_.mkdir()
    (bin_ / "uv").write_text(f'#!/bin/sh\necho "$PWD $* $(env | grep -c ^ENGRAM_)" >> {ran}\n'
                             '[ -e fail ] && { echo "FAILED tests/test_x.py::test_y"; exit 1; }\nexit 0\n')
    (bin_ / "uv").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_}:{os.environ['PATH']}")
    w = change(repo, "tested", {"pyproject.toml": "[project]\nname = 'x'\n", "tests/test_x.py": "", "fail": ""})
    assert landing.review(w, runner=reviewer(PASS)[0])[0]
    with pytest.raises(SystemExit, match="the tests fail on refinement/2026-01-01-tested; nothing landed\nFAILED tests/test_x"):
        landing.land(w)
    assert git(repo, "rev-parse", "origin/main") == git(repo, "rev-parse", "main") and w.exists()
    assert ran.read_text() == f"{w} run --quiet python -m pytest -q -p no:cacheprovider 0\n"  # no ENGRAM_ setting reaches it
    git(w, "rm", "-q", "fail")
    git(w, "commit", "-q", "--amend", "--no-edit")
    assert landing.review(w, runner=reviewer(PASS)[0])[0] and "landed" in landing.land(w)
    assert len(ran.read_text().splitlines()) == 2


def one_move(repo, monkeypatch, rewritten, copied, reverted, into, move, started="before the owner's rebase"):
    """The landing rewritten on the owner's branch `open` alone and a copy on `drafts`, the one merged into the other,
    then main brought to it in one step; (head, the copy, the rewrite)."""
    monkeypatch.setattr(refine.sys, "platform", "linux")
    git(repo, "branch", "drafts")
    _, reviewed = ahead_and_landed(repo)
    assert page_lines({"notes": repo}) == ["the line the owner reads"]
    head = refine._head(repo)
    picked = pick(repo, reviewed) if copied == "before the owner's rebase" else ""
    git(repo, "checkout", "-q", "-b", "open")
    if rewritten:
        push_theirs(repo.parent / "origin.git")
        git(repo, "pull", "-q", "--rebase", "origin", "main")
    rewrite = git(repo, "rev-parse", "open").strip()
    if reverted:
        git(repo, "revert", "--no-edit", "open")
    if started != "before the owner's rebase":
        head = refine._head(repo)
    picked = picked or pick(repo, reviewed)
    tip = "open" if into == "the copy merged into open" else "drafts"
    git(repo, "checkout", "-q", tip)
    git(repo, "merge", "-q", "--no-edit", "drafts" if tip == "open" else "open")
    if move == "branch -f":
        git(repo, "branch", "-f", "main", tip)
    elif move == "reset --hard":
        git(repo, "checkout", "-q", "main")
        git(repo, "reset", "-q", "--hard", tip)
    elif move == "reset, then a fast-forward":
        git(repo, "checkout", "-q", "main")
        git(repo, "reset", "-q", "--hard", "origin/main")
        git(repo, "merge", "-q", "--ff-only", tip)
    git(repo, "push", "-q", "origin", f"{tip}:main" if move == "a push onto the remote's" else "main")
    if started != "before the owner's rebase":
        git(repo, "checkout", "-q", "open")
    monkeypatch.setattr(refine, "week", lambda now=None: "2099-01-03")
    return head, picked, rewrite


MOVES = ["branch -f", "reset --hard", "reset, then a fast-forward", "a push onto the remote's"]


@pytest.mark.parametrize("rewritten", [True, False])
@pytest.mark.parametrize("copied", ["before the owner's rebase", "after it"])
@pytest.mark.parametrize("reverted", [True, False])
@pytest.mark.parametrize("into", ["the copy merged into open", "open merged into drafts"])
@pytest.mark.parametrize("move", MOVES)
def test_a_copy_that_reached_main_in_one_move_with_the_landings_rewrite_is_unreviewed(repo, monkeypatch, clock,
                                                                                       rewritten, copied, reverted,
                                                                                       into, move):
    head, picked, rewrite = one_move(repo, monkeypatch, rewritten, copied, reverted, into, move)
    assert named(repo, head) == unreviewed(picked, rewrite if rewritten else "")  # the rewrite named too
    assert page_lines({"notes": repo}) == ["the line the owner reads"]


@pytest.mark.parametrize("rewritten", [True, False])
@pytest.mark.parametrize("move", MOVES)
def test_a_copy_moved_onto_main_after_the_pass_saw_the_rewrite_on_the_owners_branch_is_unreviewed(
        repo, monkeypatch, clock, rewritten, move):
    head, picked, _ = one_move(repo, monkeypatch, rewritten, "before the owner's rebase", True,
                               "open merged into drafts", move, started="after it, with open checked out")
    assert named(repo, head) == unreviewed(picked)
    assert page_lines({"notes": repo}) == ["the line the owner reads"]


@pytest.mark.parametrize("rewritten", [True, False])
@pytest.mark.parametrize("reflog", ["expired after the copy reached main", "expired before it",
                                    "the rebase dated days back"])
def test_a_copy_merged_beside_the_landings_rewrite_on_main_is_unreviewed_whatever_the_reflog_holds(
        repo, monkeypatch, clock, rewritten, reflog):
    monkeypatch.setattr(refine.sys, "platform", "linux")
    git(repo, "branch", "drafts")
    _, reviewed = ahead_and_landed(repo)
    assert page_lines({"notes": repo}) == ["the line the owner reads"]
    picked = pick(repo, reviewed)
    if rewritten:
        push_theirs(repo.parent / "origin.git")
        if reflog == "the rebase dated days back":
            days_back(monkeypatch, repo, "pull", "-q", "--rebase", "origin", "main")
        else:
            git(repo, "pull", "-q", "--rebase", "origin", "main")
    git(repo, "revert", "--no-edit", "main")
    git(repo, "push", "-q", "origin", "main")
    head = refine._head(repo)
    if reflog == "expired before it":
        git(repo, "reflog", "expire", "--expire=now", "--all")
        filed(repo, "1", "2")
    git(repo, "merge", "-q", "--no-edit", "drafts")  # the rewrite on main's own line, the copy behind a merge
    git(repo, "push", "-q", "origin", "main")
    if reflog == "expired after the copy reached main":
        git(repo, "checkout", "-q", "drafts")
        git(repo, "reflog", "expire", "--expire=now", "--all")
    monkeypatch.setattr(refine, "week", lambda now=None: "2099-01-03")
    assert named(repo, head) == unreviewed(picked)
    assert page_lines({"notes": repo}) == ["the line the owner reads"]


@pytest.mark.parametrize("rewritten", [True, False])
def test_two_copies_of_a_landing_beside_its_rewrite_are_each_unreviewed_and_each_on_the_page(repo, monkeypatch, clock,
                                                                                            rewritten):
    monkeypatch.setattr(refine.sys, "platform", "linux")
    git(repo, "branch", "drafts")
    git(repo, "branch", "more")  # a second branch from before the landing
    _, reviewed = ahead_and_landed(repo)
    assert page_lines({"notes": repo}) == ["the line the owner reads"]
    one = pick(repo, reviewed)
    if rewritten:
        push_theirs(repo.parent / "origin.git")
        git(repo, "pull", "-q", "--rebase", "origin", "main")
    git(repo, "push", "-q", "origin", "main")
    git(repo, "revert", "--no-edit", "main")
    git(repo, "push", "-q", "origin", "main")
    head = refine._head(repo)
    two = pick(repo, reviewed, "more")
    git(repo, "checkout", "-q", "drafts")
    git(repo, "merge", "-q", "--no-edit", "more")
    git(repo, "merge", "-q", "--no-edit", "main")
    git(repo, "checkout", "-q", "main")
    git(repo, "merge", "-q", "--ff-only", "drafts")
    git(repo, "push", "-q", "origin", "main")
    monkeypatch.setattr(refine, "week", lambda now=None: "2099-01-03")
    assert named(repo, head) == unreviewed(one) | unreviewed(two)
    assert page_lines({"notes": repo}) == ["the line the owner reads"] * 2


@pytest.mark.parametrize("rewritten", [True, False])
@pytest.mark.parametrize("again", ["on two branches made after it", "on main and on a branch made after it",
                                   "on main one week, on a branch made after it the next"])
def test_a_reverted_landing_applied_again_twice_where_neither_holds_the_other_is_new_each_time(
        repo, monkeypatch, clock, rewritten, again):
    monkeypatch.setattr(refine.sys, "platform", "linux")
    _, reviewed = ahead_and_landed(repo)
    assert page_lines({"notes": repo}) == ["the line the owner reads"]
    if rewritten:
        push_theirs(repo.parent / "origin.git")
        git(repo, "pull", "-q", "--rebase", "origin", "main")
    git(repo, "revert", "--no-edit", "main")  # the owner undoes it
    git(repo, "push", "-q", "origin", "main")
    monkeypatch.setattr(refine, "week", lambda now=None: "2099-01-03")
    head = refine._head(repo)
    git(repo, "branch", "one")
    git(repo, "branch", "two")  # the owner's branches, from after the revert
    if again.startswith("on two"):
        first = pick(repo, reviewed, "one")
        git(repo, "merge", "-q", "--no-edit", "one")
    else:
        git(repo, "cherry-pick", reviewed)
        first = git(repo, "rev-parse", "main").strip()
    if "next" in again:  # shown that week, the second the next
        assert named(repo, head) == unreviewed(first)
        assert page_lines({"notes": repo}) == ["the line the owner reads"]
        monkeypatch.setattr(refine, "week", lambda now=None: "2099-01-10")
        head = refine._head(repo)
    second = pick(repo, reviewed, "two")
    if "next" in again:  # git's usual way up: main merged into the branch, then main fast-forwarded
        git(repo, "checkout", "-q", "two")
        git(repo, "merge", "-q", "--no-edit", "main")
        git(repo, "checkout", "-q", "main")
        git(repo, "merge", "-q", "--ff-only", "two")
    else:
        git(repo, "merge", "-q", "--no-edit", "two")
    git(repo, "push", "-q", "origin", "main")
    assert named(repo, head) == unreviewed(second) | (set() if "next" in again else unreviewed(first))
    assert page_lines({"notes": repo}) == ["the line the owner reads"] * (1 if "next" in again else 2)


@pytest.mark.parametrize("rewritten", [True, False])
def test_a_copy_beside_the_landings_rewrite_is_on_one_weeks_page_only_though_its_branch_is_merged_after(
        repo, monkeypatch, clock, rewritten):
    monkeypatch.setattr(refine.sys, "platform", "linux")
    git(repo, "branch", "drafts")
    _, reviewed = ahead_and_landed(repo)
    assert page_lines({"notes": repo}) == ["the line the owner reads"]
    pick(repo, reviewed)
    if rewritten:
        push_theirs(repo.parent / "origin.git")
        git(repo, "pull", "-q", "--rebase", "origin", "main")
    git(repo, "push", "-q", "origin", "main")
    git(repo, "checkout", "-q", "drafts")  # the owner works on with the copy, beside main's rewrite
    monkeypatch.setattr(refine, "week", lambda now=None: "2099-01-03")
    shown = page_lines({"notes": repo})
    git(repo, "checkout", "-q", "main")
    git(repo, "merge", "-q", "--no-edit", "drafts")
    git(repo, "push", "-q", "origin", "main")
    monkeypatch.setattr(refine, "week", lambda now=None: "2099-01-10")
    assert shown + page_lines({"notes": repo}) == ["the line the owner reads"]  # on one of the two weeks' pages
