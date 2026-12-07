# Configuration

Engram validates both config files strictly on load (`extra = "forbid"`). Unknown keys or invalid types fail immediately with the file path and field name.

## Host Config (`~/.config/engram/config.toml`)

Set `ENGRAM_CONFIG` to load an alternate config file (fully isolated from `~/.config/engram/config.toml`). Set `ENGRAM_DATA` to override `~/.local/share/engram`.

```toml
owner = "Sam"
zone = "America/Los_Angeles"

[daemon]
host = "127.0.0.1"
port = 7432
capture_interval_min = 60
watch_debounce_ms = 500

[llm]
provider = "claude"            # "claude" or "gemini"
model = "opus"                 # frontier model
effort = "medium"              # low | medium | high | max
timeout_sec = 600
call_cap_usd = 5.0
weekly_cap_usd = 100.0
# fallback_provider = "gemini"
# fallback_model = "gemini-pro"

[embeddings]
mode = "local"                 # "local" (ONNX via fastembed) | "api" | "off"
model = "BAAI/bge-small-en-v1.5"
dimensions = 384

[sessions]
enabled = ["claude", "gemini"]
# claude_roots = ["~/.claude/projects"]
# gemini_roots = ["~/.gemini/antigravity-cli"]

[domains.notes]
path = "~/repos/notes"
remotes = ["github.com/user/notes"]
exclude = ["scratch/"]
sessions_from = []
enabled = true
```

## Domain Config (`<repo>/.engram/domain.toml`)

Loaded live from the repository. If absent, folders with `.obsidian/` default to `mode = "vault"` (strictly read-only) and other folders default to `mode = "readonly"`.

| Section | Purpose | Key fields |
|---|---|---|
| `[store]` | Storage & git commits | `mode` (`managed` \| `readonly` \| `vault`), `events_dir`, `commit`, `push`, `commit_message` |
| `[filing]` | Session capture & summaries | `enabled`, `kinds`, `occurrence_kinds`, `agreed_kinds`, `session_pause_min`, `sessions_start`, `sessions_exclude`, `summaries`, `show_in`, `narrowing`, `prompts_dir` |
| `[entities]` | Tracked items (`engram now`) | `kind`, `prefix`, `detail_field`, `statuses`, `ongoing`, `finished`, `plain`, `hidden`, `group`, `groups`, `ahead_kinds`, `whole_names`, `origin_kind`, `strip_pattern`, `drop_words`, `stale_days`, `stopped_recent_days` |
| `[theory]` | Theory graph & linking | `enabled`, `kinds.<name>` (`folder`, `stages`, `needs_note`), `moment_rels.<name>` (`label`, `means`, `targets`, `owner_words`), `sweep_schedule` (`off` \| `hourly` \| `daily` \| `weekly`), `suggestions_enabled`, `suggestions_quiet_days` |
| `[notes]` | Working-session notes | `folder`, `stopped`, `line_words`, `sections` (`name`, `by` = `owner` \| `guide` \| `guide_unanswered`) |
| `[beliefs]` | Chronological belief trails | `kind`, `belief_kind`, `rel`, `under_rel` |
| `[threads]` | Dynamic thread creation | `create` (kinds filer may start in owner's words), `about_prefixes` |
| `[wiki]` | Compiled Obsidian wiki | `folder`, `pillars`, `plain`, `posts` (`path = "draft" \| "published"`) |
| `[sources.<name>]` | Declarative external readers | `kind` (`jsonl` \| `sqlite` \| `markdown` \| `python`), `path`, `glob`, `query`, `id_field`, `date_fields`, `title_fields`, `thread_fields`, `author_field`, `revision_key`, `disagree_key`, `way_fields`, `everyday_skip`, `milestone`, `on_request`, `module`, `read_fn`, `sync_fn` |
| `[retrieval]` | Ranking, lenses & people | `exclude`, `spines`, `whole_docs`, `index_events`, `weights`, `lenses.<name>`, `folder_boost`, `folder_words`, `people.<id>` (`name`, `aliases`, `say`, `roles`) |

Optional prompt overrides are loaded from `<repo>/.engram/<prompts_dir>/<stage>.txt` (for example `file.txt` and `summary_rules.txt`).
