"""YAML frontmatter, read as strings only so tickers, dates and prices keep their text."""
import yaml


def split(text: str, entry: bool = False) -> tuple[dict | None, str]:
    """The front matter and the text after it. An entry, which always has front matter, may end its file on the closing
    line; a document whose last line is its only other `---` has none."""
    if not text.startswith("---\n"):
        return None, text
    end = text.find("\n---\n", 4)
    if end == -1 and entry and text.endswith("\n---"):
        end = len(text) - 4
    if end == -1:
        return None, text
    fields = yaml.load(text[4:end], Loader=yaml.BaseLoader) or {}
    if not isinstance(fields, dict):
        raise ValueError("frontmatter is not a mapping")
    return fields, text[end + 5:]


def page(text: str) -> tuple[dict | None, str, str | None]:
    """A .md page as the index, the theory, ways in, notes and the sweep take it: (fields, body, None), or (None, text,
    why) when its front matter doesn't parse. Such a page is passed over by them, and the index's read names it once in
    health (sources.sections.docs_for), so one hand edit gone wrong never stops the rest."""
    try:
        fields, body = split(text)
    except (ValueError, yaml.YAMLError) as e:
        return None, text, problem(e)
    return fields, body, None


def problem(e: Exception) -> str:
    """Why front matter doesn't parse, in one line: at the file's line where YAML gives one, its first being the
    file's second."""
    at = getattr(e, "problem_mark", None)
    return f"line {at.line + 2}: {e.problem}" if at else str(e).split("\n", 1)[0]


def _scalar(v: str) -> str:
    if v == "" or v != v.strip() or any(c in v for c in ":#[]{},&*!|>'\"%@`") or v.lower() in ("null", "~"):
        return '"' + v.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return v


def dump(fields: dict) -> str:
    lines = ["---"]
    for k, v in fields.items():
        if isinstance(v, list):
            lines.append(f"{k}: [{', '.join(_scalar(str(x)) for x in v)}]")
        else:
            lines.append(f"{k}: {_scalar(str(v))}")
    lines.append("---")
    return "\n".join(lines) + "\n"
