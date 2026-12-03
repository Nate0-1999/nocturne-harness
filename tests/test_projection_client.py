"""Stage projection transport under concurrent views and changing scopes."""

import asyncio
from datetime import datetime
from uuid import NAMESPACE_URL, UUID, uuid5

import httpx
import pytest

from harness.spine_client import ListMemoriesParams, MemoryGraphQuery, SpineClient, SpineClientError


@pytest.mark.asyncio
@pytest.mark.parametrize("feed", ["graph", "spend"])
async def test_active_projection_scopes_reuse_validated_bodies(feed):
    """A-035 / ADR-024: nine scopes retain separate validators and serialize overlapping reads."""
    sent = []
    active = 0
    peak = 0
    first = "2026-08-01T00:00:00Z"
    later = "2026-08-01T00:01:00Z"

    async def handle(req):
        nonlocal active, peak
        if req.url.path.endswith("identity"):
            return httpx.Response(200, json={"principal_id": "p", "is_owner": False})
        active += 1
        peak = max(peak, active)
        try:
            await asyncio.sleep(0)
            key = req.content.decode() if feed == "graph" else str(req.url)
            tag = str(uuid5(NAMESPACE_URL, key))
            sent.append(req.headers["X-Osimos-Revision"])
            if sent[-1] == tag:
                return httpx.Response(204, headers={"X-Osimos-As-Of": later})
            payload = (
                {
                    "graph_edge_sim": 0.5,
                    "nodes": [{"key": key}],
                    "edges": [],
                    "omitted_memory_ids": [],
                }
                if feed == "graph"
                else {"window_minutes": 60, "threads": [], "purposes": []}
            )
            return httpx.Response(
                200, json={"as_of": first, **payload}, headers={"X-Osimos-Revision": tag}
            )
        finally:
            active -= 1

    async with SpineClient(
        "http://palace.test", "fixture", transport=httpx.MockTransport(handle)
    ) as client:

        async def read(i):
            ids = [UUID(int=i)]
            if feed == "graph":
                return await client.memory_graph(MemoryGraphQuery(principal_id="p", memory_ids=ids))
            return await client.spend_table(ids)

        original = [await read(i) for i in range(9)]
        refreshed = await asyncio.gather(*(read(i) for i in range(9)))
        assert peak == 1
        assert sent[:9] == [""] * 9 and all(sent[9:])
        for old, new in zip(original, refreshed, strict=True):
            assert new.as_of == datetime.fromisoformat(later)
            assert new.model_dump(exclude={"as_of"}) == old.model_dump(exclude={"as_of"})


@pytest.mark.asyncio
async def test_palace_without_revision_header_receives_full_reads():
    """A-035: older Palaces remain usable and a missing body cannot satisfy an unchanged answer."""
    sent = []

    def handle(request):
        sent.append(request.headers["X-Osimos-Revision"])
        assert "X-Nocturne-Revision" not in request.headers
        return httpx.Response(
            200,
            headers={"X-Nocturne-Revision": "legacy-only"},
            json={
                "as_of": "2026-01-01T00:00:00Z",
                "graph_edge_sim": 0.5,
                "nodes": [{"read": len(sent)}],
                "edges": [],
                "omitted_memory_ids": [],
            },
        )

    async with SpineClient(
        "http://palace.test", "fixture", transport=httpx.MockTransport(handle)
    ) as client:
        req = MemoryGraphQuery(principal_id="p", memory_ids=None)
        assert (await client.memory_graph(req)).nodes != (await client.memory_graph(req)).nodes
        assert sent == ["", ""]


@pytest.mark.asyncio
async def test_mirror_offsets_share_one_graph_until_its_idle_deadline(monkeypatch):
    """A-035: nine mirror pages reuse one graph and its idle expiry drops the retained body."""
    sent = []
    timers = []
    loop = asyncio.get_running_loop()
    schedule = loop.call_later

    def timer(delay, callback, *args, **kwargs):
        handle = schedule(delay, callback, *args, **kwargs)
        if delay == 120:
            timers.append((handle, lambda: callback(*args)))
        return handle

    monkeypatch.setattr(loop, "call_later", timer)

    def handle(request):
        revision = request.headers["X-Osimos-Revision"]
        sent.append(revision)
        timestamp = "2026-01-01T00:00:00Z"
        if revision:
            return httpx.Response(204, headers={"X-Osimos-As-Of": timestamp})
        return httpx.Response(
            200,
            headers={"X-Osimos-Revision": "revision"},
            json={
                "as_of": timestamp,
                "graph_edge_sim": 0.5,
                "nodes": [],
                "edges": [],
                "omitted_memory_ids": [],
            },
        )

    async with SpineClient(
        "http://palace.test", "fixture", principal_id="p", transport=httpx.MockTransport(handle)
    ) as client:
        for offset in range(0, 1800, 200):
            await client.list_memories(ListMemoriesParams(limit=200, offset=offset))
        assert sent == [""] + ["revision"] * 8
        assert all(handle.cancelled() for handle, _ in timers[:-1])
        timers[-1][1]()
        await client.list_memories(ListMemoriesParams(limit=200))
        assert sent[-1] == ""


@pytest.mark.asyncio
async def test_malformed_unchanged_answer_is_rejected():
    """A-035: an empty response needs both a held body and a valid observation timestamp."""
    replies = iter(
        [
            httpx.Response(204),
            httpx.Response(
                200,
                headers={"X-Osimos-Revision": "r"},
                json={
                    "as_of": "2026-01-01T00:00:00Z",
                    "graph_edge_sim": 0.5,
                    "nodes": [],
                    "edges": [],
                    "omitted_memory_ids": [],
                },
            ),
            httpx.Response(204),
        ]
    )
    async with SpineClient(
        "http://palace.test",
        "fixture",
        transport=httpx.MockTransport(lambda request: next(replies)),
    ) as client:
        query = MemoryGraphQuery(principal_id="p", memory_ids=None)
        with pytest.raises(
            SpineClientError, match="Palace returned an unchanged projection without a cached body"
        ):
            await client.memory_graph(query)
        await client.memory_graph(query)
        with pytest.raises(
            SpineClientError, match="Palace returned an invalid projection timestamp"
        ):
            await client.memory_graph(query)


@pytest.mark.asyncio
async def test_daemon_forwards_progress_cursor_to_the_palace(tmp_path, monkeypatch):
    """A-068: verify the daemon's composed progress reader through its real HTTP client."""
    from harness import visualization
    from harness.config import HarnessSettings
    from harness.daemon import create_dev_app

    mounted = {}
    requests = []

    def handle(request):
        requests.append(request.url)
        return httpx.Response(200, json={"events": [], "cursor": 27})

    monkeypatch.setattr(
        visualization, "mount_visualization_routes", lambda app, **kw: mounted.update(kw)
    )
    settings = HarnessSettings(osimos_home=tmp_path, principal_id="p", machine_id="m", agent_id="a")
    async with SpineClient(
        "http://palace.test", "fixture", transport=httpx.MockTransport(handle)
    ) as client:
        create_dev_app(settings=settings, spine=client, seed_discovery_root=tmp_path)
        assert (await mounted["progress_reader"](27)).cursor == 27
    assert requests[0].path == "/v1/curation/progress"
    assert dict(requests[0].params) == {"principal_id": "p", "after": "27"}
