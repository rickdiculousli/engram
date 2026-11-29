"""Work the hourly job pays for item by item, set aside once it has failed twice on the same input (docs/technical.md,
"Set aside"): a session the filer or its summary can't get through, a record whose summary doesn't come back, a record
the linking job's read of can't be read, an item a compiled wiki can't compile. An item set aside isn't tried, nor paid for, again until its input changes (the
session grows, the record's text changes) or `engram capture retry` brings every one back; `engram capture status` and
`engram health` say how many there are, with their errors. Each job says what counts as a failed try of its own, and
a try that goes through starts the count over: only failures in a row set an item aside."""
import contextlib
import sqlite3
from datetime import datetime

from engram.paths import data_path

TRIES = 2  # failed tries on one input before an item is set aside
RETRY = "engram capture retry"
MIRROR = "mirror"  # not a failure: a session gone from this box whose copy the second box doesn't have, by its id,
# kept so it isn't fetched again; never shown as set aside nor brought back by `retry`, the box's answer being the same
EMPTY = "empty"  # nor this: a session gone from this box whose summary plan was empty, by its id, read by the summaries
# alone so it isn't fetched for its summary again; the filer may still owe it a read
KEPT = (MIRROR, EMPTY)


def _db() -> sqlite3.Connection:
    c = sqlite3.connect(data_path("parked.sqlite"), timeout=30)
    c.execute("CREATE TABLE IF NOT EXISTS item (job TEXT NOT NULL, item TEXT NOT NULL, input TEXT NOT NULL, "
              "tries INTEGER NOT NULL, error TEXT NOT NULL, at TEXT NOT NULL, PRIMARY KEY (job, item))")
    return c


def held(job: str, inputs: dict[str, str], every: str | None = None) -> set[str]:
    """Of these items, each with its input as it is now, the ones `job` has set aside on that same input. One whose
    input has changed since comes back, its count started over. With `every`, the prefix of items `inputs` lists all
    of, one under it that's missing (its record deleted, renamed or too short now) is dropped."""
    with contextlib.closing(_db()) as c, c:
        rows = c.execute("SELECT item, input, tries FROM item WHERE job = ?", (job,)).fetchall()
        c.executemany("DELETE FROM item WHERE job = ? AND item = ?",
                      [(job, i) for i, was, _ in rows if inputs.get(i, was) != was
                       or every is not None and i.startswith(every) and i not in inputs])
    return {i for i, was, n in rows if inputs.get(i) == was and n >= TRIES}


def aside(*jobs: str) -> set[str]:
    """The items these jobs have set aside, whatever their input now: for what can't change or be read without a cost,
    like a session gone from this box."""
    if not data_path("parked.sqlite").exists():
        return set()
    with contextlib.closing(_db()) as c:
        return {i for (i,) in c.execute(f"SELECT item FROM item WHERE tries >= ? AND job IN ({', '.join('?' * len(jobs))})",
                                        (TRIES, *jobs))}


def failed(job: str, inputs: dict[str, str], error: str, tries: int = 1) -> set[str]:
    """Count `tries` failed tries at each of these items on its input (a new input starts its count over), keeping the
    latest error; the ones set aside now."""
    at = datetime.now().astimezone().isoformat(timespec="seconds")
    with contextlib.closing(_db()) as c, c:
        had = {i: (was, n) for i, was, n in c.execute("SELECT item, input, tries FROM item WHERE job = ?", (job,))}
        counts = {i: (had[i][1] if had.get(i, ("", 0))[0] == x else 0) + tries for i, x in inputs.items()}
        c.executemany("INSERT OR REPLACE INTO item VALUES (?, ?, ?, ?, ?, ?)",
                      [(job, i, inputs[i], n, " ".join(error.split())[:300], at) for i, n in counts.items()])
    return {i for i, n in counts.items() if n >= TRIES}


def clear(job: str, items) -> None:
    """These items start their counts over: they went through, or the owner asked for them again."""
    if (items := list(items)) and data_path("parked.sqlite").exists():
        with contextlib.closing(_db()) as c, c:
            c.executemany("DELETE FROM item WHERE job = ? AND item = ?", [(job, i) for i in items])


def no_copy(session: str, error: str):
    """The second box has no copy of this session gone from this box: kept, so neither the filer nor its summary
    fetches it again."""
    failed(MIRROR, {session: "gone"}, error, tries=TRIES)


def parked() -> list[dict]:
    """Every item set aside, oldest first: its job, item and latest error."""
    if not data_path("parked.sqlite").exists():
        return []
    with contextlib.closing(_db()) as c:
        return [{"job": j, "item": i, "error": e} for j, i, e in
                c.execute("SELECT job, item, error FROM item WHERE tries >= ? AND job NOT IN (?, ?) ORDER BY at, job, item",
                          (TRIES, *KEPT))]


def line() -> str:
    """What's set aside, in one line naming the command that brings it back; empty when nothing is."""
    if not (got := parked()):
        return ""
    shown = "; ".join(f"{p['job']} {p['item']}: {p['error'][:120]}" for p in got[:3]) + ("; …" if len(got) > 3 else "")
    return f"set aside after failing twice: {len(got)} ({shown}); `{RETRY}` tries them again"


def retry() -> int:
    """Every item comes back for the next run to try, its count started over; how many were set aside."""
    n = len(parked())
    with contextlib.closing(_db()) as c, c:
        c.execute("DELETE FROM item WHERE job NOT IN (?, ?)", KEPT)
    return n
