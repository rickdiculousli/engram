"""Where engram keeps its data and config on this box, and where a record repo keeps its own settings."""
import os
import re
from pathlib import Path

DIR = ".engram"  # everything engram keeps in a repo: its pack, settings, page, specs and git hooks
RECORD_TOML = f"{DIR}/engram.toml"  # a record repo's settings, beside its pack
PAGE = f"{DIR}/README.md"  # a repo's one page: its jobs (what its rewiring answers to), decisions, design and pass rules
SPECS = f"{DIR}/specs"  # the weekly pass's specs, waiting on the owner
HOOKS = f"{DIR}/hooks"  # git's hooks for a record repo

# Every entry engram writes at the top of the data folder, and what it holds; `{domain}` is each configured domain.
# A caller asks `data_path(<entry>)` for its path, and `engram health` names what's there that this doesn't list.
DATA = {
    "{domain}.sqlite": "a domain's index",
    "{domain}.lock": "held while a domain's record is read into its index",
    "usage-{domain}.sqlite": "a domain's searches and what they cost",
    "capture.sqlite": "what the hourly filer read and filed, per session",
    "spend.sqlite": "every model call: when, for which job, run, area and stage, the model, its tokens and dollars, whether it answered; a running weekly pass's row holds its cap",
    "parked.sqlite": "what the hourly job set aside after it failed twice on the same input: each item's job, input, tries and latest error",
    "capture.lock": "held while the hourly filer runs",
    "capture.log": "the hourly filer's output",
    "capture-install.json": "where `engram capture install` put the hourly job",
    "user-check.json": "where engram's session-start check in the owner's own Claude Code settings is, and that file before it",
    "vaults.json": "each remembering vault's last hourly run and its pages",
    "sessions-state.sqlite": "each session file read, and its summary's state",
    "sessions-last.txt": "when sessions were last read",
    "theory.sqlite": "theory changes proposed and applied",
    "relink.log": "the evidence re-check's output",
    "sweep": "the evidence sweep's progress per domain (each record read at which text, each target's version, the links still to confirm or file; a dry run's apart), and the links dropped on re-reading, each against its target's version",
    "summaries": "session summaries, per domain, and the summarizer's vocabulary",
    "record-summaries": "record summaries, per domain",
    "compile": "which items each compiled wiki has compiled, at which text, its parked pages, the health check's findings, and each area's run lock",
    "moved": "each domain's moved refs, old to new",
    "packs": "pinned packs, extracted read-only, per domain and commit",
    "release": "the release clone the hourly job runs",
    "releases.jsonl": "each release's tag and pins",
    "review": "the value review's findings",
    "scratch": "throwaway clones: the value review's dry runs, migrations' trials, the weekly pass's worktrees and data copy, a release's gate checkout",
    "gate": "the frozen gate's record, data and runs",
    "eval": "question sets and their results",
    "rewire": "`engram rewire analyse` output, per repo",
    "refine": "each weekly pass's and sweep's run, each pass's report, each review and landing, and the week's page",
    "archive.sqlite": "the archive, on the box that keeps it",
    "backups": "the archive's backups",
    "daily.json": "how the last daily copy to the second box went",
    "heard.json": "what the other box last said still fails in its background jobs, and when, through the daily copy",
    "logs": "the daily copy's output",
    "mirror": "mirrors of what can't be fetched again, on the archive's box",
    "usage-copies": "copies of the usage logs, on the archive's box",
    "local-copy": "copies of the instance notes, on the archive's box",
    "work": "agents' notes and spikes, not engram's own",
}
SQLITE_SIDES = ("-wal", "-shm", "-journal")


def default_data_dir() -> Path:
    """The box's own data folder, the one its install runs on; `ENGRAM_DATA` points a scratch copy elsewhere."""
    return Path.home() / ".local/share/engram"


def data_dir() -> Path:
    d = Path(os.environ.get("ENGRAM_DATA", default_data_dir())).expanduser()
    d.mkdir(parents=True, exist_ok=True)
    return d


def data_path(entry: str, domain: str = "") -> Path:
    """An entry of the data folder, by its name in DATA."""
    if entry not in DATA:
        raise KeyError(f"{entry!r} isn't an entry of the data folder (paths.DATA)")
    return data_dir() / entry.format(domain=domain)


def strays(domains: list[str]) -> list[str]:
    """What's at the top of the data folder that DATA doesn't list for these domains: a leftover, or a writer the table
    misses. A listed SQLite file's sidecars count as it, and a log's kept full ones (`<log>.1`) as the log."""
    known = {e.format(domain=d) for e in DATA for d in (domains if "{domain}" in e else [""])}
    return [p.name + "/" * p.is_dir() for p in sorted(data_dir().iterdir())
            if re.sub(r"(\.log)\.\d+$", r"\1", next((p.name[:-len(s)] for s in SQLITE_SIDES if p.name.endswith(s)), p.name))
            not in known]


def config_files() -> list[Path]:
    """This box's config, then the file `ENGRAM_CONFIG` names laid over it (a scratch copy or the gate points a domain
    at its own clone and keeps the rest)."""
    box = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "engram/config.toml"
    over = os.environ.get("ENGRAM_CONFIG")
    return [box, Path(over).expanduser()] if over else [box]


def vault_map(domain: str) -> Path:
    """A vault's reading map: in engram's config folder, since nothing is written into a vault."""
    return config_files()[0].parent / "vaults" / f"{domain}.toml"


def index_path(domain: str) -> Path:
    return data_path("{domain}.sqlite", domain)


def usage_path(domain: str) -> Path:
    return data_path("usage-{domain}.sqlite", domain)


def record_toml(repo: Path) -> Path:
    """A record repo's engram.toml, in its working tree (not the pinned pack: `engram exclude` writes it)."""
    return Path(repo).expanduser() / RECORD_TOML
