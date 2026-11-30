"""A pack in its old form (`__init__.py` setting `pack = Pack(...)`) written in the form engram reads (docs/shape.md,
"A pack"), beside it in the same folder, then proved: both loaded, every prompt's bytes and every field equal. Each
prompt prints with the first 16 hex of its text's SHA-256. It writes only inside the folder it's given, and stops,
saying what, at anything config can't say.

usage: uv run python bench/convert_pack.py <folder> [--old-core-defaults]

`--old-core-defaults` writes into the converted pack what the release before this form supplied a pack that left them
unset (OLD_CORE, PHRASES), so a pack that relied on them renders the same: the statuses of a thing still going, stopped
and left unsaid, for a pack that follows things, and what a way in's names lose to be its phrases.
"""
import ast
import builtins
import dis
import hashlib
import importlib.util
import inspect
import json
import re
import sys
from dataclasses import fields, replace
from pathlib import Path

from engram import now, pack

sys.dont_write_bytecode = True  # nothing of the converter's left in the folder it converts
OLD_CORE = {"ongoing": frozenset({"taking", "prn", "active"}), "plain": frozenset({"taking", "active"}),
            "finished": frozenset({"stopped", "done", "concluded", "ruled out", "resolved", "replaced", "inactive"})}
PHRASES = pack.Forms(r"[\d.]+\s*(%|mg|mcg)", frozenset({"topical", "oral", "cream", "ointment", "solution", "drops", "spray",
                                                       "gel", "foam", "shampoo", "tablet", "capsule"}))


def old(folder: Path) -> pack.Pack:
    """The pack as the old form loads it."""
    if bad := pack.imports(folder):
        sys.exit("a pack imports only the standard library, pyyaml and engram.pack: " + ", ".join(bad))
    spec = importlib.util.spec_from_file_location("engram_pack_old", folder / "__init__.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod.pack


def _globals(fn) -> set[str]:
    """The module names a function reads, its nested code included."""
    out, codes = set(), [fn.__code__]
    while codes:
        c = codes.pop()
        out |= {i.argval for i in dis.get_instructions(c) if i.opname == "LOAD_GLOBAL"}
        codes += [k for k in c.co_consts if hasattr(k, "co_code")]
    return out


def name_forms(fn) -> pack.Forms:
    """The old function as core's rule's pattern and words: the one compiled pattern and the one set of words it reads."""
    g, seen, todo = fn.__globals__, set(), [fn]
    while todo:
        for n in _globals(todo.pop()) - seen:
            seen.add(n)
            if inspect.isfunction(g.get(n)):
                todo.append(g[n])
    pats = [g[n] for n in sorted(seen) if isinstance(g.get(n), re.Pattern)]
    words = [g[n] for n in sorted(seen) if isinstance(g.get(n), (set, frozenset))]
    if len(pats) != 1 or len(words) != 1:
        sys.exit("current.name_forms reads no one pattern and one word set: config can't say it")
    flags = "".join(c for f, c in ((re.I, "i"), (re.M, "m"), (re.S, "s"), (re.X, "x")) if pats[0].flags & f)
    return pack.Forms(strip=(f"(?{flags})" if flags else "") + pats[0].pattern, drop=frozenset(words[0]))


def settings(p: pack.Pack) -> dict:
    """pack.toml's tables, each field that isn't its default."""
    cur = {f.name: getattr(p.current, f.name) for f in fields(pack.Current)
           if getattr(p.current, f.name) != getattr(pack.Current(), f.name)}
    if cur.get("name_forms"):
        f = name_forms(cur["name_forms"])
        cur["name_forms"] = {"strip": f.strip, "drop": f.drop}
    out = {f.name: getattr(p, f.name) for f in fields(pack.Pack)
           if f.name not in ("prompts", "current") and getattr(p, f.name) != getattr(pack.Pack(), f.name)}
    if "read" in out:
        out["read"] = {src: fn.__name__ for src, fn in out["read"].items()}
    if "health" in out:
        out["health"] = out["health"].__name__
    if "summary_rules" in out:
        out["summary_rules"] = out["summary_rules"][0]
    if "phrases" in out:
        out["phrases"] = {"strip": p.phrases.strip, "drop": p.phrases.drop}
    return {**out, "current": cur} if cur else out


def _value(v) -> str:
    if isinstance(v, (set, frozenset)):
        v = sorted(v)
    if isinstance(v, (list, tuple)):
        return "[" + ", ".join(_value(x) for x in v) + "]"
    return json.dumps(v, ensure_ascii=False)


def toml(table: dict, name: str = "") -> str:
    """A table as TOML: its keys, then each table inside it."""
    key = lambda k: k if re.fullmatch(r"[A-Za-z0-9_-]+", k) else json.dumps(k, ensure_ascii=False)
    text = (f"[{name}]\n" if name else "") + "".join(f"{key(k)} = {_value(v)}\n" for k, v in table.items() if not isinstance(v, dict))
    for k, v in table.items():
        if isinstance(v, dict):
            text += "\n" + toml(v, f"{name}.{key(k)}" if name else key(k))
    return text.lstrip("\n")


def readers(source: str, roots: set[str]) -> str:
    """The pack's module cut to what its readers need: its docstring, its imports, and each statement defining a name
    they read, as written; the rest (its prompts, `pack = Pack(...)`) is in pack.toml and the prompt files."""
    body = ast.parse(source).body
    defines = [{getattr(n, "id", getattr(n, "name", None)) for n in ([s] if hasattr(s, "name") else
                [t for t in ast.walk(s) if isinstance(t, ast.Name) and isinstance(t.ctx, ast.Store)])} for s in body]
    keep = {i for i, s in enumerate(body) if isinstance(s, (ast.Import, ast.ImportFrom)) or
            i == 0 and isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant)}
    need, grew = set(roots), True
    while grew:
        grew = False
        for i, s in enumerate(body):
            if i not in keep and defines[i] & need:
                keep.add(i)
                need |= {n.id for n in ast.walk(s) if isinstance(n, ast.Name)}
                grew = True
    lines = source.splitlines(keepends=True)
    for i, s in reversed(list(enumerate(body))):
        if i not in keep:
            first = min([s.lineno, *(d.lineno for d in getattr(s, "decorator_list", []))])
            del lines[first - 1:s.end_lineno]
    return re.sub(r"\n{3,}(?=\S)", "\n\n\n", "".join(lines)).rstrip("\n") + "\n"


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:16]


PROBES = ["Brand", "Brand XR 10 mg", "Brand (generic)", "Brand® 0.5% (generic, oral) cream", "the brand’s eye drops 2.5mg/5ml",
          "  Mixed   Case™ ", "One (part a) (part b)", "(alone)", "Name 1,000 IU", "Name 2 units", "1/2 tablet of Name", "%"]


def _same(v):
    """A value as the pack reads it: a list as a tuple, a set as a frozenset."""
    if isinstance(v, dict):
        return {k: _same(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return tuple(_same(x) for x in v)
    return frozenset(v) if isinstance(v, set) else v


def differences(a: pack.Pack, b: pack.Pack) -> list[str]:
    """Each field the converted pack reads otherwise, by name; an empty list when it's the same pack."""
    out = [f"prompt {k}" for k in sorted(a.prompts.keys() | b.prompts.keys()) if a.prompts.get(k) != b.prompts.get(k)]
    for f in fields(pack.Current):
        x, y = getattr(a.current, f.name), getattr(b.current, f.name)
        if f.name == "name_forms" and x:
            probes = PROBES + [f"Name {w}" for w in sorted(y.drop if y else ())]
            x, y = [x(n) for n in probes], [now.name_forms(n, b.current) for n in probes]
        if _same(x) != _same(y):
            out.append(f"current.{f.name}")
    for f in fields(pack.Pack):
        x, y = getattr(a, f.name), getattr(b, f.name)
        if f.name == "read":
            x, y = ({k: inspect.getsource(fn) for k, fn in z.items()} for z in (x, y))
        if f.name == "health":
            x, y = (z and inspect.getsource(z) for z in (x, y))
        if f.name not in ("prompts", "current") and _same(x) != _same(y):
            out.append(f.name)
    return out


def convert(folder: Path, old_core: bool = False) -> list[str]:
    """The new form written beside the old one, and what reads otherwise (empty when the two are one pack)."""
    p = old(folder)
    if old_core:
        if p.current != pack.Current():
            p.current = replace(p.current, **{k: v for k, v in OLD_CORE.items() if not getattr(p.current, k)})
        p.phrases = p.phrases if p.phrases.strip or p.phrases.drop else PHRASES
    s = settings(p)
    (folder / pack.SETTINGS).write_text(toml(s))
    words = folder / pack.WORDS
    words.mkdir(exist_ok=True)
    texts = {**p.prompts, **(dict(zip(pack.SUMMARY, p.summary_rules[1:])) if p.summary_rules else {})}
    for name, text in texts.items():
        (words / f"{name}.txt").write_bytes(text.encode())
    roots = set(s.get("read", {}).values()) | ({s["health"]} if s.get("health") else set())
    if roots:
        (folder / pack.READERS).write_text(readers((folder / "__init__.py").read_text(), roots))
    new = pack.load_dir("converted", folder)
    missing = {n for fn in [*new.read.values(), *([new.health] if new.health else [])] for n in _globals(fn)
               if n not in vars(sys.modules["engram_pack_converted"]) and n not in vars(builtins)}
    for name, text in sorted(texts.items()):
        print(f"{name} {sha(text)}")
    return differences(p, new) + [f"readers.py lacks {n}" for n in sorted(missing)]


def main(argv: list[str]):
    old_core = "--old-core-defaults" in argv
    argv = [a for a in argv if a != "--old-core-defaults"]
    if len(argv) != 1:
        sys.exit(__doc__)
    if wrong := convert(Path(argv[0]).expanduser(), old_core):
        sys.exit("the converted pack reads otherwise: " + ", ".join(wrong))
    print("the same pack: every prompt's bytes and every field equal")


if __name__ == "__main__":
    main(sys.argv[1:])
