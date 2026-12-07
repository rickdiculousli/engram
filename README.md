<p align="center">
  <img alt="engram: Bring your vault or repo, or start fresh. Hybrid search, timelines, and MCP for agents. ASCII-style brain illustration beside the engram title." src="docs/assets/banner.svg" width="100%">
</p>

<p align="center">
  <a href="pyproject.toml"><img alt="Python 3.12+" src="https://img.shields.io/badge/python-3.12%2B-ff8a2a?style=flat-square&logo=python&logoColor=white&labelColor=161b22"></a>
  <a href="docs/architecture.md"><img alt="SQLite FTS5 + sqlite-vec" src="https://img.shields.io/badge/index-SQLite_FTS5_%2B_vec-ffb35a?style=flat-square&logo=sqlite&logoColor=white&labelColor=161b22"></a>
  <a href="docs/architecture.md"><img alt="Plain git Markdown & JSONL" src="https://img.shields.io/badge/store-plain_git-e8590c?style=flat-square&logo=git&logoColor=white&labelColor=161b22"></a>
  <a href="LICENSE"><img alt="MIT license" src="https://img.shields.io/github/license/rickdiculousli/engram?style=flat-square&color=8b949e&labelColor=161b22"></a>
</p>

<p align="center">
  <a href="#quickstart"><b>Quickstart</b></a> &nbsp;·&nbsp;
  <a href="#keep"><b>Keep</b></a> &nbsp;·&nbsp;
  <a href="#find"><b>Find</b></a> &nbsp;·&nbsp;
  <a href="#connect"><b>Connect</b></a> &nbsp;·&nbsp;
  <a href="#serve"><b>Serve</b></a> &nbsp;·&nbsp;
  <a href="#docs"><b>Docs</b></a>
</p>

<br>

**engram** is a local-first memory, hybrid search, and knowledgebase engine over plain git Markdown, JSONL, and Obsidian repositories. It gives **Claude Code** and **Gemini / Antigravity** one-call recall over MCP or CLI on macOS and Linux, while keeping every record readable without engram.

- **[Keep](#keep):** Reads idle Claude Code and Gemini / Antigravity sessions each hour, extracts structured facts with frontier models, and enforces quote, number, date, and duplicate checks in code before committing to git.
- **[Find](#find):** Indexes each domain in a single SQLite file combining FTS5 full-text search, local CPU ONNX vectors (`sqlite-vec`), and a typed graph. Returns timelines and revision chains as single units.
- **[Connect](#connect):** Supports read-only Obsidian vaults, declarative JSONL/SQLite app stores, managed append-only records, and quote-checked compiled wikis via `<repo>/.engram/domain.toml`.
- **[Serve](#serve):** Runs `engramd` locally for warm embeddings, file watching, stdio MCP, localhost HTTP JSON, and hourly capture. The `engram` CLI also works standalone.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/loop-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/loop-light.svg">
    <img alt="The loop. Keep: you share information with Claude Code or Gemini in a session; the hourly filer checks each extracted fact with four code checks, writes the entry, and commits it to git; the hybrid index (FTS5, local ONNX vectors, and graph) indexes it. Find: you ask a question; one MCP or CLI call retrieves the match and linked entries in chronological order so your agent can answer." src="docs/assets/loop-light.svg" width="100%">
  </picture>
</p>

## Quickstart

**Prerequisites:** Python 3.12+, git, and [uv](https://docs.astral.sh/uv/). Background filing uses the `claude` (Claude Code) or `agy` (Gemini / Antigravity) CLI on your PATH.

Try engram against the included example repos in a throwaway index folder:

```sh
git clone https://github.com/rickdiculousli/engram.git && cd engram
uv sync
export ENGRAM_CONFIG=examples/config.toml ENGRAM_DATA="$(mktemp -d)"
uv run engram ingest --repo all
uv run engram search "basil bolted" --repo notes
uv run engram timeline "north bed" --repo notes
```

The first `ingest` downloads the local ONNX embedding model (~67 MB) once and indexes `notes`, `shop`, and `inner_work`. `search` returns the June correction with its revised July entry attached; `timeline` returns the north-bed story in date order.

Install `engram` and `engramd` globally on your PATH:

```sh
uv tool install -e .
```

Connect your own Obsidian vault or repository:

```sh
# Read-only Obsidian vault (does not modify files in your vault)
engram init ~/my-vault
engram search "your query" --repo my_vault

# Managed git record repo with starter .engram/domain.toml
engram init ~/my-notes --managed
```

## Keep

Every hour, `engramd` (or `engram capture run`) reads idle Claude Code and Gemini / Antigravity sessions, asks your configured frontier model for structured facts, and runs four checks in code before committing anything to git. Sessions with no durable facts produce no entries.

| Proposed fact | Action |
|---|---|
| Quote does not appear verbatim in your message | Dropped |
| Number does not appear in your message or the question you answered | Dropped |
| Date specifies a calendar day you did not mention | Narrowed to the month or year mentioned, or `not-sure` |
| Fact duplicates an existing entry | Dropped as a duplicate |
| Passes all checks | Written as an append-only Markdown entry and committed to git (pushed if `push = true`) |

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/filer-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/filer-light.svg">
    <img alt="The hourly filer waits until a Claude Code or Gemini session has been idle for an hour, then checks four extracted facts against 'picked about 3 kg of Sungold this week, the Brandywine are slow' from 2026-09-28. 'About 3 kg of Sungold picked this week' passes all four checks and is committed to git. '5 kg of Sungold picked' is dropped because 5 is not in the message. 'Brandywine slow to ripen' dated 2026-09-21 is filed with its date narrowed to 2026-09. 'Brandywine and Sungold in the north bed' is dropped as a duplicate of eyf525." src="docs/assets/filer-light.svg" width="100%">
  </picture>
</p>

File entries, external sources, or short ideas (`spark`) directly from the CLI:

```sh
engram add "First frost on the north bed" --body "Tomato leaves blackened overnight" --about story/frost --repo notes
engram source add --url "https://example.com/article" --repo wiki_domain
engram spark "Connection between soil temperature and germination" --repo wiki_domain
```

## Find

Every search combines FTS5 lexical matches with local ONNX vector similarity (`sqlite-vec`), then groups revision chains (`revises`, `supersedes`, `corrects`) into one result. Corrections are appended rather than overwriting earlier entries.

```sh
engram search "basil bolted" --repo notes              # hybrid search with revision chains
engram timeline "north bed" --repo notes               # full chronological thread + touched theory
engram now --repo inner_work                           # current standings, theory, upcoming items, last handoff
engram show hbugm6 --repo notes                        # open full record by 6-char id, ref, or path
engram show hbugm6 --as-of 2026-09-14 --repo notes     # view record as of a past date via git
engram trail belief/burden --repo inner_work           # chronological trail linked to a belief
```

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/versions-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/versions-light.svg">
    <img alt="In the record: an entry dated July and a correction dated June linked to it with revises. A search returns them as a single result: the June correction in full, with the July entry listed underneath as an earlier version. Earlier entries are preserved." src="docs/assets/versions-light.svg" width="100%">
  </picture>
</p>

## Connect

Each repository declares what it uses in `<repo>/.engram/domain.toml`. Folders with `.obsidian/` default to read-only `vault` mode; other folders default to `readonly`.

| Pattern | Config | Who writes | What engram indexes and provides |
|---|---|---|---|
| **Obsidian vault** | `mode = "vault"` | You | Notes, `#tags`, `[[wikilinks]]`, daily dates, and typed properties read-only. |
| **External app** | `mode = "readonly"` + `[sources.*]` | Your app | Declarative JSONL, SQLite, or Markdown stores (every JSON field indexed automatically) plus session summaries. |
| **Managed record** | `mode = "managed"` | Engram filer | Append-only facts, current status per tracked item (`now`), linked hypotheses (theory), working-session notes, and chronological belief histories (`trail`) from idle sessions. |
| **Compiled wiki** | `[wiki]` | Engram compiler | Saved external sources and short ideas (`spark`) compiled into quote-verified Obsidian concept and source pages. |

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/patterns-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/patterns-light.svg">
    <img alt="One engine connects four domain patterns configured in .engram/domain.toml: read-only Obsidian vaults, declarative external app stores (JSONL, SQLite, Markdown), append-only managed records, and quote-checked compiled wikis. All four feed a per-domain SQLite hybrid index (FTS5, local ONNX vectors, and typed graph) served over MCP, HTTP JSON, and CLI." src="docs/assets/patterns-light.svg" width="100%">
  </picture>
</p>

To onboard a new domain interactively with Claude Code or Gemini / Antigravity, use [`skills/engram-onboard/SKILL.md`](skills/engram-onboard/SKILL.md).

## Serve

Register `engram mcp` as a stdio MCP server in Claude Code or Gemini / Antigravity:

```json
{
  "mcpServers": {
    "engram": {
      "command": "engram",
      "args": ["mcp"]
    }
  }
}
```

Run `engramd` as a background user service for warm in-RAM embeddings, live file watching, hourly capture, and a localhost HTTP JSON API (`127.0.0.1:7432`):

```sh
engram install-service   # writes and starts a systemd user service (Linux) or launchd plist (macOS)
engram health            # index counts, sync timestamps, capture status, and problems
engram spend             # frontier LLM spend breakdown over the last 30 days
```

### File layout

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/arch-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/arch-light.svg">
    <img alt="File layout and runtime: engramd runs locally on 127.0.0.1:7432 with MCP, HTTP JSON, file watching, and hourly capture, while the CLI also runs standalone. Each repository contains .engram/domain.toml alongside plain git entries, links, and user files. ~/.config/engram/config.toml configures domains and models, and ~/.local/share/engram/ stores per-domain SQLite indexes and state.sqlite." src="docs/assets/arch-light.svg" width="100%">
  </picture>
</p>

- **Your records:** Plain git repos or Obsidian vaults on disk; `git push` runs only when a domain sets `push = true`.
- **Domain config:** `<repo>/.engram/domain.toml` (and optional prompt overrides in `<repo>/.engram/prompts/`).
- **Host config:** `~/.config/engram/config.toml` (override with `ENGRAM_CONFIG`).
- **Indexes & state:** `~/.local/share/engram/indexes/<domain>.sqlite` and `state.sqlite` (override with `ENGRAM_DATA`); every index can be rebuilt from your repos.

## Docs

- [Architecture](docs/architecture.md): system boundary, module responsibilities, data flow, invariants, and trade-offs.
- [Configuration](docs/configuration.md): every key in `~/.config/engram/config.toml` and `<repo>/.engram/domain.toml`.
- [Onboarding skill](skills/engram-onboard/SKILL.md): interactive agent guide for connecting a new vault, app store, managed record, or wiki.
- [README art](docs/assets/gen/README.md): scripts that generate the banner, logo, and dark/light diagrams.

## License

MIT.

<br>

<p align="center"><img alt="" src="docs/assets/logo.svg" width="60"></p>
