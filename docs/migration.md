# Migration

How a record repo is changed onto engram's shape, or changed again after: how a rewiring lands ([shape](shape.md#rewiring-a-repo)). Each phase ends at a gate that's checked before the next starts, and each gate's result, as counts, is in the message of the commit that passed it.

Two rules hold in every phase:
- **No opaque scripted rewrites of repo files.** Changes land as reviewable per-file commits, after the owner has seen their pages before and after.
- **Gated curation steps ask the owner for real inputs** before writing.

## In order

1. **Preconditions:** the repo's uncommitted paths are inspected and committed, the tree is clean, and it's tagged before anything moves.
2. **Questions, as the repo's paradigm** ([evaluation](evaluation.md#question-sets)): independent review with chain keys, a baseline run on today's index, the owner's review of the paradigm and grid, then the set frozen and a third sealed.
3. **Inventory:** `engram rewire analyse <repo>` lists every dated heading with its section, list line, table row, other dated line and jsonl row, each folder's files and fields, reading dates as the record writes them. Every row gets one mapping: an entry kind, a link, a status, document text left in place, or not migrated with a reason. The same pass places each row on its threads with its links and `by`, drafts the vocabulary of recurring things for the owner to confirm, repairs from the record itself (each repair citing its source), writes the gap list of what only the owner knows (checked against the whole current record first, so no repeat or settled item reaches them), and flags outdated analyses without rewriting them.
4. **Scratch iterations,** the real repo untouched. Each clones the tag into `~/.local/share/engram/scratch/<domain>/iter-N/`, migrates with a candidate split, lints, builds a scratch index, measures by script, and writes `iter-N/report.md`: recall by thread and kind, every miss with its cause, split statistics, and the owner's pages before and after. Candidate splits, weights and lenses are compared the same way. Iterations continue until the tuning set meets the bar (Decisions, "What engram is", in the private `.engram/README.md`), and then the held-out set must reach the same.
5. **Review and apply:** the owner sees their pages before and after, the gap list, the facts the migration couldn't infer, and the analyses flagged as outdated. On their OK, the chosen migrator runs from the tag, one commit per source file.
6. **Switch over:** the instruction rewrite covers finding, filing and the weekly refinement's section (`skills/engram-rewire/agents.md`) only, and the owner sees its diff first. A clean-up that edits entries lands before `engram setup` turns on the append-only check. Then `engram setup <repo>`, and one push.

**The gate,** before switching over:
- The paradigm and grid are reviewed, and the sets are frozen.
- For tuning and held-out, by script: every single fact in hand after one move, every frame question's records in one timeline call, both cheaper than grep. Then a small live check.
- Every recurring thing's timeline holds all of its occurrences, and every timeline row links to its source.
- Every summary passes lint, including the attribution and quote checks.
- The inventory is 100% mapped, and every round-trip difference is explained.
- `engram lint` passes, and `engram callers --deleted <paths>` returns zero hits.
- A handful of advisor prompts from the owner's past sessions (a check-in, something new, a decision, a status question, a history lookup) are answered with correct citations.
- Every page passes GitHub's markdown renderer, and every relative link resolves.

**Escape hatch.** Until the first new entry lands, a migrator bug is fixed by resetting to the tag and re-migrating. After that, a mechanical error is edited out with `engram fix` ([technical](technical.md#mechanical-errors)).

## When the command line changes

A record repo's instruction files (`AGENTS.md`, `CLAUDE.md`, its skills) quote engram commands, and a spelling engram no longer takes fails the advisor mid-session. When engram's command line changes, each repo's instruction files are read for the commands it refuses (`engram.cli.refused`), in a scratch clone, and each is rewritten to the new spelling, in one commit; the owner sees the diff before it lands, as any instruction rewrite. `refused` reads a command, or an old option on its own, quoted in backticks; the repo is also searched for each old option by name (`git grep -n -e <the option>`), which finds it in a fenced block and in a pack's tests. The rewrites, as the command line now is, are `engram.cli.RENAMED`: each option engram stopped taking, with the one that replaced it. Today that is one: the option that named a domain is `--repo <name>`, on every command that took it.

## A pack in the old form

A pack kept as one `.engram/__init__.py` setting `pack = Pack(...)` moves to the form engram reads ([shape](shape.md#a-pack)) once, in a scratch clone of its record repo, as one commit:

1. **Convert:** `uv run python bench/convert_pack.py <clone>/.engram --old-core-defaults` writes `pack.toml`, `prompts/` and, for a pack with readers, `readers.py` (the module cut to what its readers need) beside `__init__.py`. It prints each prompt with the first 16 hex of its SHA-256, loads both forms and says "the same pack" when every prompt's bytes and every field are equal, a thing's name forms over a fixed set of names; it stops, saying what, at anything config can't say, and writes only inside the folder it's given. The option writes into the pack what core gave every pack before this form (the statuses of a thing still going, stopped and left unsaid, and what a way in's names lose): a way in's phrases show in neither the proof nor the pages, so a pack made before this form converts with it.
2. **Prove the pages:** `uv run python bench/pages.py <clone> <clone>/.engram <clone>/.engram --code <the release's checkout> <this checkout>`, with the scratch copy's `ENGRAM_CONFIG` (its owner, zone and the domain's settings) and `--data <its data folder>` for an area whose pages read its summaries, renders every page the repo renders under each: the picture of where things stand, the theory, the lenses, each timeline by name, the wiki's index and open pages and a vault's session pages. It says "identical", or names each page that differs, which the owner then sees before and after; pages it proves identical aren't shown. Each side reads its own copy of the clone and the data, with every model call refused.
3. **Its tests drive both codes:** a pack's tests write each session line with a working folder (`cwd`), the record's own path, since a session without one is in no repo, and call `ingest` without naming the repo (`cli.main(["ingest"])`, or with `--source <name>`), which the release and this code read alike for a test's config of one area. They pass on both before the pin moves: a box's pre-commit runs each pinned pack's tests against the commit being made.
4. **The commit keeps `__init__.py`:** the release before this form reads only that file and leaves the new ones alone, and engram from this form on reads only the new ones, so either code runs from the same pin. The pin moves to that commit before the flip. Once every box runs code that reads the new form, a later commit deletes `__init__.py`, through this page like any record-repo change.
5. **Words a pack lacks,** such as the linking job's `sweep` and `sweep_confirm` (`examples/inner-work/.engram/prompts/` holds a pair), land as prompt files in a commit after the conversion, their diff shown to the owner first; the release, reading only `__init__.py`, never sees them.

## What gets deleted

Each deletion lands in the same phase as its replacement, and only after a check shows engram holds all of it: hand-kept state, rendered logs and joins, staging pages, the old capture machinery and the repo's own shape checks give way to entries, threads with status entries, the theory graph, `engram now` and `engram lint`. `engram callers --deleted <paths>` must return zero hits. The repo's skills keep their judgment and read through engram.

## Risks

| Risk | Mitigation |
|---|---|
| The migration loses nuance between entries | inventory at 100%; every round-trip difference explained; the owner's review before apply |
| Claude Code changes its session format | prefix-hash checks; re-ingest as a new version; parse failures counted |
| Ingested text carries instructions | results returned as quoted data; hits treated as leads |
| One area's content surfaces in another project | one index file per domain; classification; scope by repo identity |
| A remote diverges | fetch and rebase; a conflict is aborted, the repo left as it was, and health says why |
| Eval runs write real data | sandbox mode |
