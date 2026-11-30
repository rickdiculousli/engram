"""Inner work's session notes and stated beliefs (docs/technical.md, "Notes" and "Stated beliefs"): a chat filed
session by session, each working session saved as a note (`[notes]` and the pack's `note` words), what the owner says
about himself kept as a trail (`[beliefs]` and its `stated` words) with `engram theory trail` and `regroup`, and where
the last session stopped at a chat's start."""
import contextlib
import dataclasses
import json
import re
import sys
from pathlib import Path

from engram import capture, config, plugin, store, timeline, verbatim
from engram.capture import SHORT, _now, db
from engram.capture_read import owners, turn_before
from engram.plugins.inner_work import beliefs, notes
from engram.sources import sessions

NOTE_TRIES = 2  # a refused note is asked for once more, the next run; then the session is summarized instead


def records(repo: Path | None):
    """The notes folder and its notes, or None for a repo that keeps none."""
    return (f, notes.read(repo)) if repo and (f := notes.folder(repo)) else None


def file_chat(domain: str, root: Path, path: Path, p, s, upto: int, res: dict, file):
    """In a repo with notes, each session of the chat (`notes.parts`) is its own call, in order, and one whose note is
    refused the first time holds the mark before it, as does any while the theory has a page that doesn't read, or the
    chat an earlier note on disk that doesn't read; a refile waits whole, the mark where it is, while a session it would
    read has such a note. None where the repo keeps no notes: core files the chat whole."""
    cfg, gap = notes.settings(root, p.prompts.get("note", "")), sessions.pause(root)
    if not (cfg and gap):
        return None
    size = s.size
    again = not upto  # a refile cleared the mark: a session with a note is read again beside it, for what was missed
    split = [(part, {l: w for l, w in owners(s, upto).items() if part.first <= l <= part.last}, notes.noted(root, path.stem, part))
             for part in notes.parts(s, gap)]
    unread = notes.unread(root, path.stem, [part for part, _, _ in split])  # never asked for again, nor written over

    def waits(first: int, rel: str, then: str):
        res["dropped"].append({"session": path.stem[:8], "line": first, "text": "the session's note",
                               "why": f"the chat's note {rel} doesn't read or isn't taken as its session's: {then}"})
    if again and (due := [part.first for part, later, _ in split if later and part.first in unread]):
        for first in due:  # the whole refile waits: a part read first would move the mark, which ends the refile
            waits(first, unread[first], "the refile waits until it's mended")
        res["mark"] = (domain, path, upto, 0)
        return res
    for part, later, have in split:  # each session its own call, its note written once
        if later and part.first in unread:  # filed once, its note there: passed over
            waits(part.first, unread[part.first], "mend it and refile")
        elif later and (before := [rel for first, rel in unread.items() if first < part.first]):
            waits(part.first, before[-1], "this session waits until it's mended, so its note follows it")
            res["mark"] = (domain, path, upto, 0)
            return res
        if not later or (have and not again) or part.first in unread:  # a session saved once: a rewritten chat keeps its note
            upto = max([upto, *later])
            continue
        one = dataclasses.replace(s, exchanges=part.exchanges)
        if file(one, upto, later, (part, cfg, have)):
            res["mark"] = (domain, path, upto, 0)  # its note is asked for again next run, and nothing after it before then
            return res
        upto = max(later)
    res["mark"] = (domain, path, upto, size)
    return res


class Filing:
    """What inner work adds to one call of the filer: his stated beliefs, and for a session of a repo with notes, its
    note. `session` is what `file_chat` handed the call: the session's part, the note settings and its note on disk."""

    def __init__(self, root: Path, p, session):
        self.root, self.p, self.session = root, p, session
        self.bel = beliefs.settings(root) if p.prompts.get("stated") else None  # what he says about himself, kept as a trail
        self.theory = self.asks = bool(self.bel)  # the graph read for it; a short yes kept as the question and the yes
        self.occurrences = {self.bel.kind} if self.bel else set()  # each statement is one more time he said it
        self.files = []  # a belief a statement of his named

    def words(self, st, g) -> str:
        bel = self.bel
        return config.voice(self.p.prompts["stated"]).format(kind=bel.kind, beliefs=beliefs.block(st, g, bel)) if bel else ""

    def tail(self) -> str:
        if not self.session:
            return ""
        part, cfg, _ = self.session
        return notes.prompt(cfg, part, notes.recent(self.root))

    def fact(self, f: dict, line: int, later: dict, turns: dict, when: dict, g, res: dict, stem: str):
        """The fact as it's filed, with what its front matter and placement take: a stated belief's words, the guide's
        turn before them and the chat, and the beliefs it expresses."""
        bel, p, root, context = self.bel, self.p, self.root, " ".join(turns.get(line, "").split())
        if not (bel and f.get("kind") == bel.kind):
            return f, {}, {}
        if len(" ".join(str(f.get("quote", "")).split()).split()) < SHORT and context:  # a short reply: the guide's words
            res["dropped"].append({"session": stem[:8], "line": line, "text": str(f.get("text") or "")[:120],
                                   "why": f"a reply of under {SHORT} words is kept as the question and the reply, never as a "
                                          f"{bel.kind} in {config.owner()}'s voice"})
            return {**f, "kind": p.kinds[0] if p.kinds else "observation"}, {}, {}
        said = verbatim.span(" ".join(str(f["quote"]).split()), later[line])
        believed, whys = beliefs.check(f, g, bel, said, when[line], root, self.files)
        res["dropped"] += [{"session": stem[:8], "line": line, "why": w, "text": str(f.get("text") or "")[:120]} for w in whys]
        # his words as he typed them, the guide's message before, the chat
        return f, {"said": said, "context": context, "chat": stem}, {"beliefs": believed} if believed else {}

    def beside(self, path: Path, s, parsed: dict, st, when: dict, res: dict, dry_run: bool, made: set, entries: list,
               lines: list, places: list, cur):
        """The session's note beside its facts: (hold the session for one more try, the note's id, the note to write,
        and the facts left once what the note states is taken out, each beside it carrying its id)."""
        if not self.session:
            return False, "", None, entries, lines, places
        part, cfg, have = self.session
        root, bel = self.root, self.bel
        if have:  # read again beside the note it has, which is never rewritten
            note, hold = {"fm": have["fm"], "sections": {"": notes.cited(have)}, "path": have["path"]}, False
        else:
            note, hold = _note(root, path, s, parsed, part, cfg, st, when, res, dry_run, made)
        if hold:
            return True, "", None, entries, lines, places
        if note:  # what the note states isn't filed again; what's filed beside it is shown under it
            cited = [(l.at, " ".join(l.quote.lower().split())) for ls in note["sections"].values() for l in ls if l.who == "owner"]
            own = {cur.entity_kind, bel.kind if bel else None} - {None, ""}  # a practice's change, a stated belief: kept beside it

            def stated(i: int) -> bool:  # its words are the note's: a long message holds more than the sentence a note quotes
                q = places[i][1].lower()
                return entries[i][0]["kind"] not in own and any(at == lines[i] and (q in c or c in q) for at, c in cited)
            keep = [i for i in range(len(entries)) if not stated(i)]
            for i in [i for i in range(len(entries)) if i not in keep]:
                res["dropped"].append({"session": path.stem[:8], "line": lines[i], "why": f"in the note {note['fm']['id']}",
                                       "text": entries[i][0]["title"]})
            if not have:
                on = [a for i, (fm, _) in enumerate(entries) if i not in keep for a in fm["about"]]
                note["fm"]["about"] = list(dict.fromkeys(note["fm"]["about"] + on))  # on the threads of what it states
                note["text"] = notes.render(note["fm"], note["sections"], cfg)
            entries, lines, places = [entries[i] for i in keep], [lines[i] for i in keep], [places[i] for i in keep]
            for fm, _ in entries:
                fm["note"] = note["fm"]["id"]
        return False, note["fm"]["id"] if note else "", None if have else note, entries, lines, places


def filing(root: Path, p, session):
    return Filing(root, p, session) if session or (p.prompts.get("stated") and beliefs.settings(root)) else None


def _note(root: Path, path: Path, s: sessions.Session, parsed: dict, part: "notes.Part", cfg: "notes.Settings",
          st: store.Store, when: dict, res: dict, dry_run: bool, made: set[str] = frozenset()) -> tuple[dict | None, bool]:
    """The session's note from the reply, checked (`notes.check`), and whether to hold the session for one more try:
    (the note, False); (None, True) the first time a note is refused; else (None, False), as for a session that
    wasn't a working one."""
    if parsed.get("working") is not True:
        return None, False
    given = parsed.get("note") if isinstance(parsed.get("note"), dict) else {}
    sections, left, refused = notes.check(given, part, cfg, owners(s), turn_before(s))
    for at, why in left:
        res["dropped"].append({"session": path.stem[:8], "line": at, "why": why, "text": "a line of the note"})
    if refused:
        with contextlib.closing(db()) as c, c:
            tries = 1 + (c.execute("SELECT refused FROM note WHERE session = ? AND start = ?", (path.stem, part.start)).fetchone() or (0,))[0]
            if not dry_run:
                c.execute("INSERT OR REPLACE INTO note VALUES (?, ?, ?, ?)", (path.stem, part.start, tries, _now().isoformat(timespec="seconds")))
        again = tries < NOTE_TRIES and not dry_run
        res["dropped"].append({"session": path.stem[:8], "line": refused[0], "text": "the session's note",
                               "why": f"note refused: {refused[1]}; " + ("asked for again next run" if again else "summarized instead")})
        return None, again
    same = [n for n in notes.read(root) if n["fm"].get("chat") == path.stem and notes.first_line(n) < part.first]
    follows, named = same[-1]["fm"]["id"] if same else "", str(given.get("follows") or "")
    continues = named if named != follows and named in {n["fm"]["id"] for n in notes.recent(root)} else ""
    known = {a for e in st.events() for a in e.about} | made  # and the threads this session started
    nid, day = notes.note_id(path.stem, part), when.get(part.exchanges[0].line) or _now().date().isoformat()
    fm = {"id": nid, "title": f"{config.owner()}'s session on {day}", "date": day, "kind": "note", "chat": path.stem,
          "start": part.start, "lines": [part.first, part.last], "follows": follows,
          **({"continues": continues} if continues else {}),
          "about": [a for a in given.get("about") or [] if isinstance(a, str) and a in known],
          "source": f"said in session {path.stem[:8]} on {day}", "author": "engram-capture",
          "recorded": _now().isoformat(timespec="seconds")}
    return {"fm": fm, "sections": sections, "path": notes.note_path(cfg.folder, nid)}, False


def links(eid: str, fm: dict, where: dict, st) -> list:
    if where.get("beliefs"):  # a stated belief: each belief it expresses
        return beliefs.links(eid, fm, where["beliefs"], beliefs.settings(st.root), st.root)
    return []


def held(repo: Path, s) -> set[int] | None:
    """The lines of a chat its notes hold, which its summary leaves out since the note stands for them; None while a note
    of its chat on disk doesn't read, so its lines aren't paid for meanwhile."""
    if (gap := sessions.pause(repo)) and notes.unread(repo, s.stem, notes.parts(s, gap)):
        return None
    return notes.held(repo, s.stem)


def last_chat(root: Path, current: str) -> Path | None:
    """The repo's most recent chat file but the one starting (or resuming, or being compacted), by when it was last
    written, read off the folder alone; an excluded chat is never it. None when that one is no session of the owner's
    in the repo: one started elsewhere (a sibling folder named like it, `sessions.started_in`), an agent's
    (`sessions.by_agent`, a delegate's or an executor's in the repo or a worktree of it) or one the sessions state
    skips. Why not the one before it: chat start reads one chat file at most."""
    if not sessions.ROOT.is_dir():
        return None
    name = re.compile(rf"-{re.escape(sessions._dashed(root.name))}(-|$)")
    skip = [current, *config.record(root).sessions.exclude]
    chats = [p for d in sessions.ROOT.iterdir() if d.is_dir() and name.search(d.name) for p in d.glob("*.jsonl")
             if p.stem != current and not any(x and p.stem.startswith(x) for x in skip)]
    p = max(chats, key=lambda p: p.stat().st_mtime_ns, default=None)
    if p is None:
        return None
    with contextlib.closing(sessions._state()) as st:
        skipped = (st.execute("SELECT domain FROM file WHERE path = ?", (str(p),)).fetchone() or ("",))[0] == "skipped"
    s = sessions.parse(p, sessions.ROOT)
    return None if skipped or sessions.by_agent(s) or not sessions.started_in(s, root) else p


def last_session(root: Path, current: str) -> list[str]:
    """What a chat starts with in a repo with notes: where the last session stopped (`notes.stopped`), and, when the
    latest chat isn't filed yet, one line saying so with the command that prints it. Only data on this box is read, and
    of the chat files only that latest one."""
    if not notes.stopping(root):
        return []
    out = [t] if (t := notes.stopped(root, store.Store(root).events())) else []
    if (p := last_chat(root, current)) is not None:
        with contextlib.closing(capture.db()) as c:
            filed = (c.execute("SELECT bytes FROM filed WHERE session = ?", (p.stem,)).fetchone() or (0,))[0]
        if p.stat().st_size > filed:
            at = capture.last_message(p)
            out.append(f"The last session ({p.stem}, last message {at:%Y-%m-%d %H:%M}) isn't saved yet: "
                       f"`engram session {p.stem}` prints it.")
    return out


def area_health(d: str, dom) -> list[tuple[str, bool]]:
    if dom.repo and (odd := notes.untaken(dom.repo)):
        return [(f"{d}: notes no session takes as its own (no id, or its chat or start edited), so their chats wait: "
                 f"{', '.join(odd[:5])}", True)]
    return []


def trail(a, d: str, repo: Path):
    from engram.cli import _room
    if not a.target:
        sys.exit("engram: theory trail needs a belief, as belief/<name>")
    print(timeline.render(*beliefs.fit(d, a.target, _room(), skip=a.skip or 0)))


def regroup(a, d: str, repo: Path):
    print(json.dumps(beliefs.regroup(d, repo, dry_run=a.dry_run), ensure_ascii=False))


PLUGIN = plugin.Plugin("inner work", {"file_chat": file_chat, "filing": filing, "links": links, "records": records,
                                      "held": held, "start": last_session, "area_health": area_health,
                                      "theory": lambda: {"trail": trail, "regroup": regroup}},
                       prompts=frozenset({"note", "stated", "regroup"}))
