import os
import shutil
import subprocess
import traceback
from datetime import datetime
from pathlib import Path

import pytest

from engram import jobs
from engram.rewire import jobs_id, jobs_section

UP_SINCE = jobs.up_since  # the real one, which every test but its own sees stubbed
NOTES_PACK = Path(__file__).resolve().parents[1] / "examples/notes/.engram"  # the words a test's area is filed in
PAGE_MD = '## Jobs\n1. **Keep what I say.** "keep it"\n'  # a test record's page with its jobs, and the rewiring setup asks for
REWIRE = f'\n[rewire]\nat = "{jobs_id(jobs_section(PAGE_MD.encode()))}"\n'

GIT_LOCAL = subprocess.run(["git", "rev-parse", "--local-env-vars"], capture_output=True, text=True).stdout.split()


def write_pack(path: Path, toml: str = "", prompts: dict[str, str | None] | None = None, readers: str = "") -> Path:
    """A pack in `path`: the notes pack's words, `toml` its settings, `prompts` laid over them (None drops one) and
    `readers` its readers.py."""
    shutil.copytree(NOTES_PACK / "prompts", path / "prompts", dirs_exist_ok=True)
    (path / "pack.toml").write_text(toml)
    for name, text in (prompts or {}).items():
        f = path / "prompts" / f"{name}.txt"
        f.unlink() if text is None else f.write_text(text)
    if readers:
        (path / "readers.py").write_text(readers)
    return path


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout


def make_repo(path: Path, files: dict[str, str], origin: str | None = None) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q", "-b", "main")
    git(path, "config", "user.email", "t@example.com")
    git(path, "config", "user.name", "t")
    for rel, text in files.items():
        p = path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    git(path, "add", "-A")
    git(path, "commit", "-q", "-m", "init")
    if origin:
        git(path, "remote", "add", "origin", origin)
    return path


@pytest.fixture(autouse=True)
def box_config(tmp_path, tmp_path_factory, monkeypatch):
    """Every test sees its own box config, naming the owner and no domain, and its own home, so the owner's Claude Code
    settings and the box's job folders are the test's: never this box's."""
    (tmp_path / "xdg/engram").mkdir(parents=True)
    (tmp_path / "xdg/engram/config.toml").write_text('owner = "Sam"\n')
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("HOME", str(tmp_path_factory.mktemp("home")))  # beside the test's folder, which it may fill
    for v in ("CLAUDE_CONFIG_DIR", "CLAUDE_PROJECT_DIR"):  # a session running the tests sets them
        monkeypatch.delenv(v, raising=False)
    monkeypatch.delenv("ENGRAM_CONFIG", raising=False)
    monkeypatch.delenv("ENGRAM_REFINE", raising=False)  # under a weekly pass's commit, it names the real ledger's folder
    monkeypatch.delenv("ENGRAM_SPEND", raising=False)  # and this the real spend ledger
    (tmp_path / "no-sessions").mkdir()  # never this box's sessions either
    monkeypatch.setattr("engram.sources.sessions.ROOT", tmp_path / "no-sessions")
    for v in GIT_LOCAL:  # run from a git hook, these would point every repo a test makes at the repo committing
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setattr("engram.jobs.KIND", "launchd")  # the same job files on every platform; test_jobs covers systemd
    monkeypatch.setattr("engram.jobs.up_since", lambda: datetime.fromtimestamp(0).astimezone())  # never this box's clock
    monkeypatch.setattr("engram.paths.default_data_dir", lambda: tmp_path / "box-data")  # never this box's real install


@pytest.fixture(autouse=True)
def plugins(request, monkeypatch):
    """Core's tests run with no plugin found, so none is imported; a plugin's own, under tests/plugins/, with every one."""
    if not request.path.is_relative_to(Path(__file__).parent / "plugins"):
        monkeypatch.setattr("engram.plugin._found", lambda: ((), ()))


def health(main) -> int:
    """`engram health` run through `main`, and its exit code: 1 while any of its lines is a problem."""
    try:
        main(["health"])
    except SystemExit as e:
        return e.code
    return 0


NO_MODEL = "a test reached the model"


@pytest.fixture(autouse=True)
def no_model(tmp_path_factory, monkeypatch):
    """No test reaches the model. A call engram makes in the test's own process fails the test at the gateway's spawn,
    naming the code that made it; any other `claude` (an engram run as a subprocess, one started past the gateway) finds
    a stand-in first on PATH that writes down what ran it and exits 127, and the test fails as it ends. A test fakes a
    reply above the spawn, with its own `llm.spawn`, or with a `claude` of its own in its folder ahead on PATH. Yields
    the stand-in's log, which a test of this guard takes back."""
    bin_ = tmp_path_factory.mktemp("no-model")  # beside the test's folder, which a test may make a repo of
    log = bin_ / "ran.log"
    (bin_ / "claude").write_text(f"#!/bin/sh\nprintf 'claude %.120s\\n' \"$*\" >> '{log}'\n"
                                 f"echo 'engram tests: {NO_MODEL}; fake the call' >&2\nexit 127\n")
    (bin_ / "claude").chmod(0o755)
    (bin_ / "ssh").write_text("#!/bin/sh\necho 'engram tests: no real host; fake the second box' >&2\nexit 255\n")
    (bin_ / "ssh").chmod(0o755)  # nor a real host, as ssh fails to reach one
    monkeypatch.setenv("PATH", f"{bin_}:{os.environ['PATH']}")
    from engram import llm
    spawn, base = llm.spawn, tmp_path_factory.getbasetemp().resolve()

    def guard(cmd, input=None, *, cwd, env, timeout):
        found = shutil.which(cmd[0], path=env.get("PATH"))
        real = Path(found).resolve() if found else None
        if real and real.parent != bin_ and real.is_relative_to(base):  # the test's own stand-in, run as the file checked
            return spawn([str(real), *cmd[1:]], input, cwd=cwd, env=env, timeout=timeout)
        by = next((f"{Path(f.filename).name}:{f.lineno} {f.name}" for f in reversed(traceback.extract_stack()[:-1])
                   if "/src/engram/" in f.filename and not f.filename.endswith("/llm.py")), "llm")
        pytest.fail(f"{NO_MODEL}: {by} ran {' '.join(cmd[:2])} (as {llm.where()}); fake the reply", pytrace=False)
    monkeypatch.setattr(llm, "spawn", guard)
    yield log
    if log.exists() and (ran := log.read_text().splitlines()):
        pytest.fail(f"{NO_MODEL} through a `claude` on PATH: {'; '.join(ran)}", pytrace=False)


@pytest.fixture
def env(tmp_path, monkeypatch):
    data = tmp_path / "data"
    cfg = tmp_path / "config.toml"
    monkeypatch.setenv("ENGRAM_DATA", str(data))
    monkeypatch.setenv("ENGRAM_CONFIG", str(cfg))
    monkeypatch.delenv("ENGRAM_TAG", raising=False)

    def set_repo(domain: str, repo: Path, remotes=None, exclude=None, pack=NOTES_PACK, **more):
        lines = cfg.read_text() if cfg.exists() else ""
        lines += f'[domains.{domain}]\nrepo = "{repo}"\nremotes = {list(remotes or [])!r}\nexclude = {list(exclude or [])!r}\n'
        lines += f'pack = "{pack}"\n' if pack else ""
        lines += "".join(f"{k} = {str(v).lower() if isinstance(v, bool) else repr(v)}\n" for k, v in more.items())
        cfg.write_text(lines.replace("'", '"'))

    return {"tmp": tmp_path, "data": data, "set_repo": set_repo}


@pytest.fixture
def second_box(env, monkeypatch):
    """The daily copy's second box, `spare`, reached by a fake ssh that runs each command in that box's home and logs it
    in `ssh.log`; with SSH_DOWN set, it fails to connect, as ssh does."""
    home, bin_ = env["tmp"] / "spare-home", env["tmp"] / "bin"
    bin_.mkdir()
    (bin_ / "ssh").write_text('#!/bin/sh\nshift $(($# - 1))\necho "$1" >> "$SSH_LOG"\n'  # ssh <options> <host> <cmd>
                              '[ -n "$SSH_DOWN" ] && { echo "ssh: connect to host spare: No route to host" >&2; exit 255; }\n'
                              'cd "$SPARE_HOME" && exec sh -c "$1"\n')
    (bin_ / "ssh").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_}:{os.environ['PATH']}")
    monkeypatch.setenv("SPARE_HOME", str(home))
    monkeypatch.setenv("SSH_LOG", str(env["tmp"] / "ssh.log"))
    cfg = env["tmp"] / "config.toml"
    cfg.write_text('[daily]\nbox = "spare"\n' + cfg.read_text())
    return home / ".local/share/engram/mirror/claude-projects"
