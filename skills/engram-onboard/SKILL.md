---
name: engram-onboard
description: Connects a folder, git repository, or Obsidian vault to engram and generates `.engram/domain.toml`. Use when onboarding a new knowledgebase or configuring a domain.
---

# Onboarding a Domain to Engram

Without a matching `domain.toml`, a repository defaults to read-only indexing and skips managed filing, entity tracking, theory links, or wiki compilation.

## 1. Choose the domain pattern

Ask which pattern fits the repository (a domain can combine external sources with session summaries):

- **Obsidian vault (`mode = "vault"`):** Read-only. Run `engram init <vault-path>` to index notes, `#tags`, `[[wikilinks]]`, daily dates, and typed frontmatter links without modifying vault files.
- **External app (`mode = "readonly"`):** Another tool writes JSONL, SQLite, or Markdown files and engram only reads them. Add `[sources.<name>]` entries to `.engram/domain.toml` (all JSON fields are indexed automatically) and set `[filing] summaries = true` to index session summaries.
- **Managed record (`mode = "managed"`):** Background capture extracts durable facts from idle Claude Code and Gemini / Antigravity sessions into append-only Markdown files under `events/` and `events/links.jsonl`.
- **Compiled wiki (`mode = "managed"` + `[wiki]`):** Save external sources with `engram source add` and short notes with `engram spark`; engram compiles quote-verified concept and source pages in `wiki/`.

## 2. Gather required settings

For `managed` or `readonly` repositories, ask only what affects `domain.toml`:

1. What are the 2–4 questions you expect to ask this domain most often?
2. Which dated entry kinds belong here (for example `observation`, `decision`, `visit`, `practice`, `spark`)?
3. Do you track ongoing items with statuses (`[entities]`, such as medications, practices, or projects)?
4. Do you want a theory graph (`[theory]`), working-session notes (`[notes]`), or a compiled wiki (`[wiki]`)?
5. Should engram commit and push automatically (`[store] commit`, `push`)?

## 3. Configure and verify

1. Register the repository in `~/.config/engram/config.toml` under `[domains.<name>]` via `engram init <path>`.
2. Write `<repo>/.engram/domain.toml` containing only the sections the domain uses.
3. Run `engram ingest --repo <name>` and `engram health` to confirm there are no config or parse errors.
4. Run 2–3 representative queries with `engram search` and `engram timeline` and inspect the results with the user.
5. Register `engram mcp` in Claude Code or Gemini / Antigravity so agents can query engram directly over MCP.
