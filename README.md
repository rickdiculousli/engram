<p align="center">
  <img alt="engram: local-first memory, hybrid search, and knowledgebase engine over plain git Markdown and JSONL repos" src="docs/assets/banner.svg" width="100%">
</p>

<p align="center">
  <a href="pyproject.toml"><img alt="Python 3.12+" src="https://img.shields.io/badge/python-3.12%2B-ff8a2a?style=flat-square&logo=python&logoColor=white&labelColor=161b22"></a>
  <a href="docs/architecture.md"><img alt="SQLite FTS5 + sqlite-vec" src="https://img.shields.io/badge/index-SQLite_FTS5_%2B_vec-ffb35a?style=flat-square&logo=sqlite&logoColor=white&labelColor=161b22"></a>
  <a href="docs/architecture.md"><img alt="Plain git Markdown & JSONL" src="https://img.shields.io/badge/store-plain_git-e8590c?style=flat-square&logo=git&logoColor=white&labelColor=161b22"></a>
  <a href="LICENSE"><img alt="MIT license" src="https://img.shields.io/github/license/rickdiculousli/engram?style=flat-square&color=8b949e&labelColor=161b22"></a>
</p>

**engram** is a local-first memory, hybrid search, and knowledgebase engine over your own plain git Markdown, JSONL, or Obsidian repos. It serves **Claude Code** and **Gemini / Antigravity** over MCP or CLI, runs completely on your own machine (macOS or Linux), and keeps your records readable without engram.

- **Hybrid search in one SQLite file:** Combines SQLite FTS5 (exact terms, codes, dates, phrases) with local CPU ONNX embeddings (`sqlite-vec` + Reciprocal Rank Fusion) — zero external database servers, 100% private.
- **Time-ordered timelines & revision chains:** Corrections never erase; a fact and its revisions return as one unit, and `engram timeline` returns full chronological threads with touched theory nodes.
- **Zero-friction onboarding:** Bring an Obsidian vault read-only (`engram init ~/my-vault`), read an external app's JSONL/SQLite stores with zero schema drift, manage append-only facts filed from idle Claude and Gemini sessions, or compile a verified Obsidian wiki.
- **Frontier-only structured filing:** Background capture reads idle Claude Code and Gemini/Antigravity sessions using frontier models with native `--json-schema` enforcement and code-checked verbatim quote, number, and date invariants.
- **Local daemon + standalone CLI:** `engramd` keeps embeddings warm in RAM, watches repos for live incremental indexing, exposes MCP + local HTTP JSON (for UIs), and runs periodic capture. The `engram` CLI also works standalone with no daemon.

## Quickstart

Requires Python 3.12+, git, and [uv](https://docs.astral.sh/uv/).

```sh
git clone https://github.com/rickdiculousli/engram.git && cd engram
uv sync
ENGRAM_CONFIG=examples/config.toml ENGRAM_DATA="$(mktemp -d)" uv run engram ingest --repo all
ENGRAM_CONFIG=examples/config.toml ENGRAM_DATA="$(mktemp -d)" uv run engram search "basil bolted" --repo notes
```

Install globally on your PATH:

```sh
uv tool install -e .
```

### Connect your own Obsidian vault or repo (60 seconds)

```sh
# Read-only Obsidian vault (never modifies a single file in your vault)
engram init ~/my-vault
engram search "your query" --repo my_vault

# Or start a managed git record repo
engram init ~/my-notes --managed
```

### Connect Claude Code & Gemini / Antigravity via MCP

Register `engram mcp` as a stdio MCP server in Claude Code or Gemini/Antigravity:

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

Or run the always-on local daemon (`127.0.0.1:7432` HTTP JSON + live file watching + hourly capture):

```sh
engram install-service   # installs systemd user service on Linux or launchd plist on macOS
engram health
```

## Four Knowledge Patterns

Every domain declares only what it uses in `<repo>/.engram/domain.toml` (loaded live — no pinning or release ceremony):

| Mode / Capability | Who writes | What engram does |
|---|---|---|
| **Obsidian vault** (`mode = "vault"`) | You | Indexes notes, `#tags`, `[[wikilinks]]`, daily dates, and typed link properties read-only. |
| **External app + talk** (`mode = "readonly"` + `[sources.*]`) | Your app | Declaratively indexes JSONL/SQLite/Markdown (all JSON fields indexed automatically — zero schema drift) plus verified session summaries. |
| **Managed record** (`mode = "managed"`) | Engram filer | Files durable facts, entity standings (`now`), theory graphs, working-session notes, and stated-belief trails from idle Claude & Gemini sessions into append-only Markdown + `events/links.jsonl`. |
| **Compiled wiki** (`[wiki]`) | Engram compiler | Saves external sources (`engram source add`) and sparks (`engram spark`) and compiles verbatim-verified Obsidian concept and source pages. |

Use the interactive onboarding skill in [`skills/engram-onboard/SKILL.md`](skills/engram-onboard/SKILL.md) to set up a new domain with Claude or Gemini.

## Docs

- [Architecture](docs/architecture.md): system boundary, deep modules, data flow, invariants, and trade-offs.
- [Configuration](docs/configuration.md): every key in `~/.config/engram/config.toml` and `<repo>/.engram/domain.toml`.

## License

MIT.
