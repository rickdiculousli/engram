"""A release on the gated box moves the second box (moved from test_release.py with the plugin)."""
import subprocess

import pytest

from engram import release
from engram.plugins import daily_copy
from test_release import TODAY, at, box, land, log  # noqa: F401  (box is a fixture)


OLD = "0" * 40
BOX_CONFIG = f"""owner = "Someone"  # its own

[domains.notes]
repo = "~/notes"
pack = "{OLD}"  # moved by the gated box's release

[domains.journal]  # this box's alone
repo = "~/journal"
pack = "{"1" * 40}"

[domains.books]
repo = "~/books"
pack = "~/books-pack"
"""


@pytest.fixture
def second(box, monkeypatch):
    """A second box named in `[daily] box`, reached by a faked ssh that records each command, keeps the box's config
    (`config`), fails while `down` and fails only the move while `stuck`."""
    box["cfg"].write_text(box["cfg"].read_text() + '[daily]\nbox = "k"\n')
    sent, state = [], {"down": False, "stuck": False, "config": ""}

    def ssh(host, command, text=None):
        sent.append((host, command))
        if state["down"] or state["stuck"] and command.endswith(f"engram release {TODAY}"):
            return subprocess.CompletedProcess([], 255, "", "unreachable")
        if command == daily_copy.WRITE_CONFIG:
            state["config"] = text
        return subprocess.CompletedProcess([], 0, state["config"] if command.endswith('cat "$f"') else "", "")

    monkeypatch.setattr(daily_copy, "_ssh", ssh)
    return {"sent": sent, "state": state}


def test_a_release_on_the_gated_box_moves_the_second_box_to_the_same_tag(env, box, second):
    land(box["code"], "two\n")
    assert release.release(box["code"]) == TODAY
    assert [h for h, _ in second["sent"]] == ["k", "k"] and second["sent"][-1][1].endswith(f"engram release {TODAY}")


def test_the_second_box_runs_the_pins_the_gate_measured_its_config_otherwise_as_it_was(env, box, second):
    second["state"]["config"] = BOX_CONFIG
    land(box["code"], "two\n")
    assert release.release(box["code"]) == TODAY
    assert second["state"]["config"] == BOX_CONFIG.replace(OLD, box["pin"])  # its own pins and comments kept
    assert [c for _, c in second["sent"]].index(daily_copy.WRITE_CONFIG) < len(second["sent"]) - 1  # pinned, then moved
    second["sent"].clear()
    assert release.to_tag(box["code"], TODAY) == TODAY  # a rollback carries its pins the same way, and writes none unchanged
    assert daily_copy.WRITE_CONFIG not in [c for _, c in second["sent"]]


def test_a_second_box_that_doesnt_move_keeps_its_pins_with_its_code(env, box, second):
    second["state"] |= {"config": BOX_CONFIG, "stuck": True}
    land(box["code"], "two\n")
    with pytest.raises(SystemExit, match="stays on its last release"):
        release.release(box["code"])
    assert second["state"]["config"] == BOX_CONFIG


@pytest.mark.fast
def test_a_config_whose_pin_isnt_a_plain_line_is_refused_not_rewritten():
    pin = "2" * 40
    assert release.repinned(BOX_CONFIG, {"notes": pin, "books": pin}) == BOX_CONFIG.replace(OLD, pin)
    assert release.repinned(BOX_CONFIG, {"other": pin}) == BOX_CONFIG
    with pytest.raises(ValueError, match="notes"):
        release.repinned(f'domains.notes.pack = "{OLD}"\n', {"notes": pin})


def test_an_unreachable_second_box_leaves_this_release_standing_and_the_tag_by_name_finishes_it(env, box, second):
    sha = land(box["code"], "two\n")
    second["state"]["down"] = True
    with pytest.raises(SystemExit, match=f"stays on its last release; `engram release {TODAY}` finishes it"):
        release.release(box["code"])
    assert at(box["rel"]) == sha and [l["tag"] for l in log(env)] == [TODAY]  # this box's release stands
    second["state"]["down"] = False
    assert release.to_tag(box["code"], TODAY) == TODAY
    assert second["sent"][-1][1].endswith(f"engram release {TODAY}") and [l["tag"] for l in log(env)] == [TODAY]


def test_a_failed_gate_sends_nothing_to_the_second_box(env, box, second):
    land(box["code"], "two\n")
    box["measured"]["index"] = {"rows": 4}
    with pytest.raises(SystemExit, match="isn't \"same\""):
        release.release(box["code"])
    assert second["sent"] == []
