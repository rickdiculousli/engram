# Operations

## Where things live

| Thing | Lives in |
|---|---|
| `engram` repo: code, schema, tests, benchmarks, docs; no personal data | a clone on each box that runs it |
| each area's record and its pack (`.engram/`) | the area's own record repo |
| indexes, usage logs, summaries, question sets and results | the data folder, `~/.local/share/engram/` (`ENGRAM_DATA`), one index file per domain; `paths.DATA` lists every entry engram writes there, and agents' notes go in its `work/` |
| engram's config: the owner and their time zone, the domains and the pack commit each runs, the archive's mirror, the second box ([config](config.md)) | each box's `~/.config/engram/config.toml` (`ENGRAM_CONFIG` lays a file over it) |
| packs as pinned, extracted read-only; each release's tag and pins | `~/.local/share/engram/packs/<domain>/<commit>/`, `releases.jsonl` |
| the archive | the box `[archive] mirror` names, `~/.local/share/engram/archive.sqlite` |

## Jobs

| Job | Runs |
|---|---|
| re-read the record files | inside `engram search` and `engram timeline`, when the files changed since the last read; a pack's own sources, which git doesn't show changing, when that read is over 15 minutes old; everything, with what's built by searching the record, at the end of each hourly run and in `engram ingest` ([technical](technical.md#when-the-index-is-read)) |
| re-read the sessions | inside `engram search`, whenever the last read is over 15 minutes old |
| the hourly filer, `engram capture run` (a timed job; it also narrows a roughly dated entry when a dated document turns up ([technical](technical.md#the-filer)), compiles a compiled area's due items into its wiki, and writes a vault's session pages ([summaries](summaries.md#a-vaults-sessions))), plus each set-up repo's session-start check and pre-commit lint and drift check | every hour, at session start, at each commit, all through `~/.local/bin/engram` |
| the hourly job on its own, `engram capture install`, for domains whose summaries are on where no repo is set up, with the session-start check `engram setup` also puts in the owner's own Claude Code settings (`engram capture check --anywhere`): in every folder but a set-up repo's own, whose check says it, it repairs every set-up repo's pieces and the box's timed jobs and says the one line a set-up repo's session start says when something still fails ([technical](technical.md#setup)); `engram capture uninstall` removes the job and that check, the settings put back byte for byte, once no set-up repo runs on them. Tearing down the last set-up repo leaves the job while a domain's summaries are on, and the check while `capture install` stands | every hour, and at every session start |
| the weekly refinement, `engram refine run` (a timed job, `engram refine install`): one pass per repo engram serves, those `[refine] serves` lists where it's set, under `[refine] weekly_cap` | Saturday 04:00, or on wake; Sunday and Monday catch-ups skip a repo whose pass this week landed, is running or cost something, and retry one that failed for under $1; `engram refine run --repo NAME` starts one pass on its own and returns |
| the evidence sweep, the linking job ([technical](technical.md#the-evidence-sweep)): each domain the weekly pass serves whose pack has `sweep` words, run by `engram refine run` before the passes, under its $10 stop and the week's cap; what's new or changed since its last read, against what the record's link kinds point at (the loops and Discoveries unless it names its own), each link confirmed by a second call | with the weekly refinement, once a week by its own mark (a `--repo` run or a catch-up doesn't repeat it); skipped when the repo is paused; a dry run runs nothing. Where `[links.moment] hourly` says so, also in the hourly job after filing, paused or not, a day's wait after a run that stopped at its cap. `engram theory sweep --repo NAME [<thing>]` runs one by hand (one thing, for a look-back), `--replay FILE` lands an approved set with no model calls |
| rebuild drill: copy the index files first, rebuild from the session mirror, compare counts and scores | after any schema change (changes are additive, so rarely) |
| the daily copy to a second box, `engram daily run` (a timed job, `engram daily install`; the daily copy plugin, `src/engram/plugins/daily_copy/`): what can't be fetched again goes to `[daily] box`, which archives it with the release it runs itself; the archive's backups come back, the newest 7 kept; each call to the box gives up once the link is down for two minutes (`daily.SSH`), and a step still going after four hours is stopped (`daily.STEP_TIMEOUT`), so a dead link or a hung step fails the run instead of hanging it; the box's weekly page that waits there is opened here and marked shown there (`engram daily page`, [technical](technical.md#the-weekly-refinement)); then, whatever the copy did, the two boxes trade their word on what still fails in their background jobs (`engram daily word` on the box, given up after five minutes), which each box's session starts say ([technical](technical.md#setup)) | 04:00, or on wake; never deletes on the second box |

`[jobs] paused = "<why>"` in a box's config pauses its hourly job and weekly refinement: each hourly run re-reads each record into the index and logs an ok run that files, summarizes, repairs and writes to no record, so nothing reads the pause as a stalled job, `engram refine run` and `start` start no pass, and `engram health` says why. The daily copy and search keep running. A pause keeps a session for the filer as long as Claude Code keeps its file (`cleanupPeriodDays`, 30 days by default), and after that, where there's a second box, the filer reads the daily copy's mirror of it. Why a switch rather than unloading the jobs: session-start repair would put any unloaded job of the box's back.

A timed job is a launchd job on macOS and a systemd user timer on Linux, WSL2 included once systemd is on there (`engram.jobs`); a time missed asleep runs on wake, the hourly one included, since its Linux timer runs on the clock. A Mac stays awake while a job runs (`caffeinate -i`), so idle sleep can't stop one halfway; a closed lid or a sleep the owner picks still can. Linux runs user timers only while the user's manager runs, so `loginctl enable-linger` keeps them going logged out. A session start rewrites a timed job whose file isn't what its engram writes, and puts a missing hourly job back (a missing daily or weekly one was never installed, or was removed), and so do a release (below) and the daily copy as it makes the box's word; never the hourly run, nor on a Mac a job while a run of it is going, since there the reload stops the run. A run that failed exits 1 (`engram capture run` with an error at the end of its last line, `engram daily run` with a step that failed), so launchd and systemd record the job as failed.

A job carries PATH and HOME from the shell that installs it, and, where they're set, `ENGRAM_DATA`, `ENGRAM_CONFIG`, `XDG_CONFIG_HOME` and `CLAUDE_CONFIG_DIR` (`jobs.CARRIED`): where engram's data and config are, and where Claude Code keeps its sign-in. Why only these: launchd and systemd start a job from their own environment, so a path set only in a shell wouldn't reach it. No secret goes in: a job file is readable, so a job's model calls sign in as Claude Code's stored login does, and an `ANTHROPIC_API_KEY` set only in a shell doesn't reach them. A repair (a session start, `engram capture repair`, a release) keeps what a job carries and puts only the rest of its file right. Why: a repair runs in whatever environment started it (a terminal's session, T3 Code's, a release over ssh), and a job that followed it would be rewritten and reloaded each time two of them alternate, which on a Mac starts a run. That's how `ENGRAM_CONFIG` gets into the jobs, and how to change anything they carry: set it in a shell, and run their install again from there (`engram setup`, `engram capture install`, `engram daily install`, `engram refine install`); an install writes what its shell carries.

Each job's log (`capture.log`, `relink.log`, `logs/daily.log`, `refine/launchd.log`) starts afresh as the job starts once it's past 1 MB (`jobs.rotate`), keeping the last three full ones as `<log>.1` to `<log>.3`, newest first.

`[daily]` in the config sets `box` (an ssh host) and `copy`, pairs of a local folder an area can't fetch again and where it lands under the box's data folder; the session files, usage logs, summaries, the data folder's `moved/` (where moved records lived) and engram's `local/` notes are copied without being listed. Summaries of sessions Claude Code has since cleaned up read the box's session mirror, and so does the filer, for a session cleaned up after its repo was set up and before it was filed ([technical](technical.md#set-aside)).

## The archive

A versioned copy of untracked data an area can't fetch again, kept on a second box with no index (the daily copy plugin's `archive.py`, `engram archive ingest --backup`), its mirror set by `[archive] mirror` in that box's config:
- **Store JSONL:** one row per distinct line, by sha256. A rewritten file keeps every line it ever had.
- **Other files:** one artifact per distinct content, plus the paths it was seen at.
- **`file_state`:** lets an unchanged file be skipped.
- **Backups:** SQLite online backups, keeping 7.

## The release

`~/.local/bin/engram` is installed from `~/.local/share/engram/release`, a clone of engram checked out at a tag, so merges to `main` don't reach the hourly job. What runs is that tag plus the pack commit each domain's config pins (`[domains.<name>] pack`); the two move together, and only after the frozen gate ([evaluation](evaluation.md#the-frozen-gate)) says "same" on both. Development runs `uv run engram` inside a worktree, never in the release clone or the main checkout, and on a scratch copy of the data folder ([technical](technical.md#scratch-copies)): its searches refresh the index they read.

To release: `engram release`, from a checkout of engram (a pack change is committed and pushed in its record repo first, and pinned in the config: it's inert until then). It takes `main`'s head, which must be on `origin/main`, and:
1. runs every test (`uv run python -m pytest -q`: the checkout's own pytest, never one on PATH), then the frozen gate, on that commit, in a throwaway checkout of it, the gate with the pack the box pins for the gated area, and compares the gate's run with the baseline; unless every test passes and that says "same" it stops and prints what failed or moved, with no tag made and the clone, the pins and the baseline as they were;
2. tags the commit `release-<date>`, with a letter after the day's first (`b`, `c`, ...), and pushes the tag;
3. refuses unless the pin's pack tree ([technical](technical.md#packs)) is the one the gate measured, moves the release clone to the tag, logs the tag with its pins, and has the engram it moved to put the box's timed jobs right (`engram capture repair`), so the runs after it run under the job files that engram writes; when that repair fails, or leaves a job whose run is going, it says so and the next session start tries again. The step is the releasing engram's, which runs before the move, so a release made by an engram without it leaves the jobs to the next session start: run `engram capture repair` on each box after such a release. A release to a tag whose engram has no `capture repair` (a rollback past it) skips the step;
4. makes the run the new baseline;
5. moves the second box (`[daily] box`) to the same tag (the daily copy plugin's step after a release), over ssh: first each pack commit both boxes' configs pin is set in the second's config to this box's pin, the rest of that file as it was, then its own `engram release <tag>` in its release clone moves it and logs the tag with those pins. If it can't be reached, or doesn't move, this box's release stands, the second's config as it was, and `engram release <tag>` here finishes the second's.

Each step reads what's there first, so a rerun after a stop (a failed push, a refused pin) runs the gate again and finishes under the tag the commit already has; until it does, the hourly job stays on the last release. After it: check `engram health` and capture after the next hourly run. When the release changes what setup writes into a record repo's tracked `.claude/settings.json`, the next repair writes it there: check the diff is only that, and commit it on its own in each set-up repo, so one revert undoes it. Where setup widened the Bash window, a Bash result over 30,000 characters in that repo's next sessions arrives inline, not as a preview and a file; if it still comes back as a preview, Claude Code is overriding the setting.

A box whose config names no `[review] gate` has no frozen gate of its own: it runs the tag the box with the gate released, moved there by that box's release, through `engram release <tag>` from its release clone, which fetches the tag from `origin` when it's missing, moves the clone, logs the tag with its pins and repairs its jobs the same way.

To roll back, take the previous line of `releases.jsonl`: set its pins in the config and run `engram release <its tag>`; on the gated box, only a tag it released before moves this way, and the second box moves with it, its pins too.

In engram's config, `[review]` sets `gate` (the domain whose frozen gate a release passes), `gate_sets` (its question sets, read when it's frozen), `gate_base` (its baseline), and optionally `release` (the clone's folder).

## A record on the other box

An area's record can live on the second box while its pack is still gated and released here. Here, its `[domains.<name>]` keeps `pack`, `exclude` and `remotes`, has no `repo`, and names in `pack_repo` a clone that holds its pack commits (`git clone --mirror <its remote>`, fetched before a new commit is pinned) ([config](config.md)). With no `repo`, no hourly filing, reading, weekly pass or sweep serves it here; the frozen gate runs with `--pack <pack_repo>@<pin>`, a release checks the pin's tree there, and the pre-commit tests that pack there. Health says where its pack is read from, and its data files here are engram's, not leftovers. The second box serves it as its own: the domain with its `repo`, its `pack` pin and `exclude`, `engram setup <repo>`, and `[refine] serves` naming it. Each release here sets the second box's pin to the one the gate measured.

- **Moving one:** set it up on the second box, then `engram teardown <repo>` here before the checkout goes, then swap `repo` for `pack_repo` here.
- **Re-freezing the gate** reads the live record and its data on this box, so the record must be live here again (`repo` set, its index current) while it's frozen.
- **Its weekly page:** a box with no browser keeps its page waiting; this box's daily copy opens it and marks it shown there. The owner answers its items in a session on the second box, in the repo, where its specs are.

## The value review

engram reviews its own value ([technical](technical.md#the-value-review)). It's off for every repo until turned on.
- **Turning it on:** first the dry run, `uv run engram review <session> --dry-run`, which keeps its findings in scratch, its cost reported afterwards. Then `[review] on = true` in the repo's `engram.toml`.
- **What it found:** `review/review.sqlite` in the data folder; the weekly pass on engram's own repo reads its `tools` findings.

## The weekly refinement

How the pass behaves is each repo's rules section of `.engram/README.md` and `skills/engram-refine/SKILL.md` ([technical](technical.md#the-weekly-refinement)). The config's `[refine]` sets `repo` (engram's own, required: the pass's instructions are there), `serves` (the repos this box's passes and sweeps serve, every one when unset), `weekly_cap` and `pass_cap` in dollars, `hours` (how long one pass may run, 4 by default), `model` and `permission_mode`.
- `engram refine run --print` prints each pass's command and spends nothing; `--repo <name>` runs one repo even if it passed this week; `--dry-run <dir>` has each pass write its plan there and land nothing.
- `engram refine install` writes and loads `engram.refine`; running it again changes nothing.
- `engram refine review <worktree>` and `engram refine land <worktree>` are the only way a change lands, from the pass or from a session building a spec the owner said "apply" to: a fresh reviewer's verdict, and landing what it passed as one commit on the repo's default branch, once the repo's full test set passes, through a pull request where the remote is on GitHub (`gh` signed in on the box), pushed there for any other remote, and onto the checkout's own default branch where that branch is strictly ahead of the remote's, with commits the remote lacks and none of the remote's missing (for the owner's own push; in a repo filed with `push` on whose checkout has that branch open, the hourly push sends it once a push works). The pass branches from what `engram refine base <repo>` prints.
- Each pass's and sweep's run (`refine/ledger.jsonl`), each pass's report (`refine/runs/<week>/`), each review and landing (`refine/reviews.jsonl`), the week's page (`refine/pages/<week>.html`, and a second box's under `refine/pages/<box>/`) and what the pages have shown (`refine/page.json`), and the job's log are in the data folder's `refine/`; what each cost is in its spend ledger, `spend.sqlite`.

## Health

`engram health` reports, from local state only:
- each source's last success, row count and last error
- a plugin that didn't load, and why, and a pack that didn't load, and why (the session-start hook shows both too)
- each domain's rewiring drift, or that it's current; for a vault whose summaries are on, its last hourly run, its pages and any page left alone
- re-ingests caused by changed file prefixes
- while `[daily]` is set, the daily copy's last run, or that it has never run; two failed runs in a row, or none for two days since its last run or its job file's write, is also named in the session-start line ([technical](technical.md#setup))
- the other box's last word on its background jobs, relayed by the daily copy, and when it said it; one that names a failure ends the session-start line
- this week's weekly pass on each repo: landed, running or stopped, or failed and why; a failure is told here and never at session start
- a weekly page not yet shown, and where it is: one a Mac couldn't open, or, on a box with no browser, one waiting for a Mac's daily copy
- a domain whose record is on the other box, and where its pack is read from
- any push left failing, with why: a rebase onto the upstream that conflicted and was aborted (or left mid-rebase), an unpushed merge in its way, or uncommitted changes in its way
- what the hourly job set aside after it failed twice in a row on the same input, in one line naming `engram capture retry`, which tries each again ([technical](technical.md#set-aside))
- each entry at the top of the data folder that `paths.DATA` doesn't list: a leftover to clear, or a writer missing from the table

It exits 1 while any line is a problem rather than a count or a state: an error, a failed run, step or repair, a piece missing or stale, drift, an uncommitted record, an unpushed one where engram pushes, something set aside, a leftover in the data folder. `--problems` prints those alone, each after the lines it sits under (`capture: <area> (<folder>): session-start check: ...`), or `no problems`; `--json` prints every line as `{"line", "problem"}` with nothing else on stdout.

## A clone of engram

A clone turns its own pre-commit on once: `git config core.hooksPath .githooks`. It runs the fast tests ([technical](technical.md#building-without-touching-what-runs)) and the tests of each pack the box pins, at its pin.
