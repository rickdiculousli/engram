"""The filer's word-for-word and number checks (a stage of `capture`): a fact is filed only from the owner's own words."""
import re

from engram import config, dates, verbatim
from engram.capture_dates import AGES, TENS, _date_fits, dates_said


def _his(item: dict, later: dict[int, str], turns: dict[int, str]) -> str | None:
    """Why an item isn't in the owner's own new words, or None: its quote in one of his messages past the mark, word for word,
    and the question he answered (or the proposal he agreed to) in Claude's turn just before his words (`turn_before`)."""
    try:
        line = int(item.get("line"))
    except (TypeError, ValueError):
        line = None
    words = later.get(line)
    quote, asked = str(item.get("quote", "")), str(item.get("answering") or "")
    if words is None:
        return f"not one of {config.owner()}'s new messages"
    if not quote.strip() or not verbatim.found(quote, words):
        return f"quote not in {config.owner()}'s words"
    if asked and not verbatim.found(asked, turns.get(line, "")):
        return "question not in Claude's words"
    return None


SPELLED = re.compile(rf"\b(?:({'|'.join(TENS)})(?:[- ]({'|'.join(list(AGES)[1:10])}))?|"
                     rf"({'|'.join(sorted((w for w in AGES if w != 'one'), key=len, reverse=True))})|(twice))\b"
                     r"(?!\s+(?:hundred|thousand|million|billion|point)\b)", re.I)


def spelled(words: str) -> set[str]:
    """The numbers words spell out, as digits: "two weeks" holds 2, "twenty-five" 25, "twice" 2. Never "one", which is
    mostly a pronoun ("no one told me"), nor the first word of a larger number ("two hundred")."""
    return {str(TENS[m[1].lower()] + (AGES[m[2].lower()] if m[2] else 0) if m[1] else AGES[m[3].lower()] if m[3] else 2)
            for m in SPELLED.finditer(words)}


NAMED = re.compile(r"[A-Za-z][A-Za-z-]*$")  # the letters a number is glued to: B12, CO2, US-1000
WHEN = {"early", "mid", "late", "pre", "post", "week", "day", "month", "year", "q", "h", "fy", "x"}  # mid-2024, week-6, Q3, q6h, x2
YEAR = re.compile(r"(?:19|20)\d\d")


def check(fact: dict, later: dict[int, str], turns: dict[int, str], said_on: str | None = None, his: str = "",
          recent: dict[int, str] | None = None) -> str | None:
    """Why a fact can't be filed as the owner's, or None. A fact is filed only from the owner's own words: its quote
    found word for word in his messages after the filed-up-to point, and every number in it in his words or the question
    he answered, found in Claude's turn just before his; a date may also be the day he said it or follow from his words
    ("yesterday", "3 days ago"). A number counts by its value: "2,000" is his "2000", and "2" his "two". One glued to
    letters before it (B12, CO2, US-1000) is part of a name: it counts when that whole name is in the question he
    answered or anywhere in his own messages of the session (`his`), since he names a thing once and says "it" after.
    A when or a how-often written that way (mid-2024, week-6, Q3, q6h, x2), or any year, is no name: said of one
    thing earlier, it would date or dose another. A plan or decision is his to adopt from Claude: given `recent`
    (Claude's last few turns before his words, which the caller passes for those kinds only), its numbers may also be
    ones Claude gave there, since "that's the plan" comes some turns after the plan was laid out and adopts its
    amounts. Any other kind keeps to his words and the question: an "ok" after Claude's analysis doesn't make its
    figures his. At most 40 words."""
    why = _his(fact, later, turns)
    if why:
        return why
    words, asked, text = later[int(fact["line"])], str(fact.get("answering") or ""), str(fact.get("text") or "")
    if not text.strip():
        return "missing text or quote"
    if len(text.split()) > 40:
        return "over 40 words"
    mine = "\n".join([words, asked])
    context, days, his = dates.numbers(mine) | spelled(mine), dates_said(words, said_on), f"{his}\n{asked}".lower()
    if recent is not None:
        context |= dates.numbers(recent.get(int(fact["line"]), ""))
    for m in dates.NUMBER.finditer(text):
        name = NAMED.search(text[:m.start()])
        named = name and not YEAR.fullmatch(m[0]) and not WHEN & set(name[0].lower().split("-")) and \
            re.search(rf"(?<![a-z0-9]){re.escape((name[0] + m[0]).lower())}(?![0-9])", his)
        if dates.plain(m[0]) not in context and not _date_fits(m[0], days) and not named:
            return f"number {m[0]} not in the record"
    return None
