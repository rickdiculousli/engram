"""The filer's theory and the guide's suggestions (a stage of `capture`): what the owner says of his theory, and what the
guide suggests, checked against the graph and written as the theory takes it."""
import re

from engram import config, frontmatter, pack, store, verbatim
from engram import theory as theory_mod
from engram.capture_checks import _his

THEORY_STATUSES = theory_mod.STATUSES
STRENGTHS = theory_mod.STRENGTHS


def unfollowed(fact: dict, cur: pack.Current, g) -> str | None:
    """Why a thing the pack follows isn't followed, where the pack requires it to name the theory item it came from
    (`origin`, of the pack's `current.origin` kind), or None: it names none, or one the theory doesn't hold. Asked only
    of one that starts a chain: a later change joins the chain its start was let into."""
    o = str(fact.get("origin") or "")
    if o and (t := g.things.get(o)) and t.kind == cur.origin:
        return None
    name = fact.get("entity") or "it"
    if o:
        return f"not followed: {name} names {o} as where it came from, and the theory holds no such {cur.origin}; kept as an entry"
    return f"not followed: {name} names no {cur.origin} it came from; kept as an entry"


def theory_shape(st: store.Store, words: str, suggest: str = ""):
    """The theory graph, its link kinds and strengths, and the graph as the model reads it in the pack's `theory`
    words: each thing's id, kind, status and name (and a stage, and whose it is, where its kind or a suggestion has
    them), each loop's path, and the joins already held; then, where the pack keeps the guide's suggestions, its
    `suggest` words. None when its pack has no words for one, or the record has no theory graph and keeps no suggestions. Its last item says
    whether suggestions are kept."""
    from engram import theory
    if not words:
        return None
    g = theory.load(st.root)
    if not g.things and not (suggest and g.kinds):  # an empty theory still takes the guide's first suggestions
        return None
    conf = st.config.links.theory
    rels, strengths = list(conf.rels), list(conf.weights or STRENGTHS)
    lines = ["id\tkind\tstatus\tname"]
    for t in g.things.values():
        line = f"{t.id}\t{t.kind}\t{g.status.get(t.id, ('none',))[0] or 'none'}\t{t.title}"
        if stages := (g.kinds[t.kind].stages if t.kind in g.kinds else []):
            line += f"\tstage {g.stage.get(t.id, ('none',))[0]} (of {', '.join(stages)})"
        lines.append(line + (f"\t{w}" if (w := theory.who(g, t.id)) else ""))
    lines += [f"{l} path: {' → '.join(g.path(l))}" for l in g.loops() if g.path(l)]
    lines += [f"join: {e.a} {e.rel} {e.b} ({e.strength or 'no strength'})" for e in g.joins()]
    graph = "\n".join(lines)
    text = config.voice(words).format(statuses=", ".join(THEORY_STATUSES), rels=", ".join(rels) or "none (no links can be filed)",
                                      strengths=", ".join(strengths), graph=graph, upto="{upto}")
    if suggest:
        text += "\n" + config.voice(suggest).format(upto="{upto}", kinds=", ".join(g.kinds) or "none")
    return g, rels, strengths, text, graph, bool(suggest)


def check_theory(item: dict, later: dict[int, str], turns: dict[int, str], g, rels: list[str], strengths: list[str],
                 note: str = "") -> str | None:
    """Why a theory change can't be filed, or None: it must be in the owner's own words (his agreement when he agreed to
    Claude's proposal in the turn just before), on ids the graph holds, with a status, a stage or a rel the record
    knows. A new thing (`add`) is of one of the record's own kinds and named with his words in that message; one of a
    kind that `needs_note` is added only from a session with a note (`note`, its id)."""
    why = _his(item, later, turns)
    if why:
        return why
    st, ln, add = item.get("status"), item.get("link"), item.get("add")
    if item.get("agrees") is not None:  # a yes when asked, to a guide's suggestion: kept on it, never his
        tid = str(item["agrees"])
        if tid not in g.things or g.things[tid].by != theory_mod.SUGGESTION:
            return f"{tid} isn't one of the guide's suggestions"
        return None if item.get("answering") else "a yes when asked needs the question it answers"
    if isinstance(add, dict):
        kind, tid, name = str(add.get("kind", "")), str(add.get("id", "")), " ".join(str(add.get("name") or "").split())
        if why := _new_id(kind, tid, g):
            return why
        if not name or not verbatim.found(name, later[int(item["line"])]):
            return f"a new {kind} is named only with {config.owner()}'s words in that message"
        if g.kinds[kind].needs_note and not note:
            return f"a new {kind} names the note it came from, and this session has no note"
        return None
    if isinstance(st, dict):
        tid, to, stage = str(st.get("id", "")), str(st.get("to") or ""), str(st.get("stage") or "")
        if tid not in g.things:
            return f"unknown theory id {tid}"
        if not (to or stage):
            return "neither a status nor a stage"
        if to and to not in THEORY_STATUSES:
            return f"unknown status {to}"
        if to and g.status.get(tid, ("",))[0] == to:
            return f"{tid} is already {to}"
        stages = g.kinds[g.things[tid].kind].stages if g.things[tid].kind in g.kinds else []
        if stage and stage not in stages:
            return f"unknown stage {stage}" + (f" (one of: {', '.join(stages)})" if stages else f": {tid} has no stages")
        if stage and g.stage.get(tid, ("",))[0] == stage:
            return f"{tid} is already at {stage}"
        return None
    if isinstance(ln, dict):
        a, b, rel = str(ln.get("from", "")), str(ln.get("to", "")), str(ln.get("rel", ""))
        for x in (a, b):
            if x not in g.things:
                return f"unknown theory id {x}"
        if rel not in rels:
            return f"unknown rel {rel}"
        if str(ln.get("strength", "")) not in strengths:
            return f"unknown strength {ln.get('strength')}"
        mech = " ".join(str(ln.get("mechanism", "")).split())
        if not mech or len(mech.split()) > 40:
            return "mechanism missing or over 40 words"
        loop = str(ln.get("loop") or "")
        if loop and (rel != "feeds" or loop not in g.loops()):
            return f"unknown loop {loop}"
        if any(e.a == a and e.b == b and e.rel == rel for e in g.edges):
            return "link already in the record"
        return None
    return "neither a status nor a link"


def _new_id(kind: str, tid: str, g) -> str | None:
    """Why a new thing can't take this kind and id, or None: one of the record's own kinds, an id like <kind>/<name>
    in lower-case words and dashes, not one the theory holds, and no file already on disk where its page would go."""
    if kind not in g.kinds:
        return f"{kind or 'no kind'} isn't one of the theory's own kinds ({', '.join(g.kinds) or 'it has none'})"
    if not re.fullmatch(rf"{re.escape(kind)}/[a-z0-9]+(?:-[a-z0-9]+)*", tid):
        return f"a new {kind} needs an id like {kind}/<name>, got {tid!r}"
    if tid in g.things:
        return f"already in the theory as {tid}"
    return theory_mod.taken(g, kind, tid)


def check_suggestion(item: dict, guides: dict[int, tuple[str, str]], g, rels: list[str]) -> str | None:
    """Why the guide's suggestion can't go into the theory, or None. Its quote is the guide's own words, whole words of
    the guide's message on its line, past the filed mark (`guides`: line -> its text and day). It's a new thing of one of
    the record's own kinds (`kind`, `id`, `name`), or a join between two things the theory holds (`link`); never a
    status or a stage, which are the owner's, and never a loop's step: a suggestion can't change what he agreed to. A
    line is a reply's own, or the owner's message the replies answer, as the conversation shows them."""
    try:
        line = int(item.get("line"))
    except (TypeError, ValueError):
        line = None
    quote = " ".join(str(item.get("quote") or "").split())
    if line not in guides:
        return f"line {item.get('line')} isn't one of the guide's new messages"
    if not quote or not verbatim.found(quote, guides[line][0]):
        return f"quote not in the guide's message on line {line}"
    for what in ("stage", "status"):
        if item.get(what):
            return f"a {what} is set only from {config.owner()}'s words or with his agreement, never by the guide's suggestion"
    ln = item.get("link")
    if ln is not None:
        loop = str((ln or {}).get("loop") or "") if isinstance(ln, dict) else ""
        if not isinstance(ln, dict) or loop or ln.get("op") or ln.get("step") or ln.get("rel") == "feeds":
            return f"a suggestion never adds, removes or reorders a step of {loop or 'a loop'}"
        a, b, rel = str(ln.get("from", "")), str(ln.get("to", "")), str(ln.get("rel", ""))
        for x in (a, b):
            if x not in g.things:
                return f"unknown theory id {x}"
        if rel not in rels:
            return f"unknown rel {rel}"
        if any(e.a == a and e.b == b and e.rel == rel for e in g.edges):
            return "link already in the theory"
        return None
    if not " ".join(str(item.get("name") or "").split()):
        return "a suggestion needs a name"
    return _new_id(str(item.get("kind", "")), str(item.get("id", "")), g)


def suggested(items: list, guides: dict[int, tuple[str, str]], g, rels: list[str], stem: str,
              res: dict) -> tuple[list[tuple[str, str]], dict[str, tuple[dict, str]], list[tuple[dict, str]]]:
    """The guide's suggestions a reply gives, checked (`check_suggestion`), as the theory takes them: a new thing's file
    (by claude-suggestion, its quote the guide's words) with its "proposed" status, or a join. The graph gains each new
    thing, so one given twice is one, and what the owner says of it in the same reply finds it. Returns (files,
    proposed status by thing, joins)."""
    files, proposed, joins = [], {}, []
    for item in items:
        if not isinstance(item, dict):
            continue
        if why := check_suggestion(item, guides, g, rels):
            res["dropped"].append({"session": stem[:8], "line": item.get("line"), "why": why, "text": str(item.get("quote", ""))[:120]})
            continue
        words, day = guides[int(item["line"])]
        quote = verbatim.span(" ".join(str(item["quote"]).split()), words)
        base = {"date": day, "reported": day, "by": theory_mod.SUGGESTION, "source": f"said in session {stem[:8]} on {day}",
                "author": "engram-capture"}
        if isinstance(item.get("link"), dict):
            a, b, rel = (str(item["link"][k]) for k in ("from", "to", "rel"))
            g.edges.append(theory_mod.Edge("", a, b, rel, quote, by=theory_mod.SUGGESTION))
            joins.append(({**base, "title": f"{g.label(a)} {rel} {g.label(b)} ({theory_mod.SUGGESTED})", "kind": "link",
                           "about": [a, b], "from": a, "to": b, "family": "theory", "rel": rel, "since": day}, f"the guide: “{quote}”"))
            continue
        kind, tid, name = str(item["kind"]), str(item["id"]), " ".join(str(item["name"]).split())
        t = theory_mod.Thing(tid, kind, name, theory_mod.file_for(g, kind, tid), f"{name} ({theory_mod.SUGGESTED})", since=day,
                             by=theory_mod.SUGGESTION, quote=quote)
        g.things[tid], g.status[tid], g.word[tid] = t, ("proposed", day, ""), {"by": theory_mod.SUGGESTION}
        files.append((t.file, frontmatter.dump({"id": tid, "kind": kind, "short": name, "by": theory_mod.SUGGESTION, "quote": quote,
                                                "since": day}) + f"# {t.title}\n\nThe guide's words, on {day}: “{quote}”\n"))
        proposed[tid] = ({**base, "title": f"{t.title}: proposed", "kind": "status", "about": [tid], "status": "proposed"},
                         f"- the guide: “{quote}”\n")
    return files, proposed, joins


def owned(item: dict, said_on: str, words: str, g, note: str) -> tuple[str, str]:
    """A new thing of one of the record's own kinds the owner names (a checked `add`): its file, by him, named with his
    words as he typed them, with the session's note when it has one. The graph gains it."""
    add = item["add"]
    kind, tid = str(add["kind"]), str(add["id"])
    name = verbatim.span(" ".join(str(add["name"]).split()), words)
    g.things[tid] = theory_mod.Thing(tid, kind, name, theory_mod.file_for(g, kind, tid), name, since=said_on, by=config.owner_id())
    fm = {"id": tid, "kind": kind, "short": name, "by": config.owner_id(), "since": said_on, **({"note": note} if note else {})}
    return g.things[tid].file, frontmatter.dump(fm) + f"# {name}\n\n{config.owner()}'s words, on {said_on}: “{' '.join(str(item['quote']).split())}”\n"


SAYS = {"adopts": "provisional", "denies": "ruled out"}  # what he says of a suggestion -> its status; "agrees when
# asked" is kept on it; "doubts" and "asks" change nothing


def spoken(item: dict) -> tuple[dict | None, str]:
    """A theory item in the form that reports what the owner says of a guide's suggestion (`on`, `says`) as the item
    that does it: his own words for it adopt it, a denial rules it out, a yes when asked is kept on it (`agrees`); a
    doubt or a question changes nothing, whatever status the reply also gives. Any other item as it is."""
    if "says" not in item:
        return item, ""
    on, says = str(item.get("on") or ""), str(item.get("says") or "")
    rest = {k: v for k, v in item.items() if k not in ("on", "says", "status", "agrees")}
    if says in SAYS:
        return {**rest, "status": {"id": on, "to": SAYS[says]}}, ""
    if says == "agrees when asked":
        return {**rest, "agrees": on}, ""
    return None, f"{config.owner()} {says if says in ('doubts', 'asks') else 'says ' + repr(says)} of {on}: that changes nothing"


def adopting(item: dict, g) -> bool:
    """A status that would make a guide's suggestion still proposed the owner's own."""
    st = item.get("status") if isinstance(item.get("status"), dict) else {}
    return st.get("to") in ("provisional", "confirmed") and theory_mod.unanswered(g, str(st.get("id", "")))


def theory_entry(item: dict, said_on: str, stem: str, g) -> tuple[dict, str]:
    """A checked theory change as the store writes it: a status event on the theory (its status, its stage, or both),
    or a theory link (appended to links.jsonl by the store), by the owner, since the day he said it. On a guide's
    suggestion it keeps his words (`said`) and the question he answered, so whose it is can be shown beside the guide's."""
    who = f"{config.owner()}, agreeing to “{' '.join(item['answering'].split())}”" if item.get("answering") else config.owner()
    said = f"{who}: “{' '.join(str(item['quote']).split())}”"
    base = {"date": said_on, "reported": said_on, "by": config.owner_id(), "source": f"said in session {stem[:8]} on {said_on}",
            "author": "engram-capture"}
    if isinstance(item.get("status"), dict):
        tid, to, stage = item["status"]["id"], item["status"].get("to"), item["status"].get("stage")
        fm = {**base, "title": f"{g.label(tid)}: {', '.join(x for x in (to, stage) if x)}", "kind": "status", "about": [tid],
              **({"status": to} if to else {}), **({"stage": stage} if stage else {})}
        if g.things[tid].by == theory_mod.SUGGESTION:
            fm |= {"said": " ".join(str(item["quote"]).split()), **({"answering": " ".join(item["answering"].split())}
                                                                    if item.get("answering") else {})}
        return fm, f"- {said}\n"
    ln = item["link"]
    a, b, rel = ln["from"], ln["to"], ln["rel"]
    fm = {**base, "title": f"{g.label(a)} {rel} {g.label(b)}", "kind": "link", "about": [a, b], "from": a, "to": b,
          "family": "theory", "rel": rel, "strength": ln["strength"], "since": said_on}
    if ln.get("loop"):
        fm.update(loop=ln["loop"], step=max([e.step for e in g.edges if e.loop == ln["loop"]], default=0) + 1)
    return fm, f"{' '.join(str(ln['mechanism']).split())} ({said})"
