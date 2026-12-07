---
name: engram-onboard
description: Interactive setup skill for bringing a new repo, folder, or Obsidian vault onto Engram v2. Interviews the user on how they use the knowledgebase and generates a clean `.engram/domain.toml`.
---

# Onboarding a Knowledgebase to Engram v2

Use this skill when a user wants to connect a new folder, git repo, or Obsidian vault to Engram.

## 1. Pick the mode

Ask the user which pattern fits this area (an area can combine external sources with summaries):

- **Obsidian vault (`mode = "vault"`):** Zero edits to the vault. Run `engram init <vault-path>` and you're done — tags, wikilinks, daily notes, and typed frontmatter links are indexed immediately with hybrid FTS5 + local vector search.
- **External tool + talk (`mode = "readonly"`):** Another app writes structured JSONL, SQLite, or Markdown files; Engram never writes there. Add `[sources.<name>]` tables to `.engram/domain.toml` (all JSON fields are indexed automatically) and set `[filing] summaries = true` to keep session summaries searchable.
- **Managed record (`mode = "managed"`):** Engram files durable facts from idle Claude Code and Gemini/Antigravity sessions into append-only Markdown entries under `events/` and `events/links.jsonl`.
- **Compiled wiki (`mode = "managed"` + `[wiki]`):** Hand over links, quotes, transcripts, or files via `engram source add` and sparks via `engram spark`; Engram compiles and maintains verified Obsidian concept/source pages in `wiki/`.

## 2. Interview (short, concrete)

For `managed` or `readonly` repos, ask only what changes `domain.toml`:
1. What are the 2–4 questions you most often ask this repo?
2. Which kinds of dated entries belong here (e.g. `observation`, `decision`, `visit`, `practice`, `spark`)?
3. Do you track ongoing things with statuses (`[entities]` — e.g. medications, practices, projects)?
4. Do you want a theory/model graph (`[theory]`), working-session notes (`[notes]`), or a compiled wiki (`[wiki]`)?
5. Should Engram commit and push automatically (`[store] commit`, `push`)?

## 3. Write config & verify

1. Register the repo in `~/.config/engram/config.toml` under `[domains.<name>]` (`engram init <path>`).
2. Write `<repo>/.engram/domain.toml` with only the sections the repo actually uses.
3. Run `engram ingest --repo <name>` and `engram health` to confirm zero config or parse errors.
4. Test 2–3 real questions with `engram search` and `engram timeline` and inspect the results with the user.
5. For Claude Code or Gemini/Antigravity, register the MCP server (`engram mcp`) so agents query Engram directly with no extra CLI boilerplate in `AGENTS.md`.
