# Data model

How a record repo engram files for stores its record. A repo engram only reads keeps its own storage, and its pack's reader gives engram the records ([technical](technical.md#packs)).

| Kind | What it is | Stored as | Changes by |
|---|---|---|---|
| **Entry** | something that happened or was said | one markdown file in the repo's `events/` | adding entries; never edited or deleted |
| **Raw source** | outside material: documents, data files, sessions | the repo's reference folders; Claude Code's session files | never changes; a new version is a new row |
| **Source and spark** | what the owner hands over to be compiled (a page, a video, an image, a scribble, a quote), and their own passing thought | an entry each ([below](#sources-sparks-and-the-wiki)) | adding entries |
| **Document** | an argument or a real-world item revised as a whole | markdown files | edited in place; its history is git |
| **Thread** | a small document with an id and a lifecycle: a story, a recurring thing, a series, a question; or a theme, person or past event the filer started (`[threads] create`) | one markdown file per thread; a started one, a `thread` entry per name | its definition is edited in place; its status changes by entries; a started one changes only by entries and dated links |
| **Status and link** | a thread's state; a relation between two things | `status` entries; lines of `events/links.jsonl` | adding; the latest status wins |
| **Note** | one working session, in the owner's and the guide's own words, a section each for what the repo's pack names | one markdown file in the repo's notes folder (`[notes] folder`), its id and path from the session's first message | written once; never edited, a correction is an entry that `corrects` it |

## Entry files

Each entry's path and id come from the recording time, which is always exact: `events/YYYY/MM/YYYYMMDD-HHMMSS-<kind>-<hash4>.md`. The id is the file stem. `hash4` comes from the content hash, so concurrent writers don't collide. There's no slug, so paths and commit lists can't carry a headline with private detail in it. Every `.md` under `events/` but `events/files/` is an entry: one whose front matter is missing or doesn't parse stops the read, naming its path, rather than drop out of the record.

```markdown
---
id: 20261012-090000-observation-a1b2c3
title: First frost on the north bed
date: 2026-10-12
recorded: 2026-10-12T09:00:00-07:00
kind: observation
about: [story/frost]
by: owner
---
- the tomato leaves blackened overnight
```

The fields:
- **`date`:** `YYYY`, `YYYY-MM`, `YYYY-MM-DD` or `not-sure`, as the local calendar date. `approx: true` prints the date with `~` and makes it a range anchored to `reported`, when the owner said it, else to the entry's id day ([search](search.md#periods-and-as-it-stood)).
- **Fuzzy dates:** `as_said` holds the owner's exact words, anchored to `reported`; `range_from` and `range_to` give the span, and set the entry's range when both are there; `landmark: <slug>` names the life event a firm entry dates (`engram add --landmark`), or pins a memory's date to it. A narrowing is a new entry with `supersedes` and `narrowed_by: <source>`.
- **`by`:** whose claim it is: an outside source (`<role>:<name>`), the owner's id, `with-claude`, or `claude-suggestion` with `status: considering | adopted | dropped`, which only the owner changes; a theory thing `by: claude-suggestion` is the guide's idea, `proposed` until he speaks of it ([technical](technical.md#the-theorys-own-kinds-and-the-guides-suggestions)). `confidence` holds the claimant's words, or the record's status.
- **`author`:** who wrote the file: the owner, `claude` or `feed`.
- **`supersedes`:** marks a correction; search ranks the superseded entry at half. `engram add --supersedes` writes the `supersedes` link beside it, the link chains read.
- **`recorded`:** when it was filed; a narrowing keeps its recollection's. A migrated entry uses the author time of the first commit that held it, so reruns give the same ids.
- **Prospective items:** kind `plan`, with `target` and `as_of`.
- **A row he typed in his own app** (the kind `[app] kind` names): `said`, its words, and `source: typed in <reader>, <ref>`, the row it was saved from once ([technical](technical.md#the-filer)).
- **A stated belief** (the kind `[beliefs] kind` names): `said`, his words as typed, `context`, the guide's turn before them, and `chat`, the chat's id ([technical](technical.md#stated-beliefs)).
- **Append-only:** a commit may add files under `events/` but never modify or delete one. The only exception is `engram fix`, for a mechanical error ([technical](technical.md#mechanical-errors)) or a slip corrected in the session that filed it ([the filer](technical.md#the-filer)); something learned later is a new entry and a `revises` link.
- **Frontmatter** is YAML, because GitHub mobile renders it as a table. It's parsed with PyYAML's `BaseLoader`, so `NO` stays a string, `1.50` keeps its zero, and dates stay text. An entry may end on its closing `---` with no newline after it; a document whose last line is its only other `---` has no front matter and keeps its text.

Each repo names its own entry kinds in its pack (`kinds`); `interpretation`, `plan`, `revision`, `status` and `link` serve every area.

## Documents

- **Their history is git.** For each commit, the message and the changed lines can be read; renames are followed.
- **Consequential changes carry their reasons as entries.** A theory's status change is a `status` entry, with its reason and evidence.
- **No page is generated from the store.** A page is written by hand, drafted fresh for a reader, or, in a compiled area, written into `wiki/` by the compiler ([below](#sources-sparks-and-the-wiki)).

## Links

Every link is one line of `events/links.jsonl` (from, to, family, rel, stories, date, note), appended to and never edited. Reverse links are computed. Each repo names its link families and rels in `engram.toml` (`[links.<family>]`): a timeline family (`led-to`, pointing forward in time; `joined-into`, `split-into` and `ended` between threads; `placed-on`, an entry put on a thread, with `off` the one it leaves), a theory family (loop steps and joins, each with a strength), an evidence family (`strengthens`, `weakens`, `supersedes`), or in its place the moment kinds a record names (`[links.moment]`, [technical](technical.md#the-evidence-sweep)), and `cites`. Corrections are `revises`, `supersedes` and `disagrees`; an entry correcting a note `corrects` it, and the note stays as it was.

**Link ends:** an entry id, a theory thing (`<kind>/<id>`), a document by its stable id (`doc-k7f2qa`) or one of its sections (`doc-k7f2qa#h3kq`), with `from_hint`/`to_hint` holding the path and heading as they read when the link was written. Ids and anchors live in `events/docs.jsonl`, appended to only ([technical](technical.md#stable-document-ids)). An end written as `path#Heading` stays as written and resolves through the registry. A stated belief's link to a belief may carry `loose: true`, a partial fit.

## Sources, sparks and the wiki

An area whose knowledge needs ingesting (the owner hands things over rather than reports facts) is compiled: what's handed over is kept as saved, and Claude builds a wiki from it that the owner reads in Obsidian ([technical](technical.md#the-compiled-wiki)).

- **A source** is an entry of kind `source`: `form` (page, video, image, note or quote), `title`, `by` (its author or speaker, `other:<name>`), `url`, `transcribed_by` when a model read its text from a video or an image; its body is the text, no markup. A file handed over is kept beside it as `events/files/<sha256>.<ext>`, named in its `file:`, and is append-only like every event file. `engram source add` writes one.
- **A spark** is an entry of kind `spark`, `by` the owner, in their words; `sparked_by` names a source that set it off without being its point.
- **Posts** are the `.md` files under the folders `[wiki] posts` names (`{"drafts/" = "draft", "site/posts/" = "published"}`), read as HEAD holds them; each gets a stable id at its first compile, so a move to another folder (publishing) is followed.
- **The wiki** is `wiki/`, committed, and changed only by the compiler. The owner's own writing is linked whole, never quoted into fragments.
  - `wiki/concepts/<Name>.md`, a page per concept: properties `aliases`, `tags` (`concept` and its pillar) and `pillar`; a `> [!summary]` callout on what the concept means in the owner's thinking; then, empty ones left out, "What the sources say" (each source's words in a `> [!quote]` callout titled by its page, then its position in one short sentence), "The case against" (each steelman a `> [!warning]` callout, from a source with its words or Claude's own, ending `Answered: “<quote>” (<link>)` or `Unanswered.`), "In your writing" (each draft or post that uses it, with a line on how, then the owner's sparks on it, verbatim) and "Related".
  - `wiki/sources/<Title>.md`, a page per source: properties `by`, `url`, `kind`, `date`, `tags`; its summary; "Key quotes"; "Concepts", every concept it bears on; "Sparks it set off".
  - `index.md`, the concepts by pillar, and `open.md`, what's open; both written by code from the other pages.
- **`[wiki]`** in `engram.toml` says which folders hold posts, the index's sections and the folders kept plain ([config](config.md)).

## `.engram/engram.toml` (one per record repo)

```toml
[domain]
name = "notes"
events_dir = "events"
commit = "per-write"                     # commit every write, so a phone shows it at once
commit_message = "engram: {kind} {date}"
push = true

[about]
prefixes = ["story", "series", "node", "loop"]

[links.timeline]
rels = ["led-to", "split-into", "joined-into", "ruled-out"]
[links.theory]
rels = ["feeds", "amplifier"]
weights = ["high", "medium", "low", "open"]
[links.evidence]
rels = ["strengthens", "weakens", "supersedes"]
```

The same file holds the record's theory kinds, its index and search settings, its rewiring and what it switches on (notes, stated beliefs, threads the filer may start, the app's rows, the value review). [Config](config.md) lists every key and what each switch needs; a key it doesn't list is an error.

## The library

engram is a Python package (3.12 or later, stdlib `sqlite3`, PyYAML), installed as a tool. A record repo uses the command line; its own tools may import the library.

```python
from engram.store import Store

st = Store("examples/notes")
with st.transaction():                   # one lock, the adds, one commit of exactly those paths
    st.add({"kind": "observation", "date": "2026-10-13", "about": ["story/frost"], "title": "..."}, "...")
st.events(kind="observation", about="story/frost")
```

## A transaction

1. Take an exclusive `flock` on `<repo>/.git/engram.lock`, and read the entries afresh, so a duplicate check sees what another writer filed meanwhile.
2. Write each entry to a temporary file, then rename it into place; any other file it writes or deletes (a page, a note, engram.toml) goes through it too (`write`, `remove`), which keeps what that path held first.
3. `git commit --only` those paths as they are on disk, so anything else that's staged stays out; a path git doesn't know yet is first marked to be added (`git add -N`), so the index holds nothing of engram's before the commit does. While another git holds the index (an editor's `git status`), each step waits for it a few seconds (`INDEX_WAIT`), then fails with git's words. With HEAD on no branch (a rebase under way, say) the commit is refused: it would sit on no branch, and the rebase's abort would drop it after the session's mark had moved. The hourly job then leaves that repo's sessions due and makes no call for them, its run's error saying why, so they're filed once HEAD is back on a branch.
4. Release the lock; the next search's refresh takes the entries into the index.
5. Push, outside the lock.

If the commit fails (a refusing pre-commit, say), the transaction takes back what it wrote and nothing else, before it raises: its new entry files are deleted, links.jsonl and docs.jsonl are cut back to their old lengths, each other file it wrote or deleted is put back as it found it, and the paths it marked are unmarked. The owner's own edits and staging, in those files too, stay as they were. A stop (SIGTERM, Ctrl-C) that comes during the commit or a take-back is raised once it's done, so git is never cut off holding the index, and a commit that landed stands.

## Pushing

- **Normal case:** push after every commit.
- **Rejected push:** fetch, rebase onto the upstream, the owner's merges kept (`--rebase-merges`), and push once more; a merge a rebase can't make again as it stands stops it, for the owner to merge the upstream in (`git pull --no-rebase`) and push. Entry files can't conflict, because every one is a new path. Never forced.
- **The rebase can't apply** (a file both sides changed, links.jsonl and docs.jsonl included when each side appended to them, or an untracked file the upstream adds), or uncommitted changes or a rebase, am, merge, cherry-pick or revert of the owner's under way would be in its way: the rebase is aborted or never started, so the repo is left as it was, and `engram health` says why in one line, the conflicting files first. An abort git refuses, tried again for a few seconds while another git holds the index, says the repo is mid-rebase. While a rebase is under way (HEAD detached), each push says so in engram's line; a repo git can't read keeps git's own. A rebase that conflicted is tried again only once the upstream moves or the HEAD it ran from leaves the branch, so the owner's working tree isn't reset every hour or at every filing. It runs under the repo's write lock, so no engram write lands while it runs, and a stop that comes during it waits for git, then aborts what's left of it, so the run ends with the branch back.
- **A failed push** is recorded and retried hourly, rebase included ([technical](technical.md#the-filer)).

## The pre-commit

A set-up repo's core.hooksPath points at a tracked `.engram/hooks/` whose pre-commit runs `engram lint --staged` (entry files append-only, links.jsonl and docs.jsonl append-only, the node list may only lose rows; a moved or deleted document, or a renamed or removed heading, that a link points at needs its new home in docs.jsonl, and any move git sees of a document with an id is recorded there; `wiki/` changes only in the compiler's commits, and wiki syntax stays out of the folders `[wiki] plain` names), after any pre-commit the repo had. Drift from the rewiring is `engram health`'s to show. This hook is the real enforcement.
