"""M8WA: a settled trace can earn verification only for the marks actually rendered."""

import json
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


def test_new_journal_row_remains_unverified_after_profiler_refresh(tmp_path):
    """A-093: refreshing the screen cannot attest unrelated activity after settlement."""
    journal = TranscriptJournal(tmp_path / "transcripts")
    run = {
        "run_id": "request",
        "thread_id": "thread",
        "state": "completed",
        "request": {"sender": "owner"},
    }
    request = SwarmRequest(run, journal)
    request.edge(request.root, "request", "start")
    settle(journal, "thread", "request", "completed")
    journal.append_thread_location("thread", "later")
    path = journal.path_for_thread("thread")
    edges, position = snapshot(path, "thread")
    result = compare(
        lambda: sqlite3.connect(":memory:"),
        journal,
        "thread",
        run,
        position,
        display(edges, position)["marks"],
    )
    assert not result["verified"]


def test_waiting_spend_wall_is_an_open_trace(tmp_path):
    """A-093: a run held at a spend wall can match its current bars but cannot earn Verified."""
    journal = TranscriptJournal(tmp_path / "journal")
    run = {
        "run_id": "request",
        "thread_id": "thread",
        "request": {"sender": "owner"},
        "state": "waiting",
    }
    req = SwarmRequest(run, journal)
    req.edge(req.root, "request", "start")
    edges, pos = snapshot(journal.path_for_thread("thread"), "thread")
    result = compare(
        lambda: sqlite3.connect(":memory:"),
        journal,
        "thread",
        run,
        pos,
        display(edges, pos)["marks"],
    )
    assert result["differences"] == 0 and not result["verified"]


@pytest.mark.parametrize("offline", [False, True])
def test_proof_without_a_palace_reader_is_unavailable(tmp_path, offline):
    """A-093: an independently mounted Profiler cannot attest a request without Palace state."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from harness.spine_client import SpineTransportError
    from harness.visualization import mount_visualization_routes

    async def unreachable():
        raise SpineTransportError()

    app = FastAPI()
    mount_visualization_routes(
        app,
        home=tmp_path,
        journal=TranscriptJournal(tmp_path / "journal"),
        root=tmp_path,
        graph_reader=None,
        curator_reader=None,
        spend_reader=None,
        progress_reader=None,
        jobs_reader=unreachable if offline else None,
    )
    response = TestClient(app, raise_server_exceptions=False).post(
        "/v1/profile/thread/proof", json={"position": 0, "marks": []}
    )
    assert response.status_code == 503
    assert response.json()["detail"] == "Request records are unavailable."


@pytest.mark.parametrize("damage", ["torn_tail", "unreadable_middle"])
def test_raw_request_readers_refuse_damage_before_catalog_recovery(tmp_path, damage):
    """A-121: settlement and proof cannot silently skip unreadable request journal bytes."""
    from harness.visualization import agent_profile

    journal = TranscriptJournal(tmp_path / "journal")
    run = {"thread_id": "t", "run_id": "r", "request": {"sender": "owner"}, "state": "failed"}
    request = SwarmRequest(run, journal)
    request.edge(request.root, "request", "start")
    path = journal.path_for_thread("t")
    prefix = path.read_bytes()
    damaged = prefix + b'{"partial"'
    if damage == "unreadable_middle":
        damaged += b"\n" + prefix
    path.write_bytes(damaged)
    with pytest.raises(ValueError):
        settle(journal, "t", "r", "failed")
    with pytest.raises(ValueError):
        compare(lambda: sqlite3.connect(":memory:"), journal, "t", run, len(prefix), [])
    assert path.read_bytes() == damaged

    profile = agent_profile(journal, tmp_path, {}, "t")
    if damage == "torn_tail":
        assert path.read_bytes() == prefix and profile["swarm"]["marks"][0]["action_id"] == "r"
    else:
        assert path.read_bytes() == damaged and profile["run"] is None and "swarm" not in profile


@pytest.mark.parametrize("damage", ["absent", "invalid", "torn", "interrupted"])
def test_profiler_reports_unavailable_request_trace(tmp_path, damage):
    """A-121: a damaged request must not masquerade as an empty or verified conversation."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from harness.visualization import mount_visualization_routes

    journal = TranscriptJournal(tmp_path / "journal")
    run = {
        "thread_id": "notes",
        "run_id": "meeting",
        "state": "completed",
        "request": {"sender": "local"},
    }
    request = SwarmRequest(run, journal)
    request.edge(request.root, "request", "start")
    path = journal.path_for_thread("notes")
    request.edge("call", "model", "start", lane=Lane(request.root, "manager"))
    prefix = path.read_bytes()
    if damage == "absent":
        path.unlink()
    elif damage == "torn":
        settle(journal, "notes", "meeting", "completed")
        path.write_bytes(path.read_bytes()[:-5])
    elif damage == "invalid":
        with path.open("ab") as stream:
            stream.write(b"wrong\n")
    else:
        run["state"] = "interrupted"

    async def jobs():
        return {"runs": [run]}

    app = FastAPI()
    mount_visualization_routes(
        app,
        home=tmp_path,
        journal=journal,
        root=tmp_path,
        graph_reader=None,
        curator_reader=None,
        spend_reader=None,
        progress_reader=None,
        jobs_reader=jobs,
    )
    client = TestClient(app)
    proof = "/v1/profile/notes/proof"
    if damage != "interrupted":
        assert client.post(proof, json={"position": 0, "marks": []}).status_code == 409
    profile = client.get("/v1/profile", params={"thread_id": "notes"}).json()
    if damage in ("torn", "interrupted"):
        last_edge = json.loads(prefix.splitlines()[-1])["edge"]["at_us"] / 1e6
        again = client.get("/v1/profile", params={"thread_id": "notes"}).json()
        for observed in (profile, again):
            assert observed["run"]["end"] == observed["runs"][0]["end"] == last_edge
        assert profile["swarm"]["incomplete_state"] == run["state"]
        assert path.read_bytes() == prefix
        # The catalog repaired the tail. No settlement edge can be invented after delivery.
        trace = profile["swarm"]
        result = client.post(proof, json={"position": trace["position"], "marks": trace["marks"]})
        assert result.status_code == 200 and not result.json()["verified"]
        assert "open action on settled request" in [
            m["problem"] for m in result.json()["mismatches"]
        ]
    else:
        assert profile["unavailable"] and profile["run"] is None
