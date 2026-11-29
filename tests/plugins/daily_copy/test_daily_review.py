"""A session the daily copy brought back is never reviewed (moved from test_review.py with the plugin)."""
from engram import hourly
from test_capture import LATER, fake, world  # noqa: F401  (world is a fixture)
from test_review import rv  # noqa: F401  (a fixture)


def test_a_session_filed_from_the_second_box_is_never_reviewed_as_its_file_is_gone(rv, second_box):
    rv["s2"].unlink()
    hourly.run(ask=fake([], []), summaries=False, dry_run=True, now=LATER)  # this box sees it
    copy = second_box / rv["path"].relative_to(rv["path"].parents[1])
    copy.parent.mkdir(parents=True)
    copy.write_bytes(rv["path"].read_bytes())
    rv["path"].unlink()
    out = hourly.run(ask=fake([], []), summaries=False, now=LATER)
    assert out["error"] is None and out["sessions"] == 1 and not rv["prompts"]
