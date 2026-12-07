"""Compiled Obsidian wiki: source intake, verbatim-checked concept/source pages, and index generation."""

from __future__ import annotations

import hashlib
import html.parser
import re
import shutil
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from engram.config import DomainConfig
from engram.llm import LLMGateway, input_hash
from engram.store import Entry, RecordStore, normalize_list, render_frontmatter, split_frontmatter

MAX_FETCH_BYTES = 5 * 1024 * 1024
FETCH_TIMEOUT_SEC = 30
DASH_RE = re.compile(r"[\u2010-\u2015\u2212]+")
ELLIPSIS_RE = re.compile(r"\u2026")
WS_RE = re.compile(r"\s+")


# ---------------------------------------------------------------------------
# Whole-word verbatim quote verification (shared invariant)
# ---------------------------------------------------------------------------


def normalize_quote_text(text: str) -> str:
    s = DASH_RE.sub("-", text)
    s = ELLIPSIS_RE.sub("...", s)
    s = re.sub(r"-\s*\n\s*", "", s)  # join line-broken hyphenated words
    s = s.replace("\u2018", "'").replace("\u2019", "'").replace("\u201c", '"').replace("\u201d", '"')
    return WS_RE.sub(" ", s).strip().lower()


def quote_in_source(quote: str, source_text: str) -> bool:
    """Return True iff `quote` appears verbatim (whole-word normalized) in `source_text`."""
    q = normalize_quote_text(quote)
    src = normalize_quote_text(source_text)
    if not q or not src:
        return False
    pattern = rf"(?<!\w){re.escape(q)}(?!\w)"
    return bool(re.search(pattern, src))


# ---------------------------------------------------------------------------
# Source & Spark Intake
# ---------------------------------------------------------------------------


class _HTMLTextExtractor(html.parser.HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._skip = False
        self._in_title = False
        self.title = ""
        self.chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in ("script", "style", "noscript"):
            self._skip = True
        elif tag == "title":
            self._in_title = True

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style", "noscript"):
            self._skip = False
        elif tag == "title":
            self._in_title = False
        elif tag in ("p", "div", "li", "h1", "h2", "h3", "br", "tr"):
            self.chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip:
            return
        if self._in_title and not self.title:
            self.title = data.strip()
        self.chunks.append(data)


def fetch_http_text(url: str) -> tuple[str, str]:
    """Fetch http(s) URL safely (5 MB cap, 30 s timeout) and return (title, plain_text)."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"only http(s) URLs are allowed (got {parsed.scheme!r})")
    req = urllib.request.Request(url, headers={"User-Agent": "engram/2.0"})
    with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT_SEC) as resp:
        data = resp.read(MAX_FETCH_BYTES + 1)
        if len(data) > MAX_FETCH_BYTES:
            raise ValueError(f"response exceeds {MAX_FETCH_BYTES} byte cap")
        text = data.decode("utf-8", errors="replace")
    parser = _HTMLTextExtractor()
    parser.feed(text)
    body = re.sub(r"\n{3,}", "\n\n", "".join(parser.chunks)).strip()
    return parser.title or url, body


def add_source(
    store: RecordStore,
    *,
    title: str | None = None,
    url: str | None = None,
    file_path: Path | None = None,
    text: str | None = None,
    form: str = "note",
    by: str = "other:unknown",
    transcribed_by: str | None = None,
) -> Entry:
    """Save an external source as an append-only `source` entry (copying any file to events/files/)."""
    body = (text or "").strip()
    final_title = (title or "").strip()
    kept_rel: str | None = None

    if url and not body:
        fetched_title, fetched_body = fetch_http_text(url)
        final_title = final_title or fetched_title
        body = fetched_body
        form = "page"

    if file_path is not None:
        src = file_path.expanduser().resolve()
        if not src.is_file():
            raise FileNotFoundError(f"source file not found: {src}")
        raw_bytes = src.read_bytes()
        sha = hashlib.sha256(raw_bytes).hexdigest()
        ext = src.suffix.lower() or ".bin"
        kept_rel = f"{store.cfg.store.events_dir}/files/{sha}{ext}"
        store.write_file(kept_rel, raw_bytes)
        if not body and ext in (".md", ".txt"):
            body = raw_bytes.decode("utf-8", errors="replace").strip()
        final_title = final_title or src.stem

    meta: dict[str, Any] = {
        "kind": "source",
        "form": form,
        "title": final_title or "Untitled source",
        "by": by,
    }
    if url:
        meta["url"] = url
    if kept_rel:
        meta["file"] = kept_rel
    if transcribed_by:
        meta["transcribed_by"] = transcribed_by

    with store.transaction(f"engram: source {meta['title'][:50]}"):
        return store.add_entry(meta, body)


def add_spark(store: RecordStore, text: str, *, owner_id: str, title: str | None = None, sparked_by: str | None = None) -> Entry:
    meta: dict[str, Any] = {
        "kind": "spark",
        "title": title or text.strip().splitlines()[0][:80],
        "by": owner_id,
    }
    if sparked_by:
        meta["sparked_by"] = sparked_by
    with store.transaction("engram: spark"):
        return store.add_entry(meta, text.strip())


# ---------------------------------------------------------------------------
# Structured Compilation Models & Code-Spliced Page Updates
# ---------------------------------------------------------------------------


class ConceptEdit(BaseModel):
    concept: str
    pillar: str
    aliases: list[str] = Field(default_factory=list)
    summary: str = ""
    quote: str = ""
    position: str = ""
    steelman: str = ""
    steelman_quote: str = ""
    related: list[str] = Field(default_factory=list)


class WikiCompileOutput(BaseModel):
    source_summary: str = ""
    key_quotes: list[str] = Field(default_factory=list)
    concepts: list[ConceptEdit] = Field(default_factory=list)


def _slug_filename(name: str) -> str:
    clean = re.sub(r'[<>:"/\\|?*]+', "", name).strip()
    return clean or "Untitled"


def _render_concept_page(
    *,
    name: str,
    pillar: str,
    aliases: list[str],
    summary: str,
    sources_blocks: list[str],
    steelmans: list[str],
    writing_lines: list[str],
    related: list[str],
) -> str:
    meta = {"aliases": sorted(set(aliases)), "pillar": pillar, "tags": ["concept", pillar.replace(" ", "-")]}
    parts: list[str] = []
    if summary:
        parts.append(f"> [!summary]\n> {summary.strip()}")
    if sources_blocks:
        parts.append("## What the sources say\n\n" + "\n\n".join(sources_blocks))
    if steelmans:
        parts.append("## The case against\n\n" + "\n\n".join(steelmans))
    if writing_lines:
        parts.append("## In your writing\n\n" + "\n".join(writing_lines))
    if related:
        links = ", ".join(f"[[{r}]]" for r in sorted(set(related)))
        parts.append(f"## Related\n\n{links}")
    return render_frontmatter(meta, "\n\n".join(parts))


def _splice_section(existing_body: str, heading: str, addition: str) -> str:
    marker = f"## {heading}"
    if marker in existing_body:
        idx = existing_body.index(marker)
        # Find next section
        nxt = existing_body.find("\n## ", idx + len(marker))
        if nxt == -1:
            return existing_body.rstrip() + "\n\n" + addition.strip() + "\n"
        before = existing_body[:nxt].rstrip()
        after = existing_body[nxt:]
        return f"{before}\n\n{addition.strip()}\n{after}"
    return existing_body.rstrip() + f"\n\n{marker}\n\n{addition.strip()}\n"


def compile_source_entry(
    entry: Entry,
    store: RecordStore,
    domain_cfg: DomainConfig,
    llm: LLMGateway,
) -> dict[str, Any]:
    """Compile one source/spark entry into verified Obsidian wiki pages and rebuild index.md."""
    if not domain_cfg.wiki:
        raise ValueError("domain has no [wiki] configuration")
    wiki_dir = store.repo / domain_cfg.wiki.folder
    concepts_dir = wiki_dir / "concepts"
    sources_dir = wiki_dir / "sources"

    existing_concepts: list[str] = []
    if concepts_dir.is_dir():
        for cf in sorted(concepts_dir.glob("*.md")):
            existing_concepts.append(cf.stem)

    prompt = (
        f"Compile this {entry.kind} into Obsidian wiki concept updates.\n"
        f"Pillars: {', '.join(domain_cfg.wiki.pillars) or 'general'}.\n"
        f"Existing concepts: {', '.join(existing_concepts) or '(none yet)'}.\n"
        f"Every quote MUST appear verbatim in the source text below.\n\n"
        f"TITLE: {entry.title}\nBY: {entry.by}\nTEXT:\n{entry.body}"
    )
    out = llm.ask_structured(prompt, WikiCompileOutput, domain=domain_cfg.name, stage="wiki_compile")

    # Verify verbatim quotes in code before writing anything
    valid_key_quotes = [q for q in out.key_quotes if quote_in_source(q, entry.body)]
    accepted_concepts: list[ConceptEdit] = []
    rejected_quotes: list[str] = []
    for ce in out.concepts[:5]:
        if ce.quote and not quote_in_source(ce.quote, entry.body):
            rejected_quotes.append(ce.quote)
            continue
        if ce.steelman_quote and not quote_in_source(ce.steelman_quote, entry.body):
            rejected_quotes.append(ce.steelman_quote)
            continue
        accepted_concepts.append(ce)

    written: list[str] = []
    source_page_name = _slug_filename(entry.title)

    with store.transaction(f"engram: wiki compile {entry.id}", extra_env={"ENGRAM_WIKI": "1"}):
        # 1. Write source page for source entries
        if entry.kind == "source":
            s_meta = {
                "by": entry.by,
                "url": entry.meta.get("url", ""),
                "kind": entry.meta.get("form", "note"),
                "date": entry.date or "",
                "tags": ["source"],
            }
            s_sections: list[str] = []
            if out.source_summary:
                s_sections.append(out.source_summary.strip())
            if valid_key_quotes:
                s_sections.append("## Key quotes\n\n" + "\n\n".join(f"> {q}" for q in valid_key_quotes))
            if accepted_concepts:
                s_sections.append("## Concepts\n\n" + "\n".join(f"- [[{c.concept}]]" for c in accepted_concepts))
            s_rel = f"{domain_cfg.wiki.folder}/sources/{source_page_name}.md"
            store.write_file(s_rel, render_frontmatter(s_meta, "\n\n".join(s_sections)))
            written.append(s_rel)

        # 2. Create or splice concept pages
        for ce in accepted_concepts:
            c_rel = f"{domain_cfg.wiki.folder}/concepts/{_slug_filename(ce.concept)}.md"
            c_path = store.repo / c_rel
            quote_block = f"> [!quote] [[{source_page_name}]]\n> {ce.quote}\n\n{ce.position}".strip() if ce.quote else ""
            steelman_block = (
                f"> [!warning]\n> {ce.steelman}" + (f"\n> “{ce.steelman_quote}” ([[{source_page_name}]])" if ce.steelman_quote else "") + "\n> Unanswered."
                if ce.steelman
                else ""
            )

            if c_path.is_file():
                meta, body, _ = split_frontmatter(c_path.read_text(encoding="utf-8"))
                meta = meta or {}
                if quote_block:
                    body = _splice_section(body, "What the sources say", quote_block)
                if steelman_block:
                    body = _splice_section(body, "The case against", steelman_block)
                if entry.kind == "spark":
                    body = _splice_section(body, "In your writing", f"- Spark ({entry.date or ''}): “{entry.body.strip()}”")
                store.write_file(c_rel, render_frontmatter(meta, body))
            else:
                pillar = ce.pillar if ce.pillar in domain_cfg.wiki.pillars else (domain_cfg.wiki.pillars[0] if domain_cfg.wiki.pillars else "general")
                content = _render_concept_page(
                    name=ce.concept,
                    pillar=pillar,
                    aliases=ce.aliases,
                    summary=ce.summary,
                    sources_blocks=[quote_block] if quote_block else [],
                    steelmans=[steelman_block] if steelman_block else [],
                    writing_lines=[f"- Spark ({entry.date or ''}): “{entry.body.strip()}”"] if entry.kind == "spark" else [],
                    related=ce.related,
                )
                store.write_file(c_rel, content)
            written.append(c_rel)

        # 3. Rebuild deterministic index.md & open.md
        idx_rel, open_rel = rebuild_wiki_index(store, domain_cfg)
        written.extend([idx_rel, open_rel])

    return {"written": written, "rejected_quotes": rejected_quotes, "concepts": [c.concept for c in accepted_concepts]}


def rebuild_wiki_index(store: RecordStore, domain_cfg: DomainConfig) -> tuple[str, str]:
    """Deterministically regenerate wiki/index.md and wiki/open.md from existing pages."""
    assert domain_cfg.wiki is not None
    wiki_dir = store.repo / domain_cfg.wiki.folder
    concepts_dir = wiki_dir / "concepts"
    by_pillar: dict[str, list[tuple[str, str]]] = {}
    unanswered: list[str] = []

    if concepts_dir.is_dir():
        for cf in sorted(concepts_dir.glob("*.md")):
            meta, body, err = split_frontmatter(cf.read_text(encoding="utf-8", errors="replace"))
            if err or meta is None:
                unanswered.append(f"- Broken frontmatter: `{cf.name}` ({err})")
                continue
            pillar = str(meta.get("pillar") or "other")
            first_line = next((ln.lstrip("> ").strip() for ln in body.splitlines() if ln.strip() and not ln.startswith(("> [!", "#"))), "")
            by_pillar.setdefault(pillar, []).append((cf.stem, first_line[:140]))
            if "Unanswered." in body:
                unanswered.append(f"- Unanswered steelman in [[{cf.stem}]]")

    idx_lines = ["# Wiki Index", ""]
    ordered_pillars = [*domain_cfg.wiki.pillars, *(p for p in sorted(by_pillar) if p not in domain_cfg.wiki.pillars)]
    for p in ordered_pillars:
        items = by_pillar.get(p)
        if not items:
            continue
        idx_lines.append(f"## {p}")
        for name, blurb in sorted(items):
            idx_lines.append(f"- [[{name}]]" + (f" — {blurb}" if blurb else ""))
        idx_lines.append("")

    open_lines = ["# Open Items", ""] + (unanswered or ["- None."]) + [""]
    idx_rel = f"{domain_cfg.wiki.folder}/index.md"
    open_rel = f"{domain_cfg.wiki.folder}/open.md"
    store.write_file(idx_rel, "\n".join(idx_lines).rstrip() + "\n")
    store.write_file(open_rel, "\n".join(open_lines))
    return idx_rel, open_rel
