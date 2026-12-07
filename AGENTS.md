# engram

Local-first memory, hybrid search, and knowledgebase engine over plain git Markdown, JSONL, and Obsidian repositories. `README.md` indexes the project documentation (`docs/architecture.md`, `docs/configuration.md`, `skills/engram-onboard/SKILL.md`).

Host-specific setup (`local/AGENTS.md`) and owner decisions (`.engram/README.md`, its own gitignored repository) are not tracked here. In a git worktree, read them from the main checkout (the first path printed by `git worktree list`).

@local/AGENTS.md

## Working rules

- **Record owner decisions first:** When the owner makes or changes a decision about engram, update `.engram/README.md` and commit it in `.engram/` before updating public docs. Domain-specific decisions belong in that domain repository's `.engram/README.md`.
- **Keep this repository free of personal data:** This repository is public. Do not commit owner names, real paths, hostnames, configured domain names, or real record contents. Indexes, logs, and runtime state belong in `~/.local/share/engram/` (`ENGRAM_DATA`). Use fictional fixtures in `examples/` and `tests/`.
- **Keep docs accurate to the current code:** Update `docs/architecture.md`, `docs/configuration.md`, `README.md`, or `skills/engram-onboard/SKILL.md` when behavior changes. Describe current behavior only; omit changelogs and historical measurements.
- **Prefer subtraction:** Remove dead code and obsolete config when replacing behavior rather than layering compatibility shims.
- **Verify before committing:** Enable the repo hooks once per clone with `git config core.hooksPath .githooks`. Run `uv run pytest -q` and `uv run python .githooks/instance.py` before committing.
- **Commit each finished unit of work.**
