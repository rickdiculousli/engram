"""The inner-work area's one reader: the rows the person's gym app keeps. Its words and what "where things stand"
follows are pack.toml and prompts/. Every word is made up."""
import json
from datetime import datetime
from pathlib import Path

from engram.pack import Doc, Source


def read_gym(repo: Path) -> Source:
    """The gym app's rows: each of the owner's own dated words on a practice, for engram to keep as his (change 10);
    the app's coach's rows are read for search only; and a practice's rows with no text are only counted."""
    docs, empty = [], {}
    for n, line in enumerate((repo / "gym/rows.jsonl").read_text().splitlines(), 1):
        row = json.loads(line)
        day = datetime.fromisoformat(row["at"].replace("Z", "+00:00")).astimezone().date().isoformat()
        if not row["text"].strip():
            empty[row["practice"]] = empty.get(row["practice"], 0) + 1
            continue
        mine = row["by"] == "owner"
        docs.append(Doc(ref=f"gym/rows.jsonl#{row['id']}", source="gym", cls="said" if mine else "row", kind="app-row",
                        title=f"gym app: {row['text'][:60]}", body=row["text"], pointer=f"{repo}/gym/rows.jsonl:{n}",
                        author="{owner_id}" if mine else "coach", date=day, stories=row["practice"]))
    for practice, count in empty.items():
        docs.append(Doc(ref=f"gym/rows.jsonl#count-{practice}", source="gym", cls="row", kind="app-count",
                        title=f"{practice}: {count} check-ins with no words", body=f"{count} check-ins with no words",
                        pointer=f"{repo}/gym/rows.jsonl", author="repo"))
    return Source(docs)
