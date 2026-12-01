"""Optional, retrying projection of the mandatory local journal into Spine."""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass
from datetime import datetime
from itertools import groupby
from time import monotonic

from pydantic import BaseModel, Field

from harness.onboarding import _atomic_write_config
from harness.spine_client import (
    AppendTranscriptsRequest,
    SpineClient,
    SpineProblemError,
    TranscriptRecordInput,
    TranscriptStatus,
)
from harness.transcript import DamagedConversation, JournalCloudRecord, TranscriptJournal


class _BackupProgress(BaseModel):
    stamps: dict[str, tuple[int, int, int]] | None = None
    prefixes: dict[str, tuple[int, str]] = Field(default_factory=dict)
    status: TranscriptStatus | None = None

    def minimum_record_count(self) -> int:
        return max(
            self.status.record_count if self.status else 0,
            sum(sequence for sequence, _ in self.prefixes.values()),
        )


@dataclass(frozen=True, slots=True)
class TranscriptSyncSnapshot:
    enabled: bool
    state: str
    record_count: int | None
    latest_received_at: datetime | None
    error: str | None


class TranscriptSyncEngine:
    """Retry cloud appends without weakening locally durable turn capture."""

    def __init__(
        self,
        journal: TranscriptJournal,
        spine: SpineClient,
        principal_id: str,
        *,
        enabled: bool,
        interval_seconds: float = 1.0,
    ) -> None:
        self._journal = journal
        self._spine = spine
        self._principal_id = principal_id
        self._enabled = enabled
        self._interval_seconds = interval_seconds
        self._task: asyncio.Task[None] | None = None
        self._wake = asyncio.Event()
        destination = f"{getattr(spine, 'base_url', '')}\n{principal_id}"
        key = hashlib.sha256(destination.encode()).hexdigest()
        self._checkpoint = journal.root.with_name(f".{journal.root.name}-backup-{key}.json")
        try:
            self._progress = _BackupProgress.model_validate_json(self._checkpoint.read_bytes())
        except (OSError, ValueError):
            self._progress = _BackupProgress()
        self._error: str | None = None
        self._confirmed = False
        self._syncing = False
        self._next_status_check = 0.0
        self._status_request: asyncio.Task[TranscriptStatus] | None = None

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    def set_enabled(self, enabled: bool) -> None:
        self._enabled = enabled
        self._error = None
        self._confirmed = False
        self._next_status_check = 0.0
        if not enabled and self._status_request is not None:
            self._status_request.cancel()  # Stop the GET's transport retries after Off.
        self._wake.set()

    def snapshot(self) -> TranscriptSyncSnapshot:
        status = self._progress.status if self._confirmed else None
        if not self._enabled:
            state = "off"
        elif self._error is not None:
            state = "waiting"
        elif self._syncing:
            state = "syncing"
        else:
            state = (
                "synced" if status is not None and self._progress.stamps is not None else "starting"
            )
        return TranscriptSyncSnapshot(
            enabled=self._enabled,
            state=state,
            record_count=status.record_count if status else None,
            latest_received_at=status.latest_received_at if status else None,
            error=self._error,
        )

    async def sync_once(self) -> None:
        if not self._enabled:
            return
        self._syncing = True
        try:
            stamps = {}
            for path in self._journal.root.glob("*.jsonl"):
                info = path.lstat()
                stamps[path.name] = (info.st_ino, info.st_size, info.st_ctime_ns)
            records = None
            if self._progress.status is None:
                records = await asyncio.to_thread(self._pending_records)
            if not records and monotonic() >= self._next_status_check:
                if not self._enabled:
                    return
                self._status_request = asyncio.create_task(
                    self._spine.transcript_status(self._principal_id)
                )
                try:
                    status = await self._status_request
                except asyncio.CancelledError:
                    if not asyncio.current_task().cancelling():
                        return
                    raise
                finally:
                    self._status_request = None
                if (
                    status != self._progress.status
                    or status.record_count < self._progress.minimum_record_count()
                ):
                    # Aggregate status cannot identify the missing thread. Verify all prefixes.
                    self._progress = _BackupProgress(status=status)
                self._next_status_check = monotonic() + 60
                self._confirmed = True
            if self._confirmed and stamps == self._progress.stamps:
                self._error = None
                return
            if records is None:
                records = await asyncio.to_thread(self._pending_records)
            for offset in range(0, len(records), 100):
                if not self._enabled:
                    return
                batch = records[offset : offset + 100]
                result = await self._spine.append_transcripts(
                    AppendTranscriptsRequest(
                        principal_id=self._principal_id,
                        records=[
                            TranscriptRecordInput(
                                thread_id=record.thread_id,
                                sequence=record.sequence,
                                journal_line=record.journal_line,
                                sha256=record.sha256,
                            )
                            for record, _ in batch
                        ],
                    )
                )
                for record, digest in batch:
                    self._progress.prefixes[record.thread_id] = (record.sequence, digest)
                self._confirmed = True
                if result.status.record_count < self._progress.minimum_record_count():
                    # A new thread can succeed even when older threads have disappeared.
                    self._progress = _BackupProgress(status=result.status)
                    self._save_progress()
                    self._error = None
                    return
                self._progress.status = result.status
                self._progress.stamps = None
                if offset + len(batch) < len(records):
                    self._save_progress()
            self._progress.stamps = stamps
            self._save_progress()
            self._error = None
        except Exception as exc:
            if (
                isinstance(exc, SpineProblemError)
                and exc.status_code == 409
                and (exc.problem.detail == "Transcript append refused: non_contiguous_sequence.")
            ):
                self._progress = _BackupProgress()
            self._next_status_check = 0.0
            self._progress.stamps = None
            self._error = (
                str(exc)
                if isinstance(exc, DamagedConversation)
                else "Transcript backup is waiting for the Palace; it will retry."
            )
        finally:
            self._syncing = False

    def _save_progress(self) -> None:
        _atomic_write_config(self._checkpoint, self._progress.model_dump_json())

    def _pending_records(self) -> list[tuple[JournalCloudRecord, str]]:
        pending = []
        for thread, rows in groupby(self._journal.cloud_records(), key=lambda r: r.thread_id):
            prefix = hashlib.sha256()
            checked = []
            start = 0
            for row in rows:
                prefix.update(bytes.fromhex(row.sha256))
                digest = prefix.hexdigest()
                checked.append((row, digest))
                if self._progress.prefixes.get(thread) == (row.sequence, digest):
                    start = len(checked)
            # A different prefix must go back through the Palace's immutable-row check.
            pending.extend(checked[start:])
        return pending

    async def _run(self) -> None:
        while True:
            await self.sync_once()
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=self._interval_seconds)
            except TimeoutError:
                pass
            self._wake.clear()
