"""M8WA: a settled trace can earn verification only for the marks actually rendered."""

import sqlite3
from copy import deepcopy

import pytest

from harness.swarm import Lane, SwarmRequest
from harness.swarm_trace import compare, display, settle, snapshot
from harness.transcript import TranscriptJournal


@pytest.mark.parametrize(
    "change", ["none", "missing_id", "extra", "foreign", "wrong_time", "missing", "later"]
)
def test_page_marks_must_match_the_current_thread_journal(tmp_path, change):
    """A-093: missing, foreign, mistimed or stale bars cannot attest the recorded actions."""
    journal = TranscriptJournal(tmp_path / "journal")
    run = {
        "thread_id": "meeting",
        "run_id": "job",
        "request": {"sender": "local"},
        "state": "completed",
    }
    req = SwarmRequest(run, journal)
    req.edge("job", "request", "start")
    with req.interval("manager", Lane(req.root, "manager")):
        req.point("skill", "chosen")
    settle(journal, "meeting", "job", "completed")
    edges, pos = snapshot(journal.path_for_thread("meeting"), "meeting")
    marks = display(edges, pos)["marks"]
    if change == "missing_id":
        del marks[1]["action_id"]
    elif change == "extra":
        marks.append(deepcopy(marks[1]))
    elif change == "foreign":
        marks[1]["request_id"] = "unrelated"
    elif change == "wrong_time":
        marks[1]["end_us"] += 1
    elif change == "missing":
        marks.pop()
    elif change == "later":
        journal.append_thread_location("meeting", "local")
    result = compare(
        lambda: sqlite3.connect(tmp_path / "visualization.sqlite3"),
        journal,
        "meeting",
        run,
        pos,
        marks,
    )
    assert bool(result["verified"]) == (change == "none")
    assert (result["differences"] == 0) == (change == "none")
