"""The compiled wiki (docs/technical.md, "The compiled wiki"): `engram source` and `engram wiki`, the hourly run's
compile, the weekly pass's health check and the pre-commit's check of `wiki/`, for an area whose pack has `compile`
words."""
import json
import sys
from pathlib import Path

from engram import llm, pack, plugin, refine
from engram.cli import REPO_ONE, _repo
from engram.plugins.compiled_wiki import compile as compile_mod, intake, lint
from engram import config


def cmd_source(a):
    st = _repo(a)
    text = "" if sys.stdin.isatty() else sys.stdin.read()
    try:
        e = intake.add(st, a.kind, text, title=a.title or "", by=a.by or "", url=a.url or "",
                       file=Path(a.file) if a.file else None, transcribed_by=a.transcribed_by or "",
                       sparked_by=a.sparked_by or "")
    except (ValueError, OSError) as err:
        sys.exit(f"engram source: {err}")
    print(f"engram: kept {e.id} ({e.fm.get('form') or e.kind}: {e.fm['title']})")
    if (domain := compile_mod.domain_of(st.root)) and pack.load(domain).prompts.get("compile"):
        try:
            r = compile_mod.run(domain, only=[e.id])  # on the wiki in the same session
        except llm.Outage as err:  # no call answers until the owner signs in, the limit resets or the CLI can start
            r = {"compiled": [], "failed": [{"ok": False, "error": str(err)}]}
        for x in r["compiled"] + r["failed"]:
            print("engram: on the wiki" if x["ok"] else
                  f"engram: not on the wiki yet ({x.get('error', 'failed')}); the hourly job tries again")


def cmd_wiki(a):
    st = _repo(a)
    domain = compile_mod.domain_of(st.root)
    if not domain:
        sys.exit("engram wiki: this repo isn't a configured domain")
    if a.action == "compile":
        r = compile_mod.run(domain)
        print(json.dumps({"compiled": len(r["compiled"]), "failed": len(r["failed"]), "usd": round(r["usd"], 4)}))
    else:
        print(json.dumps(compile_mod.health(domain)))


def commands(sub) -> dict[str, str]:
    s = sub.add_parser("source", help="keep what the owner hands over, as saved: a page (fetched from --url), a video, an "
                                      "image or a scribble (the text read from it on stdin, --transcribed-by the model that "
                                      "read it, the file kept with --file), a note, a quote, or their own spark")
    s.add_argument("action", choices=["add"])
    s.add_argument("--kind", required=True, choices=["page", "video", "image", "note", "quote", "spark"])
    s.add_argument("--url")
    s.add_argument("--file")
    s.add_argument("--title")
    s.add_argument("--by", help="its author or speaker")
    s.add_argument("--transcribed-by", dest="transcribed_by", help="the model that read the text from it")
    s.add_argument("--sparked-by", dest="sparked_by", help="the source that set a spark off without being its point")
    s.add_argument("--repo", help=REPO_ONE)
    s.set_defaults(fn=cmd_source)

    s = sub.add_parser("wiki", help="the compiled wiki (wiki/): compile (every item due), check (the health check)")
    s.add_argument("action", choices=["compile", "check"])
    s.add_argument("--repo", help=REPO_ONE)
    s.set_defaults(fn=cmd_wiki)
    return {"source": "write to a record", "wiki": "write to a record"}


def area(d: str, root: Path) -> list:
    if pack.load(d).prompts.get("compile"):  # what was handed over or filed, onto the map
        return [(f"compile {d}", "compile", lambda: compile_mod.run(d))]
    return []


def weekly(name: str, started: str) -> str | None:
    if name in config.load() and pack.load(name).prompts.get("compile"):
        try:  # the compiled wiki's health check runs with the pass, its cost the pass's
            with llm.on(job=refine.WEEKLY, run=started, area=name, stage="wiki health"):
                compile_mod.health(name)
        except Exception as e:
            return f"{name}: the wiki's health check failed: {type(e).__name__}: {e}"
    return None


def check(root: Path) -> list[str]:
    hand, pasted = lint.staged_wiki_violations(root, list(config.record(root).wiki.plain))
    out = []
    if hand:
        out += ["engram lint: wiki/ is written only by engram's compiler; this commit changes:", *("  " + p for p in hand),
                "Put them back with: git restore --source=HEAD --staged --worktree -- wiki/"]
    if pasted:
        out += ["engram lint: wiki syntax ([[links]], > [!callouts]) stays out of these folders, which are published as "
                "they are:", *("  " + p for p in pasted)]
    return out


PLUGIN = plugin.Plugin("compiled wiki", {"commands": commands, "area": area, "weekly": weekly, "lint": check},
                       prompts=frozenset({"compile", "compile_post", "compile_spark", "health"}))
