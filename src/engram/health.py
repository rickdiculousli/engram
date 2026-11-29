"""`engram health` (docs/operations.md, "Health"): what engram knows of each area and of the box, from local state
only, each line marked when it's a problem. `--problems` shows those alone, each with the lines it sits under, and any
problem makes the command exit 1."""
import contextlib

from engram import config, notes, pack, plugin, rewire, setup, summarize
from engram.index import open_index
from engram.paths import index_path, strays, vault_map
from engram.sources import sessions, vault

Line = tuple[str, bool]  # its text, indented under the line it belongs to, and whether it's a problem
WEEKLY_PROBLEMS = ("FAILED", "stopped mid-run", "doesn't read")  # how a weekly pass's line says it went wrong
DAILY_PROBLEM = "FAILED"


def report() -> list[Line]:
    from engram import daily, refine, vaultpages
    out: list[Line] = []
    say = lambda text, problem=False: out.append((text, bool(problem)))
    domains, broken = config.load(), set()
    for d, dom in domains.items():  # a record's settings engram can't use stop its filing and search
        try:
            config.record(dom.repo)
        except config.ConfigError as e:
            say(f"{d}: {e}", True)
            broken.add(d)
    if why := config.get().jobs.paused:
        say(f"The hourly job and the weekly pass are paused: {why}. The daily copy and search keep running.")
    for line in plugin.problems():
        say(line, True)
    if line := daily.status():
        say(line, DAILY_PROBLEM in line)
    if line := daily.heard_status():  # the other box's word: a problem while it names a failure
        say(line, daily.heard())
    if refine.own():
        for line in refine.status():
            say(line, any(w in line for w in WEEKLY_PROBLEMS))
    for dom, v in sessions.summary().items():
        if dom == "skipped":
            say(f"sessions skipped: {v['files']} T3 title-generator files (they repeat a thread's first message)")
            continue
        say(f"sessions filed to {dom} (not indexed; their checked summaries are): {v['files']} files, {v['exchanges']} exchanges"
            + (f", {v['gone']} no longer on the Mac (kept in the index and the second box's mirror)" if v["gone"] else "")
            + (f", {v['rewrites']} rewritten and re-read" if v["rewrites"] else ""))
    for dom, v in summarize.status().items():
        say(f"summaries in {dom}: {v['sessions']} sessions"
            + (f", {len(v['flagged'])} flagged and kept out of the index: {', '.join(v['flagged'][:10])}" if v["flagged"] else ""))
    for d in domains:
        if d in broken:  # its index's error is the same one, said above
            continue
        idx = open_index(index_path(d), readonly=True)
        if idx is None:
            say(f"{d}: no index yet")
            continue
        with contextlib.closing(idx):
            groups: dict[str, dict] = {}
            for s in idx.sources():
                g = groups.setdefault(s["source"].split(":")[0], {"n": 0, "rows": 0, "last_ok": "", "errors": []})
                g["n"] += 1
                g["rows"] += s["rows"]
                g["last_ok"] = max(g["last_ok"], s["last_ok"] or "")
                if s["last_error"]:
                    g["errors"].append(f"{s['source']}: {s['last_error']}")
        for name, g in groups.items():
            what = f"{name} ({g['n']} files)" if g["n"] > 1 else name
            say(f"{d}: {what} rows {g['rows']}, last ok {g['last_ok'] or 'never'}"
                + (f", errors: {'; '.join(g['errors'][:3])}" if g["errors"] else ""), g["errors"])
    for d, dom in domains.items():
        if d in broken:
            continue
        if why := pack.problem(d):
            say(f"{d}: its pack didn't load, so nothing is filed for it: {why}", True)
        elif (check := pack.load(d).health) and (why := check(dom.repo)):
            say(f"{d}: {why}", True)
        if dom.repo and (odd := notes.untaken(dom.repo)):
            say(f"{d}: notes no session takes as its own (no id, or its chat or start edited), so their chats wait: "
                f"{', '.join(odd[:5])}", True)
    for d, dom in domains.items():
        if vault.is_vault(dom.repo):  # read as it stands: nothing to rewire
            why = vault.load_map(d)[1]
            say(f"{d}: a vault, read by " + (f"the default rule; its reading map isn't used: {' '.join(why.split())}" if why
                                             else "its reading map" if vault_map(d).exists() else "the default rule"), why)
            if dom.summaries:  # its sessions remembered, and shown where it says
                r = vaultpages.last_runs().get(d)
                say(f"{d}: its sessions are summarized; last hourly run " + (
                    "never" if not r else f"{r['at']} " + ("ok" if r["ok"] else f"failed: {r['error']}")
                    + (f"; its pages aren't written: {r['refused']}" if r["refused"] else
                       f"; {r['pages']} pages in {dom.show_in}" if dom.show_in else "")
                    + (f"; left alone, not at their own name: {', '.join(r['others'][:5])}" if r["others"] else "")),
                    r and (not r["ok"] or r["refused"]))
        elif dom.repo and d not in broken:  # the general pile has no record repo, so no rewiring
            drift = rewire.drift(dom.repo)
            say(f"{d}: rewiring " + ("; ".join(drift) or "current, no drift"), drift)
    say("capture:")
    out += [("  " + text, problem) for text, problem in setup.checked()]
    for s in strays(list(domains)):
        say(f"data folder: {s} isn't one of engram's (paths.DATA)", True)
    return out


def placed(lines: list[Line]) -> list[Line]:
    """Each line with the lines it sits under before it, as one line (`capture: garden: session-start check: ...`), so
    a problem shown alone still says where it is."""
    out, above = [], []  # the lines above this one, by indent
    for text, problem in lines:
        indent = len(text) - len(text.lstrip())
        above = [(i, t) for i, t in above if i < indent]
        out.append((": ".join([*(t.rstrip(":") for _, t in above), text.strip()]), problem))
        above.append((indent, text.strip()))
    return out
