"""Owner-local replay spool for B.6 rule-11 spend receipts. [A-038]"""

from __future__ import annotations

import asyncio
import logging
import os
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from harness.spend import SpendGateway
from harness.spine_client import SpendEventsRequest, SpineResponseError

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class AccountingQueueSnapshot:
    """Immediate Harness-owned accounting drift for the Rack. [A-038]"""

    status: str
    pending_lines: int
    oldest_queued_at: datetime | None
    source: str = "harness.receipt_queue"


@dataclass(slots=True)
class _MemoryBatch:
    request: SpendEventsRequest
    queued_at: datetime


class _QueuedRequest(SpendEventsRequest):
    queued_at: datetime | None = None


class SpendReceiptQueue:
    """Persist the original receipts and replay through A-027 idempotency."""

    def __init__(
        self,
        root: Path,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        on_enqueue: Callable[[], None] | None = None,
    ) -> None:
        self.root = root
        self._clock = clock
        self._on_enqueue = on_enqueue
        self._memory: list[_MemoryBatch] = []
        self._lock = asyncio.Lock()

    async def enqueue(self, request: SpendEventsRequest) -> bool:
        """Queue one failed batch; return whether its copy is durable."""

        async with self._lock:
            queued_at = self._aware_now()
            try:
                self._write(_QueuedRequest(events=request.events, queued_at=queued_at))
            except (OSError, ValueError, TypeError):
                self._memory.append(_MemoryBatch(request, queued_at))
                durable = False
            else:
                durable = True
            if self._on_enqueue:
                self._on_enqueue()
            return durable

    async def flush(self, gateway: SpendGateway) -> bool:
        """Keep unacknowledged batches. An individual refusal cannot starve later turns."""

        async with self._lock:
            try:
                paths = self._paths()
            except OSError:
                return False
            clear = True
            for path in paths:
                try:
                    batch = _read_batch(path)
                except (OSError, ValueError, TypeError):
                    logger.warning("Unreadable spend receipt retained at %s", path.name)
                    clear = False
                    continue
                try:
                    if await _acknowledged(gateway, batch.request):
                        path.unlink()
                    else:
                        clear = False
                except Exception:
                    return False

            retained: list[_MemoryBatch] = []
            for index, batch in enumerate(self._memory):
                try:
                    if not await _acknowledged(gateway, batch.request):
                        retained.append(batch)
                except Exception:
                    retained.extend(self._memory[index:])
                    break
            self._memory = retained
            return clear and not self._memory

    def snapshot(self) -> AccountingQueueSnapshot:
        """Read a safe local count without mutating or parsing receipt content."""

        disk_lines = 0
        oldest: datetime | None = None
        degraded = bool(self._memory)
        try:
            for path in self._paths():
                try:
                    batch = _read_batch(path)
                except (OSError, ValueError, TypeError):
                    degraded = True
                    continue
                disk_lines += len(batch.request.events)
                queued_at = batch.queued_at
                oldest = queued_at if oldest is None else min(oldest, queued_at)
        except OSError:
            degraded = True

        memory_lines = sum(len(batch.request.events) for batch in self._memory)
        for batch in self._memory:
            oldest = batch.queued_at if oldest is None else min(oldest, batch.queued_at)
        pending = disk_lines + memory_lines
        status = "degraded" if degraded else "pending" if pending else "clear"
        return AccountingQueueSnapshot(status, pending, oldest)

    def _paths(self) -> list[Path]:
        if not self.root.exists():
            return []
        return sorted(self.root.glob("*.json"), key=lambda path: path.name)

    def _write(self, request: _QueuedRequest) -> None:
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.root, 0o700)
        path = self.root / f"{request.events[0].event_uid}.json"
        encoded = request.model_dump_json()
        if path.exists():
            if _read_batch(path).request.events != request.events:
                raise OSError("receipt event id collision")
            return
        descriptor, temporary_name = tempfile.mkstemp(prefix=".receipt.", dir=self.root)
        temporary = Path(temporary_name)
        try:
            os.fchmod(descriptor, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
            os.chmod(path, 0o600)
        finally:
            if temporary.exists():
                temporary.unlink()

    def _aware_now(self) -> datetime:
        now = self._clock()
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("receipt queue clock must return an aware datetime")
        return now


def _read_batch(path: Path) -> _MemoryBatch:
    stored = _QueuedRequest.model_validate_json(path.read_bytes())
    events = stored.events
    queued_at = stored.queued_at
    if queued_at is None:
        # Older homes put queue state inside each receipt before persisting it.
        events = []
        for event in stored.events:
            meta = dict(event.meta)
            marker = meta.get("receipt_queue")
            if isinstance(marker, dict) and marker.get("reason") == "ledger_unavailable":
                queued_at = datetime.fromisoformat(marker.get("queued_at", ""))
                if queued_at.utcoffset() is None or not isinstance(
                    marker.get("original_basis"), str
                ):
                    raise ValueError("Unreadable legacy queue metadata")
                del meta["receipt_queue"]
                event = event.model_copy(update={"basis": marker["original_basis"], "meta": meta})
            events.append(event)
    queued_at = queued_at or events[0].ts
    if queued_at.utcoffset() is None:
        # The stored instant is ambiguous. The spool file has a dated write of its own.
        queued_at = datetime.fromtimestamp(path.stat().st_mtime, UTC)
    return _MemoryBatch(SpendEventsRequest(events=events), queued_at)


async def _acknowledged(gateway: SpendGateway, request: SpendEventsRequest) -> bool:
    try:
        result = await gateway.record_spend_events(request)
        if result.accepted == len(request.events):
            return True
    except SpineResponseError as exc:
        if exc.status_code not in {400, 409, 422}:
            raise
    logger.warning(
        "Palace refused spend batch %s. Its receipts remain queued for retry.",
        request.events[0].event_uid,
    )
    return False


__all__ = ["AccountingQueueSnapshot", "SpendReceiptQueue"]
