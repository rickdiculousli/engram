"""diagrams.py <dir>: writes the README's diagrams, each as <name>-dark.svg and <name>-light.svg.

One source per diagram, both palettes as CSS custom properties on the root; the light file differs only in the
root's class. Every label is true to the README and the docs; a record is a placeholder ([fact], [thing]) or
the made-up garden in examples/notes. Motion is CSS only (GitHub shows an SVG through <img>: no script, no SMIL),
and with motion off each picture is complete, in its final state.
"""
import sys
from pathlib import Path

SANS = "-apple-system,BlinkMacSystemFont,'Segoe UI','Noto Sans',Helvetica,Arial,sans-serif"
MONO = "ui-monospace,SFMono-Regular,'SF Mono',Menlo,Consolas,'Liberation Mono',monospace"
CSS = f"""
svg{{--fg:#e6edf3;--mu:#8b949e;--pf:#161b22;--ps:#30363d;--ed:#4a5260;--or:#ff8a2a;--or2:#ffb35a;--ort:rgba(255,138,42,.13);--ok:#3fb950;--rd:#f85149;--am:#d29922}}
svg.light{{--fg:#1f2328;--mu:#59636e;--pf:#f6f8fa;--ps:#d0d7de;--ed:#afb8c1;--or:#c2410c;--or2:#e8590c;--ort:rgba(232,89,12,.09);--ok:#1a7f37;--rd:#cf222e;--am:#9a6700}}
text{{fill:var(--fg);font-family:{SANS};font-size:14px}}
.m{{font-family:{MONO};font-size:13px}}.ms{{font-family:{MONO};font-size:12px}}.s{{font-size:13px}}.t{{font-size:17px;font-weight:600}}.b{{font-weight:600}}
.mu{{fill:var(--mu)}}.or{{fill:var(--or)}}.ok{{fill:var(--ok)}}.rd{{fill:var(--rd)}}.am{{fill:var(--am)}}
.pn{{fill:var(--pf);stroke:var(--ps);stroke-width:1.5}}.po{{fill:var(--ort);stroke:var(--or);stroke-width:1.5}}
.ln{{fill:none;stroke:var(--ed);stroke-width:1.5}}.lo{{fill:none;stroke:var(--or);stroke-width:1.5}}.dash{{stroke-dasharray:4 5}}
.ar{{marker-end:url(#ah)}}.aro{{marker-end:url(#aho)}}#ah path{{fill:var(--ed)}}#aho path{{fill:var(--or)}}
.chip{{fill:var(--pf);stroke:var(--or);stroke-width:1.2}}.pill{{fill:var(--pf);stroke:var(--ps);stroke-width:1.2}}.hl{{fill:var(--ort)}}
.mv{{opacity:0}}.mv .c{{fill:var(--or)}}.mv .g{{fill:var(--or);opacity:.3}}
.nd{{fill:var(--or)}}.nl{{fill:var(--fg)}}.nb{{fill:var(--ed);stroke:var(--mu);stroke-width:1.5}}.strike{{stroke:var(--rd);stroke-width:1.5}}
@supports not (offset-path:path('M0 0')){{.mv{{display:none}}}}
@media (prefers-reduced-motion: reduce){{*{{animation:none!important}}}}
"""
DEFS = ('<defs><marker id="ah" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">'
        '<path d="M0 0L10 5L0 10z"/></marker><marker id="aho" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" '
        'markerHeight="7" orient="auto-start-reverse"><path d="M0 0L10 5L0 10z"/></marker></defs>')


def esc(s):
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def T(x, y, s, cls="", anchor="", raw=False):
    a = f' text-anchor="{anchor}"' if anchor else ""
    c = f' class="{cls}"' if cls else ""
    return f'<text x="{x}" y="{y}"{c}{a}>{s if raw else esc(s)}</text>'


def R(x, y, w, h, cls="pn", rx=10, extra=""):
    return f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="{rx}" class="{cls}"{extra}/>'


def P(d, cls="ln ar"):
    return f'<path d="{d}" class="{cls}"/>'


def E(x1, y1, x2, y2, r1=6, r2=6, cls="ln"):
    """An edge between two nodes, stopping at each node's rim rather than running to its centre."""
    dx, dy = x2 - x1, y2 - y1
    d = (dx * dx + dy * dy) ** .5 or 1
    a, b = (r1 + .75) / d, (r2 + .75) / d
    return (f'<line x1="{x1 + dx * a:.1f}" y1="{y1 + dy * a:.1f}" x2="{x2 - dx * b:.1f}" y2="{y2 - dy * b:.1f}" '
            f'class="{cls}"/>')


def chip(cx, cy, s):
    w = len(s) * 8.4 + 20
    return R(cx - w / 2, cy - 12, round(w), 24, "chip", 12) + T(cx, cy + 5, s, "m or b", "middle")


def pill(x, y, s, accent=False):
    w = round(len(s) * 7.6 + 18)
    cls = "chip" if accent else "pill"
    tcls = "ms or b" if accent else "ms mu"
    return R(x, y, w, 22, cls, 11) + T(x + w / 2, y + 15, s, tcls, "middle"), w


class Anim:
    """Keyframes for one loop of `period` seconds. An element's own style is its shown state; the keyframes only
    hide it before its moment, so with motion off the picture is whole."""

    def __init__(self, period):
        self.T, self.css, self.n = period, [], 0

    def p(self, t):
        return f"{max(0.0, min(100.0, t / self.T * 100)):.2f}%"

    def _name(self):
        self.n += 1
        return f"k{self.n}"

    def appear(self, t0, dim_at=None):
        """Hidden until t0, shown until the loop's end; with dim_at, it settles at half from then (a dropped row)."""
        k, p = self._name(), self.p
        mid = f"{p(t0 + .35)},{p(dim_at)}{{opacity:1}}{p(dim_at + .35)},{p(self.T - .5)}{{opacity:.45}}" if dim_at \
            else f"{p(t0 + .35)},{p(self.T - .5)}{{opacity:1}}"
        self.css.append(f".{k}{{animation:{k} {self.T}s linear infinite}}"
                        f"@keyframes {k}{{0%,{p(t0)}{{opacity:0}}{mid}100%{{opacity:0}}}}")
        return k

    def flash(self, t0, t1):
        """Shown only from t0 to t1; hidden with motion off, so the still picture holds no passing state."""
        k, p = self._name(), self.p
        self.css.append(f".{k}{{opacity:0;animation:{k} {self.T}s linear infinite}}"
                        f"@keyframes {k}{{0%,{p(t0)}{{opacity:0}}{p(t0 + .2)},{p(t1)}{{opacity:1}}{p(t1 + .25)},100%{{opacity:0}}}}")
        return k

    def move(self, d, t0, t1):
        """A dot along the path d from t0 to t1, seen only while it moves."""
        k, p = self._name(), self.p
        self.css.append(f".{k}{{offset-path:path('{d}');offset-rotate:0deg;animation:{k} {self.T}s ease-in-out infinite}}"
                        f"@keyframes {k}{{0%,{p(t0)}{{offset-distance:0%;opacity:0}}{p(t0 + .08)}{{opacity:1}}"
                        f"{p(t1)}{{offset-distance:100%;opacity:1}}{p(t1 + .25)},100%{{offset-distance:100%;opacity:0}}}}")
        return f'<g class="mv {k}"><circle r="9" class="g"/><circle r="4.5" class="c"/></g>'


def svg(name, w, h, label, body, anim=None):
    extra = "".join(anim.css) if anim else ""
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" width="{w}" height="{h}" class="dark" '
            f'role="img" aria-label="{esc(label)}">\n<title>{esc(name)}</title>\n{DEFS}\n<style>{CSS}{extra}</style>\n'
            + "\n".join(body) + "\n</svg>\n")


def card(x, y, w, h, title, sub="", cls="pn"):
    out = [R(x, y, w, h, cls), T(x + 16, y + 26, title, "t")]
    if sub:
        out.append(T(x + 16, y + 46, sub, "ms mu"))
    return out


def N(x, y, r=5, cls="pn"):
    return f'<circle cx="{x:.0f}" cy="{y:.0f}" r="{r}" class="{cls}"/>'


def G(k, *parts):
    """Parts shown together from one keyframe."""
    return f'<g class="{k}">' + "".join(parts) + "</g>"


# --- the loop: keep and find -------------------------------------------------------------------------------------------

def loop():
    a = Anim(14)
    b = []

    def bubble(x, y, w, who, what, cls, t):
        k = a.appear(t)
        return (f'<g class="{k}">' + R(x, y, w, 34, cls, 10) + T(x + 12, y + 22, f'<tspan class="mu">{who}</tspan> {what}',
                "s", raw=True) + "</g>")

    # a session: you tell your agent things, and later ask
    b += card(16, 20, 262, 300, "a session", "Claude Code or Gemini")
    b.append(bubble(32, 76, 230, "me:", "[knowledge]", "po", 0.3))
    b.append(T(147, 174, "· · ·  later  · · ·", "s mu", "middle"))
    b.append(bubble(32, 229, 230, "me:", "[question]", "po", 6.2))
    b.append(bubble(32, 272, 230, "agent:", "[answer]", "pn", 11.0))

    # the hourly filer: frontier structured output, four code guards, git commit
    b += card(350, 20, 594, 130, "hourly filer", "frontier model · structured output")
    b.append(T(366, 94, "your words", "s"))
    for i, t in enumerate((2.0, 2.35, 2.7, 3.05)):
        x = 452 + 22 * i
        b.append(R(x, 81, 16, 16, "pn", 4))
        b.append(T(x + 8, 93, "✓", f"ok b {a.appear(t)}", "middle"))
    b.append(P("M544 89 H580"))
    k = a.appear(3.5)
    b.append(R(586, 74, 128, 30, "pn", 6) + f'<g class="{k}">' + R(586, 74, 128, 30, "po", 6) + "</g>"
             + T(650, 94, "/[latest].md", "m", "middle"))
    b.append(P("M720 89 H756"))
    b.append(T(764, 94, "git commit (+ push)", "s"))
    b.append(T(366, 134, "most sessions file nothing · waits for idle", "s mu"))

    # the hybrid index: FTS5 + local ONNX vectors + typed graph
    b += card(682, 190, 262, 130, "hybrid index", "FTS5 + ONNX vec + graph")
    nodes = {1: (716, 266), 2: (762, 256), 3: (812, 282), 4: (756, 304), 5: (862, 260), 6: (910, 292), 7: (866, 306)}
    for u, v in ((1, 2), (2, 3), (1, 4), (4, 3), (3, 5), (5, 6)):
        b.append(E(*nodes[u], *nodes[v]))
    k = a.appear(5.1)
    b.append(f'<g class="{k}">{E(812, 282, 866, 306)}</g>')
    b += [f'<circle cx="{x}" cy="{y}" r="6" class="pn{f" {k}" if n == 7 else ""}"/>' for n, (x, y) in nodes.items()]
    b.append(f'<g class="{a.flash(5.1, 5.4)}">{E(812, 282, 866, 306, cls="lo")}'
             f'<circle cx="866" cy="306" r="6" class="po"/></g>')
    b.append(f'<circle cx="812" cy="282" r="6" class="nd {a.appear(8.4)}"/>')
    k = a.appear(8.8)
    b.append(f'<g class="{k}">' + "".join(f'<circle cx="{nodes[n][0]}" cy="{nodes[n][1]}" r="4" class="nl"/>'
                                          for n in (2, 4, 5, 7)) + "</g>")

    # one call: MCP or CLI returns the match and linked history in time order
    b += card(350, 190, 262, 130, "one call", "MCP or CLI")
    k = a.appear(9.6)
    rows = (("04", "[linked]", "m"), ("06", "[match]", "m or b"), ("09", "[linked]", "m"), ("10", "[latest]", "m"))
    b.append(f'<g class="{k}">' + "".join(T(366, 257 + 17 * i, d, "m mu") + T(394, 257 + 17 * i, w, c)
                                         for i, (d, w, c) in enumerate(rows))
             + T(596, 285, "time order ↓", "s mu", "end") + "</g>")

    # edges
    e1, e3 = "M278 93 H346", "M813 150 V186"
    e4, ask, ans = "M682 255 H616", "M278 246 H346", "M350 289 H282"
    b += [P(e1), P(e3), P(e4), P(ask), P(ans)]
    b.append(T(823, 173, "indexed", "ms mu"))
    b.append(chip(314, 68, "keep"))
    b.append(chip(314, 316, "find"))
    b += [a.move(e1, 1.0, 1.8), a.move(e3, 4.3, 4.9), a.move(ask, 6.8, 7.6),
          a.move("M616 255 H682", 7.8, 8.4), a.move(e4, 9.0, 9.6), a.move(ans, 10.2, 10.9)]
    return svg("engram: keep and find", 960, 340,
               "The loop. Keep: you tell Claude Code or Gemini something in a session; the hourly filer runs a "
               "schema-constrained frontier model, checks each fact with four code guards, writes the latest entry, "
               "and commits it to git. The hybrid SQLite index (FTS5, local ONNX vectors, and graph) takes it in. "
               "Find: you ask a question; one MCP or CLI call lights its match and linked entries, returns them in "
               "time order, and your agent answers.", b, a)


# --- the filer's guards ------------------------------------------------------------------------------------------------

def filer():
    a = Anim(17)
    b = []
    b += card(16, 20, 226, 286, "what you said", "Claude Code or Gemini")
    b.append(R(30, 78, 198, 66, "po", 10))
    b += [T(42, 99, "picked about 3 kg of", "s"), T(42, 116, "Sungold this week, the", "s"),
          T(42, 133, "Brandywine are slow", "s"), T(30, 162, "said on 2026-09-28", "ms mu")]
    # a one-hour idle timer: waits for the session to settle before reading it
    k = a._name()
    a.css.append(f".{k}{{stroke-dasharray:100;animation:{k} {a.T}s linear infinite}}@keyframes {k}{{0%,{a.p(.2)}"
                 f"{{stroke-dashoffset:100}}{a.p(1.8)},{a.p(a.T - .5)}{{stroke-dashoffset:0}}100%{{stroke-dashoffset:100}}}}")
    b += [R(124, 190, 10, 6, "pn", 2), '<circle cx="129" cy="224" r="26" class="ln"/>',
          f'<circle cx="129" cy="224" r="26" pathLength="100" class="lo {k}" style="stroke-width:3" '
          'transform="rotate(-90 129 224)"/>', T(129, 229, "1 hr", "s b", "middle"),
          T(129, 278, "waits for session to settle", "s mu", "middle")]

    b.append(T(262, 42, "frontier model proposes structured facts", "s mu"))
    b.append(T(685, 24, "code guards", "s mu", "middle"))
    cols = (598, 656, 714, 772)
    for x, s in zip(cols, ("quote", "numbers", "date", "repeat")):
        b.append(T(x, 46, s, "s b", "middle"))
    b.append(T(812, 46, "outcome", "s b"))

    rows = [  # text, date, marks (✓, ✗, ~ narrowed, · nothing to check), outcome, its class, dropped
        ("About 3 kg of Sungold picked this week", "2026-09-28", "✓✓✓✓", "filed", "ok", False),
        ("5 kg of Sungold picked", "2026-09-28", "✓✗", "dropped", "rd", True),
        ("Brandywine slow to ripen", "2026-09-21", "✓·~✓", "filed, 2026-09", "am", False),
        ("Brandywine and Sungold in the north bed", "2026-09-28", "✓·✓✗", "dropped:", "rd", True),
    ]
    for i, (s, d, marks, out, oc, dropped) in enumerate(rows):
        y, t0 = 62 + 62 * i, 2.0 + 3.4 * i
        end = t0 + 0.5 + 0.4 * len(marks) + 0.4
        k = a.appear(t0, dim_at=end + .3 if dropped else None)
        g = [R(258, y, 312, 50, "pn", 8), T(272, y + 21, s, "s"), T(272, y + 40, f"date {d}", "ms mu")]
        if dropped:
            g.append(f'<path d="M270 {y + 17} H{272 + len(s) * 6.6:.0f}" class="strike"/>')
        b.append(f'<g class="{k}">' + "".join(g) + "</g>")
        b.append(R(576, y, 368, 50, "pn", 8, ' style="fill:none"'))
        for j, m in enumerate(marks):
            cls = {"✓": "ok", "✗": "rd", "~": "am", "·": "mu"}[m]
            k = a.appear(t0 + 0.5 + 0.4 * j)
            b.append(T(cols[j], y + 31, m, f"b {cls} {k}", "middle").replace("<text", '<text style="font-size:18px"'))
        k = a.appear(end)
        b.append(f'<g class="{k}">' + T(812, y + 22, out, f"s b {oc}")
                 + (T(812, y + 40, "repeats eyf525", "ms mu") if out == "dropped:" else
                    T(812, y + 40, "not in your words", "s mu") if dropped else
                    T(812, y + 40, "day never said", "s mu") if oc == "am" else T(812, y + 40, "committed to git", "s mu"))
                 + "</g>")
    return svg("engram: the filer's guards", 960, 320,
               "The hourly filer waits an hour for a Claude Code or Gemini session to settle, then files from one "
               "message, 'picked about 3 kg of Sungold this week, the Brandywine are slow', said on 2026-09-28. The "
               "frontier model proposes four facts with --json-schema and code checks each: the quote is verbatim in "
               "your words, every number is yours, the date is one you gave, and it isn't a repeat. 'About 3 kg of "
               "Sungold picked this week' passes and is filed. '5 kg of Sungold picked' is dropped: 5 isn't in your "
               "words. 'Brandywine slow to ripen' dated 2026-09-21 is filed with its date narrowed to 2026-09. "
               "'Brandywine and Sungold in the north bed' is dropped as a repeat of eyf525.", b, a)


# --- a fact and its corrections ----------------------------------------------------------------------------------------

def versions():
    a = Anim(8)
    b = []
    b += card(16, 20, 420, 210, "in the record")
    b.append(G(a.appear(0.3), R(40, 66, 372, 44, "pn", 8), T(56, 93, "[fact]", "s"), T(396, 93, "07", "m mu", "end")))
    b.append(G(a.appear(1.0), R(40, 162, 372, 44, "po", 8), T(56, 189, "[correction]", "s"), T(396, 189, "06", "m or", "end"),
               P("M96 160 V114", "lo aro"), T(108, 142, "revises", "m or")))
    search = "M440 125 H500"
    b += [P(search), T(470, 115, "search", "s mu", "middle"), a.move(search, 1.7, 2.3)]
    b += card(504, 20, 440, 210, "one result")
    b.append(T(520, 66, 'engram search "[question]"', "m mu"))
    b.append(G(a.appear(2.5), R(520, 86, 408, 44, "po", 8), T(536, 113, "[correction]", "s b"),
               T(912, 113, "06", "m or", "end")))
    b.append(G(a.appear(2.9), T(536, 158, "earlier version:", "s mu"), T(642, 158, "07", "m mu"), T(668, 158, "[fact]", "m mu")))
    b.append(G(a.appear(3.3), T(520, 206, "nothing erased · every version kept", "s mu")))
    return svg("engram: a fact and its corrections", 960, 250,
               "In the record: a fact dated July, and a correction dated June with a revises link to it. One search "
               "returns them as one result: the correction in full, and the July version on one line underneath as "
               "earlier version. Nothing is erased; every version is kept.", b, a)


# --- four knowledge patterns -------------------------------------------------------------------------------------------

def patterns():
    b = [
        T(16, 30, "one engine, four domain patterns", "s b"),
        T(944, 30, "configured live in <repo>/.engram/domain.toml", "ms mu", "end"),
    ]
    specs = [
        ("Obsidian vault", 'mode = "vault"', "read-only", False, [
            "Notes, #tags, [[wikilinks]]",
            "Daily dates & properties",
            "Never edits your vault",
        ]),
        ("External app", 'mode = "readonly"', "declarative", False, [
            "JSONL, SQLite, Markdown",
            "All JSON fields indexed",
            "Plus session summaries",
        ]),
        ("Managed record", 'mode = "managed"', "append-only", True, [
            "Facts from idle sessions",
            "Standings (now) & theory",
            "Belief trails & timelines",
        ]),
        ("Compiled wiki", "[wiki]", "quote-checked", True, [
            "source add & spark",
            "Concept & source pages",
            "Every quote verified",
        ]),
    ]
    W = 220
    for i, (title, sub, badge, accent, lines) in enumerate(specs):
        x = 16 + (W + 16) * i
        b += card(x, 44, W, 182, title, sub, "po" if accent else "pn")
        p_svg, _ = pill(x + 16, 102, badge, accent=accent)
        b.append(p_svg)
        for j, ln in enumerate(lines):
            b.append(T(x + 16, 150 + 22 * j, f"· {ln}", "s"))
        cx = x + W // 2
        b.append(P(f"M{cx} 226 V254", "lo aro" if accent else "ln ar"))

    # convergence bar: per-domain hybrid SQLite index + interfaces
    b.append(R(16, 258, 928, 66, "po", 10))
    b.append(T(34, 286, "per-domain SQLite hybrid index", "t"))
    b.append(T(34, 308, "FTS5 lexical  +  local ONNX vectors (sqlite-vec)  +  typed graph", "ms mu"))
    px = 928
    for label in ("CLI", "HTTP JSON", "MCP"):
        pw = round(len(label) * 7.6 + 18)
        px -= pw
        p_svg, _ = pill(px, 280, label, accent=True)
        b.append(p_svg)
        px -= 10

    return svg("engram: four domain patterns", 960, 340,
               "One engine connects four domain patterns via .engram/domain.toml: a read-only Obsidian vault "
               "(notes, tags, wikilinks, never edited), an external app store (declarative JSONL, SQLite, or Markdown "
               "with all JSON fields indexed), a managed record (append-only facts from idle sessions, standings, "
               "theory, and belief trails), and a compiled wiki (sources and sparks compiled into quote-checked "
               "Obsidian pages). All four feed a per-domain SQLite hybrid index (FTS5, local ONNX vectors, and "
               "typed graph) served over MCP, HTTP JSON, and CLI.", b)


# --- what a record is made of ------------------------------------------------------------------------------------------

def NB(x, y, r=6):
    return f'<circle cx="{x:.0f}" cy="{y:.0f}" r="{r}" class="nb"/>'


def record():
    def file_card(x, y, w, h, path):
        return [R(x, y, w, h, "pn", 8), T(x + 14, y + 22, path, "ms mu"), f'<path d="M{x} {y + 32} H{x + w}" class="ln"/>']

    b = [T(16, 34, "on disk: plain files", "s b"), T(520, 34, "what engram builds from them", "s b")]
    b += file_card(16, 48, 456, 132, "events/2026/06/[id].md")
    for i, (l, r) in enumerate((("date: 2026-06", "when it happened"), ("about: [thread]", "the story it's on"),
                                ("by: me", "who said it"), ("[the fact]", "one fact, never edited"))):
        b += [T(30, 104 + 21 * i, l, "m"), T(456, 104 + 21 * i, r, "s mu", "end")]
    b += file_card(16, 192, 456, 58, "events/links.jsonl")
    b += [T(30, 240, '{"from": B, "to": A, "rel": "revises"}', "ms"), T(456, 240, "one line each", "s mu", "end")]
    b += file_card(16, 262, 456, 58, "[page].md")
    b += [T(30, 310, "# [your notes or docs]", "m"), T(456, 310, "read as-is", "s mu", "end")]
    b.append(P("M480 186 H514"))

    b.append(R(520, 48, 424, 272, "pn", 10))
    nodes = {(600, 110), (740, 110), (840, 110), (680, 180), (780, 180), (880, 250)}
    for y in (110, 180, 250):
        b.append(T(536, y - 14, "[thread]", "ms mu"))
        xs = [544] + sorted(x for x, ny in nodes if ny == y) + [928]
        b += [E(x1, y, x2, y, 0 if x1 == 544 else 6, 0 if x2 == 928 else 6) for x1, x2 in zip(xs, xs[1:])]
    b += [P("M771 173 C750 150 712 150 689 173", "lo aro"), T(730, 146, "revises", "ms or", "middle"),
          P("M846 116 C880 150 880 200 878 242", "lo aro"), T(862, 216, "led-to", "ms or", "end")]
    b += [NB(x, y) for x, y in nodes]
    b += [T(680, 206, "A", "ms mu", "middle"), T(780, 206, "B", "ms mu", "middle"),
          T(536, 306, "FTS5 + ONNX vectors + typed graph · rebuildable", "s mu")]
    return svg("engram: what a record is made of", 960, 336,
               "On disk, a record is plain files: an entry file per fact (its date, the thread it's about, who said "
               "it, and the fact, never edited), one line of events/links.jsonl per link (B revises A), and your own "
               "Markdown notes read as-is. From them engram builds a rebuildable SQLite index with FTS5, ONNX "
               "vectors, and typed graph links such as revises and led-to.", b)


# --- where things live & how it runs -----------------------------------------------------------------------------------

def arch():
    b = card(16, 20, 452, 200, "engramd", "local daemon · 127.0.0.1:7432")
    daemon_rows = [
        ("MCP (stdio)", "Claude Code & Gemini / Antigravity", "ms or b"),
        ("HTTP JSON", "localhost /v1/* for external UIs", "ms"),
        ("file watcher", "live incremental index sync", "ms"),
        ("hourly capture", "idle sessions via frontier LLM", "ms"),
    ]
    for i, (left, right, lcls) in enumerate(daemon_rows):
        y = 94 + 25 * i
        b += [T(32, y, left, lcls), T(452, y, right, "s mu", "end")]
    b.append(T(32, 204, "engram CLI also runs standalone without engramd", "s mu"))

    b += card(492, 20, 452, 200, "[your repo]/", "plain git or Obsidian vault")
    b += [R(500, 76, 436, 24, "po", 6), T(508, 93, ".engram/domain.toml", "ms or b"), T(928, 93, "live config", "s mu", "end")]
    repo_rows = [
        ("events/…/[id].md", "append-only facts"),
        ("events/links.jsonl", "typed edges"),
        ("[notes / vault / app files]", "read as-is"),
    ]
    for i, (left, right) in enumerate(repo_rows):
        y = 119 + 25 * i
        b += [T(508, y, left, "ms"), T(928, y, right, "s mu", "end")]
    b.append(T(508, 204, "readable without engram · git push is optional", "s mu"))

    b.append(P("M468 120 H488"))

    b += card(16, 236, 928, 86, "your machine", "macOS or Linux · 100% local")
    b += [
        T(32, 306, "~/.config/engram/config.toml", "ms"),
        T(272, 306, "domains & models", "s mu"),
        T(460, 306, "~/.local/share/engram/", "ms"),
        T(928, 306, "indexes/<domain>.sqlite · state.sqlite", "ms mu", "end"),
    ]
    return svg("engram: where things live", 960, 338,
               "Where things live and how engram runs: engramd runs locally on 127.0.0.1:7432 with MCP for Claude "
               "Code and Gemini/Antigravity, localhost HTTP JSON for external UIs, a live file watcher, and hourly "
               "capture; the CLI also runs standalone. Your repo is plain git or an Obsidian vault with "
               ".engram/domain.toml beside your entries, links, and notes. On your machine, "
               "~/.config/engram/config.toml configures domains and models, and ~/.local/share/engram/ holds "
               "per-domain SQLite indexes and state.sqlite.", b)


if __name__ == "__main__":
    out = Path(sys.argv[1] if len(sys.argv) > 1 else "docs/assets")
    for name, fn in (("loop", loop), ("filer", filer), ("versions", versions), ("patterns", patterns),
                     ("record", record), ("arch", arch)):
        dark = fn()
        (out / f"{name}-dark.svg").write_text(dark)
        (out / f"{name}-light.svg").write_text(dark.replace('class="dark"', 'class="light"', 1))
