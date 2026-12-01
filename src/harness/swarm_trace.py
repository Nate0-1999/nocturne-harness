"""Fold the Profiler display; reread the journal independently for the SQLite comparison."""

import json
import time
from contextlib import closing
from pathlib import Path

SCOPE = ("request_id", "user_key", "target")
IDENTITY = (
    "action_id",
    "parent_id",
    "actor_id",
    "kind",
    "piece_id",
    "attempt_id",
    "job_run_id",
    "loop_run_id",
    "source_ref",
)
MARK = SCOPE + IDENTITY + ("start_us", "end_us", "outcome")
EDGE = SCOPE + IDENTITY + ("seq", "phase", "at_us", "outcome")
QUERY = Path(__file__).parent / "resources/swarm-trace.sql"


def _snapshot(path, thread):
    with path.open("rb") as stream:
        content = stream.read()
    if not content.endswith(b"\n"):
        raise ValueError("Incomplete journal row.")
    edges = []
    offset = 0
    settled_at = None
    for line in content.splitlines(keepends=True):
        offset += len(line)
        row = json.loads(line)
        if row["thread_id"] != thread:
            raise ValueError("Unexpected journal scope.")
        if row["record_type"] == "swarm_action":
            edge = row["edge"]
            edges.append(edge)
            if edge["kind"] == "request" and edge["phase"] == "end":
                settled_at = offset
    return edges, offset, settled_at


def snapshot(path, thread):
    edges, position, _ = _snapshot(path, thread)
    return edges, position


def settle(journal, thread, run, state):
    edges, _ = snapshot(journal.path_for_thread(thread), thread)
    if not edges or any(e["action_id"] == run and e["phase"] == "end" for e in edges):
        return
    root = edges[0]
    outcome = "delivered" if state == "completed" else "failed"
    journal.append_swarm(
        thread,
        {
            **root,
            "seq": edges[-1]["seq"] + 1,
            "source_ref": f"{thread}#swarm-{edges[-1]['seq'] + 1}",
            "phase": "end",
            "at_us": time.time_ns() // 1000,
            "outcome": outcome,
        },
        {},
    )


def display(edges, position):
    marks = {}
    for edge in edges:
        key = edge["action_id"]
        if edge["phase"] == "end":
            if key in marks:
                marks[key].update(end_us=edge["at_us"], outcome=edge["outcome"])
        else:
            marks[key] = {c: edge[c] for c in SCOPE + IDENTITY}
            marks[key].update(
                start_us=edge["at_us"],
                end_us=edge["at_us"] if edge["phase"] == "point" else None,
                outcome=edge["outcome"],
            )
    return {"position": position, "marks": list(marks.values())}


def compare(connect, journal, thread, run, page_position, marks):
    path = journal.path_for_thread(thread)
    edges, position, settled_at = _snapshot(path, thread)
    state = {
        "completed": "delivered",
        "failed": "failed",
        "interrupted": "failed",
        "cancelled": "failed",
    }.get(run["state"], "running")
    if settled_at is not None and settled_at != position:
        page_position = settled_at
    with closing(connect()) as db:
        db.execute(
            "CREATE TEMP TABLE trace_snapshot(request_id,user_key,target,state,"
            "journal_seq,journal_pos,page_pos)"
        )
        db.execute(
            "INSERT INTO trace_snapshot VALUES (?,?,?,?,?,?,?)",
            (
                run["run_id"],
                run["request"]["sender"],
                "local",
                state,
                max((e["seq"] for e in edges), default=0),
                position,
                page_position,
            ),
        )
        for table, columns, values in (
            ("journal_edges", EDGE, edges),
            ("drawn_marks", MARK, marks),
        ):
            db.execute(f"CREATE TEMP TABLE {table} ({','.join(columns)})")
            db.executemany(
                f"INSERT INTO {table} VALUES ({','.join('?' for _ in columns)})",
                ([v.get(c) for c in columns] for v in values),
            )
        cursor = db.execute(QUERY.read_text())
        result = dict(zip((c[0] for c in cursor.description), cursor.fetchone(), strict=True))
    if path.stat().st_size != position:
        raise ValueError("The journal advanced during verification.")
    result["mismatches"] = json.loads(result["mismatches"])
    return result
