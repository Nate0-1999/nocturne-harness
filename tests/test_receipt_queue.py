"""A-038 proofs for durable, replay-safe, fail-open receipt spooling."""

from __future__ import annotations

import stat
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from uuid import UUID

import pytest

from harness.receipt_queue import SpendReceiptQueue
from harness.spine_client import SpendEvent, SpendEventsRequest, SpendEventsResponse

NOW = datetime(2026, 8, 3, 20, 0, tzinfo=UTC)


def request() -> SpendEventsRequest:
    return SpendEventsRequest(
        events=[
            SpendEvent(
                event_uid="01K1ABCDEF0123456789ABCDEF",
                ts=NOW,
                product_type="llm.request",
                quantity_type="output",
                unit_of_measure="tokens",
                quantity=Decimal(7),
                cost_usd=Decimal("0.0007"),
                basis="measured",
                behavior="variable",
                purpose="building",
                principal_id="local",
                machine_id="machine",
                origin_agent="nocturne",
                thread_id=UUID("00000000-0000-4000-8000-000000000001"),
                run_id="01K1ABCDEF0123456789ABCDEE",
                prompt_id="01K1ABCDEF0123456789ABCDED",
                memory_id=None,
                model="openrouter:model",
                provider="openrouter",
                quantization=None,
                ref="generation-1",
                meta={"safe": True},
            )
        ]
    )


@dataclass
class RecordingGateway:
    requests: list[SpendEventsRequest] = field(default_factory=list)

    async def record_spend_events(self, value: SpendEventsRequest) -> SpendEventsResponse:
        self.requests.append(value)
        return SpendEventsResponse(accepted=len(value.events))


@pytest.mark.asyncio
async def test_failed_batch_is_mode_0600_and_replays_the_original_receipt(
    tmp_path: Path,
) -> None:
    """A-038: the durable spool preserves identity and deletes only after acceptance."""

    notified = []
    queue = SpendReceiptQueue(
        tmp_path / "receipt-queue",
        clock=lambda: NOW,
        on_enqueue=lambda: notified.append(queue.snapshot().pending_lines),
    )
    assert await queue.enqueue(request()) is True
    assert notified == [1]  # M8QI: a mounted Spend view can read the queued state immediately.
    files = list(queue.root.glob("*.json"))
    assert len(files) == 1
    assert stat.S_IMODE(files[0].stat().st_mode) == 0o600

    queued = SpendEventsRequest.model_validate_json(files[0].read_text("utf-8"))
    assert queued == request()
    assert queue.snapshot().oldest_queued_at == NOW

    reopened = SpendReceiptQueue(queue.root)
    gateway = RecordingGateway()
    assert await reopened.flush(gateway) is True
    assert gateway.requests == [queued]
    assert reopened.snapshot().status == "clear"
    assert list(queue.root.glob("*.json")) == []


@pytest.mark.asyncio
async def test_unwritable_spool_retains_degraded_memory_batch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SPEC B.6 rule 11 keeps accounting fail-open and visible after disk-spool failure."""

    queue = SpendReceiptQueue(tmp_path / "receipt-queue", clock=lambda: NOW)

    def fail_write(_request: SpendEventsRequest) -> None:
        raise OSError("disk unavailable")

    monkeypatch.setattr(queue, "_write", fail_write)
    assert await queue.enqueue(request()) is False
    snapshot = queue.snapshot()
    assert snapshot.status == "degraded"
    assert snapshot.pending_lines == 1
    assert snapshot.oldest_queued_at == NOW


@pytest.mark.asyncio
async def test_lost_ack_replays_exact_receipt_and_refusal_cannot_starve_later_batch(tmp_path):
    """ADR-024: retain a conflicting receipt while reconciling every independent turn."""
    import httpx

    from harness.spine_client import SpineResponseError

    original = request()
    other = SpendEventsRequest(
        events=[
            original.events[0].model_copy(
                update={"event_uid": "01K1ABCDEF0123456789ABCDEG"},
            )
        ]
    )
    queue = SpendReceiptQueue(tmp_path)
    await queue.enqueue(original)
    gateway = RecordingGateway()
    await queue.flush(gateway)
    assert gateway.requests == [original]

    class Refusing(RecordingGateway):
        async def record_spend_events(self, value):
            if value == original:
                raise SpineResponseError(httpx.Response(409), "Conflicting receipt")
            return await super().record_spend_events(value)

    await queue.enqueue(original)
    await queue.enqueue(other)
    refusing = Refusing()
    assert not await queue.flush(refusing)
    assert refusing.requests == [other]
    reopened = SpendReceiptQueue(tmp_path)
    assert reopened.snapshot().pending_lines == 1
    assert await reopened.flush(gateway)
    assert gateway.requests == [original, original]


@pytest.mark.asyncio
async def test_damaged_spool_metadata_cannot_hide_or_starve_valid_receipts(tmp_path, caplog):
    """A-038: local spool damage must preserve readable receipts and independent replay."""
    import json
    import os

    queue = SpendReceiptQueue(tmp_path)
    await queue.enqueue(request())
    damaged = tmp_path / "a.json"
    data = request().model_dump(mode="json")
    data["events"][0]["event_uid"] = "01K1ABCDEF0123456789ABCDEG"
    data["queued_at"] = "2026-08-01T12:00:00"
    damaged.write_text(json.dumps(data))
    os.utime(damaged, (NOW.timestamp(), NOW.timestamp()))
    (tmp_path / "0000.json").mkdir()
    snapshot = queue.snapshot()
    assert snapshot.pending_lines == 2 and snapshot.oldest_queued_at == NOW
    gateway = RecordingGateway()
    assert not await queue.flush(gateway)
    assert [r.events[0].event_uid for r in gateway.requests] == [
        request().events[0].event_uid,
        data["events"][0]["event_uid"],
    ]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["0000.json"]
    assert "0000.json" in caplog.text


@pytest.mark.asyncio
async def test_legacy_spool_replays_original_payload_and_queue_age(tmp_path):
    """A-027: an upgrade must reconcile receipts already committed before an old reply was lost."""
    import json

    original = request()
    legacy = original.model_dump(mode="json")
    event = legacy["events"][0]
    event["basis"] = "estimated"
    event["meta"]["receipt_queue"] = {
        "original_basis": "measured",
        "reason": "ledger_unavailable",
        "queued_at": NOW.isoformat(),
    }
    (tmp_path / "legacy.json").write_text(json.dumps(legacy))
    queue = SpendReceiptQueue(tmp_path)
    gateway = RecordingGateway()
    assert queue.snapshot().oldest_queued_at == NOW
    assert await queue.flush(gateway)
    assert gateway.requests == [original]
