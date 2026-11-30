"""A-057 local journal projection and resurrection proofs."""

from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import pytest

from harness.spine_client import TranscriptStatus
from harness.transcript import TranscriptJournal
from harness.transcript_sync import TranscriptSyncEngine

THREAD_ID = "00000000-0000-0000-0000-000000005701"


def _message() -> dict[str, object]:
    return {
        "message_id": "01ARZ3NDEKTSV4RRFFQ69G5FAV",
        "run_id": "01ARZ3NDEKTSV4RRFFQ69G5FAW",
        "role": "user",
        "content": "Restore my conversation",
        "state": "complete",
    }


def test_a057_exact_rows_restore_and_derive_the_catalog(tmp_path: Path) -> None:
    """A-057 restores exact transcript bytes and derives navigation from that authority."""

    source = TranscriptJournal(
        tmp_path / "source",
        clock=lambda: datetime(2026, 8, 14, 12, tzinfo=UTC),
    )
    source.append_message(THREAD_ID, _message(), parent_id=None)
    records = source.cloud_records()

    restored = TranscriptJournal(tmp_path / "restored")
    assert restored.restore_cloud_records(records) == 1
    assert (
        restored.path_for_thread(THREAD_ID).read_bytes()
        == source.path_for_thread(THREAD_ID).read_bytes()
    )
    catalog = restored.catalog()
    assert len(catalog) == 1
    assert catalog[0].thread_id == THREAD_ID
    assert catalog[0].title == "Restore my conversation"
    assert catalog[0].created_at == "2026-08-14T12:00:00.000Z"


class _Spine:
    def __init__(self) -> None:
        self.requests = []
        self.rows = set()

    async def append_transcripts(self, request):
        self.requests.append(request)
        self.rows.update((r.thread_id, r.sequence) for r in request.records)
        return type("Result", (), {"status": self._status("local")})()

    async def transcript_status(self, principal_id: str) -> TranscriptStatus:
        return self._status(principal_id)

    def _status(self, principal_id: str) -> TranscriptStatus:
        return TranscriptStatus(
            principal_id=principal_id,
            thread_count=len({thread for thread, _ in self.rows}),
            record_count=len(self.rows),
            latest_received_at=datetime(2026, 8, 14, 12, tzinfo=UTC) if self.rows else None,
        )


@pytest.mark.asyncio
async def test_a057_sync_is_optional_exact_and_owner_visible(tmp_path: Path) -> None:
    """A-057 keeps local durability primary while exposing optional Palace progress."""

    journal = TranscriptJournal(tmp_path / "journal")
    journal.append_message(THREAD_ID, _message(), parent_id=None)
    spine = _Spine()
    engine = TranscriptSyncEngine(journal, spine, "local", enabled=False)

    await engine.sync_once()
    assert spine.requests == []
    assert engine.snapshot().state == "off"

    engine.set_enabled(True)
    await engine.sync_once()
    assert len(spine.requests) == 1
    sent = spine.requests[0].records[0]
    assert sent.thread_id == UUID(THREAD_ID)
    assert sent.journal_line == journal.cloud_records()[0].journal_line
    assert engine.snapshot().state == "synced"
    assert engine.snapshot().record_count == 1


@pytest.mark.asyncio
async def test_idle_backup_checks_remote_state_without_uploading_history(tmp_path, monkeypatch):
    """A-057: an idle home verifies its checkpoint at most once per minute and on reopen."""
    from unittest.mock import AsyncMock

    now = 100
    monkeypatch.setattr("harness.transcript_sync.monotonic", lambda: now)
    journal = TranscriptJournal(tmp_path / "journal")
    journal.append_message(THREAD_ID, _message(), parent_id=None)
    spine = _Spine()
    engine = TranscriptSyncEngine(journal, spine, "local", enabled=True)
    await engine.sync_once()
    assert len(spine.requests) == 1

    spine.transcript_status = AsyncMock(wraps=spine.transcript_status)
    await engine.sync_once()
    now += 59
    await engine.sync_once()
    assert spine.transcript_status.await_count == 1
    now += 1
    await engine.sync_once()
    assert spine.transcript_status.await_count == 2
    reopened = TranscriptSyncEngine(journal, spine, "local", enabled=True)
    assert reopened.snapshot().state == "starting"
    await reopened.sync_once()
    assert spine.transcript_status.await_count == 3
    assert len(spine.requests) == 1
    journal.append_message(THREAD_ID, dict(_message(), message_id="next"), parent_id=None)
    await reopened.sync_once()
    assert [r.sequence for r in spine.requests[-1].records] == [2]


@pytest.mark.asyncio
async def test_off_while_backup_is_on_the_wire_stops_the_next_request(tmp_path):
    """A-057: revoking backup consent ends disclosure after the in-flight batch."""
    import asyncio

    journal = TranscriptJournal(tmp_path / "journal")
    for i in range(101):
        journal.append_message(THREAD_ID, dict(_message(), message_id=str(i)), parent_id=None)
    started, release = asyncio.Event(), asyncio.Event()

    class Held(_Spine):
        async def append_transcripts(self, request):
            started.set()
            await release.wait()
            return await super().append_transcripts(request)

    spine = Held()
    engine = TranscriptSyncEngine(journal, spine, "local", enabled=True)
    running = asyncio.create_task(engine.sync_once())
    await started.wait()
    engine.set_enabled(False)
    release.set()
    await running
    assert len(spine.requests) == 1
    assert engine.snapshot().state == "off"
    engine.set_enabled(True)
    await engine.sync_once()
    assert [r.sequence for r in spine.requests[-1].records] == [101]


@pytest.mark.asyncio
async def test_lost_backup_ack_retries_exact_rows_and_changed_prefix_reaches_palace(tmp_path):
    """A-057: the Palace can verify lost acknowledgements and reject a rewritten prefix."""
    journal = TranscriptJournal(tmp_path / "journal")
    journal.append_message(THREAD_ID, _message(), parent_id=None)

    class LostAck(_Spine):
        async def append_transcripts(self, request):
            result = await super().append_transcripts(request)
            if len(self.requests) == 1:
                raise ConnectionError("Palace reply lost")
            return result

    spine = LostAck()
    await TranscriptSyncEngine(journal, spine, "local", enabled=True).sync_once()
    reopened = TranscriptSyncEngine(journal, spine, "local", enabled=True)
    await reopened.sync_once()
    assert len(spine.requests) == 2
    assert spine.requests[0] == spine.requests[1]
    await reopened.sync_once()
    assert len(spine.requests) == 2  # The acknowledged replay ends the retry.
    path = journal.path_for_thread(THREAD_ID)
    path.write_bytes(path.read_bytes().replace(b"Restore my conversation", b"A different message"))
    await reopened.sync_once()
    assert spine.requests[-1].records[0].sequence == 1
    assert spine.requests[-1].records[0].sha256 != spine.requests[0].records[0].sha256


@pytest.mark.asyncio
async def test_idle_palace_rollback_refills_unchanged_journal(tmp_path, monkeypatch):
    """A-057: losing the remote database must not silently destroy the only off-machine copy."""
    now = 100
    monkeypatch.setattr("harness.transcript_sync.monotonic", lambda: now, raising=False)
    journal = TranscriptJournal(tmp_path / "journal")
    journal.append_message(THREAD_ID, _message(), parent_id=None)
    spine = _Spine()
    engine = TranscriptSyncEngine(journal, spine, "local", enabled=True)
    await engine.sync_once()
    first = spine.requests[0]
    await engine.sync_once()
    assert spine.requests == [first]
    spine.rows.clear()
    now += 60
    await engine.sync_once()
    assert spine.requests == [first, first]
    assert engine.snapshot().state == "synced"


@pytest.mark.asyncio
async def test_empty_home_confirms_palace_status_before_claiming_sync(tmp_path):
    """A-057: empty local history cannot establish whether a remote backup exists."""
    from unittest.mock import AsyncMock

    spine = _Spine()
    spine.transcript_status = AsyncMock(side_effect=ConnectionError)
    engine = TranscriptSyncEngine(TranscriptJournal(tmp_path / "j"), spine, "local", enabled=True)
    await engine.sync_once()
    assert engine.snapshot().state == "waiting"
    spine.transcript_status.side_effect = None
    spine.transcript_status.return_value = TranscriptStatus(
        principal_id="local", record_count=10, thread_count=1, latest_received_at=None
    )
    await engine.sync_once()
    assert engine.snapshot().state == "synced"
    assert engine.snapshot().record_count == 10
    await engine.sync_once()
    assert spine.transcript_status.await_count == 2
    assert spine.requests == []


@pytest.mark.asyncio
async def test_new_thread_ack_detects_missing_history_before_next_status_probe(
    tmp_path, monkeypatch
):
    """A-057: even a successful new-thread append can reveal that earlier rows were lost."""
    monkeypatch.setattr("harness.transcript_sync.monotonic", lambda: 100)
    spine = _Spine()
    journal = TranscriptJournal(tmp_path / "j")
    journal.append_message(THREAD_ID, _message(), parent_id=None)
    engine = TranscriptSyncEngine(journal, spine, "local", enabled=True)
    await engine.sync_once()
    await engine.sync_once()
    spine.rows.clear()
    journal.append_message(str(UUID(int=2)), _message(), parent_id=None)
    await engine.sync_once()
    if engine.snapshot().state == "synced":
        assert len(spine.rows) == 2
    await engine.sync_once()
    assert engine.snapshot().state == "synced"
    assert spine.rows == {(UUID(THREAD_ID), 1), (UUID(int=2), 1)}


@pytest.mark.asyncio
async def test_palace_sequence_gap_replays_from_first_row_before_next_probe(tmp_path):
    """A-057: an out-of-order refusal invalidates a saved prefix immediately."""
    import httpx

    from harness.spine_client import ProblemDetail, SpineProblemError

    class Gap(_Spine):
        async def append_transcripts(self, request):
            if request.records[0].sequence > 1:
                raise SpineProblemError(
                    httpx.Response(409),
                    ProblemDetail(detail="Transcript append refused: non_contiguous_sequence."),
                )
            return await super().append_transcripts(request)

    journal = TranscriptJournal(tmp_path / "journal")
    journal.append_message(THREAD_ID, _message(), parent_id=None)
    spine = Gap()
    engine = TranscriptSyncEngine(journal, spine, "local", enabled=True)
    await engine.sync_once()
    await engine.sync_once()
    journal.append_message(THREAD_ID, dict(_message(), message_id="next"), parent_id=None)
    await engine.sync_once()
    assert engine.snapshot().state == "waiting"
    await engine.sync_once()
    assert [r.sequence for r in spine.requests[-1].records] == [1, 2]
    assert engine.snapshot().state == "synced"


def test_restore_preserves_nonjournal_entries_through_interrupted_publication(
    tmp_path, monkeypatch
):
    """A-057: a killed restore preserves unrelated files and never publishes half a history."""
    import multiprocessing
    import os

    source = TranscriptJournal(tmp_path / "source")
    source.append_message(THREAD_ID, _message(), parent_id=None)
    records = source.cloud_records()
    dst = TranscriptJournal(tmp_path / "restored")
    (dst.root / ".DS_Store").write_bytes(b"finder")
    (dst.root / "folder").mkdir()
    (dst.root / "folder" / "note").write_text("keep")
    (dst.root / "link").symlink_to("folder")

    def interrupt():
        replace = os.replace

        def kill_before_publish(src, dest, *args, **kwargs):
            if dest == dst.root:
                os._exit(137)
            return replace(src, dest, *args, **kwargs)

        monkeypatch.setattr(os, "replace", kill_before_publish)
        dst.restore_cloud_records(records)

    child = multiprocessing.get_context("fork").Process(target=interrupt)
    child.start()
    child.join(10)
    assert child.exitcode == 137
    assert dst.cloud_records() == ()
    dst = TranscriptJournal(dst.root)  # Ordinary reopen, with no call to restore.
    assert (dst.root / "folder" / "note").read_text() == "keep"
    assert dst.restore_cloud_records(records) == 1
    assert dst.cloud_records() == records
    assert (dst.root / ".DS_Store").read_bytes() == b"finder"
    assert (dst.root / "folder" / "note").read_text() == "keep"
    assert (dst.root / "link").readlink() == Path("folder")
