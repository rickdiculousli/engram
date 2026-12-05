import contextlib
import json
import os
import plistlib
import shlex
import subprocess
import sys
import time
from pathlib import Path

import pytest

from conftest import git, make_repo
from engram import llm, refine


def call(usd: float, **where):
    """A call's row in the spend ledger, as the gateway writes one."""
    llm.record({"total_cost_usd": usd}, model="opus", ok=True, began=time.time(), **where)

HOOKS = Path(__file__).resolve().parents[1] / ".githooks"


@pytest.fixture
def served(env):
    """Engram's own repo and two domains, each with the one page; the config names engram's repo in [refine]."""
    tmp = env["tmp"]
    own = make_repo(tmp / "engram", {".engram/README.md": "## Jobs\n", ".engram/engram.toml": "[refine]\npaused = false\n"})
    med = make_repo(tmp / "med", {".engram/README.md": "## Jobs\n"})
    books = make_repo(tmp / "books", {".engram/README.md": "## Jobs\n", ".engram/engram.toml": "[refine]\npaused = true\n"})
    env["set_repo"]("med", med, pack="")
    env["set_repo"]("books", books, pack="")
    cfg = tmp / "config.toml"
    cfg.write_text(f'[refine]\nrepo = "{own}"\nweekly_cap = 50\npass_cap = 30\n' + cfg.read_text())
    return {**env, "own": own, "med": med, "books": books}


def test_the_pass_serves_engram_then_each_domain_and_skips_a_paused_one(served):
    calls = []
    lines = refine.run(show=True, runner=lambda *a, **k: calls.append(a))
    assert not calls and lines[2] == "books: paused in its rules; skipped"
    work = served["data"] / "scratch/refine"
    for line, name in zip(lines, ("engram", "med")):
        repo = served["own"] if name == "engram" else served["med"]
        assert line.startswith(f"{name}: ") and shlex.split(line.removeprefix(f"{name}: ")) == [
            "claude", "-p", f"Follow {served['own']}/skills/engram-refine/SKILL.md: repo={repo} mode=land worktrees={work}",
            "--output-format", "json", "--max-budget-usd", "30.00", "--permission-mode", "auto", "--model", "opus",
            "--settings", json.dumps({"autoMode": {"allow": ["$defaults", refine.ALLOW]}, "permissions": {"deny": [
                "Edit(**/bench/gate.py)", "Write(**/bench/gate.py)", "Edit(**/skills/engram-refine/**)",
                "Write(**/skills/engram-refine/**)", "Edit(**/.githooks/**)", "Write(**/.githooks/**)",
                "Edit(**/src/engram/landing.py)", "Write(**/src/engram/landing.py)", "Monitor", "ScheduleWakeup",
                "Bash(git merge *)", "Bash(git -C * merge *)", "Bash(gh pr merge *)"]}}),
            "--add-dir", f"{served['own']}/skills/engram-refine", "--add-dir", str(repo), "--add-dir", str(work)]
    assert not (served["data"] / "refine/ledger.jsonl").exists()


def test_a_folder_configured_only_for_search_is_never_served(served):
    notes = make_repo(served["tmp"] / "notes", {"a.md": "a\n"})  # no .engram/README.md: engram doesn't own it
    served["set_repo"]("notes", notes, pack="")
    assert list(refine.repos()) == ["engram", "med", "books"]
    assert not any(line.startswith("notes:") for line in refine.run(show=True))
    assert not any("notes" in line for line in refine.status())


def test_a_box_that_lists_what_it_serves_passes_and_sweeps_only_those(served):
    _sweeps_med(served)
    cfg = served["tmp"] / "config.toml"
    cfg.write_text(cfg.read_text().replace("pass_cap = 30\n", 'pass_cap = 30\nserves = ["books"]\n'))
    assert list(refine.repos()) == ["books"]  # engram's own left out, though its repo holds the pass's instructions
    assert refine.run(dry_run=served["tmp"] / "plans", show=True) == ["books: paused in its rules; skipped"]  # no sweep of med
    assert [line.split(":")[0] for line in refine.status()] == ["weekly pass on books"]
    with pytest.raises(SystemExit, match="med is none of books"):
        refine.start("med")
    cfg.write_text(cfg.read_text().replace('serves = ["books"]', 'serves = ["engram", "med"]'))
    assert refine.run(dry_run=served["tmp"] / "plans", show=True)[0] == "med: would sweep the evidence, up to $10.00"
    assert list(refine.repos()) == ["engram", "med"]


def test_a_run_keeps_the_ledger_under_the_weekly_cap_and_skips_a_repo_passed_this_week(served):
    costs = iter([25.0, 20.0])

    def runner(cmd, **kw):
        assert kw["cwd"] == served["data"] / "scratch/refine" and "CLAUDE_EFFORT" not in kw["env"]
        return type("P", (), {"returncode": 0, "stdout": json.dumps({"total_cost_usd": next(costs), "result": "ok"}),
                              "stderr": ""})()

    assert refine.run(runner=runner)[:2] == ["engram: ok, $25.00; week $25.00 of $50", "med: ok, $20.00; week $45.00 of $50"]
    rows = refine.ledger()
    assert [(r["repo"], refine.paid(r), r["dry_run"]) for r in rows] == [("engram", 25.0, False), ("med", 20.0, False)]
    assert (served["data"] / f"refine/runs/{refine.week()}/med.md").read_text() == "ok"
    assert refine.run(show=True)[:2] == ["engram: already ran this week", "med: already ran this week"]
    assert "--max-budget-usd 5.00" in refine.run("med", show=True)[0]  # what's left of the week


def test_a_pass_runs_engram_on_a_scratch_copy_and_a_config_fenced_to_its_repo(served, monkeypatch):
    import sqlite3
    from engram import config
    data = served["data"]
    data.mkdir(parents=True, exist_ok=True)
    with contextlib.closing(sqlite3.connect(data / "capture.sqlite")) as c:
        c.execute("CREATE TABLE repo (domain TEXT PRIMARY KEY, root TEXT NOT NULL, setup TEXT NOT NULL, at TEXT)")
        c.execute("INSERT INTO repo VALUES ('med', ?, 'hooks', NULL)", (str(served["med"]),))
        c.commit()
    for f in ("summaries/med/s.md", "record-summaries/med/r.json", "moved/med.json"):
        (data / f).parent.mkdir(parents=True, exist_ok=True)
        (data / f).write_text("x")
    left = data / "scratch/refine-data/2000-01-01-med"  # a killed pass's copy
    left.mkdir(parents=True)
    seen = {}

    def runner(cmd, **kw):
        if "repo=" in cmd[2]:
            env, name = kw["env"], cmd[2].split("repo=")[1].split(" ")[0]
            copy = Path(env["ENGRAM_DATA"])
            with contextlib.closing(sqlite3.connect(copy / "capture.sqlite")) as c:
                rows = c.execute("SELECT * FROM repo").fetchall()
            with monkeypatch.context() as m:
                m.setenv("ENGRAM_CONFIG", env["ENGRAM_CONFIG"])
                repos = {n: d.repo for n, d in config.load().items()}
            seen[Path(name).name] = (copy, rows, env["ENGRAM_GATE"], repos, left.exists())
            assert all((copy / f).exists() for f in ("summaries/med/s.md", "record-summaries/med/r.json", "moved/med.json"))
            assert env["ENGRAM_REFINE"] == str(served["data"] / "refine")  # the pre-commit's mark, and the real ledger's folder
            assert env["ENGRAM_SPEND"] == str(served["data"] / "spend.sqlite")  # its money is real: the real spend ledger
            assert env["CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"] == "1"  # what it leaves running would die with its turn
        return type("P", (), {"returncode": 0, "stdout": json.dumps({"total_cost_usd": 1.0, "result": "ok"}), "stderr": ""})()
    refine.run(runner=runner)
    copy, rows, gate, repos, stale = seen["med"]
    assert copy == data / f"scratch/refine-data/{refine.week()}-med/data" and rows == [] and not stale
    assert gate == str(data / "gate") and repos == {"med": served["med"], "books": None, "general": None}
    assert seen["engram"][3] == {"med": None, "books": None, "general": None}  # engram's own pass: every domain fenced
    with contextlib.closing(sqlite3.connect(data / "capture.sqlite")) as c:
        assert c.execute("SELECT domain FROM repo").fetchall() == [("med",)]  # the real rows stay


def _hook(script, cwd, box, over, data):
    env = {**os.environ, "XDG_CONFIG_HOME": str(box), "ENGRAM_CONFIG": str(over), "ENGRAM_DATA": str(data)}
    return subprocess.run([sys.executable, str(HOOKS / script)], cwd=cwd, env=env, capture_output=True, text=True)


def test_engrams_hooks_read_the_boxs_own_config_under_a_pass_fence(served):
    tmp = served["tmp"]
    box = tmp / "box"
    (box / "engram").mkdir(parents=True)
    pack = make_repo(tmp / "packed", {".engram/pack.toml": "", ".engram/tests/test_it.py": "def test_it():\n    assert False\n"})
    pin = git(pack, "rev-parse", "HEAD").strip()
    (box / "engram/config.toml").write_text(f'[domains.packed]\nrepo = "{pack}"\npack = "{pin}"\n'
                                            '[domains.notes]\nrepo = "~/notes-kept-elsewhere"\n')
    over = tmp / "fence.toml"
    over.write_text('[domains.packed]\nrepo = ""\n[domains.notes]\nrepo = ""\n')  # as a pass on engram's own repo sets it
    r = _hook("packs.py", tmp, box, over, tmp / "hook-data")
    assert r.returncode == 1 and f"packed's pack tests fail at {pin[:12]}" in r.stderr  # found and run, not "has no repo"
    (box / "engram/config.toml").write_text(f'[domains.packed]\npack_repo = "{pack}"\npack = "{pin}"\n')  # lives elsewhere
    r = _hook("packs.py", tmp, box, over, tmp / "hook-data-2")
    assert r.returncode == 1 and f"packed's pack tests fail at {pin[:12]}" in r.stderr
    (box / "engram/config.toml").write_text(f'[domains.packed]\nrepo = "{pack}"\npack = "{pin}"\n'
                                            '[domains.notes]\nrepo = "~/notes-kept-elsewhere"\n')
    tree = make_repo(tmp / "tree", {"docs/a.md": "kept in ~/notes-kept-elsewhere\n"})
    r = _hook("instance.py", tree, box, over, tmp / "hook-data")
    assert r.returncode == 1 and "docs/a.md:1:" in r.stderr


def test_engrams_pre_commit_refuses_the_pass_its_off_limits_paths(tmp_path):
    stub = tmp_path / "bin"
    stub.mkdir()
    (stub / "uv").write_text("#!/bin/sh\nexit 0\n")  # the hook's other checks pass
    (stub / "uv").chmod(0o755)
    files = ["bench/gate.py", "skills/engram-refine/SKILL.md", ".githooks/packs.py", "src/engram/landing.py", "src/engram/refine.py"]
    repo = make_repo(tmp_path / "engram", {f: "x\n" for f in files} | {".githooks/pre-commit": (HOOKS / "pre-commit").read_text()})

    def commit(f, marked):
        (repo / f).write_text("y\n")
        git(repo, "add", f)
        env = {k: v for k, v in os.environ.items() if k != "ENGRAM_REFINE"} | {"PATH": f"{stub}:{os.environ['PATH']}"}
        r = subprocess.run(["sh", ".githooks/pre-commit"], cwd=repo, env=env | ({"ENGRAM_REFINE": "1"} if marked else {}),
                           capture_output=True, text=True)
        git(repo, "reset", "-q", "--hard")
        return r.returncode
    assert [commit(f, True) for f in files] == [1, 1, 1, 1, 0]
    assert commit("bench/gate.py", False) == 0


def test_install_writes_the_weekly_job(served, tmp_path):
    plist = plistlib.loads(refine.install(tmp_path / "agents", load=False).read_bytes())
    assert plist["Label"] == "engram.refine" and plist["ProgramArguments"][:2] == ["/usr/bin/caffeinate", "-i"]
    assert plist["ProgramArguments"][-2:] == ["refine", "run"] and plist["StartCalendarInterval"] == refine.SCHEDULE
    assert plist["EnvironmentVariables"]["ENGRAM_DATA"] == str(served["data"])


def test_conversations_read_the_owners_week_in_the_repo_with_the_reply_they_read(served):
    root, med, now = served["tmp"] / "no-sessions", served["med"], refine.datetime.now(refine.timezone.utc)
    ts = lambda days: (now - refine.timedelta(days=days)).isoformat()

    def session(stem, *events, entry="cli"):
        p = root / ("-" + str(med).strip("/").replace("/", "-").replace(".", "-")) / f"{stem}.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("".join(json.dumps({"cwd": str(med), "entrypoint": entry, **e}) + "\n" for e in events))

    user = lambda text, days: {"type": "user", "timestamp": ts(days), "message": {"role": "user", "content": text}}
    reply = lambda text, stop="end_turn": {"type": "assistant", "message": {"stop_reason": stop, "content": [{"type": "text", "text": text}]}}
    session("aaaa1111", user("too old", 9), reply("x"), user("how is my shoulder", 1), reply("checking", "tool_use"),
            reply("Better since Monday."))
    session("bbbb2222", user("filer prompt", 1), entry="sdk-cli")
    session("cccc3333", user("# Brief\n" + "do it. " * 300, 1))
    session("dddd4444", user("Act as the review sub-agent for this task.\n\nReview the shoulder notes", 1),
            user("and the knee", 1), entry="sdk-ts")  # T3's delegate, in the owner's own entrypoint
    out = refine.conversations(med).splitlines()
    assert out[0] == f"# 1 sessions, 1 messages since {now - refine.timedelta(days=7):%Y-%m-%d}"
    assert out[2].startswith("## ") and out[2].endswith("session aaaa1111 (1 messages)")
    assert out[3].endswith(": how is my shoulder") and out[4] == "  - reply: Better since Monday."
    assert refine.conversations(med, cap=10).splitlines()[-1].endswith("session aaaa1111 (1 messages)")  # a cut one is named
    said, answer = "my left shoulder " * 100, "noted it " * 100  # past a message's 1,500 characters and a reply's 600
    session("eeee5555", user(said, 1), reply(answer))
    assert "more chars]" in refine.conversations(med)
    whole = refine.conversations(med, session="eeee")
    assert said.strip() in whole and answer.strip() in whole and "more chars]" not in whole


def test_the_cli_takes_a_repo_by_name_and_never_runs_every_repo_for_a_positional_one(served, capsys):
    from engram.cli import main
    for action in ("run", "install"):
        with pytest.raises(SystemExit, match=f"engram refine {action}: takes no repo; run one with `engram refine run --repo NAME`"):
            main(["refine", action, "med"])
    main(["refine", "conversations", "med"])
    assert capsys.readouterr().out.startswith("# 0 sessions")
    with pytest.raises(SystemExit, match="engram refine conversations: medical is neither a folder nor one of engram, med, books"):
        main(["refine", "conversations", "medical"])


def test_session_start_shows_only_files_that_wont_parse(served):
    med, own = served["med"], served["own"]
    (med / ".engram/specs").mkdir(parents=True, exist_ok=True)
    (med / ".engram/specs/a.md").write_text("---\nstatus: approved\nblocked: `engram.toml`: the record\n---\n# A\n")
    (med / ".engram/specs/b.md").write_text("---\nstatus: approved\nblocked: >-\n  it would touch: the record\n---\n# B\n")
    (med / ".engram/README.md").write_text('---\njobs: proposed\nportrait: "You said "keep it": Is that it?"\n---\n')  # what a careless rewiring writes
    git(own, "commit", "-q", "--allow-empty", "-m", "Fold\n\nRefinement: two docs are one")
    out = refine.surface(med)
    assert out.startswith("For you, not the owner") and "specs/a.md:" in out and "README.md:" in out
    assert "B" not in out.replace(str(served["tmp"]), "") and "two docs" not in out
    (med / ".engram/README.md").write_text("---\njobs: confirmed\n---\n")
    (med / ".engram/specs/a.md").unlink()
    assert refine.surface(med) == ""


def opener(code=0):
    """A stand-in for the Mac's `open`: records each page it's handed. Anything else would be a model call."""
    calls = []

    def run(cmd, **kw):
        assert cmd[0] == "open", cmd
        calls.append(cmd)
        return type("P", (), {"returncode": code})()
    return run, calls


SPEC = """---
status: {status}
---
# Spec {name}

- **Job:** keep
- **Value to the user:** fewer notes to read
  - one a day
- **Cost:** an hour
of reading
- **Recommendation:** yes
- **Evidence:** you asked twice
- **Plan:** merge them
"""


def test_a_page_brings_each_spec_waiting_on_the_owner_and_each_change_once(served, monkeypatch):
    monkeypatch.setattr(refine.sys, "platform", "darwin")
    med = served["med"]
    (med / ".engram/specs").mkdir()
    for f, status in (("a", "open"), ("b", "approved"), ("c", "deferred"), ("d", "approved\nblocked: it would rewrite the record")):
        (med / f".engram/specs/{f}.md").write_text(SPEC.format(status=status, name=f))
    git(med, "add", "-A")
    git(med, "commit", "-q", "--date", "2020-01-04T12:00:00", "-m", "Old\n\nRefinement: an old change")  # before any page
    git(med, "commit", "-q", "--allow-empty", "-m", "Shorter rules\n\nRefinement: the advisor's rules are shorter\n\n"
        "Co-Authored-By: Claude <noreply@anthropic.com>")  # not git's trailer block
    git(med, "commit", "-q", "--allow-empty", "-m", "not the pass's")
    git(med, "commit", "-q", "--allow-empty", "-m", "Tidy\n\nRefinement: none: the helpers are tidier")
    run, calls = opener()
    path = refine.page({"med": med}, run)
    page = Path(path).read_text()
    assert path == str(served["data"] / f"refine/pages/{refine.week()}.html") and calls == [["open", path]]
    assert "Spec a" in page and "Spec b" in page and "Spec d" in page and "Spec c" not in page  # deferred: left out
    assert "You said yes; it waits: it would rewrite the record" in page and "the week's pass didn't finish it" in page
    a = page[page.index("Spec a"):page.index("Spec b")]
    for label, text in (("What it changes for you", "fewer notes to read"), ("What it costs", "an hour of reading"),
                        ("Recommendation", "yes"), ("Evidence", "you asked twice")):
        assert a.index(f"<h4>{label}</h4>") < a.index(text)
    assert "one a day</li>" in a and "merge them" not in page and a.count("Yes · No · Defer · Tell me more") == 1
    day = git(med, "log", "-1", "--format=%as").strip()
    assert f"{day}: the advisor's rules are shorter" in page and "tidier" not in page and "an old change" not in page
    assert refine.page({"med": med}, run) == "" and len(calls) == 1  # nothing new: it stays shut
    git(med, "commit", "-q", "--allow-empty", "-m", "Trim\n\nRefinement: the log is shorter")  # a later pass that week
    assert refine.page({"med": med}, run) == path and len(calls) == 2
    assert "rules are shorter" in Path(path).read_text() and "the log is shorter" in Path(path).read_text()
    monkeypatch.setattr(refine, "week", lambda now=None: "2099-01-03")  # the next week
    page = Path(refine.page({"med": med}, run)).read_text()
    assert "Spec a" in page and "rules are shorter" not in page and "an old change" not in page  # a change once, a spec until answered
    for f in "abd":
        (med / f".engram/specs/{f}.md").write_text("---\nstatus: built\n---\n")
    assert refine.page({"med": med}, run) == "" and len(calls) == 3  # nothing waits: no page


def test_the_portrait_of_proposed_jobs_is_on_every_page_until_the_owner_confirms_it(served, monkeypatch):
    monkeypatch.setattr(refine.sys, "platform", "darwin")
    med = served["med"]
    portrait = 'You come here for two things: "keep what I tell you" and the plan. Is that it?'
    (med / ".engram/README.md").write_text(f"---\njobs: proposed\nportrait: >-\n  {portrait}\n---\n# Notes\n\n## Jobs\n")
    run, calls = opener()
    assert "\"keep what I tell you\" and the plan. Is that it?" in Path(refine.page({"med": med}, run)).read_text()
    monkeypatch.setattr(refine, "week", lambda now=None: "2099-01-03")
    assert "Is that it?" in Path(refine.page({"med": med}, run)).read_text() and len(calls) == 2
    (med / ".engram/README.md").write_text("---\njobs: confirmed\n---\n# Notes\n\n## Jobs\n")
    assert refine.page({"med": med}, run) == "" and len(calls) == 2


def test_a_box_with_no_opener_keeps_its_page_waiting_until_a_macs_daily_copy_marks_it_shown(served, monkeypatch):
    monkeypatch.setattr(refine.sys, "platform", "linux")
    med = served["med"]
    git(med, "commit", "-q", "--allow-empty", "-m", "Fold\n\nRefinement: two docs are one")
    run, calls = opener()
    path = refine.page({"med": med}, run)
    assert "two docs are one" in Path(path).read_text() and calls == []
    assert f"the weekly page waits for a Mac's daily copy to show it; it's at {path}" in refine.status()
    first = refine.waiting()
    assert first["week"] == refine.week() and first["text"] == Path(path).read_text()
    git(med, "commit", "-q", "--allow-empty", "-m", "Trim\n\nRefinement: the log is shorter")  # a catch-up rewrites it
    assert refine.page({"med": med}, run) == path and refine.waiting()["key"] != first["key"]
    assert not refine.shown(first["key"]) and refine.waiting()  # the page the Mac opened is no longer the one waiting
    assert refine.shown(refine.waiting()["key"]) and refine.waiting() is None
    assert not any("page" in line for line in refine.status())
    monkeypatch.setattr(refine, "week", lambda now=None: "2099-01-03")
    assert refine.page({"med": med}, run) == ""  # shown: the next week doesn't repeat it


def test_a_page_a_mac_couldnt_open_is_told_in_health_and_opened_on_the_next_run(served, monkeypatch):
    monkeypatch.setattr(refine.sys, "platform", "darwin")
    med = served["med"]
    git(med, "commit", "-q", "--allow-empty", "-m", "Fold\n\nRefinement: two docs are one")
    path = refine.page({"med": med}, opener(code=1)[0])
    assert f"the weekly page couldn't be opened on this box; it's at {path}" in refine.status()
    run, calls = opener()
    assert refine.page({"med": med}, run) == path and calls == [["open", path]]
    assert not any("page" in line for line in refine.status())
    monkeypatch.setattr(refine, "week", lambda now=None: "2099-01-03")
    assert refine.page({"med": med}, run) == ""


def test_a_mac_run_opens_the_weeks_page_after_its_pass(served, monkeypatch):
    monkeypatch.setattr(refine.sys, "platform", "darwin")
    bin_, opened = served["tmp"] / "bin", served["tmp"] / "opened"
    bin_.mkdir()
    for name, does in (("claude", """echo '{"total_cost_usd": 1.0, "result": "ok"}'"""), ("open", f'echo "$@" >> {opened}')):
        (bin_ / name).write_text(f"#!/bin/sh\n{does}\n")  # the pass, and the Mac's opener
        (bin_ / name).chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_}:{os.environ['PATH']}")
    (served["med"] / ".engram/specs").mkdir()
    (served["med"] / ".engram/specs/a.md").write_text(SPEC.format(status="open", name="a"))
    path = f"{served['data']}/refine/pages/{refine.week()}.html"
    assert refine.run(only="med") == ["med: ok, $1.00; week $1.00 of $50", f"the week's page: {path}"]
    assert opened.read_text().split() == [path]
    state = json.loads((served["data"] / "refine/page.json").read_text())
    assert "seen" in state and "unseen" not in state and not any("page" in line for line in refine.status())


def test_a_run_leaves_the_weeks_page_with_no_model_call_and_a_dry_run_none(served, monkeypatch):
    monkeypatch.setattr(refine.sys, "platform", "linux")  # no opener: the page is only written
    (served["med"] / ".engram/specs").mkdir()
    (served["med"] / ".engram/specs/a.md").write_text(SPEC.format(status="open", name="a"))
    calls = []

    def runner(cmd, **kw):
        calls.append(cmd)
        return type("P", (), {"returncode": 0, "stdout": json.dumps({"total_cost_usd": 10.0, "result": "ok"}), "stderr": ""})()
    assert refine.run("med", runner=runner, dry_run=served["tmp"] / "dry", attached=True) == ["med: ok, $10.00; week $10.00 of $50"]
    lines = refine.run("med", runner=runner, attached=True)
    assert lines == ["med: ok, $10.00; week $20.00 of $50", f"the week's page: {served['data']}/refine/pages/{refine.week()}.html"]
    assert len(calls) == 2 and refine.spent(refine.week()) == 20.0  # the two passes, and nothing for the page


def test_a_reverted_refinement_is_never_announced(served):
    med = served["med"]
    (med / "x.md").write_text("x\n")
    git(med, "add", "-A")
    git(med, "commit", "-qm", "Shorter rules\n\nRefinement: the advisor's rules are shorter\n\n"
        "Co-Authored-By: Claude <noreply@anthropic.com>")  # the line read outside git's trailer block
    git(med, "revert", "--no-edit", "HEAD")
    assert refine._landed(med) == []
    git(med, "revert", "--no-edit", "HEAD")  # reapplied: the change is back
    assert [line for _, _, line in refine._landed(med)] == ["the advisor's rules are shorter"]
    git(med, "revert", "--no-edit", "HEAD")  # and undone again
    assert refine._landed(med) == []


def test_a_failed_pass_is_told_in_health_and_only_a_free_failure_is_retried(served):
    def runner(cmd, **kw):
        if "repo=" + str(served["own"]) in cmd[2]:
            raise llm.TimedOut(f"timed out after {kw['timeout']:g} seconds")
        raise FileNotFoundError(2, "No such file or directory", "claude")

    assert refine.run(runner=runner)[:2] == ["engram: failed, $30.00; week $30.00 of $50",
                                             "med: failed, $0.00; week $30.00 of $50"]  # never started: nothing spent
    assert [(r["repo"], r["ok"], r["error"]) for r in refine.ledger() if r["repo"]] == [
        ("engram", False, "timed out after 4 hours"),
        ("med", False, "didn't start: FileNotFoundError: [Errno 2] No such file or directory: 'claude'")]
    again = refine.run(show=True)
    assert again[0] == "engram: already ran this week, and failed" and again[1].startswith("med: claude -p")  # a free failure retries
    assert refine.status()[:2] == ["weekly pass on engram: FAILED (timed out after 4 hours), $30.00",
                                   "weekly pass on med: FAILED (didn't start: FileNotFoundError: [Errno 2] No such file or "
                                   "directory: 'claude'), $0.00"]


def test_a_pass_stopped_mid_run_keeps_its_cap_spent_and_is_never_rerun_for_free(served):
    def runner(cmd, **kw):
        raise KeyboardInterrupt  # the process is stopped before the pass ends
    with pytest.raises(KeyboardInterrupt):
        refine.run(only="med", runner=runner)
    row = refine.ledger()[-1]
    assert (row["repo"], row["running"], refine.paid(row)) == ("med", True, 30.0)
    assert "med: already ran this week, stopped mid-run" in refine.run(show=True)
    assert "stopped mid-run" in refine.status()[1]  # no pass holds the lock


def test_a_pass_cut_by_its_budget_says_so(served):
    class Proc:
        returncode, stderr = 1, ""
        stdout = json.dumps({"is_error": True, "subtype": "error_max_budget_usd", "total_cost_usd": 30.0, "result": ""})
    refine.run(only="med", runner=lambda cmd, **kw: Proc())
    assert [r for r in refine.ledger() if r["repo"]][-1]["error"] == "error max budget usd"


@pytest.mark.fast
def test_a_pass_on_request_starts_on_its_own_and_health_survives_a_hand_edited_ledger(served, monkeypatch):
    started = []
    monkeypatch.setattr(refine.subprocess, "Popen", lambda cmd, **kw: started.append((cmd, kw)))
    said = refine.start("med")  # what the advisor relays: where the owner sees it, never a command
    assert "started on its own" in said and "weekly page" in said and "engram health" not in said
    cmd, kw = started[0]
    assert cmd[-3:] == ["--repo", "med", "--attached"] and kw["start_new_session"] is True
    (served["data"] / "refine").mkdir(parents=True, exist_ok=True)
    (served["data"] / "refine/ledger.jsonl").write_text(json.dumps({"week": refine.week(), "repo": "med", "dry_run": False}) + "\n")
    assert refine.status()[0].startswith("weekly pass: the ledger doesn't read")


def test_a_pass_on_request_that_cant_run_says_why_and_starts_nothing(served, monkeypatch):
    started = []
    monkeypatch.setattr(refine.subprocess, "Popen", lambda cmd, **kw: started.append(cmd))
    (served["data"] / "refine").mkdir(parents=True, exist_ok=True)
    rows = [{"week": refine.week(), "repo": "engram", "dry_run": False, "ok": False, "running": True, "started": "x"}]
    (served["data"] / "refine/ledger.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    with open(served["data"] / "refine/lock", "w") as fh:
        refine.fcntl.flock(fh, refine.fcntl.LOCK_EX)
        with pytest.raises(SystemExit, match="a pass is running now"):  # not "spent": the running pass holds its cap
            refine.start("med")
        assert "running since" in refine.status()[0]
    rows = [{"week": refine.week(), "repo": "engram", "dry_run": False, "ok": True, "started": "x"}]
    (served["data"] / "refine/ledger.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    call(50.0, job=refine.WEEKLY, run="x", area="engram", stage="pass")
    with pytest.raises(SystemExit, match="is spent"):
        refine.start("med")
    with pytest.raises(SystemExit, match="paused"):
        refine.start("books")
    assert started == []


def test_a_long_revert_chain_is_walked_without_recursion(served):
    med = served["med"]
    tree = git(med, "write-tree").strip()
    head = git(med, "commit-tree", tree, "-p", "HEAD", "-m", "Shorter\n\nRefinement: shorter").strip()
    first = head
    for _ in range(1201):  # past Python's recursion limit
        head = git(med, "commit-tree", tree, "-p", head, "-m", f"Revert\n\nThis reverts commit {head}.").strip()
    git(med, "reset", "-q", "--hard", head)
    assert refine._landed(med) == []  # an odd number of reverts: undone
    assert first


def test_a_commit_that_reverts_a_change_and_its_revert_settles_both(served):
    med = served["med"]
    tree = git(med, "write-tree").strip()
    c0 = git(med, "commit-tree", tree, "-p", "HEAD", "-m", "A\n\nRefinement: a").strip()
    c1 = git(med, "commit-tree", tree, "-p", c0, "-m", f"B\n\nRefinement: b\n\nThis reverts commit {c0}.").strip()
    c2 = git(med, "commit-tree", tree, "-p", c1, "-m", f"C\n\nThis reverts commit {c1}.").strip()
    c3 = git(med, "commit-tree", tree, "-p", c2, "-m", f"D\n\nRefinement: d\n\nThis reverts commit {c2}.\nThis reverts commit {c0}.").strip()
    git(med, "reset", "-q", "--hard", c3)
    assert [line for _, _, line in refine._landed(med)] == ["b", "d"]  # d stands, so c2 is undone, so b stands, and a is undone


def test_the_detached_pass_inherits_the_lock_and_runs_without_taking_it(served, monkeypatch):
    seen = {}
    monkeypatch.setattr(refine.subprocess, "Popen", lambda cmd, **kw: seen.update(cmd=cmd, kw=kw))
    refine.start("med")
    assert seen["cmd"][:2] == ["/usr/bin/caffeinate", "-i"] and seen["cmd"][-1] == "--attached" and seen["kw"]["pass_fds"]
    calls = []
    monkeypatch.setattr(refine, "_lock", lambda **kw: (_ for _ in ()).throw(AssertionError("took the lock")))
    refine.run(only="med", show=True, attached=True)


def _sweeps_med(served):
    """med takes the made-up area's pack, whose words include `sweep`."""
    from conftest import NOTES_PACK
    cfg, head = served["tmp"] / "config.toml", f'[domains.med]\nrepo = "{served["med"]}"\n'
    cfg.write_text(cfg.read_text().replace(head, head + f'pack = "{NOTES_PACK}"\n'))


def test_the_evidence_sweep_runs_before_the_passes_once_a_week_and_is_told_in_health(served, monkeypatch):
    from engram import relink
    _sweeps_med(served)
    swept, order = [], []
    results = iter([{"usd": 4.0, "confirmed": [1, 2], "stopped": True}])

    def sweep(repo, cap):
        swept.append((repo, cap))
        order.append("sweep")
        call(4.0)  # its calls, through the gateway
        return next(results)
    monkeypatch.setattr(relink, "sweep", sweep)

    def runner(cmd, **kw):
        order.append("pass")
        return type("P", (), {"returncode": 0, "stdout": json.dumps({"total_cost_usd": 10.0, "result": "ok"}), "stderr": ""})()
    assert refine.run(dry_run=served["tmp"] / "plans", show=True)[0] == "med: would sweep the evidence, up to $10.00"
    assert not swept and not (served["data"] / "refine/ledger.jsonl").exists()  # a dry run runs and writes nothing
    lines = refine.run(runner=runner)
    assert order[0] == "sweep" and swept == [(served["med"], relink.SWEEP_CAP)]
    assert lines[0] == "med: evidence sweep stopped at its cap, 2 filed, $4.00; the next run picks up"
    assert lines[2] == "med: ok, $10.00; week $24.00 of $50"  # the money left counts the sweep; its row isn't the pass's
    rows = refine.ledger()
    assert [(r["repo"], r.get("job"), refine.paid(r)) for r in rows] == [("med", "sweep", 4.0), ("engram", None, 10.0), ("med", None, 10.0)]
    assert "evidence sweep on med: stopped at its $10 cap, $4.00; the next run picks up" in refine.status()
    assert "weekly pass on med: ok, $10.00" in refine.status()
    refine.run("med", show=True)
    assert len(swept) == 1  # its own weekly mark: a --repo run or a catch-up doesn't repeat it
    (served["med"] / ".engram/engram.toml").write_text("[refine]\npaused = true\n")
    assert refine.run(show=True)[0] == "med: evidence sweep paused with the repo; skipped"


def test_a_failed_sweep_is_told_in_health_and_counts_what_its_calls_cost(served, monkeypatch):
    from engram import relink
    _sweeps_med(served)

    def sweep(repo, cap):
        call(2.5)  # one call answered before the next failed
        raise RuntimeError("usage limit")
    monkeypatch.setattr(relink, "sweep", sweep)
    refine.run(runner=lambda cmd, **kw: type("P", (), {"returncode": 0, "stdout": json.dumps({"total_cost_usd": 1.0}), "stderr": ""})())
    assert "evidence sweep on med: FAILED (RuntimeError: usage limit), $2.50" in refine.status()
    assert refine.spent(refine.week()) == 4.5  # the sweep's call and the two passes


def test_a_pass_whose_data_copy_fails_is_a_pass_that_never_started(served, monkeypatch):
    import sqlite3

    def broken(to):
        raise sqlite3.DatabaseError("file is not a database")
    monkeypatch.setattr(refine, "copy_data", broken)
    refine.run("med", runner=lambda cmd, **kw: None, attached=True)
    assert [(r["repo"], r["ok"], refine.paid(r), r.get("running")) for r in refine.ledger()] == [("med", False, 0.0, None)]


def test_a_paused_box_runs_and_starts_no_pass(served):
    cfg = served["tmp"] / "config.toml"
    cfg.write_text('[jobs]\npaused = "the rebuild"\n' + cfg.read_text())
    calls = []
    assert refine.run(runner=lambda *a, **k: calls.append(a)) == ["paused (the rebuild); no pass ran"] and not calls
    with pytest.raises(SystemExit, match="paused"):
        refine.start("med")
