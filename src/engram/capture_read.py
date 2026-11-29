"""The filer's session reader (a stage of `capture`): a session's file, the owner's words in it and Claude's turns before them."""
import contextlib
import json
from datetime import datetime
from pathlib import Path

from engram import config, dates, summarize
from engram.sources import sessions

MAX_CHARS = 600_000  # a session longer than this is read from a little before where it was filed up to


def _parse(path: Path) -> sessions.Session:
    """The session, from its file, or once Claude Code has cleaned that up, from the daily copy's mirror of it
    (`summarize.load_session`)."""
    if (s := summarize.load_session(path)) is None:
        raise FileNotFoundError(f"{path.name} is gone from this box, and there's no second box to read its copy from")
    return s


def last_message(path: Path) -> datetime:
    """When the session's last message was written: the transcript's last timestamp, else the file's modified time."""
    with path.open("rb") as f:
        f.seek(0, 2)
        f.seek(max(0, f.tell() - 262144))
        tail = f.read().decode(errors="replace").splitlines()
    for line in reversed(tail):
        with contextlib.suppress(json.JSONDecodeError, ValueError, AttributeError, TypeError):
            ts = json.loads(line).get("timestamp")
            if ts:
                return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone()
    return datetime.fromtimestamp(path.stat().st_mtime).astimezone()


def _mine(s: sessions.Session, x: sessions.Exchange, me: str) -> list[tuple[int, str]]:
    """The owner's messages in an exchange, each with how many of Claude's replies came before it: what he asked, then
    what he sent while Claude worked. Text a skill, a program or another session wrote isn't his."""
    if x.meta or x.summary:
        return []
    who, words = summarize.speaker(s, x.asked, me)
    return ([(0, words)] if who == me else []) + [(k, q) for k, q in x.queued if summarize.speaker(s, q, me)[0] == me]


def owners(s: sessions.Session, after: int = 0) -> dict[int, str]:
    """line -> the owner's own words in each exchange past `after`, with what he sent while Claude worked. A short reply
    is his, since "yes" to "did you take 10mg?" can be a fact."""
    me, out = config.owner(), {}
    for x in s.exchanges:
        said = _mine(s, x, me) if x.line > after else []
        if said:
            out[x.line] = "\n\n".join(w for _, w in said)
    return out


RECENT = 5  # how many of Claude's turns back a plan the owner agrees to may have been laid out


def turn_before(s: sessions.Session, back: int = 1) -> dict[int, str]:
    """line -> Claude's turn just before the owner's words there, where the question he answered must be: all Claude's
    text since his previous message (a skill's turn, a summary or another speaker in between isn't his, so Claude's text
    after one still counts), and, as what he sent while Claude worked joins the line, this turn's text before the last of it.
    With `back`, that many of Claude's turns up to his words, oldest first: where a plan he agrees to may have been laid out."""
    me, out, since, past = config.owner(), {}, [], []
    for x in s.exchanges:
        said = _mine(s, x, me)
        if not said:
            since += x.replies
            continue
        k = said[-1][0]
        past.append("\n".join(since + x.replies[:k]))
        out[x.line] = "\n".join(past[-back:])
        since = x.replies[k:]
    return out


def conversation(s: sessions.Session, upto: int) -> str:
    turns = summarize.clean(s)
    text = summarize.render_turns(turns)
    if len(text) > MAX_CHARS:  # start a few turns before the new part
        i = next((n for n, t in enumerate(turns) if t.line > upto), len(turns))
        text = summarize.render_turns(turns[max(0, i - 4):])
    return text


def wrote(s: sessions.Session, root: Path) -> set[str]:
    """The record's files the session itself wrote or edited, by their path in the repo."""
    out = set()
    for x in s.exchanges:
        for r in x.ran:
            name, _, path = r.partition(": ")
            if name in ("Write", "Edit", "MultiEdit") and Path(path).is_absolute() and Path(path).is_relative_to(root):
                out.add(Path(path).relative_to(root).as_posix())
    return out


def forms(s: sessions.Session, root: Path) -> set[str]:
    """The documents the session saved that carry no written date (YYYY-MM or YYYY-MM-DD) anywhere, in their name or
    their text: a form filled in from his answers. Anything the advisor writes about a day (a visit brief, a log)
    carries one somewhere, though not in every section."""
    out = set()
    for rel in wrote(s, root):
        with contextlib.suppress(OSError):
            if not dates.FIND.search(f"{rel}\n{(root / rel).read_text(errors='replace')}"):
                out.add(rel)
    return out


def answered(s: sessions.Session) -> dict[int, str]:
    """line -> Claude's message just before each of the owner's: the context he was answering."""
    before, last = {}, ""
    for x in s.exchanges:
        before[x.line] = last
        last = x.replies[-1] if x.replies else last
    return before
