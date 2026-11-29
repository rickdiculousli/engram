"""`engram release` (docs/operations.md, "The release") on made-up repos: engram's own with a bare `origin`, a pinned
notes pack and a release clone. The frozen gate is faked by what its run writes; its compare is the real one."""
import importlib.util
import json
import os
import stat
import subprocess
from datetime import date
from pathlib import Path

import pytest

from conftest import git, make_repo
from engram import pack, release
from engram.cli import main
from test_pack import notes_repo

spec = importlib.util.spec_from_file_location("gate_bench", Path(__file__).parent.parent / "bench/gate.py")
bench = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bench)
DAY = date(2026, 3, 14)  # the day the release reads, pinned: a run that crosses midnight tags the same day
TODAY = f"release-{DAY.isoformat()}"


class Day(date):
    @classmethod
    def today(cls):
        return DAY


@pytest.fixture
def box(env, tmp_path, monkeypatch):
    """The gated box: engram pushed to its origin with a first release the clone runs, a baseline, and a gate whose
    run gives `measured` (the pack tree it ran with filled in, unless set)."""
    monkeypatch.setattr(release, "date", Day)
    repo, sha = notes_repo(tmp_path / "notes")
    env["set_repo"]("notes", repo, pack=sha)
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "-q", "--bare", str(origin))
    code = make_repo(tmp_path / "engram", {"README.md": "one\n"}, origin=str(origin))
    git(code, "tag", "release-old")
    git(code, "push", "-q", "origin", "main", "release-old")
    rel = tmp_path / "release"
    git(tmp_path, "clone", "-q", str(origin), str(rel))
    git(rel, "checkout", "-q", "release-old")
    base = tmp_path / "base.json"
    base.write_text(json.dumps({"pack_tree": pack.tree(repo, sha), "index": {"rows": 3}, "meta": {"at": "then"}}))
    cfg = env["tmp"] / "config.toml"
    cfg.write_text(cfg.read_text() + f'[review]\nrelease = "{rel}"\ngate = "notes"\ngate_base = "{base}"\n')
    measured = {"index": {"rows": 3}}
    ran = []

    def fake_gate(where, *args):
        ran.append(args[0])
        if args[0] == "run":
            assert args[2] == "--pack" and args[3] == f"{repo}@{sha}"  # the box's pinned pack
            Path(args[1]).write_text(json.dumps({"pack_tree": pack.tree(repo, sha), **measured, "meta": {"at": "now"}}))
            return subprocess.CompletedProcess(args, 0, "", "")
        diff = bench.compare(*(json.loads(Path(p).read_text()) for p in args[1:]))
        return subprocess.CompletedProcess(args, 1 if diff else 0, "same\n" if not diff else "\n".join(diff) + "\n", "")

    monkeypatch.setattr(release, "_gate", fake_gate)
    tested = []  # the commit each test run was on

    def fake_tests(where):
        tested.append(git(where, "rev-parse", "HEAD").strip())
        return subprocess.CompletedProcess([], 0, "1 passed\n", "")

    monkeypatch.setattr(release, "_tests", fake_tests)
    repaired = []  # the commit the clone was on as each repair of the box's jobs ran: never this box's own
    monkeypatch.setattr(release, "_repair_jobs", lambda: repaired.append(git(rel, "rev-parse", "HEAD").strip())
                        or subprocess.CompletedProcess([], 0, "", ""))
    return {"code": code, "origin": origin, "rel": rel, "base": base, "cfg": cfg, "measured": measured, "ran": ran,
            "tested": tested, "repo": repo, "pin": sha, "repaired": repaired}


def land(code: Path, text: str) -> str:
    (code / "README.md").write_text(text)
    git(code, "commit", "-qam", text)
    git(code, "push", "-q", "origin", "main")
    return git(code, "rev-parse", "HEAD").strip()


def tags(where: Path) -> list[str]:
    return sorted(git(where, "tag", "-l", "release-*").split())


def remote_tags(box) -> dict[str, str]:
    return {l.split("\t")[1].removeprefix("refs/tags/"): l.split("\t")[0]
            for l in git(box["code"], "ls-remote", "--tags", "origin").splitlines()}


def at(rel: Path) -> str:
    return git(rel, "rev-parse", "HEAD").strip()


def log(env) -> list[dict]:
    f = env["data"] / "releases.jsonl"
    return [json.loads(l) for l in f.read_text().splitlines()] if f.exists() else []


def test_a_gate_that_isnt_same_stops_before_the_tag_with_nothing_moved(env, box, capsys):
    land(box["code"], "two\n")
    box["measured"]["index"] = {"rows": 4}
    before = (at(box["rel"]), box["base"].read_text(), box["cfg"].read_text())
    with pytest.raises(SystemExit, match="index.rows: 3 -> 4"):
        release.release(box["code"])
    assert tags(box["code"]) == ["release-old"] and set(remote_tags(box)) == {"release-old"}
    assert (at(box["rel"]), box["base"].read_text(), box["cfg"].read_text()) == before and log(env) == []
    assert "release-" not in git(box["code"], "worktree", "list")  # the gate's checkout is gone


def test_a_failing_test_stops_the_release_before_the_gate_and_the_tag_with_nothing_moved(env, box, monkeypatch):
    land(box["code"], "two\n")
    monkeypatch.setattr(release, "_tests", lambda where: subprocess.CompletedProcess([], 1, "FAILED tests/test_x.py::test_y\n", ""))
    before = (at(box["rel"]), box["base"].read_text(), box["cfg"].read_text())
    with pytest.raises(SystemExit, match="the tests fail(.|\n)*FAILED tests/test_x.py::test_y"):
        release.release(box["code"])
    assert box["ran"] == [] and tags(box["code"]) == ["release-old"] and set(remote_tags(box)) == {"release-old"}
    assert (at(box["rel"]), box["base"].read_text(), box["cfg"].read_text()) == before and log(env) == []
    assert "release-" not in git(box["code"], "worktree", "list")  # the tests' checkout is gone


def test_a_passing_release_leaves_what_the_manual_steps_did(env, box):
    sha = land(box["code"], "two\n")
    assert release.release(box["code"]) == TODAY
    assert box["ran"] == ["run", "compare"] and box["tested"] == [sha]  # every test ran, on the commit released
    assert remote_tags(box)[TODAY] == sha and at(box["rel"]) == sha  # the tag on origin, the clone on it
    [line] = log(env)
    assert line["tag"] == TODAY and line["pins"] == {"notes": box["pin"]}
    assert json.loads(box["base"].read_text())["meta"] == {"at": "now"}  # the run is the baseline
    assert box["repaired"] == [sha]  # the box's jobs, by the code it moved to
    sha2 = land(box["code"], "three\n")
    assert release.release(box["code"]) == TODAY + "b" and remote_tags(box)[TODAY + "b"] == sha2  # a letter after the first


def test_main_not_yet_pushed_isnt_released(env, box):
    (box["code"] / "README.md").write_text("local\n")
    git(box["code"], "commit", "-qam", "local")
    with pytest.raises(SystemExit, match="isn't on origin/main"):
        release.release(box["code"])
    assert box["ran"] == [] and tags(box["code"]) == ["release-old"]


def test_a_failed_push_keeps_the_last_release_and_a_rerun_finishes_under_the_same_tag(env, box):
    sha = land(box["code"], "two\n")
    git(box["code"], "remote", "set-url", "--push", "origin", str(env["tmp"] / "nowhere.git"))
    with pytest.raises(subprocess.CalledProcessError):
        release.release(box["code"])
    assert at(box["rel"]) == git(box["code"], "rev-parse", "release-old").strip() and log(env) == []
    assert json.loads(box["base"].read_text())["meta"] == {"at": "then"}
    git(box["code"], "remote", "set-url", "--push", "origin", str(box["origin"]))
    assert release.release(box["code"]) == TODAY
    assert tags(box["code"]) == [TODAY, "release-old"] and remote_tags(box)[TODAY] == sha and at(box["rel"]) == sha
    assert release.release(box["code"]) == TODAY and len(log(env)) == 1  # once more changes nothing


def test_a_refused_pin_keeps_the_last_release_and_a_rerun_finishes_under_the_same_tag(env, box, monkeypatch):
    sha = land(box["code"], "two\n")
    tree = pack.tree
    monkeypatch.setattr(pack, "tree", lambda repo, commit: "0" * 40)  # the pin moved off the pack the gate measured

    def gated(where, *a):  # the run measured the pinned pack and says "same"
        if a[0] == "run":
            Path(a[1]).write_text(json.dumps({"pack_tree": tree(box["repo"], box["pin"])}))
        return subprocess.CompletedProcess(a, 0, "same\n", "")

    monkeypatch.setattr(release, "_gate", gated)
    with pytest.raises(SystemExit, match="isn't the pack the gate measured"):
        release.release(box["code"])
    assert remote_tags(box)[TODAY] == sha  # tagged and pushed, but the hourly job stays where it was
    assert at(box["rel"]) == git(box["code"], "rev-parse", "release-old").strip() and log(env) == []
    monkeypatch.setattr(pack, "tree", tree)
    assert release.release(box["code"]) == TODAY and tags(box["code"]) == [TODAY, "release-old"] and at(box["rel"]) == sha


def test_the_second_box_releases_a_tag_by_name_and_logs_it(env, box, monkeypatch):
    sha = land(box["code"], "two\n")
    git(box["code"], "tag", "release-x", sha)
    git(box["code"], "push", "-q", "origin", "release-x")
    checkout = env["tmp"] / "k-checkout"
    git(env["tmp"], "clone", "-q", "--no-tags", str(box["origin"]), str(checkout))  # lacks the tag: fetched from origin
    box["cfg"].write_text(box["cfg"].read_text().replace('gate = "notes"\n', ""))
    monkeypatch.chdir(checkout)
    with pytest.raises(SystemExit, match="no frozen gate"):
        main(["release"])
    main(["release", "release-x"])
    assert at(box["rel"]) == sha and [l["tag"] for l in log(env)] == ["release-x"] and box["ran"] == []
    assert box["repaired"] == [sha]  # the second box's jobs too, by the code it moved to


def test_a_failed_repair_of_the_jobs_leaves_the_release_standing_and_says_so(env, box, monkeypatch, capsys):
    sha = land(box["code"], "two\n")
    monkeypatch.setattr(release, "_repair_jobs", lambda: subprocess.CompletedProcess([], 1, "", "launchctl bootstrap: denied"))
    assert release.release(box["code"]) == TODAY and at(box["rel"]) == sha
    assert "the next session start tries again\nlaunchctl bootstrap: denied" in capsys.readouterr().out


def test_the_gated_box_moves_by_name_only_back_to_a_tag_it_released(env, box):
    git(box["code"], "tag", "release-y", land(box["code"], "two\n"))
    land(box["code"], "three\n")
    with pytest.raises(SystemExit, match="never released here"):
        release.to_tag(box["code"], "release-y")
    assert release.release(box["code"]) == TODAY
    assert release.to_tag(box["code"], TODAY) == TODAY  # a rollback to a release it made


@pytest.mark.fast
def test_a_gate_with_no_baseline_is_an_error_the_release_reports(env):
    cfg = env["tmp"] / "config.toml"
    cfg.write_text((cfg.read_text() if cfg.exists() else "") + '[review]\ngate = "notes"\n')
    with pytest.raises(Exception, match="no gate_base") as e:
        release.gate()
    assert not isinstance(e.value, SystemExit)


@pytest.fixture
def second(box, monkeypatch):
    """A second box named in `[daily] box`, reached by a faked ssh that records each command and fails while `down`."""
    box["cfg"].write_text(box["cfg"].read_text() + '[daily]\nbox = "k"\n')
    sent, state = [], {"down": False}

    def ssh(host, command):
        sent.append((host, command))
        return subprocess.CompletedProcess([], 255 if state["down"] else 0, "", "unreachable" if state["down"] else "")

    monkeypatch.setattr(release, "_ssh", ssh)
    return {"sent": sent, "state": state}


def test_a_release_on_the_gated_box_moves_the_second_box_to_the_same_tag(env, box, second):
    land(box["code"], "two\n")
    assert release.release(box["code"]) == TODAY
    assert [h for h, _ in second["sent"]] == ["k"] and second["sent"][0][1].endswith(f"engram release {TODAY}")


def test_an_unreachable_second_box_leaves_this_release_standing_and_the_tag_by_name_finishes_it(env, box, second):
    sha = land(box["code"], "two\n")
    second["state"]["down"] = True
    with pytest.raises(SystemExit, match=f"stays on its last release; `engram release {TODAY}` finishes it"):
        release.release(box["code"])
    assert at(box["rel"]) == sha and [l["tag"] for l in log(env)] == [TODAY]  # this box's release stands
    second["state"]["down"] = False
    assert release.to_tag(box["code"], TODAY) == TODAY
    assert second["sent"][-1][1].endswith(f"engram release {TODAY}") and [l["tag"] for l in log(env)] == [TODAY]


def test_a_failed_gate_sends_nothing_to_the_second_box(env, box, second):
    land(box["code"], "two\n")
    box["measured"]["index"] = {"rows": 4}
    with pytest.raises(SystemExit, match="isn't \"same\""):
        release.release(box["code"])
    assert second["sent"] == []


def test_the_releases_tests_are_the_checkouts_own_never_a_pytest_found_on_path(tmp_path, monkeypatch):
    code = tmp_path / "code"  # a checkout whose own environment has no pytest
    code.mkdir()
    (code / "pyproject.toml").write_text('[project]\nname = "code"\nversion = "0"\nrequires-python = ">=3.10"\n'
                                         'dependencies = []\n\n[tool.uv]\npackage = false\n')
    (code / "test_it.py").write_text("def test_it():\n    assert False\n")
    other = tmp_path / "bin/pytest"  # another checkout's pytest, early on PATH
    other.parent.mkdir()
    other.write_text("#!/bin/sh\necho '1 passed'\n")
    other.chmod(other.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{other.parent}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("UV_OFFLINE", "1")
    r = release._tests(code)
    assert r.returncode != 0 and "No module named pytest" in r.stderr, r.stderr


@pytest.mark.fast
def test_a_release_to_a_tag_whose_engram_has_no_job_repair_skips_it_quietly(tmp_path, monkeypatch):
    import os
    bin_ = tmp_path / ".local/bin"
    bin_.mkdir(parents=True)
    engram = bin_ / "engram"
    monkeypatch.setenv("HOME", str(tmp_path))
    engram.write_text("#!/bin/sh\necho \"usage: engram capture [-h] {run,check}\" >&2\n"
                      "echo \"engram capture: error: argument action: invalid choice: 'repair' (choose from run, check)\" >&2\n"
                      "exit 2\n")  # a rollback past the command: argparse refuses it
    engram.chmod(0o755)
    r = release._repair_jobs()
    assert r.returncode == 0 and not (r.stdout + r.stderr)
    engram.write_text("#!/bin/sh\necho 'failed: the hourly job is missing (launchctl bootstrap: denied)'\nexit 1\n")
    r = release._repair_jobs()
    assert r.returncode == 1 and "denied" in r.stdout  # a repair that ran and failed is still said
