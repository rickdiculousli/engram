# Config

Engram reads two kinds of config file, and this page lists every key of both: the keys `src/engram/config.py` reads,
no more and no fewer.

- **The box's config,** `~/.config/engram/config.toml` (`$XDG_CONFIG_HOME/engram/` where that's set). `ENGRAM_CONFIG`
  names a file laid over it table by table: a scratch copy or the frozen gate points a domain at its own clone and keeps
  the rest.
- **A record repo's `.engram/engram.toml`,** read from its working tree, since `engram exclude` writes it.
  `examples/notes/.engram/engram.toml` is the smallest working one.

Each file is read once per version of it, told apart by its modification time, size and inode. A key that isn't listed here, a value of
the wrong type, or a switch without what it needs is an error naming the file and the key, raised when the file is
read: never a feature left off without a word.

- **The box's config broken:** every command stops at that one line; the hourly run records it as its error and reads
  nothing, and a session starts with it.
- **A record's broken:** that repo stops (its filing, its summaries, its searches, its pack, its chats' indexing, which wait unread
  for the fix), and health names it, as do every session start, the hourly run's error for a set-up repo's and
  `engram summarize` asked for it or a chat of it; the other repos run.
- **A `""` path in the file `ENGRAM_CONFIG` names** (a domain's `repo`, `[refine] repo`) blanks the box's: a scratch
  copy fences a repo off that way.

`<name>` stands for a name the file chooses: a domain, a lens, a person, a kind.

## The box's config

| key | what it is |
|---|---|
| `owner` | whose record it is, as prompts and labels name them; a record's `by` is it in lower case. "the owner" when unset |
| `zone` | the owner's IANA time zone, made the process's before any command runs; the box's own when unset. A name that isn't a zone is an error |
| `[domains.<name>] repo` | the area's record repo, or a vault folder |
| `[domains.<name>] remotes` | parts of its remotes' paths: a search started in a clone of it searches it |
| `[domains.<name>] exclude` | paths kept out of its index, beside the record's own `[index] exclude` |
| `[domains.<name>] sessions_from` | parts of other folders' names its sessions start in |
| `[domains.<name>] pack` | its pack: a commit of the repo's `.engram/`, or a directory. None: searched, never filed for |
| `[domains.<name>] pack_repo` | a git repo its pack commits are read from in place of `repo` (a `--mirror` clone serves). A record that lives on another box keeps `pack`, `pack_repo`, `exclude` and `remotes` here and no `repo`: no job serves it here, and the frozen gate and the release still read its pack ([operations](operations.md#a-record-on-the-other-box)). Needs `pack` |
| `[domains.<name>] summaries` | the hourly job keeps its session summaries current, though engram doesn't file for it |
| `[domains.<name>] show_in` | a vault's folder for its session pages (the vault pages plugin); needs `summaries = true` |
| `[archive] mirror` | the folder of session files `engram archive` takes in (the daily copy plugin) |
| `[daily] box` | the ssh host the daily copy goes to (the daily copy plugin), which keeps the mirror and the archive |
| `[daily] copy` | pairs of a local folder and where under that box's data folder it lands; needs `box` |
| `[refine] repo` | engram's own checkout: where the pass's instructions are, and the first repo it serves |
| `[refine] serves` | the repos this box's weekly passes and evidence sweeps serve, by name: `engram` for engram's own, else a domain's. Every one when unset |
| `[refine] weekly_cap` | dollars a week for every pass and sweep together (100) |
| `[refine] pass_cap` | dollars one repo's pass may spend (40) |
| `[refine] hours` | how long one pass may run (4) |
| `[refine] model` | the pass's model (`opus`) |
| `[refine] permission_mode` | the pass's permission mode (`auto`) |
| `[review] release` | the clone the hourly job runs (the data folder's `release/`) |
| `[review] gate` | the domain whose frozen gate a release passes; needs `gate_base` |
| `[review] gate_base` | the gate run a release is compared against |
| `[review] gate_sets` | the gate's question sets (`<gate>.toml`); needs `gate` |
| `[sessions] roots` | the folders of sessions rewiring reads, a mirror among them (Claude Code's own) |
| `[jobs] paused` | why the hourly job and the weekly pass are paused on this box: each hourly run re-reads the records and logs an ok run, filing nothing ([operations](operations.md#jobs)) |

## A record's engram.toml

| key | what it is |
|---|---|
| `schema_version` | the record repo's own version marker, which engram doesn't act on |
| `[asks.<name>] about` | a kind of question described for people and agents, which engram doesn't act on |
| `[ways.treatment] from` | where these ways in come from, described for people and agents; engram doesn't act on it |
| `[ways.theory] from` | the same, for theory files and discovery files |
| `[ways.test] from` | the same, for test files |
| `[ways.symptom] from` | the same, for recurring symptoms |
| `[domain] name` | the domain's name, written on each entry |
| `[domain] events_dir` | the folder of entry files, `links.jsonl`, the document registry `docs.jsonl` and the node list `_nodes.jsonl` (`events`) |
| `[domain] commit` | `per-write`, every write committed, or `none` (`per-write`) |
| `[domain] commit_message` | a write's commit message, with `{kind}` and `{date}` |
| `[domain] push` | each commit is pushed to the record's remote |
| `[about] prefixes` | what an entry's `about` may start with; any, when unset |
| `[links.<name>] rels` | the rels a family of links allows (`timeline`, `evidence`, or one the record names); any, when unset |
| `[links.theory] rels` | a loop's steps and joins |
| `[links.theory] weights` | the strengths a theory link may have (high, medium, low, open) |
| `[links.moment] skip_by` | entries by these never go to the linking job |
| `[links.moment] skip_kinds` | nor entries of these kinds |
| `[links.moment] hourly` | the linking job runs in the hourly job |
| `[links.moment.rels.<name>] label` | how a link kind from a moment to the theory is said (its name). `[links.moment]` needs at least one, and then replaces strengthens and weakens ([technical](technical.md#the-evidence-sweep)) |
| `[links.moment.rels.<name>] means` | what it means, as the linking job reads it |
| `[links.moment.rels.<name>] to` | the theory kinds it may point at; any, when unset |
| `[links.moment.rels.<name>] owner_words` | only on a passage of the owner's own words |
| `[nodes] <name>` | the file pattern, or patterns, a theory kind's things are (`discovery = "evidence/{id}-*"`) |
| `[timeline] whole` | patterns of files a timeline shows as one item |
| `[index] exclude` | paths kept out of the index; `engram exclude <path>` adds one |
| `[index] events` | each entry is indexed as itself, read straight from its event file |
| `[index] spines` | folders whose sub-folders are spines (`<folder><name>/`) |
| `[weights] about` | what a search with no lens favours, in a line |
| `[weights] <name>` | a lens key's weight in every search ([search](search.md#weights-and-lenses)) |
| `[lenses.<name>] about` | what the lens is for, in a line |
| `[lenses.<name>] for` | the questions it's for |
| `[lenses.<name>] kinds` | the question kinds it answers, in a question set |
| `[lenses.<name>.weights] <name>` | a lens key's weight under the lens |
| `[asks.<name>] words` | the words that name a kind of question; it and `weights` need each other |
| `[asks.<name>.weights] <name>` | a lens key's weight when a question uses those words |
| `[synonyms] weight` | a near-synonym's weight (0.5) |
| `[synonyms.same] <name>` | a short form or a word, and what it stands for, at full weight |
| `[synonyms.words] <name>` | a word, and its near-synonyms |
| `[folders] boost` | how much higher a folder's records rank when a question names it (1.5) |
| `[folders.words] <name>` | a word, and the folder or folders it names |
| `[ways.treatment] lists` | JSON-lines files of treatments, one `entity` a line |
| `[ways.treatment] entities` | the entry kind whose `entity` names a treatment |
| `[ways.treatment] series_about` | a series an entry is about is a treatment |
| `[ways.treatment] series_docs` | patterns of a treatment's own document |
| `[ways.treatment] series` | patterns of a treatment series' file |
| `[ways.theory] threads` | patterns of theory files, each a way in by the names in its `say`. The table present also makes each discovery file an evidence link points at a way in |
| `[ways.test] files` | patterns of test files |
| `[ways.symptom] pages` | patterns of recurring symptoms' pages, the first `<folder>/*#<section>` |
| `[people.<name>] name` | the name to print (its id) |
| `[people.<name>] aliases` | how the record writes them in `by` |
| `[people.<name>] say` | the words that name them anywhere |
| `[people.<name>] roles` | what the owner calls them: names them in a question, never in a record |
| `[review] on` | the value review runs in the hourly job ([technical](technical.md#the-value-review)) |
| `[refine] paused` | the weekly pass skips the repo |
| `[sessions] start` | the record's first day: what was typed before it is never filed, summarized or quoted |
| `[sessions] exclude` | chats, by id, that aren't record |
| `[sessions] pause` | minutes: a silence this long ends a session, and a chat is saved once it's this old, and summarized then when that's over two hours |
| `[notes] folder` | where a working session's note goes (the inner work plugin, [technical](technical.md#notes)); `[notes]` needs it, its sections, `[sessions] pause` and the pack's `note` words |
| `[notes] line_words` | past this, a line of the guide's is kept by its opening words (40) |
| `[notes] stopped` | the section a chat starts with |
| `[notes.sections] name` | a section of the note |
| `[notes.sections] by` | whose words go in it: `owner`, `guide`, `guide unanswered` |
| `[threads] create` | the kinds of thread the filer may start |
| `[theory.kinds.<name>] folder` | where a theory kind of the record's own keeps its things; needed |
| `[theory.kinds.<name>] stages` | how far along a change made gradually is |
| `[theory.kinds.<name>] needs_note` | one is added only from a session with a note |
| `[suggestions] quiet_days` | a guide's suggestion the owner never mentions leaves the picture a chat starts with after this many days; needs `[theory.kinds]` |
| `[app] kind` | the entry kind a row typed in the owner's own app is saved as; needs a pack reader |
| `[beliefs] kind` | the entry kind a statement the owner makes about himself is saved as (the inner work plugin, [technical](technical.md#stated-beliefs)); `[beliefs]` needs all four keys and the pack's `stated` words |
| `[beliefs] belief` | the theory kind a statement links to: one of `[theory.kinds]` |
| `[beliefs] rel` | the moment link kind it links by: one of `[links.moment.rels]` |
| `[beliefs] under` | the theory link that puts a belief under a broader one: one of `[links.theory] rels`, where that's set |
| `[wiki] pillars` | the compiled wiki index's sections, one per concept (the compiled wiki plugin, [data model](data-model.md#sources-sparks-and-the-wiki)) |
| `[wiki] plain` | folders published as they are, where the pre-commit refuses wiki syntax |
| `[wiki.posts] <name>` | a folder of posts, and its stage: `draft` or `published` |
| `[rewire] at` | the id of the jobs the repo was rewired against ([shape](shape.md#rewiring-a-repo)) |
| `[rewire.asks] kind` | a kind of ask the rewiring settled |
| `[rewire.asks] axis` | how it's organised |
| `[rewire.asks] piece` | the canon anchor it uses |
| `[rewire.asks] jobs` | the jobs it serves |
| `[rewire.asks] turns` | the owner's messages it cites, word for word |
| `[rewire.homes] <name>` | a copy's one home, a folder or file, and why |
| `[departures] <name>` | a canon anchor the repo departs from, and its reason |

## A pack's words

A pack (`Pack.prompts`, a file `prompts/<name>.txt` each) may word only the calls core makes (`pack.PROMPTS`); one
naming any other doesn't load, and health and the session start say why. Its `pack.toml` is checked like these files
([technical](technical.md#packs)).
