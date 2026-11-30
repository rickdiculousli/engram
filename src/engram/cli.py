"""The engram command."""
import argparse
import contextlib
import io
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

from datetime import date, datetime

from engram import archive, config, dates, evalset, ingest, labels, lint, llm, search, store, summarize, usage
from engram.index import open_index
from engram.paths import RECORD_TOML, data_path, index_path, record_toml, vault_map
from engram.scope import folder, named, repo_domain, resolve
from engram.sources import sections, sessions

# Old names kept for callers outside engram's own code: the pinned packs' tests call `_ingest(domain, sections)`, and
# `bench/gate.py` calls `_ingest` and `render`.
_ingest = ingest.record
render = search.render


def _header(domains: list[str]) -> str:
    parts = []
    for d in domains:
        idx = open_index(index_path(d), readonly=True)
        if idx is None:
            parts.append(f"{d}: no index yet")
            continue
        srcs = idx.sources()
        idx.close()
        rows = sum(s["rows"] for s in srcs)
        last = max((s["last_ok"] or "" for s in srcs), default="")
        errs = [s["source"] for s in srcs if s["last_error"]]
        parts.append(f"{d}: {rows} rows, last ingest {last[:16].replace('T', ' ') or 'never'}"
                     + (f", errors in {', '.join(errs)}" if errs else ""))
    return "engram · " + " · ".join(parts)


def _usable(domains: list[str]) -> list[str]:
    """The domains whose record engram can use, each other one said in a line; with none left, its error stops the
    command."""
    ok, bad = [], []
    for d in domains:
        try:
            config.record(config.load()[d].repo)
            ok.append(d)
        except config.ConfigError as e:
            bad.append(e)
    if bad and not ok:
        raise bad[0]
    for e in bad:
        print(f"engram: {e}; searching the rest", file=sys.stderr)
    return ok


def cmd_search(a):
    domains = _usable(resolve(Path.cwd(), config.load(), a.domain))
    ingest.refresh_if_stale(domains)
    ingest.refresh_sessions()
    if a.lens and not any(a.lens in search.lenses(d) for d in domains):
        sys.exit(f"engram: no lens {a.lens!r} in {', '.join(domains)}; `engram lenses` lists them")
    results = search.search(a.query, domains, limit=a.limit, after=a.after, kind=a.kind, cls=a.cls, lens=a.lens,
                            as_of=a.as_of, as_it_stood=a.as_it_stood)
    sids = {d: usage.log_search(d, a.query, domains, "default", results, a.lens) for d in domains if index_path(d).exists()}
    if a.json:
        print(json.dumps({"scope": domains, "search_ids": sids, "results": results}, indent=1))
        return
    print(_header(domains))
    print(search.render(results, a.explain))


def _window() -> int:
    """Claude's Bash window where this runs: the project's own setting (setup widens it in a repo it sets up), else
    the user's, else Claude Code's default."""
    from engram import setup
    top = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True).stdout.strip()
    for root in (Path(top or Path.cwd()), Path.home()):
        if isinstance(w := setup.settings(root).get(setup.WINDOW_KEY), int):
            return w
    return WINDOW


def _room() -> int:
    """What timeline, a belief's trail and show may print: the window less a margin for Claude's own framing."""
    return int(_window() * 0.95)


def cmd_timeline(a):
    from engram import timeline
    domains, told = resolve(Path.cwd(), config.load(), a.domain), False
    if a.name:
        ingest.refresh_if_stale(domains)
    for d in domains:
        have = timeline.names(d)
        if not a.name:
            if (have["stories"] or have["symptoms"]) and a.format == "jsonl":
                print(json.dumps({"domain": d, **{k: v for k, v in have.items() if k != "note"}}, ensure_ascii=False))
            elif have["stories"] or have["symptoms"]:
                print(f"[{d}] stories: {', '.join(have['stories'])}\n[{d}] recurring: {', '.join(have['symptoms'])}")
                for kind in sorted(set(have) - {"stories", "symptoms", "note"}):  # a vault's every note is too long a list
                    print(f"[{d}] {kind}: {', '.join(have[kind])}")
            continue
        if not have["stories"] + have["symptoms"] + have.get("note", []):  # a vault's links tell a timeline with no tags
            continue
        every = {n for v in have.values() for n in v}
        named = all(n.lower() in every or n in every for n in a.name)  # chain names, or else free text to pick them
        header, rows = timeline.chain(d, a.name, None) if named else timeline.chain(d, [], " ".join(a.name))
        with contextlib.closing(open_index(index_path(d), readonly=True)) as idx:
            if failed := [s["source"] for s in idx.sources() if s["last_error"]]:  # loud when a read failed, as a search's header is
                header["errors in"] = ", ".join(failed)
        header, rows = timeline.fit({"domain": d, **header} if len(domains) > 1 else header, rows,
                                    _room() // len(domains), a.format)
        usage.log_search(d, f"timeline {' '.join(a.name)}", [d], "timeline",
                         [{"domain": d, "rank": 1, "ref": ref, "score": 0, "factors": {}}
                          for r in rows for ref in ([r["_ref"]] if "_ref" in r else r["_refs"])])
        print(timeline.render(header, rows, a.format))
        told = True
    if a.name and not told:
        sys.exit("engram: no stories here; a repo gets them once it's rewired, and `engram timeline` lists what there is")


def cmd_now(a):
    from engram import now
    for d in resolve(Path.cwd(), config.load(), a.domain):
        repo = config.load()[d].repo
        if repo and search.repo_conf(d).index.events:
            print(now.text(repo))
            return
    sys.exit("engram: no record here keeps its entries as events; `engram now` needs one")


def cmd_session(a):
    """A chat's messages, the owner's and Claude's written replies, without tool calls or their output: for a session
    the filer hasn't saved yet."""
    found = sorted(sessions.ROOT.glob(f"*/{a.id}*.jsonl")) if sessions.ROOT.is_dir() else []
    if len(found) != 1:
        sys.exit(f"engram: {len(found) or 'no'} chats here have an id starting {a.id}")
    print(summarize.render_turns(summarize.clean(sessions.parse(found[0]))))


def cmd_theory(a):
    from engram import theory
    if a.action == "relink":
        from engram import relink
        if not a.change:
            sys.exit("engram: theory relink needs --change <id>")
        r = relink.run(a.change, dry_run=a.dry_run, force=a.force)
        print(json.dumps(r.get("result") or r, ensure_ascii=False))
        return
    for d in resolve(Path.cwd(), config.load(), a.domain):
        repo = config.load()[d].repo
        if repo and (repo / "theory").exists():
            if a.action == "recheck":
                from engram import relink
                if not a.target:
                    sys.exit("engram: theory recheck needs a loop or Discovery, as loop/<id> or discovery/<id>")
                print(json.dumps(relink.recheck(repo, [a.target], dry_run=a.dry_run, why="a request")))
                return
            if a.action == "sweep":
                from engram import relink
                r = relink.sweep(repo, dry_run=a.dry_run, replay=json.loads(Path(a.replay).read_text()) if a.replay else None,
                                 items=[a.target] if a.target else None)
                if a.out:
                    Path(a.out).write_text(json.dumps(r, ensure_ascii=False, indent=1))
                print(json.dumps({k: len(v) if isinstance(v, list) else v for k, v in r.items()}))
                return
            if a.action in ("trail", "regroup"):
                from engram import beliefs
                if a.action == "regroup":
                    print(json.dumps(beliefs.regroup(d, repo, dry_run=a.dry_run), ensure_ascii=False))
                    return
                if not a.target:
                    sys.exit("engram: theory trail needs a belief, as belief/<name>")
                from engram import timeline
                print(timeline.render(*beliefs.fit(d, a.target, _room(), skip=a.skip or 0)))
                return
            if a.action == "change":
                from engram import theorychange
                if a.by not in (config.owner_id(), "with-claude"):
                    sys.exit(f"engram: --by is {config.owner_id()} or with-claude")
                try:
                    res = theorychange.apply(repo, theorychange.ops_from_args(a), by=a.by, why=a.why or "", said=a.said or "",
                                             date=a.date, dry_run=a.dry_run)
                except theorychange.ChangeError as e:
                    sys.exit(f"engram: {e}")
                for l, drawn in res.drawn.items():
                    print(f"{l}: {drawn}")
                print(("would write" if a.dry_run else "written") + f": {len(res.ops)} change(s)"
                      + (f"; the evidence re-check runs in the background ({res.change})" if res.structural and not a.dry_run else ""))
                return
            g = theory.load(repo, asof=a.as_of)
            print(theory.mermaid(g) if a.mermaid else theory.text(g))
            if a.as_of and not a.mermaid:
                print(theory.files_then(repo, g, a.as_of))
            return
    sys.exit("engram: no theory graph here")


def cmd_lenses(a):
    got = []
    for d in resolve(Path.cwd(), config.load(), a.domain):
        if about := search.repo_conf(d).weights.about:
            got.append({"domain": d, "lens": None, "about": about, "for": ""})
        got += [{"domain": d, "lens": name, "about": l.about, "for": l.for_} for name, l in search.lenses(d).items()]
    if a.json:
        print(json.dumps(got, ensure_ascii=False, indent=1))
        return
    for g in got:
        print(f"{g['lens'] or '(no lens)'} [{g['domain']}]: {g['about']}" + (f"\n  for: {g['for']}" if g["for"] else ""))


WINDOW = 30_000  # Claude Code's default Bash output window, in force wherever setup hasn't raised it


def cmd_show(a):
    own = None if a.domain else repo_domain(Path.cwd(), config.load())  # its own repo's record first, then the rest
    domains = sorted(resolve(Path.cwd(), config.load(), a.domain or "all"), key=lambda d: d != own)
    choices, long, room = [], False, _room()
    for d in domains:
        idx = open_index(index_path(d), readonly=True)
        ref = _registered(d, a.ref)
        row, near = idx.resolve(ref) if idx else (None, [])
        if near and "#" not in ref:  # a whole document, by its path or id
            row = idx.whole(near[0]["ref"].partition("#")[0])
        if row:
            who = labels.who(row.get("author", ""), search.labels_people(d))
            head = (f"{row['title']}\nref: {row['ref']}\nfrom: {row['pointer']}" + (f"\nby: {who}" if who else "")
                    + (f"\n{config.voice(labels.KEY)}" if labels.coded(who) else "") + "\n")
            if ("#" not in row["ref"] and not a.as_of and len(f"{head}\n{row['body']}\n") > room
                    and (secs := idx.resolve(row["ref"])[1])):  # a document past the window: its sections
                row, near, long = None, secs, True
        if idx:
            idx.close()
        if row:
            usage.log_open(d, row["ref"], a.search)
            got = {"domain": d, "ref": row["ref"], "title": row["title"], "from": row["pointer"], "by": who,
                   "body": row["body"]}
            if a.as_of:  # as it stood then, from git: its own file, or the old home it moved from
                from engram import asof
                repo = config.load()[d].repo
                then = asof.stood(repo, row["ref"], a.as_of, row.get("pointer", "")) if repo else None
                where = f", then at {then[2]}" if then and then[2] != row["ref"] else ""
                got |= {"as_of": a.as_of, "committed": then[0] if then else None, "then_at": then[2] if then else None,
                        "body": then[1] if then else None}
                said = f"as of {a.as_of}: " + (f"the version committed {then[0]}{where}\n\n{then[1]}" if then
                                               else "neither it nor an old home of it was in git yet")
            print(json.dumps(got, ensure_ascii=False, indent=1) if a.json else f"{head}\n{said if a.as_of else row['body']}")
            return
        choices += near
    if choices:
        secs = {}
        for r in choices:  # a long section's chunks, once
            secs.setdefault(r.get("parent") or r["ref"], r["title"].rsplit(" › ", 1)[-1])
        if a.json:
            print(json.dumps({"ref": a.ref, "past_window": room if long else None,
                              "sections": [{"title": t, "ref": sec} for sec, t in secs.items()]}, ensure_ascii=False, indent=1))
            return
        print(f"{a.ref!r} is past the {room:,} characters show prints whole; its sections:" if long
              else f"no section {a.ref!r}; the sections of that file:")
        for sec, title in secs.items():
            print(f"- {title}\n  ref: {sec}")
        return
    sys.exit(f"engram: no record {a.ref!r} in {', '.join(domains)}")


def _registered(domain: str, ref: str) -> str:
    """A document end through the record's registry (engram.docreg): `doc-…#anchor`, or an old `path#Heading` whose
    file moved or heading was renamed, as the index names it now; a bare `doc-…` is its document's path. Anything else
    is returned as given."""
    repo = config.load()[domain].repo
    if not repo or not record_toml(repo).exists() or not ("#" in ref or ref.startswith("doc-")):
        return ref
    from engram import docreg
    w = docreg.Registry(Path(repo)).resolve(ref)
    return (w.ref if "#" in ref else w.path) if w else ref


def cmd_feedback(a):
    usage.log_feedback(a.domain, a.search_id, a.verdict, a.note)
    print("noted")


def cmd_ingest(a):
    doms = config.load()
    names = [a.domain] if a.domain else [n for n, d in doms.items() if d.repo]
    failed = False
    if a.source in ("sessions", "all"):
        print(f"sessions: {sessions.ingest(doms)}")
        print(f"summaries indexed: {summarize.index_all()}")
        (data_path("sessions-last.txt")).write_text(datetime.now().astimezone().isoformat(timespec="seconds"))
        if a.source == "sessions":
            return
    from engram import pack
    read = False
    for n in names:
        p = pack.load(n)
        read |= a.source in ("sections", "all") or a.source in p.read
        if a.source in ("sections", "all"):
            lines = [ingest.record(n)]
            if a.source == "all" and p.on_request:
                lines += ingest.asked(n, sorted(p.on_request))
        elif a.source in p.read:
            lines = ingest.asked(n, [a.source])
        else:
            continue
        for line in lines:
            failed |= " failed: " in line
            print(line, file=sys.stderr if " failed: " in line else sys.stdout)
    if not read:
        sys.exit(f"engram: no pack reads a source called {a.source}")
    if failed:
        sys.exit(1)


def cmd_archive(a):
    mirror = Path(a.mirror).expanduser() if a.mirror else config.get().archive.mirror
    if not mirror:
        sys.exit("engram: no mirror to archive; set `[archive] mirror` in engram's config, or pass --mirror")
    db = Path(a.db).expanduser() if a.db else data_path("archive.sqlite")
    if a.action == "ingest":
        out = archive.ingest(mirror, db)
        if a.backup:
            out["backup"] = str(archive.backup(db, data_path("backups"), a.keep))
    elif a.action == "verify":
        out = archive.verify(mirror, db)
    else:
        out = archive.stats(db)
    print(json.dumps(out))
    if a.action == "verify" and (out["missing_store_lines"] or out["missing_files"]):
        sys.exit(1)


def cmd_daily(a):
    from engram import daily
    if a.action == "install":
        print(daily.install())
    elif a.action == "word":
        print(json.dumps(daily.answer(sys.stdin.read())))
    elif not daily.run()["ok"]:
        sys.exit(1)


def cmd_health(a):
    from engram import health
    lines = health.report()
    placed = health.placed(lines)
    if a.json:
        print(json.dumps([{"line": t, "problem": p} for t, p in placed if p or not a.problems], ensure_ascii=False, indent=1))
    else:
        print("\n".join(t for t, p in (placed if a.problems else lines) if p or not a.problems) or "no problems")
    if any(p for _, p in lines):
        sys.exit(1)


def cmd_stats(a):
    for d in config.load():
        idx = open_index(index_path(d), readonly=True)
        if idx is None:
            continue
        for r in idx.db.execute("SELECT source, class, kind, count(*) n FROM doc GROUP BY 1, 2, 3 ORDER BY n DESC"):
            print(f"{d}\t{r['source']}\t{r['class']}\t{r['kind']}\t{r['n']}")
        idx.close()


def cmd_lint(a):
    from engram import docreg
    root = _folder(a.repo)
    bad = lint.staged_event_violations(root)
    if bad:
        print("engram lint: event files and notes are append-only; these staged changes edit, delete or rename one:", file=sys.stderr)
        for b in bad:
            print("  " + b, file=sys.stderr)
        sys.exit(1)
    hand, pasted = lint.staged_wiki_violations(root, list(config.record(root).wiki.plain))
    if hand:
        print("engram lint: wiki/ is written only by engram's compiler; this commit changes:", file=sys.stderr)
        for p in hand:
            print("  " + p, file=sys.stderr)
        print("Put them back with: git restore --source=HEAD --staged --worktree -- wiki/", file=sys.stderr)
    if pasted:
        print("engram lint: wiki syntax ([[links]], > [!callouts]) stays out of these folders, which are published as "
              "they are:", file=sys.stderr)
        for p in pasted:
            print("  " + p, file=sys.stderr)
    if hand or pasted:
        sys.exit(1)
    problems, fixed = docreg.staged_problems(root)
    for f in fixed:
        print(f"engram lint: recorded {f} in {docreg.Registry(root).rel}, staged with this commit", file=sys.stderr)
    if problems:
        print("engram lint: links point at what this commit moves or removes, and the registry doesn't say where it went. "
              "Run the command for each (it stages the record beside your change), then commit again:", file=sys.stderr)
        for p in problems:
            print("- " + p, file=sys.stderr)
        sys.exit(1)


def cmd_moved(a):
    from engram import docreg
    try:
        print("engram: " + docreg.moved(_repo(a).root, a.old, a.new))
    except docreg.MoveError as e:
        sys.exit(f"engram moved: {e}")


def cmd_docs(a):
    from engram import docreg
    root = _repo(a).root
    if a.action == "sync":
        out = docreg.sync(root, dry_run=a.dry_run)
        print(f"engram docs: {'would give' if a.dry_run else 'gave'} {out['documents']} documents an id and "
              f"{out['anchors']} linked headings an anchor")
        return
    out = docreg.check(root)
    print("link ends by kind: " + ", ".join(f"{k} {v}" for k, v in sorted(out["kinds"].items(), key=lambda x: -x[1])))
    n = sum(len(v) for v in out["dangling"].values())
    print(f"dangling (a document, heading or thing not in today's files): {n}")
    for k, rows in out["dangling"].items():
        for lid, side, end in rows:
            print(f"  {k}\t{lid}\t{side}\t{end}")
    if n and a.strict:
        sys.exit(1)


def cmd_eval(a):
    path = Path(a.file).expanduser() if a.file else data_path("eval") / f"{a.domain}.toml"
    qset = evalset.load(path)
    qs = evalset.live(qset["q"])
    if a.only:
        qs = [q for q in qs if q["id"] in a.only.split(",")]
    if a.mode == "direct":
        rows = evalset.run_direct(qs, a.domain)
    elif a.mode == "replay":
        prior = Path(a.prior).expanduser() if a.prior else sorted((data_path("eval") / "results").glob(f"{a.domain}-agent-*.json"))[-1]
        rows = evalset.run_replay(qs, a.domain, prior, a.lens)
    else:
        done, todo = evalset.resume(qs, Path(a.resume).expanduser()) if a.resume else ([], qs)
        new = (evalset.run_answer(todo, a.domain, a.workers, a.model, a.grader if a.grade else None) if a.mode == "answer"
               else evalset.run_grep(todo, a.domain, Path(a.repo).expanduser(), a.workers, a.model) if a.mode == "grep"
               else evalset.run_agent(todo, a.domain, a.workers, a.model))
        got = {r["id"]: r for r in done + new}
        rows = [got[q["id"]] for q in qs]
    out = evalset.save(a.domain, a.mode, rows)
    print(json.dumps(evalset.summarize(rows)), f"\nsaved {out}")




def _folder(given: str) -> Path:
    return folder(given, config.load())


def _repo(a) -> store.Store:
    root = _folder(a.repo) if a.repo else subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True,
                                                         text=True).stdout.strip()
    if not root or not record_toml(root).exists():
        sys.exit(f"engram: not in a repo with a {RECORD_TOML} (pass --repo)")
    return store.Store(Path(root))


def _write(st: store.Store, fm: dict, body: str, ends=None):
    """One event in one commit; a link's document ends (`ends`, the registry) are written as stable ids, with the
    path and heading kept beside each as a hint."""
    prefixes = st.config.about.prefixes
    for a in fm.get("about", []):
        if prefixes and a.split("/")[0] not in prefixes:
            sys.exit(f"engram: about {a!r} must start with one of {', '.join(prefixes)}")
    from engram import pack
    team = pack.for_repo(st.root).current.team[0]
    if fm.get("by") and not labels.by_pattern(team).match(fm["by"]):
        sys.exit(f"engram: --by is {config.owner_id()}, with-claude, claude-suggestion, {team + ':<name> (<role>) ' if team else ''}or other:<who>")
    with st.transaction() as tx:
        if ends is not None:
            from engram import docreg
            try:
                fm = docreg.id_ends(ends, st, fm)
            except docreg.MoveError as e:
                sys.exit(f"engram: {e}")
        e = tx.add({**fm, "domain": st.config.domain.name}, body)
        if fm.get("supersedes"):  # a correction is an entry plus its link, which chains read, filed as `engram link` files it
            tx.add({**_link(st, e.id, "evidence:supersedes", fm["supersedes"], author=fm.get("author")),
                    "domain": e.fm["domain"]}, "corrected")
    print(f"engram: added {e.id} ({e.kind} {e.date})")


def cmd_add(a):
    st = _repo(a)
    if not dates.valid(a.date):
        sys.exit("engram: --date is YYYY, YYYY-MM, YYYY-MM-DD or not-sure")
    from engram import pack
    cur = pack.for_repo(st.root).current
    if cur.entity_kind and a.kind == cur.entity_kind and (not a.entity or a.status not in cur.statuses):
        sys.exit(f"engram: a {a.kind} needs --entity and --status {'|'.join(cur.statuses)}")
    body = "" if sys.stdin.isatty() else sys.stdin.read()
    fm = {"title": a.title, "date": a.date, "date_note": a.date_note, "reported": a.reported,
          "approx": "true" if a.date_note and "approx" in a.date_note else "", "kind": a.kind,
          "about": [x.strip() for x in (a.about or "").split(",") if x.strip()], "by": a.by, "confidence": a.confidence,
          "entity": a.entity, "status": a.status, "dose": a.dose, "supersedes": a.supersedes, "landmark": a.landmark,
          "author": a.author}
    _write(st, fm, body)


def cmd_status(a):
    st = _repo(a)
    _write(st, {"title": f"{a.thread} → {a.status}", "date": a.date or datetime.now().date().isoformat(), "kind": "status",
                "about": [a.thread], "status": a.status, "author": a.author}, a.why)


def cmd_link(a):
    from engram import docreg
    st = _repo(a)
    reg = docreg.Registry(st.root)
    _write(st, _link(st, a.source, a.rel, a.target, reg, a.date, a.weight, a.author), a.why,
           ends=reg if reg else None)  # ids once the record keeps a registry (engram docs sync)


def _link(st: store.Store, source: str, family_rel: str, target: str, reg=None, date: str | None = None,
          weight: str | None = None, author: str = "claude") -> dict:
    """A link's front matter as `engram link` files it, dated the day it's filed unless given: its rel one the record
    allows, never a second copy of a filed link."""
    family, _, rel = family_rel.partition(":")
    rels = st.config.links.rels(family)
    if rels and rel not in rels:
        sys.exit(f"engram: {family} links are {', '.join(rels)}")

    def now(x):  # where an end stands now, so an old path#Heading and its id end are the same link
        w = reg.resolve(x) if reg else None
        return w.ref if w else x
    same = next((e for e in st.events(kind="link") if (now(str(e.fm.get("from"))), now(str(e.fm.get("to"))), e.fm.get("family"),
                 e.fm.get("rel")) == (now(source), now(target), family, rel)), None)
    if same:  # links are append-only, so a second copy could never be taken back
        sys.exit(f"engram: that link is already filed ({same.id}): {same.body}")
    # what the link is about: the stories its ends sit on (an entry's own `about`), or the ends themselves where they
    # are things the record's `about` names (node/C, discovery/D01); record ids and document sections aren't `about` values
    prefixes = st.config.about.prefixes
    ends = {e.id: e for e in st.events() if e.id in (source, target)}
    about = [x for end in (source, target) for x in (ends[end].about if end in ends else [end])
             if not prefixes or x.split("/")[0] in prefixes]
    return {"title": f"{source} {rel} {target}", "date": date or datetime.now().date().isoformat(), "kind": "link",
            "about": list(dict.fromkeys(about)), "from": source, "to": target, "family": family, "rel": rel,
            "weight": weight, "author": author}


def cmd_source(a):
    from engram import intake
    st = _repo(a)
    text = "" if sys.stdin.isatty() else sys.stdin.read()
    try:
        e = intake.add(st, a.kind, text, title=a.title or "", by=a.by or "", url=a.url or "",
                       file=Path(a.file) if a.file else None, transcribed_by=a.transcribed_by or "",
                       sparked_by=a.sparked_by or "")
    except (ValueError, OSError) as err:
        sys.exit(f"engram source: {err}")
    print(f"engram: kept {e.id} ({e.fm.get('form') or e.kind}: {e.fm['title']})")
    from engram import compile as compile_mod, pack
    if (domain := compile_mod.domain_of(st.root)) and pack.load(domain).prompts.get("compile"):
        try:
            r = compile_mod.run(domain, only=[e.id])  # on the wiki in the same session
        except llm.Outage as err:  # no call answers until the owner signs in, the limit resets or the CLI can start
            r = {"compiled": [], "failed": [{"ok": False, "error": str(err)}]}
        for x in r["compiled"] + r["failed"]:
            print("engram: on the wiki" if x["ok"] else
                  f"engram: not on the wiki yet ({x.get('error', 'failed')}); the hourly job tries again")


def cmd_wiki(a):
    from engram import compile as compile_mod
    st = _repo(a)
    domain = compile_mod.domain_of(st.root)
    if not domain:
        sys.exit("engram wiki: this repo isn't a configured domain")
    if a.action == "compile":
        r = compile_mod.run(domain)
        print(json.dumps({"compiled": len(r["compiled"]), "failed": len(r["failed"]), "usd": round(r["usd"], 4)}))
    else:
        print(json.dumps(compile_mod.health(domain)))


def _payload(a) -> dict:
    raw = a.payload if getattr(a, "payload", None) else ("" if sys.stdin.isatty() else sys.stdin.read())
    try:
        return json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError:
        return {}


def cmd_capture(a):
    from engram import capture, hourly
    if a.action in ("install", "uninstall"):
        from engram import setup
        print("\n".join(setup.install() if a.action == "install" else setup.uninstall()))
    elif a.action == "status":
        from engram import setup
        print("\n".join(setup.status(_folder(a.repo) if a.repo else None)))
    elif a.action == "refile":
        if not a.sessions:
            sys.exit("engram capture refile: name at least one session id prefix")
        missing = []
        for pre, hits in capture.refile(a.sessions).items():
            for h in hits:
                print(f"{h}: the next run reads it again")
            missing += [] if hits else [pre]
        if missing:
            sys.exit(f"no session filed, or whose filing is set aside, starts with: {', '.join(missing)}")
    elif a.action == "repair":
        from engram import setup
        if why := setup.refused().get("job"):
            sys.exit(f"engram capture repair: the box's jobs are left alone: {why}")
        done = setup.repair_jobs() + setup.repair_user()
        for r in done:
            print(f"{'repaired' if r['ok'] else 'left' if r['ok'] is None else 'failed'}: {r['what']}"
                  + (f" ({r['error']})" if r["error"] else ""))
        if any(not r["ok"] for r in done):
            sys.exit(1)
    elif a.action == "retry":
        from engram import parking
        print(f"{parking.retry()} set aside; the next run tries each again")
    elif a.action == "check":
        line = (hourly.anywhere_start if a.anywhere else hourly.session_start)(_payload(a))
        if line:
            print(line)
    else:
        out = hourly.run(dry_run=a.dry_run or a.prompt_only, ask=capture.prompt_only if a.prompt_only else None)
        if a.json:
            print(json.dumps(out, ensure_ascii=False, default=str))
        else:
            if a.dry_run and not a.prompt_only:
                for f in out["would_file"]:
                    print(json.dumps(f, ensure_ascii=False))
            for d in out["dropped"]:
                print(f"dropped: {json.dumps(d, ensure_ascii=False)}")
            for k in out.get("kept", []):
                print(f"kept: {json.dumps(k, ensure_ascii=False)}")
            for r in out["repairs"]:
                print(f"repaired: {r['what']}" + ("" if r["ok"] else f" (failed: {r['error']})"))
            for d, n in out["narrowing"].items():
                if n:
                    print(f"narrowing {d}: {json.dumps(n)}")
            print(f"engram capture run: {out['sessions']} sessions read, {out['filed']} filed, {len(out['dropped'])} dropped, "
                  f"${out['usd']:.2f}" + (" (another run is going)" if out["skipped"] else "") +
                  (f"; error: {out['error']}" if out.get("error") else ""))
        if out.get("error"):  # the job's own exit says it failed, as launchd and systemd record it
            sys.exit(1)


def cmd_review(a):
    """The value review (docs/technical.md, "The value review") of one session on demand."""
    from engram import review
    r = review.on_demand(a.session, a.dry_run)
    print(review.summary(r) + (f"\nstate in {r['state']}" if a.dry_run else ""))


def cmd_release(a):
    """The release (docs/operations.md, "The release"), from the engram checkout it's run in."""
    from engram import release
    r = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    if r.returncode:
        sys.exit("engram release: run it from a checkout of engram")
    source = Path(r.stdout.strip())
    try:
        tag = release.to_tag(source, a.tag) if a.tag else release.release(source)
    except (RuntimeError, subprocess.CalledProcessError) as e:
        raise SystemExit(f"engram release: {e}" + (f"\n{e.stderr.strip()}" if getattr(e, "stderr", None) else ""))
    print(f"engram: the release runs {tag}, pins {release.pins()}")


def cmd_setup(a):
    from engram import setup
    print("\n".join(setup.setup(_folder(a.repo), Path(a.launch_agents_dir).expanduser() if a.launch_agents_dir else None,
                               load=not a.no_load)))


def cmd_teardown(a):
    from engram import setup
    print("\n".join(setup.teardown(_folder(a.repo))))


def cmd_nodes(a):
    st = _repo(a)
    drop = sections.prune_nodes(st.root, dry_run=a.dry_run)
    for line in drop:
        print(f"{'would drop' if a.dry_run else 'dropped'}: {json.loads(line)['ref']}")
    print(f"engram nodes prune: {len(drop)} rows for files that are gone" + (" (dry run)" if a.dry_run else ""))


def cmd_exclude(a):
    from engram import setup
    st = _repo(a)
    added = setup.exclude(st, a.path, dry_run=a.dry_run)
    print(f"engram exclude: {a.path} " + ("would be" if a.dry_run and added else "is now" if added else "was already")
          + " kept out of the index")


def cmd_fix(a):
    from engram import fix
    st = _repo(a)
    try:
        done = fix.apply(st, a.paths, a.why, a.drop_link or [], a.drop_run)
    except fix.Refused as e:
        sys.exit(f"engram fix: {e}")
    print(f"engram fix: committed {', '.join(done)}")


def cmd_rewire(a):
    from engram import rewire
    if a.step == "map":
        return _vault_map(a)
    repo = _folder(a.repo).resolve()
    out = Path(a.out).expanduser() if a.out else data_path("rewire") / repo.name
    if a.drift:
        if a.step != "check":
            sys.exit("engram rewire: --drift goes with check")
        for why in (found := rewire.drift(repo, introduced=True)):
            print(f"engram rewire: {why}", file=sys.stderr)
        sys.exit(1 if found else 0)
    if a.step == "turns":
        t = rewire.turns(repo, a.before, also=tuple(a.session or ()))
        path = rewire.write_turns(t, out / "turns.md")
        print(json.dumps({k: v for k, v in t.items() if k != "turns"}), f"\nsaved {path}")
    elif a.step == "analyse":
        try:
            res = rewire.analyse(repo)
        except ValueError as e:
            sys.exit(f"engram rewire: {e}")
        (out / "analysis.json").parent.mkdir(parents=True, exist_ok=True)
        (out / "analysis.json").write_text(json.dumps(res, indent=1, ensure_ascii=False))
        print(json.dumps(rewire.summary(res)), f"\nsaved {out / 'analysis.json'}")
    else:
        res = rewire.check(repo, out, Path(a.canon).expanduser() if a.canon else rewire.CANON, tuple(a.session or ()))
        print(json.dumps(res, indent=1, ensure_ascii=False))
        sys.exit(0 if res["ok"] and not res["drift"] else 1)


def _vault_map(a):
    """A vault's reading map: its facts, or `--save <draft> --session <id>` (docs/shape.md, "A vault read your way")."""
    from engram import rewire
    a.repo = named(a.repo, config.load()) or a.repo
    try:
        facts = rewire.vault_facts(a.repo)
    except ValueError as e:
        sys.exit(f"engram rewire: {e}")
    if not a.save:
        print(json.dumps(facts, indent=1, ensure_ascii=False))
        return
    if not (a.session and a.session[0]):
        sys.exit("engram rewire: --save needs --session, the interview's session id")
    if problems := rewire.save_map(a.repo, Path(a.save).expanduser(), a.session[0]):
        sys.exit("engram rewire: not saved:\n  " + "\n  ".join(problems))
    print(f"saved {vault_map(a.repo)}\n{ingest.record(a.repo)}")


def cmd_refine(a):
    from engram import refine
    if a.action in ("surface", "conversations", "base", "review", "land") and not a.repo:
        sys.exit(f"engram refine {a.action}: name the repo")
    if a.action in ("run", "install") and a.repo:
        sys.exit(f"engram refine {a.action}: takes no repo; run one with `engram refine run --repo NAME`")
    if a.approved:  # a record repo rewired before "apply" built in the session still names it; never a pass in its place
        sys.exit("engram refine run --approved: \"apply\" builds the spec in this session, on a refinement/ branch in a worktree, "
                 "each piece landing through `engram refine review <worktree> --spec <spec>` and `engram refine land <worktree>`; "
                 "don't start a pass instead")
    a.only = a.only and (named(a.only, config.load()) or a.only)
    if a.action == "run" and a.only and not (a.print or a.dry_run or a.attached):
        print(refine.start(a.only))  # a pass on request outlives the session that asked for it
    elif a.action == "run":
        print("\n".join(refine.run(a.only, Path(a.dry_run).expanduser().resolve() if a.dry_run else None, a.print,
                                   attached=a.attached)))
    elif a.action == "surface":
        with contextlib.suppress(Exception):  # a session start never fails on this
            if text := refine.surface(_folder(a.repo)):
                print(text)
    elif a.action == "conversations":
        repo = refine.repos().get(a.repo) or _folder(a.repo).resolve()
        if not repo.is_dir():
            sys.exit(f"engram refine conversations: {a.repo} is neither a folder nor one of {', '.join(refine.repos())}")
        print(refine.conversations(repo, a.days, a.session))
    elif a.action == "review":
        from engram import landing
        passed, told = landing.review(Path(a.repo).expanduser().resolve(), Path(a.spec).expanduser().resolve() if a.spec else None)
        print(told)
        sys.exit(0 if passed else 1)
    elif a.action in ("base", "land"):
        from engram import landing
        at = _folder(a.repo).resolve()
        print(landing.target(at)[1] if a.action == "base" else landing.land(at))
    else:
        print(f"timed job: {refine.install()}")


def cmd_callers(a):
    from collections import Counter
    from engram import callers
    hits = callers.find([Path(r).expanduser() for r in a.repo or ["."]], a.deleted, tuple(a.name or ()))
    if a.json:
        print(json.dumps(hits, indent=1))
    else:
        code = [h for h in hits if h["kind"] == "caller"]
        print(f"callers: {len(code)}")
        for h in code:
            print(f"  {h['repo']}/{h['file']}:{h['line']}  ({h['target']})")
        prose = Counter(f"{h['repo']}/{h['file']}" for h in hits if h["kind"] == "mention")
        print(f"mentions in prose: {sum(prose.values())} in {len(prose)} files")
        for f, n in sorted(prose.items()):
            print(f"  {f}  {n}")
        print(f"history (records of past runs, left as they were): {sum(h['kind'] == 'history' for h in hits)}")
    sys.exit(1 if any(h["kind"] == "caller" for h in hits) else 0)


def cmd_summarize(a):
    stems = a.session.split(",") if a.session else None
    asked = [a.domain] if a.domain else {d for _, d in summarize.known_sessions(stems=stems)} if stems else ()
    for dom in filter(None, map(config.load().get, asked)):  # an area asked for: a record engram can't use says why
        config.record(dom.repo)
    if a.estimate:
        print(json.dumps(summarize.estimate(a.domain), indent=1))
        return
    try:
        out = summarize.run(a.domain, stems, a.limit, a.workers, a.sample, a.seed)
    except llm.Outage as e:  # what was summarized before it is searchable, and the stop stays the one line
        with contextlib.suppress(Exception):
            summarize.index_all()
        sys.exit(f"engram: stopped, {type(e).__name__}: {e}. Run it again later to pick up the rest.")
    out["usd"] = llm.spent(run=llm.where()["run"])
    out["indexed"] = summarize.index_all()
    print(json.dumps(out))
    if out["stopped"]:
        sys.exit(f"engram: stopped, a session's summary failed: {out['stopped']}. Run it again later to pick up the rest.")


REPO = "a repo engram serves, by its name in the config or its folder; a comma list, general or all; default the working directory's"
REPO_ONE = "a repo engram serves, by its name in the config or its folder; default the working directory's"
REPO_FOLDER = "the repo, by its name in the config or its folder"


GROUPS = {  # how `engram --help` lists the commands; every command is in one
    "find in a record": ["search", "timeline", "show", "now", "theory", "lenses", "session"],
    "write to a record": ["add", "status", "link", "source", "fix", "exclude", "moved", "docs", "nodes", "wiki", "feedback"],
    "set up and run": ["setup", "teardown", "capture", "daily", "refine", "archive", "release", "health"],
    "index, measure and rewire": ["ingest", "stats", "summarize", "rewire", "eval", "review", "callers", "lint"],
}


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="engram", formatter_class=argparse.RawDescriptionHelpFormatter,
                                description="A repo is named the one way every command takes it: --repo <its name in "
                                            "engram's config, or its folder>, default the working directory's.")
    sub = p.add_subparsers(dest="cmd", required=True, metavar="<command>")

    s = sub.add_parser("search", help="keyword search over the records in scope")
    s.add_argument("query")
    s.add_argument("--repo", dest="domain", metavar="REPO", help=REPO)
    s.add_argument("--limit", type=int, default=10)
    s.add_argument("--after", help="only records dated on or after YYYY-MM-DD")
    s.add_argument("--kind")
    s.add_argument("--class", dest="cls")
    s.add_argument("--lens", help="weigh results by a lens (`engram lenses` lists them); default: everything, unweighted")
    s.add_argument("--as-of", help="each fact at its version current on YYYY-MM-DD; later versions show as changed later")
    s.add_argument("--as-it-stood", action="store_true", help="with --as-of, leave later versions out")
    s.add_argument("--explain", action="store_true")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_search)

    s = sub.add_parser("timeline", help="whole chains in time order, merged into one: name stories or recurring things, or "
                       "give free text to pick them by search; no argument lists them")
    s.add_argument("name", nargs="*", help="story or recurring-thing names, or free text to pick them by search")
    s.add_argument("--repo", dest="domain", metavar="REPO", help=REPO)
    s.add_argument("--format", choices=["jsonl", "tsv"], default=os.environ.get("ENGRAM_TIMELINE_FORMAT", "tsv"))
    s.set_defaults(fn=cmd_timeline)

    s = sub.add_parser("now", help="where things stand: what's current, what's coming, open questions, built from the "
                       "record")
    s.add_argument("--repo", dest="domain", metavar="REPO", help=REPO)
    s.set_defaults(fn=cmd_now)

    s = sub.add_parser("session", help="a chat's messages without tool calls or their output, for one not saved yet")
    s.add_argument("id", help="the chat's id, or the start of it")
    s.set_defaults(fn=cmd_session)

    s = sub.add_parser("theory", help="the whole theory graph (conditions, loops with their paths, joins, statuses); "
                       "`theory change` revises it when the owner agrees; `theory relink` re-checks the evidence after one; "
                       "`theory sweep [<thing>]` links the whole record's moments to the theory (its loops and Discoveries, or "
                       "what its own link kinds point at), or to one thing, as a look-back asks; `theory recheck <target>` reads "
                       "again the links engram placed on one; `theory trail <belief>` gives every statement of the owner's "
                       "about himself linked to it or to a belief under it, oldest first; `theory regroup` reads them all "
                       "and adds the guide's suggested groupings")
    s.add_argument("action", nargs="?", choices=["change", "relink", "sweep", "recheck", "trail", "regroup"])
    s.add_argument("target", nargs="?", help="for recheck: the loop or Discovery whose links engram placed are read again; "
                   "for sweep: the one thing every record is read against; for trail: the belief")
    s.add_argument("--skip", type=int, help="for trail: start after this many statements, as a cut trail's header says")
    s.add_argument("--repo", dest="domain", metavar="REPO", help=REPO)
    s.add_argument("--mermaid", action="store_true", help="as a Mermaid diagram")
    s.add_argument("--as-of", help="the graph as it stood on YYYY-MM-DD")
    s.add_argument("--add-node", help="a new condition or state: node/<name> or state/<name>")
    s.add_argument("--title", help="the new thing's name")
    s.add_argument("--short", help="the label a path is drawn with")
    s.add_argument("--stories", help="the stories it sits on, comma-separated")
    s.add_argument("--say", help="words that name it in a question, comma-separated")
    s.add_argument("--about", help="what it is, a sentence or two")
    s.add_argument("--insert", metavar="LOOP", help="insert --node into LOOP after --after")
    s.add_argument("--remove", metavar="LOOP", help="take --node out of LOOP")
    s.add_argument("--after")
    s.add_argument("--node")
    s.add_argument("--mechanism", help="the new step's or join's mechanism, one line")
    s.add_argument("--mechanism-next", help="for --insert: the mechanism of the step out of the new member")
    s.add_argument("--join", nargs=2, metavar=("FROM", "TO"))
    s.add_argument("--retire-join", nargs=2, metavar=("FROM", "TO"))
    s.add_argument("--rel", help="a join's kind")
    s.add_argument("--strength")
    s.add_argument("--replaced-by", help="for --retire-join: what replaced it")
    s.add_argument("--status", metavar="ID", help="change a theory's status to --to")
    s.add_argument("--to")
    s.add_argument("--ops", help="a compound change as a JSON list of operations (a file, or - for stdin)")
    s.add_argument("--why", help="why the model changed (required when anything is retired)")
    s.add_argument("--said", help="the owner's words agreeing to it, verbatim")
    s.add_argument("--by", default="with-claude", help="the owner's id, or with-claude")
    s.add_argument("--date")
    s.add_argument("--change", help="for relink: the change id")
    s.add_argument("--force", action="store_true", help="for relink: restart one left running")
    s.add_argument("--out", help="for sweep: write every proposed, dropped, confirmed and rejected link to this file")
    s.add_argument("--replay", help="for sweep: land an approved set (its proposals and approved verdicts, as JSON) with no "
                   "model calls, every guard run against the record as it stands")
    s.add_argument("--dry-run", action="store_true")
    s.set_defaults(fn=cmd_theory)

    s = sub.add_parser("lenses", help="the lenses a search can weigh results by, and what each is for")
    s.add_argument("--repo", dest="domain", metavar="REPO", help=REPO)
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_lenses)

    s = sub.add_parser("show", help="print a record in full")
    s.add_argument("ref")
    s.add_argument("--repo", dest="domain", metavar="REPO", help=REPO)
    s.add_argument("--search", type=int, help="the search id this open came from")
    s.add_argument("--as-of", help="the record as it stood on this date (YYYY-MM-DD), from git")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_show)

    s = sub.add_parser("feedback", help="record a correction to a search")
    s.add_argument("domain")
    s.add_argument("search_id", type=int)
    s.add_argument("verdict", choices=["missed", "outdated", "wrong"])
    s.add_argument("note")
    s.set_defaults(fn=cmd_feedback)

    s = sub.add_parser("ingest", help="index the configured repos")
    s.add_argument("--repo", dest="domain", metavar="REPO", help=REPO_FOLDER + "; default every one")
    s.add_argument("--source", default="sections",
                   help="sections (the files and what a pack reads before each search), sessions, all, or a source a pack reads on request")
    s.set_defaults(fn=cmd_ingest)

    s = sub.add_parser("archive", help="a versioned archive of a mirrored folder (`[archive] mirror` in engram's config)")
    s.add_argument("action", choices=["ingest", "verify", "stats"])
    s.add_argument("--mirror")
    s.add_argument("--db")
    s.add_argument("--backup", action="store_true", help="after ingest, write a dated backup and keep the newest --keep")
    s.add_argument("--keep", type=int, default=7)
    s.set_defaults(fn=cmd_archive)

    s = sub.add_parser("daily", help="copy what can't be fetched again to the second box (`[daily]` in engram's config); "
                                     "word, on the second box: keep the other box's word on its jobs, from stdin, and print this one's")
    s.add_argument("action", choices=["run", "install", "word"])
    s.set_defaults(fn=cmd_daily)

    s = sub.add_parser("health", help="each area's sources, filing, jobs and repairs; exits 1 when anything is wrong")
    s.add_argument("--problems", action="store_true", help="only what's wrong, each with the lines it sits under")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_health)
    sub.add_parser("stats", help="row counts by source, class and kind").set_defaults(fn=cmd_stats)

    s = sub.add_parser("lint", help="check a repo's staged changes")
    s.add_argument("--staged", action="store_true", required=True)
    s.add_argument("--repo", default=".", help=REPO_FOLDER)
    s.set_defaults(fn=cmd_lint)

    s = sub.add_parser("moved", help="record where a document or a linked heading went, so links to it still resolve: "
                                     "engram moved <old path>[#heading] <new path>[#heading]")
    s.add_argument("old")
    s.add_argument("new")
    s.add_argument("--repo", help=REPO_ONE)
    s.set_defaults(fn=cmd_moved)

    s = sub.add_parser("docs", help="the document registry (events/docs.jsonl): sync gives every indexed document an id "
                                    "and every linked heading an anchor, in one commit; check counts link ends and "
                                    "lists any that point at nothing")
    s.add_argument("action", choices=["sync", "check"])
    s.add_argument("--repo", help=REPO_ONE)
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("--strict", action="store_true", help="check: exit 1 when any end dangles")
    s.set_defaults(fn=cmd_docs)

    s = sub.add_parser("eval", help="run a fixed question set")
    s.add_argument("domain")
    s.add_argument("--mode", choices=["direct", "agent", "replay", "answer", "grep"], default="direct",
                   help="answer: Claude answers in full through engram search; grep: the same through Read and Grep on the record as it was")
    s.add_argument("--prior", help="agent results file whose queries a replay reruns; default the latest")
    s.add_argument("--lens", help="replay: a lens for every query, or auto (each question's kind's lens); default the lens each query had; none drops them")
    s.add_argument("--file")
    s.add_argument("--only", help="comma list of question ids")
    s.add_argument("--workers", type=int, default=4)
    s.add_argument("--model")
    s.add_argument("--grade", action="store_true", help="answer mode: also grade each answer against its key (a diagnostic)")
    s.add_argument("--grader", default="opus", help="model that grades answers")
    s.add_argument("--repo", help="grep mode: a copy of the record as it was, for the original approach")
    s.add_argument("--resume", help="an earlier agent or answer results file: keep its answered rows, ask only the rest")
    s.set_defaults(fn=cmd_eval)

    s = sub.add_parser("add", help="add one event (one lock, one render, one commit)")
    s.add_argument("--kind", required=True)
    s.add_argument("--date", required=True)
    s.add_argument("--reported")
    s.add_argument("--date-note", dest="date_note")
    s.add_argument("--about")
    s.add_argument("--by")
    s.add_argument("--title")
    s.add_argument("--confidence")
    s.add_argument("--entity")
    s.add_argument("--status")
    s.add_argument("--dose")
    s.add_argument("--supersedes")
    s.add_argument("--landmark", help="the life event this entry dates (a slug: birth)")
    s.add_argument("--author", default="claude")
    s.add_argument("--repo", help=REPO_ONE)
    s.set_defaults(fn=cmd_add)

    s = sub.add_parser("status", help="a status event on a thread")
    s.add_argument("thread")
    s.add_argument("status")
    s.add_argument("--why", required=True)
    s.add_argument("--date")
    s.add_argument("--author", default="claude")
    s.add_argument("--repo", help=REPO_ONE)
    s.set_defaults(fn=cmd_status)

    s = sub.add_parser("link", help="a link event: engram link <from> <family>:<rel> <to> --why ...")
    s.add_argument("source")
    s.add_argument("rel")
    s.add_argument("target")
    s.add_argument("--why", required=True)
    s.add_argument("--weight")
    s.add_argument("--date")
    s.add_argument("--author", default="claude")
    s.add_argument("--repo", help=REPO_ONE)
    s.set_defaults(fn=cmd_link)

    s = sub.add_parser("source", help="keep what the owner hands over, as saved: a page (fetched from --url), a video, an "
                                      "image or a scribble (the text read from it on stdin, --transcribed-by the model that "
                                      "read it, the file kept with --file), a note, a quote, or their own spark")
    s.add_argument("action", choices=["add"])
    s.add_argument("--kind", required=True, choices=["page", "video", "image", "note", "quote", "spark"])
    s.add_argument("--url")
    s.add_argument("--file")
    s.add_argument("--title")
    s.add_argument("--by", help="its author or speaker")
    s.add_argument("--transcribed-by", dest="transcribed_by", help="the model that read the text from it")
    s.add_argument("--sparked-by", dest="sparked_by", help="the source that set a spark off without being its point")
    s.add_argument("--repo", help=REPO_ONE)
    s.set_defaults(fn=cmd_source)

    s = sub.add_parser("wiki", help="the compiled wiki (wiki/): compile (every item due), check (the health check)")
    s.add_argument("action", choices=["compile", "check"])
    s.add_argument("--repo", help=REPO_ONE)
    s.set_defaults(fn=cmd_wiki)

    s = sub.add_parser("capture", help="file what the owner says in a repo's sessions: run (the hourly job), check (the "
                                       "session-start health check and repair), repair (the box's timed jobs and the check in your own settings put "
                                       "right, as a release does), status "
                                       "(whether it's running), install (the "
                                       "hourly job on its own, for a vault whose summaries are on), uninstall (undoes install), "
                                       "refile <session-prefix>... (clear sessions' filed mark so the next run reads them "
                                       "again; deletes nothing), retry (what the hourly job set aside after it failed twice, "
                                       "tried again at the next run)")
    s.add_argument("action", choices=["run", "check", "repair", "status", "install", "uninstall", "refile", "retry"])
    s.add_argument("--anywhere", action="store_true", help="check: the one in your own settings, run in every folder")
    s.add_argument("sessions", nargs="*", help="refile: session id prefixes")
    s.add_argument("--payload", help="check: the hook's JSON payload (default: stdin)")
    s.add_argument("--repo", help="status: just this repo, by its name in the config or its folder")
    s.add_argument("--dry-run", action="store_true", help="run: ask the model, print what it would file, file nothing")
    s.add_argument("--prompt-only", action="store_true", help="run: print each prompt; spends nothing, files nothing")
    s.add_argument("--json", action="store_true", help="run: what it read, filed, dropped, repaired and spent, as JSON")
    s.set_defaults(fn=cmd_capture)

    s = sub.add_parser("review", help="engram's value review of one session (when the value wasn't there): findings by "
                                      "count and the cost, recorded for the weekly pass")
    s.add_argument("session", help="a session id prefix")
    s.add_argument("--dry-run", action="store_true", help="keep the findings in scratch, out of the weekly pass's evidence")
    s.set_defaults(fn=cmd_review)

    s = sub.add_parser("release", help="gate main's head, tag it, push the tag and move the hourly job to it; with a "
                                       "tag: move to that tag (the second box's release, or a rollback)")
    s.add_argument("tag", nargs="?", help="a tag already made: on a box with no gate of its own, the gated box's release")
    s.set_defaults(fn=cmd_release)

    s = sub.add_parser("setup", help="set a repo up for capture: the session-start check, git pre-commit, the hourly job")
    s.add_argument("repo")
    s.add_argument("--launch-agents-dir", help="where the hourly job's files go (default ~/Library/LaunchAgents on macOS, "
                   "~/.config/systemd/user on Linux)")
    s.add_argument("--no-load", action="store_true", help="write the job without loading it")
    s.set_defaults(fn=cmd_setup)

    s = sub.add_parser("teardown", help="remove exactly what setup added; records are never touched")
    s.add_argument("repo")
    s.set_defaults(fn=cmd_teardown)

    s = sub.add_parser("nodes", help="the node list (_nodes.jsonl in the events folder): prune drops rows for files that are gone, "
                                     "in one commit")
    s.add_argument("action", choices=["prune"])
    s.add_argument("--repo", help=REPO_ONE)
    s.add_argument("--dry-run", action="store_true")
    s.set_defaults(fn=cmd_nodes)

    s = sub.add_parser("fix", help="edit out a mechanical error (a date never said, a cut title, a correction filed for one): "
                                   "the listed event files as edited or deleted, and --drop-link lines, in one commit with "
                                   "an Engram-Fix trailer; a correction the owner learned is a new entry and a revises link instead")
    s.add_argument("paths", nargs="*")
    s.add_argument("--why", required=True)
    s.add_argument("--drop-link", action="append")
    s.add_argument("--drop-run", metavar="COMMIT", action="append", help="drop every link that run of the evidence sweep filed; "
                   "name each run a backlog landed in")
    s.add_argument("--repo", help=REPO_ONE)
    s.set_defaults(fn=cmd_fix)

    s = sub.add_parser("exclude", help="keep a path of the record out of the index ([index] exclude in its engram.toml), "
                                       "in one commit")
    s.add_argument("path")
    s.add_argument("--repo", help=REPO_ONE)
    s.add_argument("--dry-run", action="store_true")
    s.set_defaults(fn=cmd_exclude)

    s = sub.add_parser("rewire", help="rewiring's steps (docs/shape.md, \"Rewiring a repo\"): turns (what the owner "
                       "typed in the repo's sessions), analyse (its units, names, copies and stale items), check (a proposal "
                       "against the owner's words and the canon, and drift since the last rewire), map (a vault's tags and properties "
                       "as written; --save its reading map)")
    s.add_argument("step", choices=["turns", "analyse", "check", "map"])
    s.add_argument("repo", help="its folder; map: the vault's domain")
    s.add_argument("--before", help="only messages before this time (ISO date or datetime)")
    s.add_argument("--session", action="append", help="turns: also the owner's turns in this session (an id prefix), "
                   "the jobs interview of a repo with few sessions of its own; check: kinds of ask may cite this session "
                   "as it stands, the design session; map: the interview's session")
    s.add_argument("--out", help="the run's folder; default the data folder's rewire/<repo>/")
    s.add_argument("--canon", help="check against this shape.md instead of engram's own")
    s.add_argument("--save", help="map: check this draft of the reading map against --session and save it")
    s.add_argument("--drift", action="store_true", help="check only for drift that what's being committed (the index) "
                   "brings and HEAD doesn't have, with no run folder")
    s.set_defaults(fn=cmd_rewire)

    s = sub.add_parser("refine", help="the weekly refinement: run (one pass per repo engram serves, under the week's "
                       "cap, then the week's page for the owner), surface (spec files that won't parse, for the agent at a session "
                       "start), install (its timed job), "
                       "conversations (a repo's week of the owner's messages, for the pass), base (the ref its worktree "
                       "branches from), review and land (a fresh reviewer's verdict on a pass's worktree, and landing what it "
                       "passed)")
    s.add_argument("action", choices=["run", "surface", "install", "conversations", "base", "review", "land"])
    s.add_argument("repo", nargs="?", help="surface, base: the repo's folder; conversations: its folder or its name; review, "
                   "land: the pass's worktree")
    s.add_argument("--spec", help="review: the approved spec this builds")
    s.add_argument("--repo", dest="only", metavar="NAME", help="run: only this repo (its name in the config or its folder), even if it passed this week")
    s.add_argument("--dry-run", metavar="DIR", help="run: each pass lands nothing and writes its plan to DIR/<repo>.md")
    s.add_argument("--approved", action="store_true", help=argparse.SUPPRESS)  # refused, with the route that replaced it
    s.add_argument("--print", action="store_true", help="run: print each pass's command; spends nothing")
    s.add_argument("--attached", action="store_true", help=argparse.SUPPRESS)  # the detached pass itself
    s.add_argument("--days", type=float, default=7)
    s.add_argument("--session", help="conversations: one session (id prefix), read whole")
    s.set_defaults(fn=cmd_refine)

    s = sub.add_parser("callers", help="what still reaches deleted files: code lines (callers, must be zero) and "
                       "prose lines (mentions, for the instruction diff)")
    s.add_argument("--deleted", nargs="+", required=True, help="the deleted paths, relative to their repo")
    s.add_argument("--repo", action="append", help="a repo to search; repeat it; default the working directory")
    s.add_argument("--name", action="append", help="a retired command to look for too, as it's typed")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_callers)

    s = sub.add_parser("summarize", help="summarize sessions (docs/summaries.md)")
    s.add_argument("--estimate", action="store_true", help="what a full run would take; spends nothing")
    s.add_argument("--repo", dest="domain", metavar="REPO", help=REPO_FOLDER + "; default every one")
    s.add_argument("--session", help="comma list of session ids")
    s.add_argument("--limit", type=int)
    s.add_argument("--sample", type=int, help="a reproducible sample of this many sessions, picked by --seed")
    s.add_argument("--seed", default="")
    s.add_argument("--workers", type=int, default=4)
    s.set_defaults(fn=cmd_summarize)

    helps = {c.dest: c.help for c in sub._choices_actions}  # listed by group below, not in one long list
    sub._choices_actions.clear()
    for c, sp in sub.choices.items():  # and whole atop each command's own help
        sp.description = helps[c]
    p.epilog = "\n\n".join(f"{g}:\n" + "\n".join(f"  {c:<10} {helps[c].split(': ')[0].split('; ')[0]}" for c in cs)
                            for g, cs in GROUPS.items())
    return p


QUOTED = re.compile(r"`(?:uv run )?engram ([a-z]+(?: [^`]*)?)`")  # an engram command quoted in an instruction file
RENAMED = {"--domain": "--repo"}  # an option engram took and no longer does -> the one that replaced it
ALONE = re.compile(r"`(--[a-z][a-z-]*)(?:[ =][^`\n]*)?`")  # an option quoted on its own: add `--domain a,b` to the search


def refused(text: str) -> list[tuple[str, str]]:
    """Each engram command quoted in `text` (an AGENTS.md, a skill) that this engram refuses as it's spelled, with
    argparse's reason: an option or a choice it doesn't take. A mention short of its arguments isn't one, and a
    placeholder (`<ref>`, `${CLAUDE_SESSION_ID}`, `[--skip N]`'s brackets) stands for any value. An option engram no
    longer takes (`RENAMED`) is one quoted on its own too, as an instruction to add it to a command is."""
    out, p = [], parser()
    commands = p._subparsers._group_actions[0].choices
    for m in QUOTED.finditer(text):
        line = re.sub(r"<[^>]*>|\$\{[^}]*\}", "x", m.group(1)).split(" | ")[0]
        try:
            words = shlex.split(line.replace("[", "").replace("]", "").replace("...", ""))
        except ValueError:
            continue
        if words[0] not in commands:  # prose: `engram value review`
            continue
        said = io.StringIO()
        try:
            with contextlib.redirect_stderr(said):
                p.parse_args(words)
        except SystemExit as e:
            why = said.getvalue().strip().splitlines()[-1] if said.getvalue().strip() else ""
            if e.code and ("unrecognized arguments" in why or "invalid choice" in why and "'x'" not in why):
                out.append((f"engram {m.group(1)}", why))
    return out + [(m.group(0)[1:-1], f"{m.group(1)} is {RENAMED[m.group(1)]} now") for m in ALONE.finditer(text) if m.group(1) in RENAMED]


def main(argv=None):
    a = parser().parse_args(argv)
    if getattr(a, "as_of", None):  # one form of a day for git, the theory's dates and the period header
        try:
            a.as_of = date.fromisoformat(a.as_of).isoformat()
        except ValueError:
            sys.exit(f"engram: --as-of takes a day, YYYY-MM-DD, not {a.as_of!r}")
    try:
        try:
            config.use_zone()
        except config.ConfigError:  # the hourly run and session start say it where the owner hears it, and go no further
            if not (a.fn is cmd_capture and a.action in ("run", "check") or a.fn is cmd_daily and a.action == "word"):
                raise
        domain = getattr(a, "domain", None)  # one area named, for the spend ledger; a job sets its own where it knows more
        if isinstance(domain, str) and "," not in domain and domain != "all":  # one repo, by its name or its folder
            if not (name := named(domain, config.load())):
                sys.exit(f"engram: {domain} names no repo engram serves (known: {', '.join(config.load())})")
            domain = a.domain = name
        with llm.stopping(), llm.on(job=" ".join(filter(None, [a.cmd, getattr(a, "action", None)])),
                                    area=domain if isinstance(domain, str) and "," not in domain else ""):
            a.fn(a)
    except config.ConfigError as e:  # one line naming the file and the key, never a traceback
        sys.exit(f"engram: {e}")
    except llm.Stopped as e:  # its manager, Ctrl-C or a closed terminal stopped it, and every call it had going ended
        sys.exit(128 + e.signum)


if __name__ == "__main__":
    main()
