"""Two- or three-line summaries of long records, for the timeline's milestones and direct matches (.engram/README.md:
summaries for milestones and direct matches; every other record is a headline, and the full text is one call away).

Opus at low effort reads about 20 records per call. Each summary sentence comes with a quote copied from the record,
and code checks it: the quote must be in the record word for word, every number in the sentence must be in the record,
and a sentence fails if it's over 40 words. A failing sentence is dropped, never kept. Summaries are cached by the
record's text, so an unchanged record isn't summarized twice; the cache lives in the data folder, never in a repo."""
import hashlib
import json
import os

from engram import config, dates, llm, pack, parking, verbatim
from engram.index import open_index
from engram.paths import data_path, index_path

MODEL, EFFORT, BATCH = "claude-opus-5-5", "low", 20
LONG = 600  # characters; a shorter record is cheaper to open whole than to summarize
JOB = "record summary"  # its job in `parking`: a record, by its area and ref, on its text
SYSTEM = "You summarize sections of a person's record for a reader who will open the full record when needed."  # unless
# the domain's pack says what kind of record (`recsum_system`)
PROMPT = """Summarize each record below in one to three short sentences: what happened or what it says, and what came of it.

Rules:
- Use only what the record says. No outside knowledge, no guesses, no advice.
- Keep who said it when the record says (a clinician, {owner}, an analysis worked out with Claude).
- Every number, dose, date or test value you mention must appear in the record exactly as written.
- After each sentence, give a quote: a short phrase (at most 15 words) copied exactly from the record that supports it.
- At most 40 words per sentence.

Reply with JSON only: {{"summaries": [{{"id": "<id>", "sentences": [{{"text": "...", "quote": "..."}}]}}]}}

{records}"""


def check(sentence: dict, body: str) -> str | None:
    """Why a summary sentence fails, or None."""
    text, quote = sentence.get("text", ""), sentence.get("quote", "")
    if not text or not quote:
        return "missing text or quote"
    if not verbatim.found(quote, body):
        return "quote not in the record"
    if len(text.split()) > 40:
        return "over 40 words"
    have = dates.numbers(body)
    for n in dates.NUMBER.findall(text):
        if dates.plain(n) not in have:
            return f"number {n} not in the record"
    return None


def _cache(domain: str):
    d = data_path("record-summaries") / domain
    d.mkdir(parents=True, exist_ok=True)
    return d


def _key(body: str) -> str:
    return hashlib.sha256(body.encode()).hexdigest()[:16]


def wanted(domain: str) -> list[tuple[str, str, str]]:
    """(ref, title, body) for every record long enough to summarize, whole sections with their chunks joined."""
    idx = open_index(index_path(domain), readonly=True)
    if idx is None:  # an area not indexed yet has no records to summarize
        return []
    out = []
    for (ref,) in idx.db.execute("SELECT DISTINCT coalesce(parent, ref) FROM doc WHERE source IN ('repo-sections', 'events')"):
        row = idx.get(ref) or idx.section(ref)
        if row and len(row["body"]) > LONG:
            out.append((ref, row["title"], row["body"]))
    idx.close()
    return out


def _ask(prompt: str, system: str = SYSTEM) -> tuple[str, float]:
    return llm.ask(prompt, system, model=MODEL, effort=EFFORT)


def _summaries(reply: str) -> list[dict]:
    """The reply's summaries, from its first JSON object whatever prose follows; a reply that holds no list of them is
    Unreadable, so nothing is cached from it and its records are asked again."""
    got = llm.parse(reply).get("summaries")
    if not isinstance(got, list):
        raise llm.Unreadable("the reply holds no list of summaries")
    return [s for s in got if isinstance(s, dict)]


def run(domain: str, limit: int | None = None) -> dict:
    """Summarize the long records not yet cached, up to `limit`; returns counts and the sentences dropped, by why. A
    record the reply leaves out, or whose batch's reply doesn't read, is asked again the next run, and after a second
    failure on the same text is set aside (`parking`) until its text changes; the next batch goes on. Any other failed
    call counts the same when it cost something, and stops the run."""
    cache = _cache(domain)
    system = pack.load(domain).prompts.get("recsum_system") or SYSTEM
    todo = [w for w in wanted(domain) if not (cache / f"{_key(w[2])}.json").exists()]
    inputs = lambda ws: {f"{domain} {ref}": _key(body) for ref, _, body in ws}  # records in `parking`, on their text
    every = f"{domain} " if index_path(domain).exists() else None  # with no index its records aren't listed: none drops
    aside = parking.held(JOB, inputs(todo), every=every)
    todo = [w for w in todo if f"{domain} {w[0]}" not in aside][:limit]
    stats = {"records": len(todo), "kept": 0, "sentences": 0, "dropped": {}}
    for i in range(0, len(todo), BATCH):
        batch = todo[i:i + BATCH]
        records = "\n\n".join(f"<record id=\"{n}\">\n{title}\n\n{body}\n</record>" for n, (_, title, body) in enumerate(batch))
        try:
            with llm.spending() as spent:
                reply, _ = _ask(config.voice(PROMPT).format(records=records), system)
            got = {str(s.get("id")): s.get("sentences") or [] for s in _summaries(reply)}
        except llm.Outage:
            raise
        except Exception as e:
            if sum(spent):  # past a paid call; one that cost nothing waits for the next run
                parking.failed(JOB, inputs(batch), f"{type(e).__name__}: {e}")
            if isinstance(e, llm.Unreadable):
                continue
            raise
        if left := [w for n, w in enumerate(batch) if str(n) not in got]:
            parking.failed(JOB, inputs(left), "the reply left it out")
        parking.clear(JOB, inputs([w for n, w in enumerate(batch) if str(n) in got]))
        for n, (ref, _, body) in enumerate(batch):
            if str(n) not in got:
                continue
            kept = []
            for s in got[str(n)]:
                why = check(s, body) if isinstance(s, dict) else "not a sentence"
                stats["sentences"] += 1
                if why:
                    why = "number not in the record" if why.startswith("number") else why
                    stats["dropped"][why] = stats["dropped"].get(why, 0) + 1
                else:
                    kept.append(s["text"].strip())
            keep(domain, ref, body, " ".join(kept))
            stats["kept"] += bool(kept)
    return stats


def keep(domain: str, ref: str, body: str, summary: str):
    """A record's summary, cached by its text (the compiler's for a source too), written whole or not at all: a file
    cut off halfway would fail every later read of the area's summaries."""
    p = _cache(domain) / f"{_key(body)}.json"
    tmp = p.with_suffix(f".{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps({"ref": ref, "summary": summary}))
        tmp.replace(p)
    finally:
        tmp.unlink(missing_ok=True)


def cached(domain: str, body: str) -> str:
    """The cached summary of a record's text, or ""."""
    p = _cache(domain) / f"{_key(body)}.json"
    return json.loads(p.read_text()).get("summary", "") if p.exists() else ""


def summaries(domain: str) -> dict[str, str]:
    """ref -> summary for every cached record whose text hasn't changed since."""
    cache = _cache(domain)
    out = {}
    for ref, _, body in wanted(domain):
        p = cache / f"{_key(body)}.json"
        if p.exists() and (s := json.loads(p.read_text()).get("summary")):
            out[ref] = s
    return out


def sync(idx, domain: str) -> int:
    """Copy the cached summaries of unchanged records into the index, for the timeline to print."""
    have = summaries(domain)
    with idx.db:
        idx.db.execute("CREATE TABLE IF NOT EXISTS rec_summary (ref TEXT PRIMARY KEY, summary TEXT NOT NULL)")
        idx.db.execute("DELETE FROM rec_summary")
        idx.db.executemany("INSERT INTO rec_summary (ref, summary) VALUES (?, ?)", have.items())
    return len(have)
