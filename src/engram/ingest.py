"""Background ingestion pipeline: external sync, frontier filing with code guards, notes, summaries, and linking."""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from engram.config import DomainConfig, HostConfig, load_prompt
from engram.index import HybridIndex
from engram.llm import LLMError, LLMGateway, OutageError, StateDB, input_hash
from engram.sessions import Session, Turn, read_all_sessions
from engram.sources import collect_domain_snapshot, run_external_syncs
from engram.store import LinkRecord, RecordStore, render_frontmatter, short_hash
from engram.wiki import compile_source_entry, quote_in_source

NUMBER_RE = re.compile(r"(?<![A-Za-z0-9.])(\d+(?:,\d{3})*(?:\.\d+)?)(?![A-Za-z0-9.])")
ISO_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
ISO_MONTH_RE = re.compile(r"^\d{4}-\d{2}$")
ISO_YEAR_RE = re.compile(r"^\d{4}$")
SPELLED_NUMS = {"two": "2", "twice": "2", "three": "3", "four": "4", "five": "5", "six": "6", "seven": "7", "eight": "8", "nine": "9", "ten": "10"}


# ---------------------------------------------------------------------------
# Code-enforced provenance checks
# ---------------------------------------------------------------------------


def extract_numbers(text: str) -> set[str]:
    nums = {m.replace(",", "") for m in NUMBER_RE.findall(text)}
    low_words = re.findall(r"[a-z]+", text.lower())
    for w in low_words:
        if w in SPELLED_NUMS:
            nums.add(SPELLED_NUMS[w])
    return nums


def numbers_grounded(fact_text: str, owner_text: str, answered_question: str = "", recent_assistant: str = "") -> bool:
    """Every number in a fact must appear in the owner's turn or the question answered (or recent plan for agreed kinds)."""
    fact_nums = extract_numbers(fact_text)
    if not fact_nums:
        return True
    allowed = extract_numbers(owner_text) | extract_numbers(answered_question) | extract_numbers(recent_assistant)
    return fact_nums.issubset(allowed)


def is_short_reply(text: str) -> bool:
    return len(re.findall(r"[A-Za-z0-9']+", text)) < 3


def ground_date(proposed_date: str | None, turn: Turn, as_said: str | None = None) -> tuple[str, bool]:
    """Preserve day precision only when stated or matching the turn date; otherwise narrow to month, year, or not-sure."""
    if not proposed_date or proposed_date == "not-sure":
        return "not-sure", False
    d = proposed_date.strip()
    if d == turn.day:
        return d, False
    haystack = f"{turn.text} {turn.answering}".lower()
    if ISO_DAY_RE.match(d):
        if d in haystack or re.search(rf"\b{int(d[8:10])}(?:st|nd|rd|th)?\b", haystack):
            return d, False
        if any(w in haystack for w in ("yesterday", "last night", "days ago", "weeks ago", "day before")):
            return d, False
        # Narrow to month if month/year was spoken, else year if year spoken, else not-sure
        if d[:7] in haystack or (d[:4] in haystack):
            return d[:7], True
        return "not-sure", False
    if ISO_MONTH_RE.match(d) or ISO_YEAR_RE.match(d):
        return d, bool(as_said)
    return "not-sure", False


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-") or "item"


# ---------------------------------------------------------------------------
# Structured LLM schemas (enforced natively via --json-schema)
# ---------------------------------------------------------------------------


class ProposedFact(BaseModel):
    turn_index: int
    kind: str
    title: str
    quote: str
    body: str = ""
    date: str | None = None
    as_said: str | None = None
    approx: bool = False
    about: list[str] = Field(default_factory=list)
    entity: str | None = None
    status: str | None = None
    detail: str | None = None
    origin: str | None = None
    corrects: str | None = None
    create_thread_kind: str | None = None
    create_thread_name: str | None = None
    belief_ids: list[str] = Field(default_factory=list)
    new_belief_name: str | None = None


class ProposedNoteLine(BaseModel):
    turn_index: int
    speaker: Literal["owner", "guide"]
    quote: str


class ProposedNote(BaseModel):
    title: str = ""
    sections: dict[str, list[ProposedNoteLine]] = Field(default_factory=dict)
    about: list[str] = Field(default_factory=list)
    continues: str | None = None


class ProposedSuggestion(BaseModel):
    turn_index: int
    kind: str
    id: str
    title: str
    quote: str


class FilingBatchOutput(BaseModel):
    working_session: bool = False
    facts: list[ProposedFact] = Field(default_factory=list)
    note: ProposedNote | None = None
    suggestions: list[ProposedSuggestion] = Field(default_factory=list)


class RepeatVerdict(BaseModel):
    candidate_index: int
    is_repeat: bool
    existing_ref: str = ""


class RepeatCheckOutput(BaseModel):
    verdicts: list[RepeatVerdict] = Field(default_factory=list)


class SaidItem(BaseModel):
    turn_index: int
    quote: str
    headline: str
    kind: str = "said"
    threads: list[str] = Field(default_factory=list)


class SummaryOutput(BaseModel):
    title: str
    summary: str
    topics: list[str] = Field(default_factory=list)
    said: list[SaidItem] = Field(default_factory=list)


class ProposedLink(BaseModel):
    from_ref: str
    to_ref: str
    rel: str
    passage: str


class SweepOutput(BaseModel):
    links: list[ProposedLink] = Field(default_factory=list)


class SweepConfirmOutput(BaseModel):
    confirmed: bool
    reason: str = ""


# ---------------------------------------------------------------------------
# Pipeline execution
# ---------------------------------------------------------------------------


@dataclass
class CaptureOutcome:
    domain: str
    sessions_read: int = 0
    filed: int = 0
    notes_written: int = 0
    dropped: int = 0
    summaries_written: int = 0
    links_filed: int = 0
    wiki_compiled: int = 0
    errors: list[str] = field(default_factory=list)


def _format_transcript_for_llm(turns: list[Turn], owner: str) -> str:
    lines: list[str] = []
    for t in turns:
        who = owner if t.speaker == "owner" else "assistant"
        lines.append(f"[turn {t.index} | {t.day} | {who}] {t.text}")
    return "\n".join(lines)


def _write_summary(
    session: Session,
    turns: list[Turn],
    domain_cfg: DomainConfig,
    host_cfg: HostConfig,
    llm: LLMGateway,
) -> Path | None:
    owner_turns = {t.index: t for t in turns if t.speaker == "owner"}
    if not owner_turns:
        return None
    custom_rules = load_prompt(host_cfg.domains[session.domain].resolved_path, domain_cfg, "summary_rules") if session.domain in host_cfg.domains else None
    prompt = (
        f"Summarize this session for {host_cfg.owner}'s {domain_cfg.name} knowledgebase.\n"
        f"Keep exact figures, dates, and decisions. Every `said` quote MUST appear verbatim in {host_cfg.owner}'s own turn.\n"
        + (f"\nDomain rules:\n{custom_rules}\n" if custom_rules else "")
        + "\nTRANSCRIPT:\n"
        + _format_transcript_for_llm(turns, host_cfg.owner)
    )
    out = llm.ask_structured(prompt, SummaryOutput, domain=domain_cfg.name, stage="summarize")
    # Keep only verbatim-verified owner quotes
    verified_said: list[dict[str, Any]] = []
    for item in out.said:
        turn = owner_turns.get(item.turn_index)
        if turn and quote_in_source(item.quote, turn.text):
            verified_said.append(
                {
                    "turn_index": item.turn_index,
                    "date": turn.day,
                    "quote": item.quote,
                    "headline": item.headline,
                    "kind": item.kind,
                    "by": host_cfg.owner_id,
                    "threads": item.threads,
                }
            )
    sdir = host_cfg.resolved_data_dir / "summaries" / domain_cfg.name
    sdir.mkdir(parents=True, exist_ok=True)
    target = sdir / f"{session.id}.json"
    payload = {
        "session_id": session.id,
        "provider": session.provider,
        "date": turns[-1].day,
        "updated_at": session.updated_at.isoformat(),
        "title": out.title,
        "summary": out.summary,
        "topics": out.topics,
        "said": verified_said,
    }
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return target


def _verify_and_write_note(
    proposed: ProposedNote,
    session: Session,
    turns: list[Turn],
    store: RecordStore,
    domain_cfg: DomainConfig,
    host_cfg: HostConfig,
) -> str | None:
    """Validate every note line against speaker turns; return note id if written, else None."""
    ncfg = domain_cfg.notes
    if not ncfg or not ncfg.sections:
        return None
    turn_map = {t.index: t for t in turns}
    last_owner_idx = max((t.index for t in turns if t.speaker == "owner"), default=-1)
    rendered_sections: list[str] = []
    owner_line_count = 0

    for sec in ncfg.sections:
        lines_in = proposed.sections.get(sec.name, [])
        kept_lines: list[str] = []
        for ln in lines_in:
            t = turn_map.get(ln.turn_index)
            if not t:
                return None  # fabricated turn ref rejects whole note
            # Verify speaker actually said those words
            if t.speaker == "owner":
                if not quote_in_source(ln.quote, t.text):
                    return None
                if "owner" not in sec.by:
                    continue
                owner_line_count += 1
                ans = f" (answering “{t.answering[-120:]}”)" if t.answering and is_short_reply(ln.quote) else ""
                kept_lines.append(f"- {host_cfg.owner} (turn {t.index}){ans}: “{ln.quote}”")
            else:
                if not quote_in_source(ln.quote, t.text):
                    return None
                if "guide" in sec.by:
                    words = ln.quote.split()
                    trimmed = " ".join(words[: ncfg.line_words]) + ("…" if len(words) > ncfg.line_words else "")
                    kept_lines.append(f"- guide (turn {t.index}): “{trimmed}”")
                elif "guide_unanswered" in sec.by and t.index > last_owner_idx:
                    words = ln.quote.split()
                    trimmed = " ".join(words[: ncfg.line_words]) + ("…" if len(words) > ncfg.line_words else "")
                    kept_lines.append(f"- guide (turn {t.index}): “{trimmed}”")
        body_sec = "\n".join(kept_lines) if kept_lines else "- not said"
        rendered_sections.append(f"## {sec.name}\n{body_sec}")

    if owner_line_count == 0:
        return None

    first_turn = turns[0]
    nid = f"{first_turn.timestamp.astimezone().strftime('%Y%m%d-%H%M%S')}-note-{short_hash(session.id + str(first_turn.index), 4)}"
    rel = f"{ncfg.folder}/{first_turn.day[:4]}/{first_turn.day[5:7]}/{nid}.md"
    if (store.repo / rel).exists():
        return nid
    meta: dict[str, Any] = {
        "id": nid,
        "title": proposed.title or f"Working session {first_turn.day}",
        "date": first_turn.day,
        "recorded": datetime.now().astimezone().isoformat(timespec="seconds"),
        "kind": "note",
        "chat": session.id,
        "start": first_turn.index,
        "lines": [turns[0].index, turns[-1].index],
        "about": proposed.about,
        "author": "engram-capture",
    }
    if proposed.continues:
        meta["continues"] = proposed.continues
    store.write_file(rel, render_frontmatter(meta, "\n\n".join(rendered_sections)))
    return nid


def _file_session_segment(
    session: Session,
    turns: list[Turn],
    store: RecordStore,
    index: HybridIndex,
    domain_cfg: DomainConfig,
    host_cfg: HostConfig,
    llm: LLMGateway,
    outcome: CaptureOutcome,
) -> bool:
    """File facts, optional note, suggestions, and stated beliefs for one idle session segment.

    Returns True if a working-session note was written (skipping separate session summary).
    """
    owner_turns = {t.index: t for t in turns if t.speaker == "owner"}
    assistant_turns = {t.index: t for t in turns if t.speaker == "assistant"}
    if not owner_turns:
        return False

    custom_file_prompt = load_prompt(store.repo, domain_cfg, "file")
    kinds_str = ", ".join(domain_cfg.filing.kinds)
    note_hint = ""
    if domain_cfg.notes:
        sec_list = ", ".join(f"{s.name} ({'/'.join(s.by)})" for s in domain_cfg.notes.sections)
        note_hint = f"\nIf this was a working session (not a quick check-in), set working_session=true and populate note sections: {sec_list}."

    prompt = (
        f"Extract only durable facts worth keeping for {host_cfg.owner}'s {domain_cfg.name} record.\n"
        f"Allowed kinds: {kinds_str}. Return an empty list when a session contains no durable facts.\n"
        f"RULES: Every fact quote MUST appear verbatim in {host_cfg.owner}'s message at turn_index. "
        f"Do not infer a calendar day that was not stated, and do not attribute assistant suggestions to {host_cfg.owner}."
        f"{note_hint}\n"
        + (f"\nDomain guidance:\n{custom_file_prompt}\n" if custom_file_prompt else "")
        + "\nTRANSCRIPT:\n"
        + _format_transcript_for_llm(turns, host_cfg.owner)
    )
    reply = llm.ask_structured(prompt, FilingBatchOutput, domain=domain_cfg.name, stage="file")

    # Code-check every proposed fact
    accepted: list[tuple[ProposedFact, Turn, str, bool]] = []
    for fact in reply.facts:
        turn = owner_turns.get(fact.turn_index)
        if not turn:
            outcome.dropped += 1
            continue
        if not quote_in_source(fact.quote, turn.text):
            outcome.dropped += 1
            continue
        recent_plan = ""
        if fact.kind in domain_cfg.filing.agreed_kinds:
            recent = [t.text for t in turns if t.speaker == "assistant" and t.index < turn.index][-5:]
            recent_plan = "\n".join(recent)
        if not numbers_grounded(f"{fact.title} {fact.body}", turn.text, turn.answering, recent_plan):
            outcome.dropped += 1
            continue
        grounded_day, is_approx = ground_date(fact.date, turn, fact.as_said)
        accepted.append((fact, turn, grounded_day, is_approx or fact.approx))

    # Repeat verification against hybrid search (skipping non-occurrence exact repeats)
    if accepted:
        candidates_prompt: list[str] = []
        valid_refs: dict[int, set[str]] = {}
        for i, (fact, _, _, _) in enumerate(accepted):
            hits = index.search(f"{fact.title} {fact.quote}", domain_cfg, limit=5)
            if not hits:
                continue
            valid_refs[i] = {h.ref for h in hits}
            hits_txt = "\n".join(f"  - [{h.ref}] ({h.date or 'undated'}) {h.title}: {h.snippet[:180]}" for h in hits)
            candidates_prompt.append(f"Candidate {i} ({fact.kind}, {fact.date or 'undated'}): {fact.title} — “{fact.quote}”\nMatches:\n{hits_txt}")
        if candidates_prompt:
            v_reply = llm.ask_structured(
                "Mark is_repeat=true ONLY if a shown match already records this exact fact (new occurrences on different days are NOT repeats).\n\n"
                + "\n\n".join(candidates_prompt),
                RepeatCheckOutput,
                domain=domain_cfg.name,
                stage="verify",
            )
            drop_indices = {
                v.candidate_index
                for v in v_reply.verdicts
                if v.is_repeat and v.existing_ref in valid_refs.get(v.candidate_index, set())
            }
            if drop_indices:
                outcome.dropped += len(drop_indices)
                accepted = [x for i, x in enumerate(accepted) if i not in drop_indices]

    wrote_note_id: str | None = None
    allowed_kinds = set(domain_cfg.filing.kinds)
    fallback_kind = domain_cfg.filing.kinds[0] if domain_cfg.filing.kinds else "observation"

    with store.transaction(f"engram: capture {session.id[:8]}"):
        if reply.working_session and reply.note and domain_cfg.notes:
            wrote_note_id = _verify_and_write_note(reply.note, session, turns, store, domain_cfg, host_cfg)
            if wrote_note_id:
                outcome.notes_written += 1

        for fact, turn, grounded_day, is_approx in accepted:
            kind = fact.kind if fact.kind in allowed_kinds else fallback_kind
            # Short reply check: pair question + reply; do not file as a standalone belief in owner's voice
            title = fact.title
            body = fact.body or f"- {fact.quote}"
            if is_short_reply(fact.quote) and turn.answering:
                if domain_cfg.beliefs and kind == domain_cfg.beliefs.kind:
                    kind = fallback_kind
                title = f"{turn.answering.splitlines()[-1][:80]} → “{fact.quote}”"
                body = f"Q: {turn.answering[-240:]}\n{host_cfg.owner}: “{fact.quote}”"

            about = list(fact.about)
            # Dynamic thread creation (strictly in owner's own words)
            if (
                fact.create_thread_kind
                and fact.create_thread_name
                and fact.create_thread_kind in domain_cfg.threads.create
                and quote_in_source(fact.create_thread_name, turn.text)
            ):
                th_id = f"{fact.create_thread_kind}/{_slug(fact.create_thread_name)}"
                if th_id not in about:
                    about.append(th_id)
                store.add_entry(
                    {
                        "kind": "thread",
                        "title": fact.create_thread_name,
                        "name": fact.create_thread_name,
                        "date": grounded_day,
                        "about": [th_id],
                        "by": host_cfg.owner_id,
                        "author": "engram-capture",
                        "source": f"said in session {session.id[:8]}",
                    },
                    f"- {fact.quote}",
                )

            meta: dict[str, Any] = {
                "kind": kind,
                "title": title,
                "date": grounded_day,
                "reported": turn.day,
                "by": host_cfg.owner_id,
                "author": "engram-capture",
                "source": f"said in session {session.id[:8]}",
                "about": about,
                "said": fact.quote,
            }
            if is_approx:
                meta["approx"] = True
            if fact.as_said and quote_in_source(fact.as_said, turn.text):
                meta["as_said"] = fact.as_said
            if fact.entity:
                meta["entity"] = fact.entity
            if fact.status:
                meta["status"] = fact.status
            if fact.detail and domain_cfg.entities and domain_cfg.entities.detail_field:
                meta[domain_cfg.entities.detail_field] = fact.detail
            if fact.origin:
                meta["origin"] = fact.origin
            if wrote_note_id:
                meta["note"] = wrote_note_id
            if domain_cfg.beliefs and kind == domain_cfg.beliefs.kind:
                meta["chat"] = session.id
                meta["context"] = turn.answering[-400:] if turn.answering else ""

            entry = store.add_entry(meta, body)
            outcome.filed += 1

            if fact.corrects:
                store.add_link(
                    LinkRecord(
                        from_ref=entry.id,
                        to_ref=fact.corrects,
                        family="evidence",
                        rel="supersedes",
                        date=grounded_day,
                        note=fact.quote[:120],
                        by=host_cfg.owner_id,
                        author="engram-capture",
                    )
                )

            # Stated belief linking (including creating new belief named strictly in owner's words)
            if domain_cfg.beliefs and kind == domain_cfg.beliefs.kind:
                target_beliefs = list(fact.belief_ids)
                if fact.new_belief_name and quote_in_source(fact.new_belief_name, fact.quote):
                    bkind = domain_cfg.beliefs.belief_kind
                    bk_cfg = domain_cfg.theory.kinds.get(bkind)
                    if bk_cfg:
                        bid = f"{bkind}/{_slug(fact.new_belief_name)}"
                        bpath = f"{bk_cfg.folder}/{_slug(fact.new_belief_name)}.md"
                        if not (store.repo / bpath).exists():
                            store.write_file(
                                bpath,
                                render_frontmatter(
                                    {"id": bid, "kind": bkind, "short": fact.new_belief_name, "by": host_cfg.owner_id, "since": grounded_day},
                                    f"Named from {host_cfg.owner}'s words: “{fact.quote}”",
                                ),
                            )
                        target_beliefs.append(bid)
                for bid in dict.fromkeys(target_beliefs):
                    store.add_link(
                        LinkRecord(
                            from_ref=entry.id,
                            to_ref=bid,
                            family="moment",
                            rel=domain_cfg.beliefs.rel,
                            date=grounded_day,
                            note=fact.quote[:120],
                            by="claude",
                            author="engram-capture",
                        )
                    )

        # Assistant suggestions (strictly labelled assistant-suggestion, quote verified against assistant turn)
        if domain_cfg.theory.suggestions_enabled:
            for sug in reply.suggestions:
                aturn = assistant_turns.get(sug.turn_index)
                bk_cfg = domain_cfg.theory.kinds.get(sug.kind)
                if not aturn or not bk_cfg or not quote_in_source(sug.quote, aturn.text):
                    continue
                sid = f"{sug.kind}/{_slug(sug.id)}"
                spath = f"{bk_cfg.folder}/{_slug(sug.id)}.md"
                if (store.repo / spath).exists():
                    continue
                store.write_file(
                    spath,
                    render_frontmatter(
                        {
                            "id": sid,
                            "kind": sug.kind,
                            "short": sug.title,
                            "by": "assistant-suggestion",
                            "status": "proposed",
                            "since": aturn.day,
                            "quote": sug.quote,
                        },
                        f"Assistant suggestion: “{sug.quote}”",
                    ),
                )

    return wrote_note_id is not None


def run_evidence_sweep(
    store: RecordStore,
    index: HybridIndex,
    domain_cfg: DomainConfig,
    host_cfg: HostConfig,
    llm: LLMGateway,
    *,
    state: StateDB | None = None,
    domain_name: str | None = None,
) -> int:
    """Link recent unlinked moments/entries to theory items, with independent frontier confirmation."""
    if not domain_cfg.theory.enabled or domain_cfg.theory.sweep_schedule == "off":
        return 0
    th = index.theory(store.repo, domain_cfg)
    targets = [it for it in th["items"] if not it.get("is_suggestion") and it.get("status") not in ("ruled out", "replaced")]
    if not targets:
        return 0

    rels = (
        {k: {"label": v.label, "means": v.means, "owner_words": v.owner_words} for k, v in domain_cfg.theory.moment_rels.items()}
        if domain_cfg.theory.moment_rels
        else {
            "strengthens": {"label": "strengthens", "means": "evidence supporting the theory item", "owner_words": False},
            "weakens": {"label": "weakens", "means": "evidence contradicting or weakening the theory item", "owner_words": False},
        }
    )
    family = "moment" if domain_cfg.theory.moment_rels else "evidence"

    # Gather recent candidate entries not yet linked
    recent_docs = index.con.execute(
        "SELECT ref, date, kind, author, title, body FROM doc WHERE cls IN ('entry', 'note') ORDER BY date DESC LIMIT 40"
    ).fetchall()
    candidates = [
        dict(r)
        for r in recent_docs
        if r["author"] not in ("claude-suggestion", "assistant-suggestion", *domain_cfg.theory.skip_by)
        and r["kind"] not in domain_cfg.theory.skip_kinds
    ]
    if not candidates:
        return 0

    wm_domain = domain_name or domain_cfg.name
    sweep_sig = input_hash(
        json.dumps(
            {
                "targets": sorted((t["id"], t["title"], t["status"]) for t in targets),
                "candidates": [(c["ref"], c["date"], c["title"], c["body"][:800]) for c in candidates],
            },
            sort_keys=True,
        )
    )
    if state is not None:
        wm = state.get_watermark(wm_domain, "sweep:state")
        if wm and wm["provider"] == f"sweep:{sweep_sig}":
            return 0

    targets_txt = "\n".join(f"- {t['id']}: {t['title']} ({t['status']})" for t in targets)
    rels_txt = "\n".join(f"- {k}: {v['means']}" for k, v in rels.items())
    docs_txt = "\n\n".join(f"[{c['ref']}] ({c['date'] or 'undated'}, {c['author']}) {c['title']}\n{c['body'][:800]}" for c in candidates)

    proposed = llm.ask_structured(
        f"Propose links from records to theory targets.\nLink kinds:\n{rels_txt}\n\nTargets:\n{targets_txt}\n\nRecords:\n{docs_txt}",
        SweepOutput,
        domain=domain_cfg.name,
        stage="sweep",
    )

    by_ref = {c["ref"]: c for c in candidates}
    valid_targets = {t["id"] for t in targets}
    existing_pairs = {
        (r["from_ref"], r["to_ref"], r["rel"])
        for r in index.con.execute("SELECT from_ref, to_ref, rel FROM edge WHERE family IN ('evidence', 'moment')")
    }

    confirmed: list[LinkRecord] = []
    for lk in proposed.links:
        rec = by_ref.get(lk.from_ref)
        if not rec or lk.to_ref not in valid_targets or lk.rel not in rels:
            continue
        if (lk.from_ref, lk.to_ref, lk.rel) in existing_pairs:
            continue
        if not quote_in_source(lk.passage, rec["body"]):
            continue
        if rels[lk.rel]["owner_words"] and rec["author"].lower() not in (host_cfg.owner_id, "owner", "me"):
            continue
        # Independent frontier confirmation call (sees only record, passage, target, and rel meaning)
        verdict = llm.ask_structured(
            f"Does this record passage satisfy `{lk.rel}` ({rels[lk.rel]['means']}) for target `{lk.to_ref}`?\n"
            f"Passage: “{lk.passage}”\nRecord:\n{rec['body'][:1200]}",
            SweepConfirmOutput,
            domain=domain_cfg.name,
            stage="sweep_confirm",
        )
        if verdict.confirmed:
            confirmed.append(
                LinkRecord(
                    from_ref=lk.from_ref,
                    to_ref=lk.to_ref,
                    family=family,
                    rel=lk.rel,
                    date=rec["date"] or "",
                    note=lk.passage[:200],
                    by="claude",
                    author="engram-sweep",
                )
            )
            existing_pairs.add((lk.from_ref, lk.to_ref, lk.rel))

    if confirmed:
        with store.transaction(f"engram: linked {len(confirmed)} record(s) to theory"):
            for lk in confirmed:
                store.add_link(lk)
    if state is not None:
        state.set_watermark(wm_domain, "sweep:state", f"sweep:{sweep_sig}", len(candidates), len(targets))
    return len(confirmed)


def run_domain_capture(
    domain_name: str,
    repo_path: Path,
    domain_cfg: DomainConfig,
    host_cfg: HostConfig,
    llm: LLMGateway,
    state: StateDB,
    index: HybridIndex,
    *,
    now: datetime | None = None,
) -> CaptureOutcome:
    """Execute one full background capture cycle for a single domain."""
    outcome = CaptureOutcome(domain=domain_name)
    store = RecordStore(repo_path, domain_cfg)
    cur_now = now or datetime.now(timezone.utc).astimezone()

    # 1. Explicit external write sync (never executed during reads)
    try:
        run_external_syncs(repo_path, domain_cfg, store)
    except Exception as exc:
        outcome.errors.append(f"external sync: {exc}")

    # 2. Idle Claude + Gemini sessions
    if domain_cfg.filing.enabled or domain_cfg.filing.summaries:
        pause_sec = domain_cfg.filing.session_pause_min * 60
        sessions = read_all_sessions(host_cfg, domain=domain_name, domain_cfg=domain_cfg)
        for sess in sessions:
            idle_sec = (cur_now - sess.last_turn_at).total_seconds()
            if idle_sec < pause_sec:
                continue
            wm = state.get_watermark(domain_name, sess.id)
            last_idx = int(wm["last_turn_index"]) if wm else -1
            new_turns = [t for t in sess.turns if t.index > last_idx]
            if not any(t.speaker == "owner" for t in new_turns):
                continue

            ihash = input_hash(f"{sess.id}:{new_turns[-1].index}:{sess.size_bytes}")
            if state.is_parked(domain_name, "session", sess.id, ihash):
                continue

            outcome.sessions_read += 1
            prev_filed = outcome.filed
            prev_notes = outcome.notes_written
            try:
                wrote_note = False
                if domain_cfg.filing.enabled and domain_cfg.store.mode == "managed":
                    segments = (
                        sess.split_by_pause(domain_cfg.filing.session_pause_min)
                        if domain_cfg.notes
                        else [new_turns]
                    )
                    for seg in segments:
                        seg_new = [t for t in seg if t.index > last_idx]
                        if not any(t.speaker == "owner" for t in seg_new):
                            continue
                        if _file_session_segment(sess, seg_new, store, index, domain_cfg, host_cfg, llm, outcome):
                            wrote_note = True
                if domain_cfg.filing.summaries and not wrote_note:
                    if _write_summary(sess, list(sess.turns), domain_cfg, host_cfg, llm):
                        outcome.summaries_written += 1
                state.set_watermark(domain_name, sess.id, sess.provider, new_turns[-1].index, sess.size_bytes)
                state.clear_parked_item(domain_name, "session", sess.id)
                if outcome.filed > prev_filed or outcome.notes_written > prev_notes:
                    snap = collect_domain_snapshot(domain_name, repo_path, domain_cfg, host_cfg)
                    index.sync(snap)
            except OutageError:
                raise
            except LLMError as exc:
                state.record_failure(domain_name, "session", sess.id, ihash, str(exc))
                outcome.errors.append(f"session {sess.id[:8]}: {exc}")

    # 3. Evidence / moment sweep
    if domain_cfg.theory.enabled and domain_cfg.theory.sweep_schedule == "hourly" and domain_cfg.store.mode == "managed":
        try:
            outcome.links_filed = run_evidence_sweep(
                store, index, domain_cfg, host_cfg, llm, state=state, domain_name=domain_name
            )
        except OutageError:
            raise
        except LLMError as exc:
            outcome.errors.append(f"sweep: {exc}")

    # 4. Wiki compile for new uncompiled sources/sparks
    if domain_cfg.wiki and domain_cfg.store.mode == "managed":
        entries, _ = store.read_entries()
        for e in entries:
            if e.kind not in ("source", "spark"):
                continue
            ihash = input_hash(f"{e.id}:{e.body}")
            wm = state.get_watermark(domain_name, f"wiki:{e.id}")
            if wm and int(wm["size_bytes"]) == len(e.body):
                continue
            if state.is_parked(domain_name, "wiki", e.id, ihash):
                continue
            try:
                compile_source_entry(e, store, domain_cfg, llm)
                state.set_watermark(domain_name, f"wiki:{e.id}", "wiki", 0, len(e.body))
                state.clear_parked_item(domain_name, "wiki", e.id)
                outcome.wiki_compiled += 1
            except OutageError:
                raise
            except LLMError as exc:
                state.record_failure(domain_name, "wiki", e.id, ihash, str(exc))
                outcome.errors.append(f"wiki {e.id}: {exc}")

    # 5. Incremental index refresh
    snap = collect_domain_snapshot(domain_name, repo_path, domain_cfg, host_cfg)
    index.sync(snap)
    return outcome


def run_capture_all(
    host_cfg: HostConfig,
    *,
    domains: list[str] | None = None,
    llm_runner=None,
    embedder=None,
) -> dict[str, Any]:
    """Run one background capture cycle across all enabled (or named) domains."""
    run_id = uuid.uuid4().hex[:12]
    started_at = datetime.now().astimezone().isoformat(timespec="seconds")
    targets = domains or [k for k, v in host_cfg.domains.items() if v.enabled]
    outcomes: list[CaptureOutcome] = []
    run_error = ""

    from engram.config import load_domain_config
    from engram.embeddings import make_embedder

    emb = embedder if embedder is not None else make_embedder(host_cfg.embeddings)
    with StateDB(host_cfg.resolved_data_dir) as state:
        llm = LLMGateway(host_cfg.llm, state, runner=llm_runner, job="capture", run_id=run_id)
        try:
            for dname in targets:
                entry = host_cfg.domains.get(dname)
                if not entry or not entry.resolved_path.is_dir():
                    continue
                dcfg = load_domain_config(entry.resolved_path, name=dname)
                db_path = host_cfg.resolved_data_dir / "indexes" / f"{dname}.sqlite"
                with HybridIndex(db_path, emb) as idx:
                    outcomes.append(run_domain_capture(dname, entry.resolved_path, dcfg, host_cfg, llm, state, idx))
        except OutageError as exc:
            run_error = f"outage: {exc}"

        total_usd = state.run_spend(run_id)
        tot_sessions = sum(o.sessions_read for o in outcomes)
        tot_filed = sum(o.filed for o in outcomes)
        tot_dropped = sum(o.dropped for o in outcomes)
        all_errs = [e for o in outcomes for e in o.errors]
        if run_error:
            all_errs.insert(0, run_error)
        state.record_run(
            run_id=run_id,
            started_at=started_at,
            ok=not all_errs,
            sessions_read=tot_sessions,
            filed=tot_filed,
            dropped=tot_dropped,
            usd=total_usd,
            error="; ".join(all_errs),
        )
    return {
        "run_id": run_id,
        "ok": not all_errs,
        "sessions_read": tot_sessions,
        "filed": tot_filed,
        "dropped": tot_dropped,
        "usd": round(total_usd, 4),
        "errors": all_errs,
        "domains": [o.__dict__ for o in outcomes],
    }
