"""Host and domain configuration models for Engram v2.

Two files govern runtime behavior, both read live from disk (no SHA pinning):
1. Host config (`~/.config/engram/config.toml`, overlaid by `ENGRAM_CONFIG` if set).
2. Domain config (`<repo>/.engram/domain.toml`), optional for read-only folders and Obsidian vaults.
"""

from __future__ import annotations

import os
import subprocess
import time
import tomllib
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator


class ConfigError(ValueError):
    """Raised when a host or domain config file is invalid."""


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


# ---------------------------------------------------------------------------
# Host configuration (~/.config/engram/config.toml)
# ---------------------------------------------------------------------------


class DaemonConfig(StrictModel):
    host: str = "127.0.0.1"
    port: int = 7432
    capture_interval_min: int = 60
    watch_debounce_ms: int = 500


class LLMConfig(StrictModel):
    provider: Literal["claude", "gemini"] = "claude"
    model: str = "opus"
    effort: Literal["low", "medium", "high", "max"] = "medium"
    timeout_sec: int = 600
    call_cap_usd: float = 5.0
    weekly_cap_usd: float = 100.0
    fallback_provider: Literal["claude", "gemini"] | None = None
    fallback_model: str | None = None


class EmbeddingsConfig(StrictModel):
    mode: Literal["local", "api", "off"] = "local"
    model: str = "BAAI/bge-small-en-v1.5"
    dimensions: int = 384
    api_url: str | None = None
    api_key_env: str | None = None


class SessionsConfig(StrictModel):
    enabled: list[Literal["claude", "gemini"]] = Field(default_factory=lambda: ["claude", "gemini"])
    claude_roots: list[str] = Field(default_factory=list)
    gemini_roots: list[str] = Field(default_factory=list)


class HostDomainEntry(StrictModel):
    path: str
    remotes: list[str] = Field(default_factory=list)
    exclude: list[str] = Field(default_factory=list)
    sessions_from: list[str] = Field(default_factory=list)
    enabled: bool = True

    @property
    def resolved_path(self) -> Path:
        return Path(self.path).expanduser().resolve()


class HostConfig(StrictModel):
    owner: str = "the owner"
    zone: str | None = None
    data_dir: str | None = None
    daemon: DaemonConfig = Field(default_factory=DaemonConfig)
    llm: LLMConfig = Field(default_factory=LLMConfig)
    embeddings: EmbeddingsConfig = Field(default_factory=EmbeddingsConfig)
    sessions: SessionsConfig = Field(default_factory=SessionsConfig)
    domains: dict[str, HostDomainEntry] = Field(default_factory=dict)

    @field_validator("zone")
    @classmethod
    def _valid_zone(cls, v: str | None) -> str | None:
        if v is not None:
            try:
                ZoneInfo(v)
            except ZoneInfoNotFoundError as exc:
                raise ValueError(f"unknown IANA timezone: {v!r}") from exc
        return v

    @property
    def owner_id(self) -> str:
        return self.owner.strip().lower()

    @property
    def resolved_data_dir(self) -> Path:
        env = os.environ.get("ENGRAM_DATA")
        if env:
            return Path(env).expanduser().resolve()
        if self.data_dir:
            return Path(self.data_dir).expanduser().resolve()
        xdg = os.environ.get("XDG_DATA_HOME")
        base = Path(xdg).expanduser() if xdg else Path.home() / ".local" / "share"
        return (base / "engram").resolve()

    def apply_timezone(self) -> None:
        if self.zone:
            os.environ["TZ"] = self.zone
            if hasattr(time, "tzset"):
                time.tzset()


# ---------------------------------------------------------------------------
# Domain configuration (<repo>/.engram/domain.toml)
# ---------------------------------------------------------------------------


class StoreConfig(StrictModel):
    mode: Literal["managed", "readonly", "vault"] = "managed"
    events_dir: str = "events"
    commit: bool = True
    push: bool = False
    commit_message: str = "engram: {kind} {date}"


class FilingConfig(StrictModel):
    enabled: bool = False
    kinds: list[str] = Field(default_factory=lambda: ["observation", "decision", "plan"])
    occurrence_kinds: list[str] = Field(default_factory=list)
    agreed_kinds: list[str] = Field(default_factory=lambda: ["plan", "decision"])
    session_pause_min: int = 60
    sessions_start: str | None = None
    sessions_exclude: list[str] = Field(default_factory=list)
    summaries: bool = False
    show_in: str | None = None
    narrowing: bool = False
    prompts_dir: str = "prompts"


class EntityConfig(StrictModel):
    kind: str
    prefix: str = ""
    detail_field: str | None = None
    statuses: list[str] = Field(default_factory=list)
    ongoing: list[str] = Field(default_factory=list)
    finished: list[str] = Field(default_factory=list)
    plain: list[str] = Field(default_factory=list)
    hidden: list[str] = Field(default_factory=list)
    repeats: dict[str, list[str]] = Field(default_factory=dict)
    group: str = "items"
    groups: dict[str, str] = Field(default_factory=dict)
    sections: list[str] = Field(default_factory=list)
    threads: dict[str, str] = Field(default_factory=dict)
    ahead_kinds: list[str] = Field(default_factory=list)
    ahead_dir: str | None = None
    whole_names: bool = False
    origin_kind: str | None = None
    strip_pattern: str | None = None
    drop_words: list[str] = Field(default_factory=list)
    stale_days: int = 90
    stopped_recent_days: int = 30
    team_prefix: str | None = None
    team_label: str = "people"


class TheoryKindConfig(StrictModel):
    folder: str
    stages: list[str] = Field(default_factory=list)
    needs_note: bool = False


class MomentRelConfig(StrictModel):
    label: str
    means: str
    targets: list[str] = Field(default_factory=list)
    owner_words: bool = False


class TheoryConfig(StrictModel):
    enabled: bool = False
    kinds: dict[str, TheoryKindConfig] = Field(default_factory=dict)
    node_patterns: dict[str, str | list[str]] = Field(default_factory=dict)
    timeline_rels: list[str] = Field(
        default_factory=lambda: ["led-to", "split-into", "joined-into", "ended", "placed-on", "ruled-out"]
    )
    theory_rels: list[str] = Field(
        default_factory=lambda: ["feeds", "under", "drives", "amplifier", "dampens", "feedback"]
    )
    evidence_rels: list[str] = Field(
        default_factory=lambda: ["strengthens", "weakens", "supersedes", "revises", "disagrees", "corrects"]
    )
    moment_rels: dict[str, MomentRelConfig] = Field(default_factory=dict)
    skip_by: list[str] = Field(default_factory=list)
    skip_kinds: list[str] = Field(default_factory=list)
    skip_paths: list[str] = Field(default_factory=list)
    sweep_schedule: Literal["off", "hourly", "daily", "weekly"] = "off"
    suggestions_enabled: bool = False
    suggestions_quiet_days: int = 30


class NoteSectionConfig(StrictModel):
    name: str
    by: list[Literal["owner", "guide", "guide_unanswered"]] = Field(default_factory=lambda: ["owner"])


class NotesConfig(StrictModel):
    folder: str = "notes"
    stopped: str | None = None
    line_words: int = 40
    sections: list[NoteSectionConfig] = Field(default_factory=list)


class BeliefsConfig(StrictModel):
    kind: str = "stated-belief"
    belief_kind: str = "belief"
    rel: str = "showed-up"
    under_rel: str = "under"


class ThreadsConfig(StrictModel):
    create: list[str] = Field(default_factory=list)
    about_prefixes: list[str] = Field(default_factory=list)


class WikiConfig(StrictModel):
    posts: dict[str, Literal["draft", "published"]] = Field(default_factory=dict)
    pillars: list[str] = Field(default_factory=list)
    plain: list[str] = Field(default_factory=list)
    folder: str = "wiki"


class SourceConfig(StrictModel):
    kind: Literal["jsonl", "sqlite", "markdown", "python"]
    path: str = ""
    glob: str | None = None
    query: str | None = None
    id_field: str = "id"
    date_fields: list[str] = Field(default_factory=lambda: ["date", "on", "happened", "learned", "since", "raised"])
    title_fields: list[str] = Field(default_factory=lambda: ["name", "title", "headline", "what", "ticker"])
    thread_fields: list[str] = Field(default_factory=lambda: ["thread", "threads"])
    author_field: str | None = None
    advisor_values: list[str] = Field(default_factory=lambda: ["advisor", "claude", "assistant"])
    revision_key: list[str] = Field(default_factory=list)
    disagree_key: list[str] = Field(default_factory=list)
    way_fields: list[str] = Field(default_factory=list)
    everyday_skip: list[str] = Field(default_factory=list)
    milestone: bool = False
    on_request: bool = False
    pointer_template: str | None = None
    module: str | None = None
    read_fn: str | None = None
    sync_fn: str | None = None
    app_entry_kind: str | None = None


class PersonConfig(StrictModel):
    name: str
    aliases: list[str] = Field(default_factory=list)
    say: list[str] = Field(default_factory=list)
    roles: list[str] = Field(default_factory=list)


class LensConfig(StrictModel):
    about: str = ""
    weights: dict[str, float] = Field(default_factory=dict)


class RetrievalConfig(StrictModel):
    exclude: list[str] = Field(default_factory=list)
    spines: list[str] = Field(default_factory=list)
    whole_docs: list[str] = Field(default_factory=list)
    index_events: bool = True
    weights: dict[str, float] = Field(default_factory=dict)
    lenses: dict[str, LensConfig] = Field(default_factory=dict)
    folder_boost: float = 1.5
    folder_words: dict[str, str | list[str]] = Field(default_factory=dict)
    people: dict[str, PersonConfig] = Field(default_factory=dict)
    ways: dict[str, list[str]] = Field(default_factory=dict)
    recurring_pages: list[str] = Field(default_factory=list)


class DomainConfig(StrictModel):
    name: str = ""
    store: StoreConfig = Field(default_factory=StoreConfig)
    filing: FilingConfig = Field(default_factory=FilingConfig)
    entities: EntityConfig | None = None
    theory: TheoryConfig = Field(default_factory=TheoryConfig)
    notes: NotesConfig | None = None
    beliefs: BeliefsConfig | None = None
    threads: ThreadsConfig = Field(default_factory=ThreadsConfig)
    wiki: WikiConfig | None = None
    sources: dict[str, SourceConfig] = Field(default_factory=dict)
    retrieval: RetrievalConfig = Field(default_factory=RetrievalConfig)


# ---------------------------------------------------------------------------
# Loading & scope resolution
# ---------------------------------------------------------------------------


def default_host_config_path() -> Path:
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".config"
    return (base / "engram" / "config.toml").resolve()


def _deep_merge(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for k, v in overlay.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def _read_toml(path: Path) -> dict[str, Any]:
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"{path}: {exc}") from exc


def load_host_config(path: Path | None = None) -> HostConfig:
    """Load host config from ENGRAM_CONFIG (if set) or ~/.config/engram/config.toml."""
    if path is not None:
        source = path
    elif env_cfg := os.environ.get("ENGRAM_CONFIG"):
        source = Path(env_cfg).expanduser().resolve()
        if not source.is_file():
            raise ConfigError(f"ENGRAM_CONFIG file not found: {source}")
    else:
        source = default_host_config_path()

    data: dict[str, Any] = _read_toml(source) if source.is_file() else {}
    # Remove any domains blanked out (`path = ""`)
    if isinstance(data.get("domains"), dict):
        data["domains"] = {
            k: v for k, v in data["domains"].items() if isinstance(v, dict) and str(v.get("path", "")).strip()
        }
    try:
        cfg = HostConfig.model_validate(data)
    except ValidationError as exc:
        raise ConfigError(f"{source}: {exc}") from exc
    cfg.apply_timezone()
    return cfg


def is_obsidian_vault(repo_path: Path) -> bool:
    return (repo_path / ".obsidian").is_dir() and not (repo_path / ".engram" / "domain.toml").is_file()


def load_domain_config(repo_path: Path, name: str = "") -> DomainConfig:
    """Load <repo>/.engram/domain.toml live, or infer vault/readonly defaults if absent."""
    repo_path = repo_path.expanduser().resolve()
    toml_path = repo_path / ".engram" / "domain.toml"
    inferred_name = name or repo_path.name
    if not toml_path.is_file():
        mode: Literal["managed", "readonly", "vault"] = "vault" if (repo_path / ".obsidian").is_dir() else "readonly"
        return DomainConfig(name=inferred_name, store=StoreConfig(mode=mode))
    raw = _read_toml(toml_path)
    if not raw.get("name"):
        raw["name"] = inferred_name
    try:
        return DomainConfig.model_validate(raw)
    except ValidationError as exc:
        raise ConfigError(f"{toml_path}: {exc}") from exc


def load_prompt(repo_path: Path, domain_cfg: DomainConfig, name: str) -> str | None:
    """Load an optional domain prompt override from <repo>/.engram/<prompts_dir>/<name>.txt."""
    p = repo_path / ".engram" / domain_cfg.filing.prompts_dir / f"{name}.txt"
    return p.read_text(encoding="utf-8") if p.is_file() else None


def _git_common_root(cwd: Path) -> Path | None:
    try:
        res = subprocess.run(
            ["git", "-C", str(cwd), "rev-parse", "--git-common-dir"],
            capture_output=True,
            text=True,
            timeout=3,
        )
        if res.returncode != 0:
            return None
        common = Path(res.stdout.strip())
        if not common.is_absolute():
            common = (cwd / common).resolve()
        return common.parent if common.name == ".git" else common
    except (OSError, subprocess.SubprocessError):
        return None


def _git_origin_url(cwd: Path) -> str:
    try:
        res = subprocess.run(
            ["git", "-C", str(cwd), "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            timeout=3,
        )
        return res.stdout.strip() if res.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def resolve_domains(
    host_cfg: HostConfig,
    repo_arg: str | None = None,
    cwd: Path | None = None,
) -> list[tuple[str, Path]]:
    """Resolve one or more (domain_name, repo_path) pairs from --repo or working directory."""
    enabled = {k: v for k, v in host_cfg.domains.items() if v.enabled}

    if repo_arg:
        arg = repo_arg.strip()
        if arg == "all":
            return [(k, v.resolved_path) for k, v in enabled.items()]
        out: list[tuple[str, Path]] = []
        for part in [p.strip() for p in arg.split(",") if p.strip()]:
            if part in enabled:
                out.append((part, enabled[part].resolved_path))
                continue
            cand = Path(part).expanduser().resolve()
            matched = next((k for k, v in enabled.items() if v.resolved_path == cand), None)
            if matched:
                out.append((matched, enabled[matched].resolved_path))
            elif cand.is_dir():
                out.append((cand.name, cand))
            else:
                avail = ", ".join(sorted(enabled)) or "(none configured)"
                raise ConfigError(f"unknown domain or folder: {part!r} (configured: {avail})")
        return out

    here = (cwd or Path.cwd()).resolve()
    # 1. Deepest configured directory containing cwd
    best: tuple[int, str, Path] | None = None
    for name, entry in enabled.items():
        rp = entry.resolved_path
        if here == rp or rp in here.parents:
            depth = len(rp.parts)
            if best is None or depth > best[0]:
                best = (depth, name, rp)
    if best:
        return [(best[1], best[2])]

    # 2. Git worktree belonging to a configured repo
    common = _git_common_root(here)
    if common:
        for name, entry in enabled.items():
            if entry.resolved_path == common:
                return [(name, entry.resolved_path)]

    # 3. Git remote match
    origin = _git_origin_url(here)
    if origin:
        clean_origin = origin.removesuffix(".git")
        for name, entry in enabled.items():
            for rem in entry.remotes:
                clean_rem = rem.removesuffix(".git")
                if clean_origin.endswith(clean_rem):
                    return [(name, entry.resolved_path)]

    avail = ", ".join(sorted(enabled)) or "(none configured)"
    raise ConfigError(f"no domain matches {here}; pass --repo <name> (configured: {avail})")
