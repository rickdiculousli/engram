"""Plugins (docs/technical.md, "Plugins"): what only some areas use, kept out of core. Each is a package under
`engram/plugins/` whose `PLUGIN` says what it adds: the pack prompts it reads, and a function for each hook below
it serves. Core imports none of them; it asks `each(hook)` for the loaded ones' functions. One that can't be
imported is left out and said in one line (`problems`), in health and at every session start."""
import importlib
import pkgutil
from dataclasses import dataclass, field
from functools import cache
from typing import Callable

HOOKS = {  # every hook core calls, with what it's given and what it does with the answer
    "commands": "(the parser's subcommands) adds its commands; gives each one's help group by name",
    "theory": "() the `engram theory` actions it adds, by name, each given (args, domain, repo)",
    "area": "(domain, repo) the hourly run's steps of its own for an area, after filing: (what, stage, call) each",
    "read": "(domain, its config, ok) the hourly run's step after it read a domain, ok when its summaries and read went through",
    "jobs": "() its timed jobs, as `setup.timed_jobs` gives each",
    "failing": "() what fails in its background jobs on this box: parts of the session-start line and of the box's word",
    "heard": "() what another box said fails there: the session-start line's last parts",
    "health": "() its lines in `engram health`, each (text, problem)",
    "area_health": "(domain, its config) its lines about that area in `engram health`, each (text, problem)",
    "copies": "() a reader of a session gone from this box, from the copy another box keeps (`summarize.load_session`)",
    "records": "(repo) the folder of its own records in the repo and each one (front matter, path, body), or None: each is read whole, never rewritten",
    "file_chat": "(domain, repo, chat, pack, session, upto, result, file) files a chat its own way through `file`, or None",
    "filing": "(repo, pack, its part of the call) what it adds to one call of the filer (`capture._file`), or None",
    "links": "(entry id, front matter, placement, store) the links it files with an entry",
    "held": "(repo, session) the lines its records stand for, left out of the session's summary; None, the summary waits",
    "start": "(repo, the session starting) its lines at a set-up repo's session start",
    "released": "(tag) after a release moved this box, on the box with the gate",
    "weekly": "(domain, the pass's start) after an area's weekly pass; an error line, or None",
    "lint": "(repo) what's wrong with its staged commit, a line each: the pre-commit refuses it",
}


@dataclass(frozen=True)
class Plugin:
    name: str
    hooks: dict[str, Callable] = field(default_factory=dict)  # by name, from HOOKS
    prompts: frozenset[str] = frozenset()  # the calls a pack may word for it, beside core's (`pack.PROMPTS`)


@cache
def _found() -> tuple[tuple[Plugin, ...], tuple[str, ...]]:
    from engram import plugins
    got, bad = [], []
    for m in pkgutil.iter_modules(plugins.__path__):
        try:
            got.append(importlib.import_module(f"{plugins.__name__}.{m.name}").PLUGIN)
        except Exception as e:  # what it does is left undone, said where the owner hears it
            bad.append(f"the {m.name} plugin didn't load, so nothing of it runs: {type(e).__name__}: {e}"[:300])
    return tuple(got), tuple(bad)


def loaded() -> tuple[Plugin, ...]:
    return _found()[0]


def problems() -> list[str]:
    return list(_found()[1])


def each(hook: str) -> list[Callable]:
    """Every loaded plugin's function for `hook` (one of HOOKS), in the order they're found."""
    return [p.hooks[hook] for p in loaded() if hook in p.hooks]


def first(hook: str, *args):
    """The first loaded plugin's answer to `hook` that isn't None, else None."""
    return next((got for f in each(hook) if (got := f(*args)) is not None), None)


def prompts() -> frozenset[str]:
    """The calls a pack may word for the loaded plugins."""
    return frozenset().union(*(p.prompts for p in loaded()))
