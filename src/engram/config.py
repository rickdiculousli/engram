"""Engram's two config files, each read once per version of the file, checked, and handed out as typed values.

- The box's config (`get`, from `paths.config_files`: `~/.config/engram/config.toml`, with the file `ENGRAM_CONFIG`
  names laid over it table by table) says whose record it is (`owner`), the domains (which repo each lives in and what
  to index from it) and the box's jobs. The code names no instance: with no config there is no domain but the general
  pile, and every domain the config declares is served.
- A record repo's `.engram/engram.toml` (`record`) says how its record is kept, linked and searched.

Every table and key is a dataclass field below, in the shape the code reads it; docs/config.md lists the same set. A
file is parsed again only when its modification time or size changes. A key the code doesn't read, a value of the wrong
type, or a feature switched on without the settings it needs is a ConfigError, raised when the file is read: one line
naming the file and the key, never a feature left off without a word."""
import os
import time
import tomllib
import types
from dataclasses import MISSING, dataclass, field, fields, is_dataclass, replace
from datetime import date
from pathlib import Path
from typing import Annotated, Literal, Union, get_args, get_origin, get_type_hints
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from engram.paths import config_files, record_toml

GENERAL = "general"  # sessions started outside every configured repo, searched only on request
OneOrMore = Annotated[tuple[str, ...], "one or more"]  # a string or a list of strings, read as a list
REST = {"rest": True}  # the field that takes every key of its table the other fields don't name
NOT_A_KEY = {"key": False}  # a field the code fills, never read from the file
table = dataclass(frozen=True, kw_only=True)  # a table of a config file, as the code reads it


class ConfigError(ValueError):
    """A config file engram can't use: one line naming the file, the key and what's wrong."""


def unusable(repo: Path) -> str:
    """What the hourly run and capture status say of a record whose engram.toml can't be used: the file, and where its
    keys are named, so health says the error itself once."""
    return f"{record_toml(repo)} can't be used, so nothing is filed for it: `engram health` names the key"


# ---- the box's config

@dataclass(frozen=True)
class Domain:  # [domains.<name>]
    name: str = field(default="", metadata=NOT_A_KEY)
    repo: Path | None = None
    remotes: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()
    sessions_from: tuple[str, ...] = ()
    pack: str = ""
    summaries: bool = False
    show_in: str = ""


@table
class Archive:
    mirror: Path | None = None


@table
class Daily:
    box: str = ""
    copy: tuple[tuple[str, str], ...] = ()


@table
class Pass:  # [refine], the weekly pass
    repo: Path | None = None
    weekly_cap: float = 100.0
    pass_cap: float = 40.0
    hours: float = 4.0
    model: str = "opus"
    permission_mode: str = "auto"


@table
class Release:  # [review], what a release reads
    release: Path | None = None
    gate: str = ""
    gate_base: Path | None = None
    gate_sets: tuple[str, ...] = ()


@table
class Roots:  # [sessions]
    roots: tuple[Path, ...] = ()


@table
class Jobs:
    paused: str = ""


@table
class Config:  # the box's config
    owner: str = ""
    zone: str = ""
    domains: dict[str, Domain] = field(default_factory=dict)
    archive: Archive = Archive()
    daily: Daily = Daily()
    refine: Pass = Pass()
    review: Release = Release()
    sessions: Roots = Roots()
    jobs: Jobs = Jobs()


def _check_config(c: Config) -> list[str]:
    """What a box's config switches on without what it needs."""
    out = []
    if c.zone:
        try:
            ZoneInfo(c.zone)
        except (ZoneInfoNotFoundError, ValueError):  # the process would read an unknown zone as UTC, silently
            out.append(f"zone {c.zone!r} isn't a time zone (one such as America/Los_Angeles)")
    if c.review.gate and not c.review.gate_base:
        out.append("[review] names a gate but no gate_base, the run it's compared against")
    if c.review.gate_sets and not c.review.gate:
        out.append("[review] gate_sets needs gate, the domain they're asked of")
    if c.daily.copy and not c.daily.box:
        out.append("[daily] copy needs box, the host it copies to")
    out += [f"[domains.{n}] show_in needs summaries = true: a vault's pages are its session summaries"
            for n, d in c.domains.items() if d.show_in and not d.summaries]
    return out


# ---- a record repo's engram.toml

@table
class Kept:  # [domain], how the record is written
    name: str = ""
    events_dir: str = "events"
    commit: Literal["per-write", "none"] = "per-write"
    commit_message: str = ""
    push: bool = False


@table
class About:
    prefixes: tuple[str, ...] = ()


@table
class Family:  # [links.<family>]
    rels: tuple[str, ...] = ()


@table
class TheoryLinks:  # [links.theory]
    rels: tuple[str, ...] = ()
    weights: tuple[str, ...] = ()


@table
class MomentRel:  # [links.moment.rels.<id>]
    label: str = ""
    means: str = ""
    to: tuple[str, ...] | None = None
    owner_words: bool = False


@table
class Moment:  # [links.moment]
    rels: dict[str, MomentRel]
    skip_by: tuple[str, ...] = ()
    skip_kinds: tuple[str, ...] = ()
    hourly: bool = False


@table
class Links:
    theory: TheoryLinks = TheoryLinks()
    moment: Moment | None = None
    families: dict[str, Family] = field(default_factory=dict, metadata=REST)

    def rels(self, family: str) -> tuple[str, ...]:
        """The rels a family allows; empty, any."""
        if family == "theory":
            return self.theory.rels
        if family == "moment":
            return tuple(self.moment.rels) if self.moment else ()
        return self.families.get(family, Family()).rels


@table
class Index:
    exclude: tuple[str, ...] = ()
    events: bool = False
    spines: tuple[str, ...] = ()


@table
class Weights:  # [weights]: `about` and lens keys' weights
    about: str = ""
    by: dict[str, float] = field(default_factory=dict, metadata=REST)


@table
class Lens:
    about: str = ""
    for_: str = ""
    kinds: tuple[str, ...] = ()
    weights: dict[str, float] = field(default_factory=dict)


@table
class Ask:
    words: tuple[str, ...]
    weights: dict[str, float]
    about: str = ""  # a description for people and agents; engram doesn't act on it


@table
class Synonyms:
    weight: float = 0.5
    same: dict[str, tuple[str, ...]] = field(default_factory=dict)
    words: dict[str, tuple[str, ...]] = field(default_factory=dict)


@table
class Folders:
    boost: float = 1.5
    words: dict[str, OneOrMore] = field(default_factory=dict)


@table
class Timeline:
    whole: tuple[str, ...] = ()


@table
class Treatment:  # [ways.treatment]
    from_: str = ""  # a description for people and agents, as on every [ways.*]; engram doesn't act on it
    lists: tuple[str, ...] = ()
    entities: str = ""
    series_about: bool = False
    series_docs: tuple[str, ...] = ()
    series: tuple[str, ...] = ()


@table
class WaysTheory:  # [ways.theory]: present, discovery files are ways in too
    from_: str = ""
    threads: tuple[str, ...] = ()


@table
class WaysTest:  # [ways.test]
    from_: str = ""
    files: tuple[str, ...] = ()


@table
class WaysSymptom:  # [ways.symptom]
    from_: str = ""
    pages: tuple[str, ...] = ()


@table
class Ways:
    treatment: Treatment = Treatment()
    theory: WaysTheory | None = None
    test: WaysTest = WaysTest()
    symptom: WaysSymptom = WaysSymptom()


@table
class Person:
    name: str = ""
    aliases: tuple[str, ...] = ()
    say: tuple[str, ...] = ()
    roles: tuple[str, ...] = ()


@table
class Review:
    on: bool = False


@table
class Refine:
    paused: bool = False


@table
class Sessions:
    start: str = ""
    exclude: tuple[str, ...] = ()
    pause: float | None = None


@table
class NoteSection:  # [notes] sections
    name: str
    by: tuple[Literal["owner", "guide", "guide unanswered"], ...] = ()


@table
class Notes:
    folder: str
    sections: tuple[NoteSection, ...]
    line_words: int = 40
    stopped: str = ""


@table
class Threads:
    create: tuple[str, ...] = ()


@table
class TheoryKind:  # [theory.kinds.<kind>]
    folder: str
    stages: tuple[str, ...] = ()
    needs_note: bool = False


@table
class Theory:
    kinds: dict[str, TheoryKind] = field(default_factory=dict)


@table
class Suggestions:
    quiet_days: int | None = None


@table
class App:
    kind: str = ""


@table
class Beliefs:
    kind: str
    belief: str
    rel: str
    under: str


@table
class Wiki:
    posts: dict[str, Literal["draft", "published"]] = field(default_factory=dict)
    pillars: tuple[str, ...] = ()
    plain: tuple[str, ...] = ()


@table
class RewireAsk:  # [[rewire.asks]]
    kind: str = ""
    axis: str = ""
    piece: str = ""
    jobs: tuple[str, ...] = ()
    turns: tuple[str, ...] = ()


@table
class Rewire:
    at: str = ""
    asks: tuple[RewireAsk, ...] = ()
    homes: dict[str, str] = field(default_factory=dict)


@table
class Record:  # a record's engram.toml
    schema_version: int | None = None  # the record repo's own marker; engram doesn't act on it
    domain: Kept = Kept()
    about: About = About()
    links: Links = Links()
    nodes: dict[str, OneOrMore] = field(default_factory=dict)
    timeline: Timeline = Timeline()
    index: Index = Index()
    weights: Weights = Weights()
    lenses: dict[str, Lens] = field(default_factory=dict)
    asks: dict[str, Ask] = field(default_factory=dict)
    synonyms: Synonyms = Synonyms()
    folders: Folders = Folders()
    ways: Ways = Ways()
    people: dict[str, Person] = field(default_factory=dict)
    review: Review = Review()
    refine: Refine = Refine()
    sessions: Sessions = Sessions()
    notes: Notes | None = None
    threads: Threads = Threads()
    theory: Theory = Theory()
    suggestions: Suggestions = Suggestions()
    app: App = App()
    beliefs: Beliefs | None = None
    wiki: Wiki = Wiki()
    rewire: Rewire | None = None
    departures: dict[str, str] = field(default_factory=dict)


def _check_record(r: Record) -> list[str]:
    """What a record's engram.toml switches on without what it needs."""
    out = []
    if r.notes and not (r.notes.folder and r.notes.sections):
        out.append("[notes] needs a folder and its sections")
    if r.notes and r.sessions.pause is None:
        out.append("[notes] needs [sessions] pause, the silence that ends a session")
    out += [f"[theory.kinds.{k}] needs a folder" for k, v in r.theory.kinds.items() if not v.folder.strip("/")]
    if r.suggestions.quiet_days is not None and not r.theory.kinds:
        out.append("[suggestions] quiet_days needs [theory.kinds]: only the record's own kinds hold suggestions")
    if r.links.moment and not r.links.moment.rels:
        out.append("[links.moment] needs rels, its link kinds")
    if b := r.beliefs:
        if not b.kind:
            out.append("[beliefs] needs kind, the entry kind a statement is saved as")
        if b.belief not in r.theory.kinds:
            out.append(f"[beliefs] belief {b.belief!r} isn't one of [theory.kinds]")
        if b.rel not in r.links.rels("moment"):
            out.append(f"[beliefs] rel {b.rel!r} isn't one of [links.moment.rels]")
        if r.links.theory.rels and b.under not in r.links.theory.rels:
            out.append(f"[beliefs] under {b.under!r} isn't one of [links.theory] rels")
    return out


# ---- reading a table into its dataclass

class _Bad(Exception):
    def __init__(self, path: tuple, what: str, table: bool = False):
        self.path, self.what, self.table = path, what, table  # `table`: what's wrong is the table at `path` itself


def _key(f) -> str:
    return f.name.rstrip("_")  # `for_` is the key `for`


def _table(cls, data, path: tuple, bad: list):
    """The table as its dataclass; every key that's wrong goes on `bad`, and a table missing a key it needs is None."""
    if not isinstance(data, dict):
        raise _Bad(path, "is a table")
    hints = get_type_hints(cls, include_extras=True)
    own = {_key(f): f for f in fields(cls) if not f.metadata.get("rest") and f.metadata.get("key", True)}
    rest = next((f for f in fields(cls) if f.metadata.get("rest")), None)
    kw, extra = {}, {}
    for k, v in data.items():
        if k in own:
            try:
                kw[own[k].name] = _value(hints[own[k].name], v, (*path, k), bad)
            except _Bad as e:
                bad.append(e)
        elif rest:
            extra[k] = v
        else:
            bad.append(_Bad((*path, k), "isn't a key engram reads" + (f" (it reads {', '.join(own)})" if len(own) <= 10 else "")))
    if rest:
        kw[rest.name] = _value(hints[rest.name], extra, path, bad)
    if missing := [_key(f) for f in fields(cls) if f.name not in kw and f.default is MISSING and f.default_factory is MISSING]:
        bad.append(_Bad(path, "needs " + " and ".join(missing), table=True))
        return None
    return cls(**kw)


SCALARS = {str: "a string", Path: "a path", bool: "true or false", int: "a whole number", float: "a number"}


def _value(t, v, path: tuple, bad: list):
    origin, args = get_origin(t), get_args(t)
    if origin is Annotated:  # OneOrMore
        return (v,) if isinstance(v, str) else _value(args[0], v, path, bad)
    if origin in (Union, types.UnionType):  # X | None: a key left out is None, and so is a path an overlay blanks
        inner = next(a for a in args if a is not type(None))
        return None if inner is Path and v == "" else _value(inner, v, path, bad)
    if origin is Literal:
        if v not in args:
            raise _Bad(path, "is one of " + ", ".join(map(repr, args)))
        return v
    if is_dataclass(t):
        return _table(t, v, path, bad)
    if origin is tuple:
        if not isinstance(v, list):
            raise _Bad(path, "is a list")
        if args[-1] is Ellipsis:
            return tuple(_value(args[0], x, path, bad) for x in v)
        if len(v) != len(args):
            raise _Bad(path, f"is a list of {len(args)}")
        return tuple(_value(a, x, path, bad) for a, x in zip(args, v))
    if origin is frozenset:
        if not isinstance(v, list):
            raise _Bad(path, "is a list")
        return frozenset(_value(args[0], x, path, bad) for x in v)
    if origin is dict:
        if not isinstance(v, dict):
            raise _Bad(path, "is a table")
        out = {}
        for k, x in v.items():
            try:
                out[k] = _value(args[1], x, (*path, k), bad)
            except _Bad as e:
                bad.append(e)
        return out
    if t is str and isinstance(v, date):  # a day written bare: `start = 2026-01-05`
        return v.isoformat()
    if t in (str, Path):
        ok = isinstance(v, str)
    elif t is bool:
        ok = isinstance(v, bool)
    else:
        ok = isinstance(v, int if t is int else (int, float)) and not isinstance(v, bool)
    if not ok:
        raise _Bad(path, f"is {SCALARS[t]}")
    return Path(v).expanduser() if t is Path else float(v) if t is float else v


def _where(e: _Bad) -> str:
    """Where in the file: a key as the file writes it, `[a.b] c` or `c` at the top, or a table, `[a.b]`."""
    if e.table:
        return f"[{'.'.join(e.path)}]" if e.path else "the file"
    return f"[{'.'.join(e.path[:-1])}] {e.path[-1]}" if len(e.path) > 1 else e.path[0]


def _build(cls, data: dict, name: str):
    """The file's table as its dataclass, or a ConfigError naming every key that's wrong, in one line."""
    bad: list[_Bad] = []
    out = _table(cls, data, (), bad)
    if bad:
        raise ConfigError(f"{name}: " + "; ".join(f"{_where(e)} {e.what}" for e in bad))
    return out


def _toml(text: str, name: str) -> dict:
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{name} doesn't load: {e}") from None


def _text(p: Path) -> str:
    try:
        return p.read_text()
    except (OSError, UnicodeDecodeError) as e:
        raise ConfigError(f"{p} doesn't load: {e}") from None


def _stamp(p: Path):
    """What tells one version of a file from the next; None when there's no file."""
    try:
        s = p.stat()
    except FileNotFoundError:
        return None
    return s.st_mtime_ns, s.st_size, s.st_ino


def _merge(a: dict, b: dict) -> dict:
    for k, v in b.items():
        a[k] = _merge(dict(a[k]), v) if isinstance(v, dict) and isinstance(a.get(k), dict) else v
    return a


def _read_box(files: list[Path]) -> Config:
    merged: dict = {}
    for p in files:  # each file's keys checked on its own, so an error names the file it's in
        data = _toml(_text(p), str(p))
        _build(Config, data, str(p))
        _merge(merged, data)
    name = " with ".join(map(str, files)) or "the config"
    c = _build(Config, merged, name)
    if problems := _check_config(c):
        raise ConfigError(f"{name}: {'; '.join(problems)}")
    return replace(c, domains={n: replace(d, name=n) for n, d in c.domains.items()})


def parse_record(text: str, name: str) -> Record:
    """An engram.toml's text, checked; `name` is the file its error names."""
    r = _build(Record, _toml(text, name), name)
    if problems := _check_record(r):
        raise ConfigError(f"{name}: {'; '.join(problems)}")
    return r


def parse(cls, p: Path):
    """Another TOML file engram reads (a pack's `pack.toml`), checked as these two are, as `cls`."""
    return _build(cls, _toml(_text(p), str(p)), str(p))


_read: dict[tuple, tuple] = {}  # what each file, or the box's pair of files, read as last: (stamps, value or error)


def _cached(key: tuple, stamps: tuple, read):
    hit = _read.get(key)
    if not hit or hit[0] != stamps:
        try:
            got = read()
        except ConfigError as e:
            got = e
        _read[key] = hit = (stamps, got)
    if isinstance(hit[1], ConfigError):
        raise hit[1]
    return hit[1]


def get() -> Config:
    """This box's config: its own file with `ENGRAM_CONFIG`'s laid over it, table by table (a scratch copy or the gate
    points a domain at its own clone and keeps the rest)."""
    files = tuple(config_files())
    stamps = tuple(_stamp(p) for p in files)
    return _cached(files, stamps, lambda: _read_box([p for p, s in zip(files, stamps) if s]))


def record(repo: Path | None) -> Record:
    """A record repo's engram.toml, from its working tree (not the pinned pack: `engram exclude` writes it); every
    default when it has none."""
    if repo is None:
        return Record()
    p = record_toml(repo)
    stamp = _stamp(p)
    return _cached((p,), (stamp,), lambda: parse_record(_text(p), str(p)) if stamp else Record())


# ---- what the code asks of the box's config

def load() -> dict[str, Domain]:
    """The configured domains in the config's order, then the general pile."""
    doms = get().domains
    return {**{n: d for n, d in doms.items() if n != GENERAL}, GENERAL: doms.get(GENERAL, Domain(GENERAL))}


def owner() -> str:
    """The owner's name, as the prompts and the record's labels say it."""
    return get().owner or "the owner"


def owner_id() -> str:
    """The owner as a record's `by` and a summary's speaker name them: the name in lower case."""
    return owner().lower().replace(" ", "-")


def voice(text: str) -> str:
    """A template with the owner's name (`{owner}`) and id (`{owner_id}`) filled in."""
    return text.replace("{owner}", owner()).replace("{owner_id}", owner_id())


def use_zone():
    """The owner's time zone (`zone`, an IANA name such as "America/Los_Angeles") as this process's, so every date read
    off a clock is the owner's day: a message's, the day "last night" counts back from, an entry's, a status's, "today".
    Every command takes it first, and what engram starts inherits it. With none set, the box's own zone stands."""
    if zone := get().zone:
        os.environ["TZ"] = zone
        time.tzset()
