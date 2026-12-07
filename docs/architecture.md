# Architecture

Engram is a local-first memory, hybrid retrieval, and knowledgebase engine backed by plain git Markdown and JSONL repositories. It runs on a single host (macOS or Linux) and exposes an MCP server, a local HTTP JSON API, and a standalone CLI.

## System Boundary

```mermaid
flowchart LR
    CC["Claude Code"] <-->|"MCP / CLI"| Daemon["engramd\n(HTTP JSON + MCP + Watcher)"]
    AG["Gemini / Antigravity"] <-->|"MCP / CLI"| Daemon
    UI["External UI (e.g. Helm)"] <-->|"Local HTTP JSON"| Daemon
    CLI["engram CLI"] -.->|"Local HTTP or Embedded"| Core["Core Engine"]
    Daemon --> Core
    Core <--> DB[("Per-Domain SQLite\nFTS5 + sqlite-vec + Graph")]
    Core <--> Records["Plain-Git Record Repos"]
    Core --> Ext["External App Stores\n(JSONL / SQLite / Adapter)"]
    Core --> Sess["Session Transcripts\n(Claude + Gemini)"]
```

- **Inside Engram:** Plain-git record storage, incremental hybrid indexing (FTS5 + local ONNX embeddings), graph/timeline/entity/theory queries, Claude and Gemini session readers, frontier-model filing and wiki compilation, local file watching, MCP server, HTTP JSON API, and CLI.
- **Outside Engram:** Web UIs, multi-repo orchestration, autonomous PR/review workflows, and host backups. External tools consume `engramd`'s localhost HTTP JSON API or CLI `--json` outputs.

## Components

| Module | Responsibility | Owns |
|---|---|---|
| `config` | Live host and domain schema validation (`Pydantic` strict models) and workspace scope resolution. | `~/.config/engram/config.toml`, `<repo>/.engram/domain.toml` contract |
| `store` | Plain-git Markdown entries (`events/`), append-only `events/links.jsonl` and `events/docs.jsonl`, atomic `flock` + `git commit --only` transactions, rollback, pre-commit lint, mechanical `fix`, and git `--as-of` reads. | On-disk record files and git write locks |
| `sources` | Strictly pure (read-only) readers for managed entries, notes, repo Markdown, Obsidian vaults, declarative JSONL/SQLite/Markdown sources, and verified session summaries; separate explicit `run_external_syncs` for write-side app sync. | Snapshot assembly and entity standing computation |
| `embeddings` | Vector embedding seam (`LocalOnnxEmbedder` via `fastembed`, optional `ApiEmbedder`, or `NullEmbedder`). | Local ONNX model lifecycle |
| `index` | Per-domain SQLite index (`FTS5` + `sqlite-vec` + graph edges, threads, ways-in, entity standings). Incremental hash-based sync, RRF hybrid search, revision-chain collapsing, chronological timelines, `now`, theory graph, and belief trails. | `<data_dir>/indexes/<domain>.sqlite` |
| `sessions` | Concrete read-only session readers for Claude Code (`~/.claude/projects`) and Gemini/Antigravity (`conversation_summaries.db` + `brain/*/transcript.jsonl`), with rewind pruning, `AskUserQuestion` extraction, and pause splitting. | Normalized `Session` / `Turn` stream |
| `llm` | Frontier-only schema-constrained model gateway (`claude -p --json-schema`, `agy --input-format stream-json --json-schema`), process-group timeouts, typed outages, spend ledger, two-strike parking, and capture watermarks. | `<data_dir>/state.sqlite` |
| `wiki` | Source and spark intake (HTTP fetch cap/timeout, sha256 file preservation), verbatim-verified Obsidian concept/source compilation, and deterministic `index.md` / `open.md` generation. | `<repo>/wiki/` and `events/files/` |
| `ingest` | Hourly background pipeline: external sync, idle session filing with code-enforced provenance guards, working-session notes, summaries, confirmed evidence/moment sweeps, wiki compilation, and incremental index refresh. | Background capture orchestration |
| `daemon` & `cli` | `EngramService` runtime, Starlette HTTP JSON API (`/v1/...`), MCP 2.x server (`engram mcp`), `watchfiles` repo watcher, background capture loop, systemd/launchd unit emitter, and thin CLI with standalone fallback. | Network/IPC surfaces (`127.0.0.1:7432`, stdio MCP) |

## Data Flow

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/record-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="assets/record-light.svg">
    <img alt="On disk, a record uses plain files: one entry file per fact under events/, one line per typed link in events/links.jsonl, and Markdown notes read as-is. From these files engram builds a rebuildable SQLite index with FTS5, ONNX vectors, and typed links such as revises and led-to." src="assets/record-light.svg" width="100%">
  </picture>
</p>

1. **Write / Capture:** Idle Claude or Gemini sessions are normalized by `sessions` -> `ingest` invokes frontier structured output via `llm` -> code enforces verbatim quote, number, short-reply, and date invariants -> `store` commits atomically under repo lock -> `index` incrementally embeds and updates only changed rows.
2. **Read / Query:** Claude Code, Gemini/Antigravity (via MCP), Helm (via HTTP JSON), or CLI calls `EngramService` -> `index` runs FTS5 + `sqlite-vec` + way-in matching -> fuses via Reciprocal Rank Fusion (`k=60`) -> applies lens weights and collapses revision chains (`revises`, `supersedes`, `corrects`, `disagrees`) into single units.
3. **External Apps:** Read-only domains declare JSONL/SQLite sources in `domain.toml`. Every JSON field is serialized into the indexed document automatically, eliminating reader drift when upstream schemas add columns.

## Invariants

- **Plain-git truth:** Every SQLite index under `<data_dir>/indexes/` is disposable and rebuildable from the record repos and stored session summaries.
- **Per-domain isolation:** Each domain keeps its own SQLite file; cross-domain retrieval occurs only when explicitly requested.
- **Append-only history:** Committed entries under `events/` and rows in `events/links.jsonl` and `events/docs.jsonl` are never edited in place except through `engram fix` for mechanical errors. Corrections are new entries linked via `revises` or `supersedes`.
- **Code-enforced provenance:** Owner quotes must match verbatim (whole-word normalized) against an owner turn; non-plan numbers must appear in the owner turn or answered question; replies under three words are paired with the question answered and are not filed as standalone claims; assistant suggestions are tagged `by: assistant-suggestion`.
- **Pure reads:** Indexing and search do not mutate git repositories or external stores.
- **Frontier structured outputs:** Model calls use configured frontier models with native JSON Schema enforcement; outages pause runs without advancing watermarks, and repeated paid failures park after two attempts until the input changes.

## Trade-Offs

- **Single SQLite file per domain (`FTS5` + `sqlite-vec`) over external vector/graph servers:** Keeps installation to a single Python package with no external database services and sub-20 ms warm queries, at the cost of loading in-memory graph traversals suited to tens of thousands of records per domain rather than millions.
- **Local CPU ONNX embeddings over remote embedding APIs by default:** Sensitive records stay on the host during indexing and no API key is required; adds ~67 MB cached model weights and ~150 MB resident RAM inside `engramd` (disable via `[embeddings] mode = "off"`).
- **Live declarative `domain.toml` over compiled or pinned plugins:** Schema and reader changes take effect immediately without a rebuild or release step; correctness relies on strict Pydantic validation, pre-commit append-only checks, and behavioral tests.
