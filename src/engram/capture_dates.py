"""The filer's dates (a stage of `capture`): when a fact happened, read from the owner's words and the day he said them."""
import contextlib
import re
from datetime import date, datetime, timedelta

from engram import dates, periods, store, units, verbatim

DATEISH = re.compile(r"^(\d{4}-\d{1,2}(-\d{1,2})?|\d{1,2}[-/]\d{1,2}([-/]\d{2,4})?)$")
WORDS = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
         "ten": 10, "few": 3, "a few": 3}  # "a couple of" is a span of its own
_N = r"((?<![\d.,])\d+|a few|few|an?|one|two|three|four|five|six|seven|eight|nine|ten)"  # never the tail of "1.5"
_ABOUT = r"\b(?:(?:about|around|roughly|approximately|maybe)\s+)?"
_UNIT = r"(day|week|month|year)s?"
WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
HEDGE = re.compile(r"\b(about|around|roughly|approximately|maybe|or so|ish)\b|~", re.I)
MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
_MONTH = (r"\b(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sept?(?:ember)?|"
          r"oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\b\.?")
DATE_WORD = re.compile(r"\b(?:in|on|by|until|since|of|during|around|from|before|after|the)\s+$", re.I)  # before May, not the verb


def _count(word: str) -> int:
    return WORDS.get(word.lower(), 0) or int(word)


def _back(day: date, n: int, unit: str) -> date:
    """n days, weeks, calendar months or years before the day; a month before March 31 is February's last day."""
    if unit in ("day", "week"):
        return day - timedelta(days=n * (7 if unit == "week" else 1))
    y, m = divmod(day.year * 12 + day.month - 1 - n * (12 if unit == "year" else 1), 12)
    return date(y, m + 1, min(day.day, periods._month_end(y, m + 1).day))


def _half(day: date, unit: str) -> date:
    """Half a unit before the day: six months for a year, 15 days for a month, 4 for a week."""
    return _back(day, 6, "month") if unit == "year" else day - timedelta(days={"day": 0, "week": 4, "month": 15}[unit])


BOUND = re.compile(r"\d|\b(?:than|under|over|almost|nearly|within|least|most|between|through|thru|till|until|vs|versus|up to|if not|even|like|say|some|probably|perhaps)\b", re.I)


def _hours(m: re.Match, d: date) -> date | None:
    """N hours ago, a day or more back, when it's one plain count: the nearest day that many hours back, always an
    estimate, since the hour he spoke isn't known and a qualifier may sit where code doesn't look. With another number
    or a bound before it in its clause ("24 to 48", "less than 24", "24, maybe 48") it isn't one count, and is left to
    the old reading."""
    n, clause = int(m[1]), re.split(r"[.;:!?\n]", m.string[:m.start(1)])[-1]
    return d - timedelta(days=(n + 12) // 24) if n >= 24 and not BOUND.search(clause) else None


def _third(m: re.Match, day: date) -> tuple[date, date] | None:
    """Early, mid or late: days 1-10, 11-20 or 21 to the end of a month (the latest one begun by the day said, without
    its year); January to April, May to August or September to December of a year. A bare "late may" is mostly the verb:
    May without its year needs a word like "in" before it."""
    i = ("early", "mid", "late").index(m[1].lower())
    if m[4]:
        return date(int(m[4]), 4 * i + 1, 1), periods._month_end(int(m[4]), 4 * i + 4)
    mo = MONTHS.index(m[2].lower()[:3]) + 1
    if mo == 5 and not m[3] and not DATE_WORD.search(m.string[:m.start()]):
        return None
    y = int(m[3]) if m[3] else day.year - (date(day.year, mo, 10 * i + 1) > day)
    return date(y, mo, 10 * i + 1), date(y, mo, 10 * i + 10) if i < 2 else periods._month_end(y, mo)


def _either(m: re.Match, day: date) -> tuple[date, date]:
    """"two or three weeks ago", "a year or two ago": from the farther back to the nearer."""
    n = sorted((_count(m[1]), _count(m[3] or m[4])))
    unit = (m[2] or m[5]).lower()
    return _back(day, n[1], unit), _back(day, n[0], unit)


_SEASON = "|".join(periods.SEASONS)
# (pattern, the day or (first day, last day) from the match and the day said, estimated?); the ends come first, and a
# point inside a span already read ("three weeks ago" in "two or three weeks ago") isn't read again
RELATIVE = [
    (re.compile(rf"\b(?:(?:last|this|past)\s+(?:{_SEASON})|(?:{_SEASON})\s+(?:of\s+)?{periods.YEAR})\b", re.I),
     lambda m, d: periods._when(m[0], d), True),
    (re.compile(r"\b(early|mid|late)[\s-]+(?:" + _MONTH + r"(?:,?\s*(?:of\s+)?((?:19|20)\d\d))?|((?:19|20)\d\d)\b)", re.I),
     _third, True),
    (re.compile(_ABOUT + _N + r"\s+(?:" + _UNIT + r"\s+or\s+" + _N + r"(?:\s+(?:day|week|month|year)s?)?|or\s+" + _N +
                r"\s+" + _UNIT + r")\s+ago\b", re.I), _either, True),
    (re.compile(_ABOUT + r"(?:a\s+)?couple(?:\s+of)?\s+" + _UNIT + r"\s+ago\b", re.I),
     lambda m, d: (_back(d, 4, m[1].lower()), _back(d, 1, m[1].lower())), True),
    (re.compile(_ABOUT + r"(?:" + _N + r"\s+" + _UNIT + r"\s+and\s+a\s+half|(?<![\d.,])(\d+)\.5\s+" + _UNIT + r")\s+ago\b", re.I),
     lambda m, d: _half(_back(d, _count(m[1] or m[3]), (m[2] or m[4]).lower()), (m[2] or m[4]).lower()), True),
    (re.compile(r"\bhalf\s+an?\s+" + _UNIT + r"\s+ago\b", re.I), lambda m, d: _half(d, m[1].lower()), True),
    (re.compile(_ABOUT + r"(?<![\d.,])(\d+)\s+hours?\s+ago\b(?!\s+or\b)", re.I), _hours, True),
    (re.compile(r"\b(today|this morning|this afternoon|this evening|tonight|just now|\w+(?: or \w+)? (?:hour|minute)s?(?: or \w+)? ago)\b", re.I),
     lambda m, d: d, False),
    (re.compile(r"\b(day before yesterday)\b", re.I), lambda m, d: d - timedelta(days=2), False),
    (re.compile(r"\b(yesterday|last night)\b", re.I), lambda m, d: d - timedelta(days=1), False),
    (re.compile(_ABOUT + _N + r"\s+(day)s?\s+ago\b", re.I), lambda m, d: _back(d, _count(m[1]), "day"), None),
    (re.compile(_ABOUT + _N + r"\s+(week|month|year)s?\s+ago\b", re.I), lambda m, d: _back(d, _count(m[1]), m[2].lower()), True),
    (re.compile(r"\bsince (?:last )?(" + "|".join(WEEKDAYS) + r")\b", re.I),
     lambda m, d: d - timedelta(days=(d.weekday() - WEEKDAYS.index(m[1].lower())) % 7 or 7), False),
    (re.compile(r"\bthis week\b", re.I), lambda m, d: d - timedelta(days=d.weekday()), True),
    (re.compile(r"\blast week\b", re.I), lambda m, d: d - timedelta(days=7), True),
]


def relative_days(words: str, said_on: str | None) -> list[tuple[str, str, bool, str]]:
    """What a message's own date words name, counted back from the day it was sent: each phrase's first and last day
    (one day for a point), whether it's an estimate, and the phrase as he said it. "about 2 days ago" on 2026-09-23 is
    (2026-09-21, 2026-09-21, True, "about 2 days ago"); "since Monday", the latest Monday before; "last spring", "late
    September", "two or three weeks ago" and "a couple of weeks ago" (1 to 4 weeks back) are spans."""
    return _phrases(words, said_on)[0]


def _phrases(words: str, said_on: str | None) -> tuple[list[tuple[str, str, bool, str]], list[str]]:
    """`relative_days`, and the phrases that say when but name no day: further back than the calendar goes ("3000
    years ago")."""
    if not said_on or len(said_on) != 10 or not dates.valid(said_on):
        return [], []
    day = datetime.fromisoformat(said_on).date()
    out, taken, none = [], [], []
    for pat, when, est in RELATIVE:
        for m in pat.finditer(words):
            if any(a < m.end() and m.start() < b for a, b in taken):
                continue
            try:
                got = when(m, day)
            except (ValueError, OverflowError):  # no shorter reading of it ("hours ago" as today) dates it either
                taken.append(m.span())
                none.append(m[0])
                continue
            if got is None:
                continue
            taken.append(m.span())
            a, b = got if isinstance(got, tuple) else (got, got)
            hedged = est if est is not None else bool(HEDGE.search(words[max(0, m.start() - 12):m.end()])) or \
                m[1].lower() in ("few", "a few")
            out.append((a.isoformat(), b.isoformat(), bool(hedged), m[0]))
    return out, none


STRETCH = re.compile(r"\b(?P<the>(?:the|these|this)\s+)?(?P<w>past|last)\s+(?:(?:(?P<n>(?<![\d.,])\d+|a few|few|one|two|three|four|five|"
                     r"six|seven|eight|nine|ten)|(?P<couple>(?:a\s+)?couple(?:\s+of)?))\s+(?P<unit>day|week|month|year)s?|"
                     r"(?P<one>day|week|month|year))(?P<half>\s+and\s+a\s+half)?\b"
                     r"(?!\s+(?:of|before|after)\b|\s+or\s+(?:two|three|\d))", re.I)


def stretches(words: str, said_on: str | None) -> list[tuple[str, str, str]]:
    """The stretches up to the day said that words name ("the past week and a half", "the last 3 months", "past 2 days"):
    first day, last day, the phrase. "Last" needs its "the" (else it's mostly the verb: "didn't last a week"), and so
    does a stretch with no count ("past week 3 of the plan"); a plural with no count has no length, and a stretch of or
    beside something else ("the last two weeks of September", "the last week before the trip") isn't counted from today."""
    if not said_on or len(said_on) != 10 or not dates.valid(said_on):
        return []
    day, out = datetime.fromisoformat(said_on).date(), []
    for m in STRETCH.finditer(words):
        if not m["the"] and (m["w"].lower() == "last" or m["one"]):
            continue
        unit = (m["unit"] or m["one"]).lower()
        with contextlib.suppress(ValueError, OverflowError):  # "the past 3000 years" has no first day
            start = _back(day, 2 if m["couple"] else _count(m["n"]) if m["n"] else 1, unit)
            out.append(((_half(start, unit) if m["half"] else start).isoformat(), said_on, m[0]))
    return out


def dates_said(words: str, said_on: str | None) -> set[str]:
    """The days a message's date words can mean: the day it was sent, and the days "yesterday", "last night" or "3
    days ago" count back to, or a span's ends."""
    if not said_on or not dates.valid(said_on) or len(said_on) != 10:
        return set()
    return {said_on} | {d for a, b, *_ in relative_days(words, said_on) for d in (a, b)}


MONTH_DAY = re.compile(r"(?:" + _MONTH + r"\s+(\d{1,2})(?:st|nd|rd|th)?\b|\b(\d{1,2})(?:st|nd|rd|th)?\s+(?:of\s+)?" + _MONTH +
                       r")(?:,?\s+((?:19|20)\d\d)\b)?", re.I)
MONTH_NAME = re.compile(_MONTH, re.I)
DATE_TOKEN = re.compile(r"\b\d{1,4}(?:[-/]\d{1,2}){1,2}(?:[-/]\d{2,4})?\b")
PAST = re.compile(r"\b(last time|the time before|before that|the other day|previously|back then|used to|ago)\b", re.I)
WEEKDAY = re.compile(r"\b(" + "|".join(WEEKDAYS) + r")\b", re.I)
# an age, in explicit age context only (a bare "at 3" or "2-3" never is), its number ending the phrase ("when I was 12",
# "ages 12-14", "when I was twelve, I…", "in my teens"; never "when I was 5 minutes into the run")
AGES = {w: n for n, w in enumerate("zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen "
                                   "fifteen sixteen seventeen eighteen nineteen".split())}
TENS = {w: 10 * n for n, w in enumerate("twenty thirty forty fifty sixty seventy eighty ninety".split(), 2)}
_A = rf"(\d{{1,2}}|(?:{'|'.join(TENS)})(?:[- ](?:one|two|three|four|five|six|seven|eight|nine)\b)?|" + \
    "|".join(sorted(AGES, key=len, reverse=True)) + ")"  # "twenty-five" is one age
ROUGHLY = r"(?:about|around|roughly|maybe)\s+"  # "when I was about ten": a year either side, where the record keeps past events


def _age(rough: str = "") -> re.Pattern:
    return re.compile(r"\b(?:(?:when I was|at age|at the age of|aged|ages)\s+" + rough + _A + r"(?:\s*(?:-|–|to)\s*" + _A + r")?"
                      r"(?:\s+(?:years?|yrs?)\s+old)?|at " + _A + r"\s+(?:years?|yrs?)\s+old|in my teens|adolescence)"
                      r"(?=\s*(?:$|[^\w\s]|(?:and|but|or|so|then|when|while|because|i|we|my|he|she|it|they)\b))", re.I)


AGE, AGE_ROUGH = _age(), _age(f"(?:{ROUGHLY})?")


def month_days(words: str) -> list[tuple[int, int, int | None]]:
    """The days written by their month's name ("Oct 7", "the 7th of October", "Sept 3 2019"): month, day and the year
    when written. A bare "may" is the verb unless its year or a word like "on" or "since" comes with it ("I may 5 times")."""
    return [(MONTHS.index((m[1] or m[4]).lower()[:3]) + 1, int(m[2] or m[3]), m[5] and int(m[5])) for m in MONTH_DAY.finditer(words)
            if m[5] or (m[1] or m[4]).lower() != "may" or DATE_WORD.search(words[:m.start()])]


def written(value: str, words: str) -> bool:
    """Whether a day is written out in the words: "2026-10-07", "10/7", "Oct 7", "the 7th of October"."""
    when = date.fromisoformat(value)
    return any(_date_fits(t, {value}) for t in DATE_TOKEN.findall(words)) or \
        any((mo, n) == (when.month, when.day) and y in (None, when.year) for mo, n, y in month_days(words))


def written_days(words: str) -> list[tuple[str, str, bool, None]]:
    """The days written out with their year, as phrases with no words to keep: 2026-09-03, "Sept 3 2019"."""
    out = [m[0] for m in re.finditer(r"\b\d{4}-\d\d-\d\d\b", words)] + [f"{y}-{mo:02}-{n:02}" for mo, n, y in month_days(words) if y]
    return [(v, v, False, None) for v in out if dates.valid(v)]


def said_date(value: str, words: str, said_on: str | None) -> bool:
    """Whether a date rests on what was said: the day he said it, a day his relative words count back to ("yesterday",
    "3 days ago"), a weekday he named in the fortnight before, a day of a weekend he named, or a date written out ("2026-10-07", "10/7", "Oct 7");
    a month by its name, number or "this/last month"; a year by its digits or "this/last year"."""
    if not said_on or len(said_on) != 10 or not dates.valid(said_on) or not dates.valid(value) or value == "not-sure":
        return False
    day, low = date.fromisoformat(said_on), words.lower()
    if len(value) == 10:
        if value == said_on or any(a <= value <= b for a, b, *_ in relative_days(words, said_on)) or written(value, words):
            return True
        when = date.fromisoformat(value)
        back = (day - when).days
        return 0 < back <= 14 and any(WEEKDAYS.index(w.lower()) == when.weekday() for w in WEEKDAY.findall(words)) or \
            0 < back <= 13 and when.weekday() >= 5 and "weekend" in low
    if len(value) == 7:
        y, m = int(value[:4]), int(value[5:])
        last = day.replace(day=1) - timedelta(days=1)
        named = {MONTHS.index(x.lower()[:3]) + 1 for x in MONTH_NAME.findall(words) if x.lower() != "may"}
        if re.search(r"\b(in|since|of|early|mid|late|last|this) may\b", low):  # bare "may" is mostly the verb
            named.add(5)
        named = named if y in (day.year, day.year - 1) and (y, m) <= (day.year, day.month) and \
            (y == day.year or m > day.month) else set()  # "October" is the latest October up to now
        return value in words or m in named or ("this month" in low and (y, m) == (day.year, day.month)) or \
            ("last month" in low and (y, m) == (last.year, last.month))
    return value in words or ("this year" in low and int(value) == day.year) or \
        ("last year" in low and int(value) == day.year - 1)


def landmarks(st: store.Store) -> dict[str, str]:
    """Each landmark's date (slug → date), from the firm entries (a date, no `approx`, no ends) that head their chains:
    neither revised nor superseded. A restated date inside the other's span agrees, and the finer wins; two dates
    that don't agree give no date."""
    out, gone = {}, units.corrected(st)
    for e in st.events():
        d = str(e.date)
        if not (slug := e.fm.get("landmark")) or e.id in gone or e.fm.get("approx") or e.fm.get("range_to") or \
                not (y := periods.span(d)) or (old := out.get(slug, d)) is None:
            continue
        x = periods.span(old)
        out[slug] = d if x[0] <= y[0] and y[1] <= x[1] else old if y[0] <= x[0] and x[1] <= y[1] else None
    return {k: v for k, v in out.items() if v}


def full_date(fact: dict, said_on: str, words: str | None = None, marks: dict | None = None,
              rough: bool = False) -> tuple[str, bool, dict]:
    """The fact's date, whether it's an estimate, and what code read of how he said it (`as_said`, and a span's
    `range_from` and `range_to`). Code's reading of his quote wins: one phrase it reads ("yesterday", "about six months
    ago", "last spring", "two or three weeks ago", or a day written with its year) gives the date, or a span's first day,
    whatever the model gave; with two or more, the model's date must fall in one, and a not-sure one stays not sure. A day
    written without its year counts as one of them, but only confirms the model's date. The model's
    text is read when the quote holds none, but only his quote gives `as_said`. Else,
    given what he said (`words`: his message and what he was answering), a date that doesn't rest on it narrows to the
    month or year that does, else "never-said": the model counted a day he never gave (a "last time" or an "ago" code
    can't count placed on a date, on the day he said it, or left not sure). Where the reply gives the fact's own when
    as a stretch up to the day he said it (`as_said`, word for word in his message: "the past week and a half"), and its
    date is a day or month he never gave that lies wholly inside that stretch, the fact is filed as the stretch
    (`stretches`), the shortest that holds the date, never as the model's point in it. A day, month or year he did
    give stands, a fact tied to a landmark keeps the landmark's rules, and a stretch his message names that the reply
    doesn't give as this fact's when doesn't date it. An age ("when I was 12") the model's date
    doesn't rest on runs from that birthday (`marks`, the landmarks' dates: its `birth`) to the day before the next one
    past it; without a birth date, or before that birthday, it's never-said, its words kept. With `rough` (a record
    that creates past events), "about ten" runs from his ninth birthday to the day before his twelfth; else a rough
    age isn't one."""
    date, approx = str(fact.get("date") or "not-sure"), fact.get("approx") in (True, "true", "yes")
    if not dates.valid(date):
        date = "not-sure"
    quote, s = str(fact.get("quote", "")), periods.span(date)
    found, none = _phrases(quote, said_on)
    found += written_days(quote)
    if not (mine := bool(found or none)):
        found, none = _phrases(str(fact.get("text") or ""), said_on)
    n = len(found) + len(none) + sum(not y for *_, y in month_days(quote))  # a day without its year only confirms the model's
    fits = [f for f in found if n == 1 or s and s[0].isoformat() <= f[1] and f[0] <= s[1].isoformat()]
    if fits:
        a, b, hedged, said = fits[0]
        return a, approx or hedged or a < b, ({"as_said": said} if mine and said else {}) | \
            ({"range_from": a, "range_to": b} if a < b else {})
    if n > 1 and date == "not-sure":
        return "never-said", False, {}  # his words say when, more than one way, and the model didn't pick
    if (m := (AGE_ROUGH if rough else AGE).search(quote)) and not (date != said_on and said_date(date, quote, said_on)):
        if not (born := periods.span((marks or {}).get("birth"))):
            return "never-said", False, {"as_said": m[0]}
        n = [int(x) if x.isdigit() else sum((AGES | TENS)[w] for w in re.split(r"[- ]", x.lower()))
             for x in (m[1] or m[3], m[2] or m[1] or m[3]) if x]
        lo, hi = sorted(n) or (12, 18)  # teens: his 12 to 18
        if re.search(ROUGHLY, m[0], re.I):
            lo, hi = lo - 1, hi + 1
        a, b = _back(born[0], -lo, "year").isoformat(), (_back(born[1], -hi - 1, "year") - timedelta(days=1)).isoformat()
        if a > said_on:  # not yet that old: not an age
            return "never-said", False, {"as_said": m[0]}
        return a, True, {"as_said": m[0], "range_from": a, "range_to": b}
    if words is not None and date in (said_on, "not-sure") and PAST.search(quote) and not found:
        return "never-said", False, {}  # a "last time" never happened the day he said it
    if words is not None and len(date) in (7, 10) and not fact.get("landmark") and \
            not any(said_date(x, words, said_on) for x in {date, date[:7], date[:4]}):
        his = str(fact.get("as_said") or "")  # the fact's own when, as the reply gives it: his words, or it gives no date
        if his and verbatim.found(his, words.removesuffix(str(fact.get("answering") or ""))):
            if holds := [x for x in stretches(his, said_on) if x[0] <= s[0].isoformat() and s[1].isoformat() <= x[1]]:
                a, b, _ = max(holds)  # every stretch ends the day said, so the latest start is the shortest
                return a, True, {"range_from": a, "range_to": b, "as_said": his}
    if words is None or date == "not-sure" or said_date(date, words, said_on):
        return date, approx, {}
    for part in (date[:7], date[:4]):
        if len(part) < len(date) and said_date(part, words, said_on):
            return part, approx, {}
    return "never-said", False, {}


def _date_fits(token: str, days: set[str]) -> bool:
    """A date in the fact (2026-09-22, 09-22, 9/22) that names one of the days."""
    if not DATEISH.match(token):
        return False
    parts = [int(x) for x in re.split(r"[-/]", token)]
    for d in days:
        y, m, dd = (int(x) for x in d.split("-"))
        if parts in ([y, m, dd], [y, m], [m, dd], [m, dd, y], [m, dd, y % 100]):
            return True
    return False
