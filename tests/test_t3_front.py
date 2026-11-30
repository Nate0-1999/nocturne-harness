import asyncio
import io
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from harness.t3_front_session import FrontSession
from harness.transcript import TranscriptJournal


def user_item(key, text):
    return {"item": {"type": "user_message", "messageId": key, "text": text}}


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["session/new", "session/load"])
async def test_front_refuses_its_own_worktree_before_opening_a_conversation(tmp_path, method):
    """P2.5 / SD-128: a front worktree must never become a second journal project."""
    from harness.t3_front import FrontServer

    front = FrontServer(tmp_path, None, None, tmp_path)
    folder = front.root / "state/worktrees/fixture/checkout"
    folder.mkdir(parents=True)
    alias = tmp_path / "linked-checkout"
    alias.symlink_to(folder, target_is_directory=True)
    reader = asyncio.StreamReader()
    params = {"cwd": str(alias), "sessionId": "prior-thread"}
    reader.feed_data(json.dumps({"id": 1, "method": method, "params": params}).encode() + b"\n")
    session = FrontSession(front, None, reader, None)

    async def prompt_after_setup(**reply):
        if reply.get("id") == 1:
            prompt = {
                "sessionId": reply["result"].get("sessionId", "prior-thread"),
                "prompt": [{"type": "text", "text": "Hello"}],
            }
            reader.feed_data(
                json.dumps({"id": 2, "method": "session/prompt", "params": prompt}).encode() + b"\n"
            )
            reader.feed_eof()

    session.send = AsyncMock(side_effect=prompt_after_setup)
    await session.serve()
    update = session.send.await_args_list[1].kwargs["params"]["update"]
    assert update["sessionUpdate"] == "agent_message_chunk"
    assert update["content"]["text"] == (
        "A worktree conversation is unavailable here. Use the project's own folder."
    )
    session.send.assert_awaited_with(id=2, result={"stopReason": "refusal"})
    assert session.workspace_root is None and session.turn is None


def test_t3_open_explains_the_worktree_limit(monkeypatch):
    """P2.5 / SD-128: opening the window must tell the person which checkout is safe to use."""
    from harness import cli

    monkeypatch.setattr(cli, "load_config", lambda: SimpleNamespace(daemon_port=1, machine_id="x"))
    monkeypatch.setattr(
        httpx.Client,
        "post",
        lambda self, url, **kw: httpx.Response(200, request=httpx.Request("POST", url)),
    )
    output = io.StringIO()
    assert cli.main(["t3", "open"], stdout=output) == 0
    assert "Use the project's current checkout" in output.getvalue()
    assert "Direct terminal, file and Git controls are blocked" in output.getvalue()
    assert "can create a branch and folder before Nocturne refuses the chat" in output.getvalue()
    assert "Add environment pairs a separate server" in output.getvalue()


@pytest.mark.asyncio
async def test_new_window_pairs_with_only_the_permissions_needed_to_chat(tmp_path, monkeypatch):
    """P2.5 / SD-128: a paired window must not act on owner files outside the wall."""
    from harness.t3_front import FrontServer

    front = FrontServer(tmp_path, None, None, tmp_path)
    client = SimpleNamespace(
        origin="http://127.0.0.1",
        session="fixture",
        call=AsyncMock(return_value={"providers": [{"instanceId": "nocturne", "enabled": True}]}),
    )
    monkeypatch.setattr(front, "client", AsyncMock(return_value=client))
    pairing = AsyncMock(return_value=httpx.Response(200, json={"credential": "fixture"}))
    monkeypatch.setattr(httpx.AsyncClient, "post", pairing)
    try:
        await front.browser_url()
        pairing.assert_awaited_once()
        grant = pairing.await_args.kwargs["json"]["scopes"]
        assert set(grant) == {"orchestration:read", "orchestration:operate"}
    finally:
        await front.close()


@pytest.mark.asyncio
async def test_restored_window_can_send_the_existing_compact_command(tmp_path):
    """P4 / FL-044: T3 rejects /compact unless the session advertises journaled compaction."""
    import asyncio
    import json
    from unittest.mock import Mock

    journal = TranscriptJournal(tmp_path)
    journal.append_message(
        "thread", dict(role="user", message_id="m", content="Keep this"), parent_id=None
    )
    reader = asyncio.StreamReader()
    writer = Mock(drain=AsyncMock())
    session = FrontSession(SimpleNamespace(journal=journal), None, reader, writer)
    for rid, method in enumerate(("session/new", "session/load")):
        reader.feed_data(
            json.dumps(
                dict(id=rid, method=method, params={"cwd": str(tmp_path), "sessionId": "thread"})
            ).encode()
            + b"\n"
        )
    reader.feed_eof()
    await session.serve()
    frames = [json.loads(call.args[0]) for call in writer.write.call_args_list]
    new_id = next(f["result"]["sessionId"] for f in frames if f.get("id") == 0)
    offered = {
        f["params"]["sessionId"]
        for f in frames
        if f.get("method") == "session/update"
        and any(c["name"] == "compact" for c in f["params"]["update"].get("availableCommands", []))
    }
    assert offered == {new_id, "thread"}


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["rewind", "archive", "fork", "clear"])
async def test_a_stale_window_cannot_start_work_or_reopen_the_journal(tmp_path, change):
    """P4 / FL-076 / FL-124: a restart cannot turn a stale window into an accepted prompt."""
    journal = TranscriptJournal(tmp_path)
    earlier = journal.bind_front_prompt("thread", "env", "native", "m1")
    journal.append_message(
        "thread", dict(role="user", message_id=earlier, content="old"), parent_id=None
    )
    if change == "archive":
        journal.append_archive("thread")
    if change == "rewind":
        journal.rewind("thread", None)
    items = [{"item": {"type": "user_message", "messageId": key}} for key in ("m1", "m2")]
    run = dict(
        id="paid",
        status="running",
        providerInstanceId="nocturne",
        userMessageId="m2",
        freshContext=change == "clear",
    )
    projection = dict(
        thread={"forkedFrom": {"type": "run"} if change == "fork" else None},
        runs=[run],
        messages=[{"role": "user", "id": "m2", "text": "next"}],
    )
    client = SimpleNamespace(
        environment_id="env",
        call=AsyncMock(return_value=projection),
        orchestration_get=AsyncMock(return_value={"items": items}),
    )
    loop = AsyncMock()
    loop.request_snapshot.side_effect = AssertionError("stale thread selected")
    session = FrontSession(
        SimpleNamespace(journal=journal, loop=loop, client=AsyncMock(return_value=client)),
        "native",
        None,
        None,
    )
    session.session, session.cwd = "thread", tmp_path
    session.send, session.text = AsyncMock(), AsyncMock()
    before = journal.path_for_thread("thread").read_bytes()
    await session.prompt(7, [{"type": "text", "text": "next"}])
    loop.request_snapshot.assert_not_awaited()
    loop.submit.assert_not_awaited()
    session.text.assert_awaited_once()
    assert "Nocturne" in session.text.await_args.args[0]
    assert journal.path_for_thread("thread").read_bytes() == before


@pytest.mark.asyncio
@pytest.mark.parametrize("reason,should_cancel", [("steering_restart", False), ("retry", True)])
async def test_window_cancel_preserves_work_only_for_its_own_steering_restart(
    reason, should_cancel
):
    """P4 / FL-075: a second message keeps the original task; an explicit Stop still stops it."""
    import asyncio

    projection = {
        "runs": [{"id": "native-run", "activeAttemptId": "next", "rootNodeId": "next-node"}],
        "attempts": [
            {
                "id": "first",
                "runId": "native-run",
                "rootNodeId": "old-node",
                "status": "superseded",
            },
            {"id": "next", "runId": "native-run", "reason": reason},
        ],
    }
    front = SimpleNamespace(
        loop=AsyncMock(),
        client=AsyncMock(return_value=SimpleNamespace(call=AsyncMock(return_value=projection))),
    )
    session = FrontSession(front, "native-thread", None, None)
    session.thread, session.run = "thread", "journal-run"
    session.native_run, session.node = "native-run", "old-node"
    session.turn_client = await front.client()
    session.events = asyncio.Queue()
    await session.window_cancel()
    if should_cancel:
        front.loop.cancel.assert_awaited_once_with(thread_id="thread", run_id="journal-run")
    else:
        front.loop.cancel.assert_not_awaited()
        assert session.events.get_nowait() is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text,expected",
    [
        ("Earlier", "end_turn"),
        ("Changed", "error"),
        ("/compact", "refusal"),
        ("/compact", "end_turn"),
    ],
)
async def test_retry_of_mirrored_message_never_runs_or_bills_the_prompt_again(
    tmp_path, text, expected
):
    """P4 / SD-114: a retried cross-window history copy cannot submit a second paid turn."""
    journal = TranscriptJournal(tmp_path)
    journal.append_message(
        "thread",
        {
            "role": "user",
            "message_id": "prompt",
            "content": "/compact" if text == "/compact" else "Earlier",
            "state": "end_turn",
            "run_id": "run",
        },
        parent_id=None,
    )
    journal.append_message(
        "thread",
        {
            "role": "assistant",
            "message_id": "answer",
            "content": "Settled",
            "partial": False,
            "run_id": "run",
        },
        parent_id="prompt",
    )
    message_id = "nocturne-journal-prompt"
    if text == "/compact" and expected == "end_turn":
        journal.append_compaction_record("thread", {"run_id": "run", "event_uid": "receipt"})
    client = SimpleNamespace(
        call=AsyncMock(
            return_value={
                "runs": [
                    {
                        "status": "running",
                        "providerInstanceId": "nocturne",
                        "userMessageId": message_id,
                    }
                ],
                "messages": [{"id": message_id, "role": "user", "text": text}],
            }
        )
    )
    loop = AsyncMock()
    session = FrontSession(
        SimpleNamespace(client=AsyncMock(return_value=client), loop=loop, journal=journal),
        "thread",
        None,
        None,
    )
    session.session, session.cwd = "thread", tmp_path
    session.send, session.text = AsyncMock(), AsyncMock()
    session.can_show_compaction = True
    session.update = AsyncMock()
    await session.prompt(7, [{"type": "text", "text": text}])
    loop.submit.assert_not_awaited()
    loop.request_snapshot.assert_not_awaited()
    if expected != "error":
        session.text.assert_awaited_once_with("Settled")
        session.send.assert_awaited_once_with(id=7, result={"stopReason": expected})
        if text == "/compact" and expected == "end_turn":
            session.update.assert_awaited_once_with(
                sessionUpdate="compaction_update", compactionId="receipt", status="completed"
            )
    else:
        assert "error" in session.send.await_args.kwargs
        session.text.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("keep", [0, 1])
async def test_rewind_marks_front_list_once_and_waits_for_a_journal_change(tmp_path, keep):
    """P4 / SD-114: a stale window must identify itself and stop fetching an abandoned branch."""
    from harness.t3_front import OUT_OF_STEP, FrontServer

    journal = TranscriptJournal(tmp_path)
    parent = None
    for index in range(2):
        for role in ("user", "assistant"):
            message_id = f"{role}-{index}"
            journal.append_message(
                "thread",
                dict(
                    role=role,
                    message_id=message_id,
                    content=message_id,
                    state="end_turn",
                    run_id=f"run-{index}",
                ),
                parent_id=parent,
            )
            parent = message_id
    journal.bind_front_window("thread", "env")
    journal.rewind("thread", "assistant-0" if keep else None)
    projection = dict(
        thread={"title": "My conversation"},
        runs=[],
        messages=[{"role": "user", "text": f"user-{i}"} for i in range(2)],
    )
    client = SimpleNamespace(
        environment_id="env",
        call=AsyncMock(return_value=projection),
        orchestration_get=AsyncMock(
            return_value={
                "items": [user_item(f"nocturne-journal-user-{i}", f"user-{i}") for i in range(2)]
            }
        ),
        dispatch=AsyncMock(),
    )
    front = FrontServer(tmp_path, None, journal, tmp_path)
    row = journal.catalog()[0]
    assert await front.sync_thread(client, row)
    client.dispatch.assert_awaited_once_with(
        "thread", "thread.metadata.update", title=OUT_OF_STEP + "My conversation"
    )
    projection["thread"]["title"] = OUT_OF_STEP + "My conversation"
    assert await front.sync_thread(client, row)
    client.dispatch.assert_awaited_once()


@pytest.mark.asyncio
async def test_sync_continues_from_full_transcript_when_projection_drops_old_turns(tmp_path):
    """P4 / SD-114: a short projection must not skip or duplicate a journal prompt."""
    from harness.t3_front import FrontServer

    users = [
        dict(role="user", message_id=str(i), content=f"Prompt {i}", state="end_turn")
        for i in range(12)
    ]
    history = SimpleNamespace(messages=[*users, {"role": "assistant"}])
    journal = SimpleNamespace(
        current_thread=lambda _: history,
        front_thread=lambda *_: "thread",
        front_prompts=lambda _: {},
    )
    previous = [dict(role="user", text=m["content"]) for m in users[:-1]]
    client = SimpleNamespace(
        environment_id="env",
        call=AsyncMock(
            return_value=dict(thread={"title": "Long conversation"}, runs=[], messages=previous[1:])
        ),
        orchestration_get=AsyncMock(
            return_value={
                "items": [
                    user_item(f"nocturne-journal-{i}", m["text"]) for i, m in enumerate(previous)
                ]
            }
        ),
        message=AsyncMock(),
        dispatch=AsyncMock(),
    )
    front = FrontServer(tmp_path, None, journal, tmp_path)
    assert not await front.sync_thread(client, SimpleNamespace(thread_id="thread"))
    client.dispatch.assert_not_awaited()
    client.message.assert_awaited_once_with(
        "thread", "nocturne-journal-11", "Prompt 11", {"instanceId": "nocturne", "model": "default"}
    )


def test_a_thread_born_in_t3_is_the_open_thread_only_once_the_journal_holds_it(tmp_path):
    """A-104 / SD-124: until then the Stage keeps its own open thread; nothing goes blank."""
    from uuid import NAMESPACE_URL, uuid5

    from harness.t3_front import FrontServer

    journal = TranscriptJournal(tmp_path / "journal")
    front = FrontServer(tmp_path, None, journal, tmp_path)
    front._client = SimpleNamespace(environment_id="env")
    assert front.open_thread() is None  # T3's page has named no thread
    front.through.thread = "native"
    assert front.open_thread() is None  # a T3 thread the journal does not hold yet
    born = str(uuid5(NAMESPACE_URL, "nocturne:t3:env/native"))
    journal.bind_front_prompt(born, "env", "native", "message")
    assert front.open_thread() == born
    journal.append_message(
        "ours", dict(role="user", message_id="1", content="Hello"), parent_id=None
    )
    front.through.thread = "ours"
    assert front.open_thread() is None  # a journal thread with no T3 window is not T3's thread
    journal.bind_front_window("ours", "env")
    assert front.open_thread() == "ours"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind",
    [
        "image",
        "file",
        "damaged",
        "multiple",
        "oversize",
        "recover_text",
        "recover_image",
        "blank",
        "spaces",
        "compact_image",
        "move_image",
        "compact_case",
        "empty_file",
        "size_mismatch",
    ],
)
async def test_paperclip_preserves_image_bytes_or_explains_the_refusal(tmp_path, kind):
    """P4 / FL-070: files from T3 must not disappear into a text-only paid turn."""
    import base64

    data = b"GIF89a" + bytes(5 * 1024 * 1024 - 6 + (kind == "oversize"))
    block = {"type": "image", "mimeType": "image/gif", "data": base64.b64encode(data).decode()}
    files = [{"type": "image", "mimeType": "image/gif", "sizeBytes": len(data)}]
    blocks = [{"type": "text", "text": "T3 instructions"}, block]
    if kind in {"file", "empty_file"}:
        files = [{"type": "file", "mimeType": "text/plain"}]
        blocks.pop()
        if kind == "empty_file":
            blocks.clear()
    elif kind == "size_mismatch":
        files[0]["sizeBytes"] -= 1
    elif kind == "compact_case":
        files.clear()
        blocks.pop()
    elif kind == "damaged":
        block["data"] = "AA=="
    elif kind == "multiple":
        files *= 2
        blocks.append(block)
    elif kind.startswith("recover"):
        # T3 prepends missed attachments when it replaces the failed provider session.
        blocks.insert(1, {"type": "image", "mimeType": "image/gif", "data": "R0lGODlh"})
        if kind == "recover_text":
            files.clear()
            blocks.pop()
    run = dict(status="running", providerInstanceId="nocturne", userMessageId="current")
    message = dict(role="user", id="current", text="Describe this", attachments=files)
    message["text"] = {
        "blank": "",
        "spaces": "   ",
        "compact_image": "/compact",
        "move_image": "/move docs",
        "compact_case": " /COMPACT ",
    }.get(kind, message["text"])
    client = SimpleNamespace(
        environment_id="env",
        call=AsyncMock(return_value=dict(thread={}, runs=[run], messages=[message])),
        orchestration_get=AsyncMock(
            return_value={"items": [{"item": {"type": "user_message", "messageId": "current"}}]}
        ),
    )
    loop = AsyncMock()

    async def snapshot(thread, sink, **kwargs):
        await sink(SimpleNamespace(payload=SimpleNamespace(messages=[])))

    async def submit(**kwargs):
        await kwargs["sink"](
            SimpleNamespace(
                type="run.done", payload=SimpleNamespace(run_id="run", stop_reason="end_turn")
            )
        )
        return "run"

    loop.request_snapshot.side_effect = snapshot
    loop.submit.side_effect = submit
    journal = TranscriptJournal(tmp_path)
    session = FrontSession(
        SimpleNamespace(journal=journal, loop=loop, client=AsyncMock(return_value=client)),
        "native",
        None,
        None,
    )
    session.session, session.cwd = "thread", tmp_path
    session.send, session.text = AsyncMock(), AsyncMock()
    await session.prompt(7, blocks)
    session.send.assert_awaited_once_with(
        id=7, result={"stopReason": "refusal" if kind == "compact_case" else "end_turn"}
    )
    if kind == "recover_text":
        assert loop.submit.await_args.kwargs["image"] is None
    elif kind in {"image", "recover_image"}:
        sent = loop.submit.await_args.kwargs
        assert sent["prompt"] == "Describe this"
        assert sent["image"].decoded_bytes() == data
    else:
        loop.submit.assert_not_awaited()
        assert ("compact" if kind == "compact_case" else "image") in session.text.await_args.args[
            0
        ].lower()


@pytest.mark.asyncio
async def test_rejected_unbound_attachment_does_not_hide_a_rewound_turn(tmp_path):
    """P4 / FL-070 / FL-076: resending after a failed start must preserve branch ancestry."""
    journal = TranscriptJournal(tmp_path)
    ids = ["rejected", "later"]
    items = [{"item": {"type": "user_message", "messageId": key}} for key in ids]
    items[0]["item"]["attachments"] = [{"type": "file"}]
    items[1:1] = [
        {"item": {"type": "user_message", "messageId": "retry", "runId": "failed"}},
        {"item": {"type": "error", "runId": "failed"}},
    ]
    client = SimpleNamespace(orchestration_get=AsyncMock(return_value={"items": items}))
    projection = {
        "thread": {},
        "runs": [],
        "messages": [],
    }
    session = FrontSession(SimpleNamespace(journal=journal), "native", None, None)
    session.thread = "thread"
    assert await session.admission_reason(client, projection, "later") is None
    bound = journal.bind_front_prompt("thread", "env", "native", "rejected")
    journal.append_message(
        "thread", dict(role="user", message_id=bound, content="old"), parent_id=None
    )
    journal.rewind("thread", None)
    assert "history changed" in await session.admission_reason(client, projection, "later")


@pytest.mark.asyncio
async def test_fresh_acp_sessions_resume_the_same_journal_even_before_first_accept(tmp_path):
    """P4 / FL-070 / A-104: T3 rejects a recovery session with the old ID after a failed send."""
    import asyncio
    import json
    from unittest.mock import Mock

    front = SimpleNamespace(
        journal=TranscriptJournal(tmp_path),
        client=AsyncMock(return_value=SimpleNamespace(environment_id="env")),
    )

    async def exchange(method, **params):
        reader = asyncio.StreamReader()
        writer = Mock(drain=AsyncMock())
        session = FrontSession(front, "native", reader, writer)
        for rid, name, args in [
            (1, "initialize", {}),
            (2, method, {"cwd": str(tmp_path), **params}),
        ]:
            reader.feed_data(json.dumps(dict(id=rid, method=name, params=args)).encode() + b"\n")
        reader.feed_eof()
        await session.serve()
        frames = [json.loads(c.args[0]) for c in writer.write.call_args_list]
        assert frames[0]["result"]["agentCapabilities"]["promptCapabilities"]["image"]
        assert "result" in next(f for f in frames if f.get("id") == 2)
        return session

    first = await exchange("session/new")
    replacement = await exchange("session/new")
    restored = await exchange("session/load", sessionId=replacement.session)
    assert replacement.session != first.session
    assert first.thread == replacement.thread == restored.thread


@pytest.mark.asyncio
@pytest.mark.parametrize("bound", [False, True], ids=["refused", "failed-after-bind"])
async def test_only_captured_history_counts_after_restart(tmp_path, bound):
    """P4 / FL-076: a failed send survives in T3, but only captured history can diverge."""
    journal = TranscriptJournal(tmp_path)
    first = journal.bind_front_prompt("thread", "env", "native", "m1")
    journal.append_message(
        "thread", dict(role="user", message_id=first, content="hello"), parent_id=None
    )
    journal.append_message(
        "thread", dict(role="assistant", message_id="answer", content="hi"), parent_id=first
    )
    if bound:
        journal.bind_front_prompt("thread", "env", "native", "m2")
    items = [user_item("m1", "hello"), user_item("m2", "failed"), user_item("m3", "next")]
    client = SimpleNamespace(orchestration_get=AsyncMock(return_value={"items": items}))
    restored = TranscriptJournal(tmp_path)
    session = FrontSession(SimpleNamespace(journal=restored), "native", None, None)
    session.thread = "thread"
    assert await session.admission_reason(client, {"thread": {}}, "m3") is None
    items[0]["item"]["text"] = "edited"
    assert "history changed" in await session.admission_reason(client, {"thread": {}}, "m3")
    assert "history changed" in await session.admission_reason(client, {"thread": {}}, "m1")
    items[0]["item"]["text"] = "hello"
    restored.rewind("thread", None)
    assert "history changed" in await session.admission_reason(client, {"thread": {}}, "m3")
    assert "history changed" in await session.admission_reason(client, {"thread": {}}, "m1")


@pytest.mark.asyncio
async def test_sync_skips_an_unsubmitted_message_before_mirroring_the_next_prompt(tmp_path):
    """P4 / SD-114: a refusal in the T3 transcript must not stall catalog sync."""
    from harness.t3_front import FrontServer

    journal = TranscriptJournal(tmp_path)
    first = journal.bind_front_prompt("thread", "env", "native", "m1")
    parent = None
    for key, text in [(first, "first"), ("second", "next from Nocturne")]:
        journal.append_message(
            "thread",
            dict(role="user", message_id=key, content=text, state="end_turn"),
            parent_id=parent,
        )
        parent = f"answer-{key}"
        journal.append_message(
            "thread", dict(role="assistant", message_id=parent, content="ok"), parent_id=key
        )
    client = SimpleNamespace(
        environment_id="env",
        call=AsyncMock(return_value={"thread": {"title": "Conversation"}, "runs": []}),
        orchestration_get=AsyncMock(
            return_value={"items": [user_item("m1", "first"), user_item("m2", "declined")]}
        ),
        dispatch=AsyncMock(),
        message=AsyncMock(),
    )
    front = FrontServer(tmp_path, None, journal, tmp_path)
    assert not await front.sync_thread(client, journal.catalog()[0])
    client.dispatch.assert_not_awaited()
    client.message.assert_awaited_once_with(
        "native",
        "nocturne-journal-second",
        "next from Nocturne",
        {"instanceId": "nocturne", "model": "default"},
    )


@pytest.mark.asyncio
async def test_stop_while_queued_cancels_only_the_second_turn(tmp_path):
    """P4 / FL-075: Stop while the first run works must reach the queued turn when it starts."""
    import asyncio

    from harness.envelope import EnvelopeFactory, StopReason, generate_ulid
    from harness.run_loop import RunLoop
    from harness.run_protocol import TurnOutcome

    queued, release_first, release_second = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def run(*, prompt, **kwargs):
        await (release_first if prompt == "first" else release_second).wait()
        return TurnOutcome(StopReason.END_TURN, ())

    async def observe(event):
        if event.type == "prompt.queued":
            queued.set()

    journal = TranscriptJournal(tmp_path)
    loop = RunLoop(
        SimpleNamespace(run=run),
        EnvelopeFactory(machine_id="m", agent_id="a"),
        transcript_journal=journal,
    )
    first = generate_ulid()
    await loop.submit(thread_id="thread", prompt_id=first, prompt="first", sink=observe)
    client = SimpleNamespace(
        environment_id="env",
        call=AsyncMock(
            return_value={
                "thread": {},
                "runs": [
                    dict(status="running", providerInstanceId="nocturne", userMessageId="second")
                ],
                "messages": [dict(role="user", id="second", text="second")],
            }
        ),
        orchestration_get=AsyncMock(
            return_value={
                "items": [
                    user_item("nocturne-journal-" + first, "first"),
                    user_item("second", "second"),
                ]
            }
        ),
    )
    session = FrontSession(
        SimpleNamespace(client=AsyncMock(return_value=client), journal=journal, loop=loop),
        "native",
        None,
        None,
    )
    session.session, session.cwd = "thread", tmp_path
    session.send = AsyncMock()
    session.text = AsyncMock()
    turn = asyncio.create_task(session.prompt(1, [{"type": "text", "text": "second"}]))
    try:
        await asyncio.wait_for(queued.wait(), 2)
        await session.window_cancel()
        release_first.set()
        await asyncio.wait_for(asyncio.shield(turn), 2)
        session.send.assert_awaited_once_with(id=1, result={"stopReason": "cancelled"})
        assert [
            m["state"] for m in journal.current_thread("thread").messages if m["role"] == "user"
        ] == ["end_turn", "cancelled"]
    finally:
        release_first.set()
        release_second.set()
        await turn
        await loop.close()


async def acp_exchange(session, *requests):
    import asyncio
    import json
    from unittest.mock import Mock

    session.reader = asyncio.StreamReader()
    session.writer = Mock(drain=AsyncMock())
    for rid, method, params in requests:
        session.reader.feed_data(
            json.dumps(dict(id=rid, method=method, params=params)).encode() + b"\n"
        )
    session.reader.feed_eof()
    await session.serve()
    return [json.loads(call.args[0]) for call in session.writer.write.call_args_list]


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["session/new", "session/load"])
async def test_a_moved_project_gets_a_reply_and_keeps_the_connection(tmp_path, method):
    """P4 / FL-076: a stale project address must explain the failure without losing the client."""
    session = FrontSession(None, None, None, None)
    frames = await acp_exchange(
        session, (1, method, {"cwd": str(tmp_path / "gone")}), (2, "initialize", {})
    )
    assert "folder" in frames[0]["error"]["message"].lower()
    assert frames[1]["result"]["protocolVersion"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "caps,enabled",
    [
        (None, False),
        ({"session": {"compaction": False}}, False),
        ({"session": {"compaction": {}}}, True),
    ],
)
async def test_compaction_updates_require_the_negotiated_capability(caps, enabled):
    """P4 / SD-114: an absent or disabled capability cannot opt the client into notifications."""
    session = FrontSession(None, None, None, None)
    await acp_exchange(session, (1, "initialize", {"clientCapabilities": caps}))
    assert session.can_show_compaction is enabled


@pytest.mark.asyncio
async def test_stop_after_compaction_still_displays_its_receipt(tmp_path):
    """P4 / FL-044: Stop during streaming does not undo a committed compaction."""
    journal = TranscriptJournal(tmp_path)
    journal.append_compaction_record("thread", {"run_id": "r", "event_uid": "receipt"})
    session = FrontSession(SimpleNamespace(journal=journal), None, None, None)
    session.thread, session.can_show_compaction = "thread", True
    session.send, session.update = AsyncMock(), AsyncMock()
    await session.finish(7, "cancelled", "r", "keep working", True)
    session.update.assert_awaited_once_with(
        sessionUpdate="compaction_update", compactionId="receipt", status="completed"
    )
    session.send.assert_awaited_once_with(id=7, result={"stopReason": "cancelled"})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad", [{"text": "hello"}, {"messageId": None, "text": "hello"}, {"messageId": "m"}]
)
async def test_malformed_t3_history_only_marks_its_own_thread(tmp_path, bad):
    """P4 / SD-114: one unreadable user item must not end the shared catalog follower."""
    from harness.t3_front import OUT_OF_STEP, FrontServer

    j = TranscriptJournal(tmp_path)
    key = j.bind_front_prompt("thread", "env", "native", "m")
    j.append_message(
        "thread",
        dict(role="user", message_id=key, content="hello", state="end_turn"),
        parent_id=None,
    )
    j.append_message(
        "thread", dict(role="assistant", message_id="answer", content="ok"), parent_id=key
    )
    client = SimpleNamespace(
        environment_id="env",
        call=AsyncMock(return_value=dict(thread={"title": "T"}, runs=[])),
        orchestration_get=AsyncMock(
            return_value={"items": [{"item": {"type": "user_message", **bad}}]}
        ),
        dispatch=AsyncMock(),
    )
    assert await FrontServer(tmp_path, None, j, tmp_path).sync_thread(client, j.catalog()[0])
    client.dispatch.assert_awaited_once_with(
        "native", "thread.metadata.update", title=OUT_OF_STEP + "T"
    )


@pytest.mark.asyncio
async def test_deleted_t3_thread_is_not_an_openable_stage_route(tmp_path):
    """P4 / SD-124: a deleted T3 projection still answers but its old URL cannot show the thread."""
    from harness.t3_front import FrontServer

    j = TranscriptJournal(tmp_path)
    j.append_thread_context("thread", "project")
    j.bind_front_window("thread", "env")
    front = FrontServer(tmp_path, None, j, tmp_path)
    front.client = AsyncMock(
        return_value=SimpleNamespace(
            environment_id="env",
            origin="http://127.0.0.1:20000",
            call=AsyncMock(
                return_value={"thread": {"title": "T", "deletedAt": "today"}, "runs": []}
            ),
            orchestration_get=AsyncMock(return_value={"items": []}),
        )
    )
    front.through.start = AsyncMock()
    assert await front.frame_url("http://127.0.0.1:20001", "thread", paired=True) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("already_replaced", [False, True])
async def test_a_steering_cancel_waits_for_the_prompt_identity(tmp_path, already_replaced):
    """P4 / FL-075: steering during the initial projection must preserve the first Nocturne run."""
    import asyncio

    first_read, resume = asyncio.Event(), asyncio.Event()
    initial = dict(
        id="r",
        rootNodeId="first",
        status="running",
        providerInstanceId="nocturne",
        userMessageId="m",
    )
    changed = dict(
        runs=[dict(id="r", activeAttemptId="b")],
        attempts=[
            dict(runId="r", id="a", rootNodeId="first", status="superseded"),
            dict(
                runId="r", id="b", rootNodeId="second", status="running", reason="steering_restart"
            ),
        ],
    )

    async def projection(*_):
        if first_read.is_set():
            return changed
        first_read.set()
        await resume.wait()
        if already_replaced:
            return dict(
                thread={},
                runs=[
                    dict(initial, activeAttemptId="b", rootNodeId="second", userMessageId="next")
                ],
                attempts=changed["attempts"],
                messages=[dict(id="next", role="user", text="second")],
            )
        return dict(thread={}, runs=[initial], messages=[dict(id="m", role="user", text="first")])

    client = SimpleNamespace(
        environment_id="env",
        call=projection,
        orchestration_get=AsyncMock(return_value={"items": [user_item("m", "first")]}),
    )
    loop = AsyncMock()

    async def snapshot(thread, sink, **kw):
        await sink(SimpleNamespace(payload=SimpleNamespace(messages=[], active_run=None)))

    loop.request_snapshot.side_effect = snapshot

    async def submit(**kw):
        for kind in ["run.started", "run.done"]:
            await kw["sink"](
                SimpleNamespace(
                    type=kind, payload=SimpleNamespace(run_id="local", stop_reason="end_turn")
                )
            )
        return "local"

    loop.submit.side_effect = submit
    session = FrontSession(
        SimpleNamespace(
            client=AsyncMock(return_value=client), loop=loop, journal=TranscriptJournal(tmp_path)
        ),
        "native",
        None,
        None,
    )
    session.session, session.cwd = "thread", tmp_path
    session.send, session.text = AsyncMock(), AsyncMock()
    session.turn = asyncio.create_task(session.prompt(1, [{"type": "text", "text": "first"}]))
    await first_read.wait()
    interrupt = asyncio.create_task(session.window_cancel())
    await asyncio.sleep(0)
    resume.set()
    await asyncio.gather(interrupt, session.turn)
    if already_replaced:
        loop.submit.assert_not_awaited()
        assert "resend" in session.text.await_args.args[0]
    else:
        loop.submit.assert_awaited_once()
    loop.cancel.assert_not_awaited()
    assert session.superseded


@pytest.mark.asyncio
async def test_replacement_waits_for_superseded_response_cleanup():
    """P4 / FL-075: T3 can send the replacement as soon as the cancelled response is visible."""
    import asyncio

    session = FrontSession(None, "native", None, None)
    session.session = "s"
    session.superseded = True
    session.turn = asyncio.create_task(asyncio.sleep(0))
    session.prompt = AsyncMock()
    frames = await acp_exchange(
        session,
        (2, "session/prompt", {"sessionId": "s", "prompt": [{"type": "text", "text": "next"}]}),
    )
    assert not any("error" in f for f in frames)
    session.prompt.assert_awaited_once()


@pytest.mark.asyncio
async def test_waiting_turn_points_to_the_first_answer_and_relays_its_review(tmp_path):
    """P4 / FL-075: a queued turn cannot leave its predecessor's review invisible in T3."""
    s = SimpleNamespace
    client = s(
        environment_id="env",
        call=AsyncMock(
            return_value=dict(
                thread={},
                runs=[dict(status="running", providerInstanceId="nocturne", userMessageId="m")],
                messages=[dict(id="m", role="user", text="second")],
            )
        ),
        orchestration_get=AsyncMock(return_value={"items": [user_item("m", "second")]}),
    )
    loop = AsyncMock()

    async def snapshot(thread, sink, **kw):
        await sink(s(payload=s(messages=[], active_run=s(run_id="one"), open_gate=None)))

    async def submit(**kw):
        for kind, run in [
            ("gate.open", "one"),
            ("run.done", "one"),
            ("run.started", "two"),
            ("run.done", "two"),
        ]:
            await kw["sink"](s(type=kind, payload=s(run_id=run, stop_reason="end_turn")))
        return "two"

    loop.request_snapshot.side_effect = snapshot
    loop.submit.side_effect = submit
    session = FrontSession(
        s(client=AsyncMock(return_value=client), loop=loop, journal=TranscriptJournal(tmp_path)),
        "native",
        None,
        None,
    )
    session.session, session.cwd = "thread", tmp_path
    session.send, session.text, session.show_card, session.dismiss_card = (
        AsyncMock(),
        AsyncMock(),
        AsyncMock(),
        AsyncMock(),
    )
    await session.prompt(2, [{"type": "text", "text": "second"}])
    assert "Nocturne" in session.text.await_args.args[0]
    session.show_card.assert_awaited_once()
    assert session.dismiss_card.await_count == 2


@pytest.mark.asyncio
async def test_load_shows_an_already_captured_image_with_no_caption(tmp_path):
    """P4 / FL-070: reopening an older captionless image must still show the user's turn."""
    from harness.envelope import ImageInput, generate_ulid

    journal = TranscriptJournal(tmp_path)
    prompt = generate_ulid()
    image = ImageInput(kind="image", media_type="image/gif", data_base64="R0lGODlh")
    view = journal.append_image_attachment("thread", prompt, image)
    journal.append_message(
        "thread",
        dict(role="user", message_id=prompt, content="", image=view.model_dump()),
        parent_id=None,
    )
    session = FrontSession(SimpleNamespace(journal=journal), None, None, None)
    frames = await acp_exchange(
        session, (1, "session/load", {"sessionId": "thread", "cwd": str(tmp_path)})
    )
    updates = [f["params"]["update"] for f in frames if "params" in f]
    assert any(
        u["sessionUpdate"] == "user_message_chunk" and "image" in u["content"]["text"].lower()
        for u in updates
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["archivedAt", "deletedAt"])
async def test_t3_retired_thread_does_not_accept_a_late_prompt(tmp_path, field):
    """P4 / FL-124: a provider request racing a T3 archive or delete must explain the refusal."""
    client = SimpleNamespace(
        orchestration_get=AsyncMock(return_value={"items": [user_item("m", "next")]})
    )
    session = FrontSession(
        SimpleNamespace(journal=TranscriptJournal(tmp_path)), "native", None, None
    )
    session.thread = "thread"
    reason = await session.admission_reason(client, {"thread": {field: "today"}}, "m")
    assert ("archived" if field == "archivedAt" else "deleted") in reason.lower()


@pytest.mark.asyncio
@pytest.mark.parametrize("next_id", ["first", "second"])
async def test_front_continues_after_catalog_failure_and_refuses_real_rewind(tmp_path, next_id):
    """P4 / SD-133: retrying across a catalog outage must neither bill twice nor lose history."""
    from unittest.mock import patch

    from test_transcript import Ids, RecordingRunner, factory

    from harness.model_policy import ModelCatalogUnavailable
    from harness.run_loop import RunLoop

    root = tmp_path / "journal"
    journal = TranscriptJournal(root)
    runner = RecordingRunner()
    loop = RunLoop(runner, factory(Ids()), transcript_journal=journal)
    client = SimpleNamespace(environment_id="env", call=AsyncMock(), orchestration_get=AsyncMock())
    front = SimpleNamespace(loop=loop, journal=journal, client=AsyncMock(return_value=client))
    items = []

    async def send(key):
        # T3 opens a fresh provider session on reconnection, with the same native thread.
        session = FrontSession(front, "native", None, None)
        session.session, session.cwd, session.workspace_root = "thread", tmp_path, str(tmp_path)
        session.send, session.text = AsyncMock(), AsyncMock()
        if not any(row["item"]["messageId"] == key for row in items):
            items.append(user_item(key, key))
        client.orchestration_get.return_value = {"items": items}
        client.call.return_value = {
            "thread": {},
            "runs": [dict(status="running", providerInstanceId="nocturne", userMessageId=key)],
            "messages": [dict(role="user", id=key, text=key)],
        }
        await session.prompt(1, [{"type": "text", "text": key}])
        return session.send.await_args.kwargs

    try:
        with patch.object(loop, "_resolution_for_thread", side_effect=ModelCatalogUnavailable()):
            assert "error" in await send("first")
        assert not runner.histories
        assert (await send(next_id)).get("result") == {"stopReason": "end_turn"}
        assert len(runner.histories) == 1
        assert [m["content"] for m in journal.current_thread("thread").messages] == [
            next_id,
            "durable answer",
        ]
    finally:
        await loop.close()
    front.journal = TranscriptJournal(root)
    front.loop = RunLoop(runner, factory(Ids(400)), transcript_journal=front.journal)
    try:
        assert [m["content"] for m in front.journal.current_thread("thread").messages] == [
            next_id,
            "durable answer",
        ]
        front.journal.rewind("thread", None)
        assert (await send("after-rewind")).get("result") == {"stopReason": "refusal"}
        assert len(runner.histories) == 1
    finally:
        await front.loop.close()


@pytest.mark.asyncio
async def test_embedded_stage_pairs_the_page_with_only_conversation_scopes(tmp_path, monkeypatch):
    """SD-128 / P2.5: embedding T3 must not give its page direct file, Git or terminal access."""
    from harness.t3_front import FrontServer

    front = FrontServer(tmp_path, None, TranscriptJournal(tmp_path / "journal"), tmp_path)
    client = SimpleNamespace(
        origin="http://127.0.0.1:1234",
        session="fixture",
        environment_id="env",
        call=AsyncMock(return_value={"providers": [{"instanceId": "nocturne", "enabled": True}]}),
    )
    front.client = AsyncMock(return_value=client)
    front.through = SimpleNamespace(
        start=AsyncMock(), close=AsyncMock(), origin="http://127.0.0.1:5678"
    )
    front.follow_catalog = AsyncMock()
    pairing = AsyncMock(return_value=httpx.Response(200, json={"credential": "fixture"}))
    monkeypatch.setattr(httpx.AsyncClient, "post", pairing)
    try:
        url = await front.frame_url("http://127.0.0.1:9012")
        assert url.startswith(front.through.origin + "/#")
        assert set(pairing.await_args.kwargs["json"]["scopes"]) == {
            "orchestration:read",
            "orchestration:operate",
        }
    finally:
        await front.close()


@pytest.mark.asyncio
async def test_relocated_folder_cannot_resume_inside_a_private_t3_worktree(tmp_path):
    """SD-128 / FL-076: reconnecting after a move must retain the private worktree refusal."""
    from harness.t3_front import FrontServer

    front = FrontServer(tmp_path, None, TranscriptJournal(tmp_path / "journal"), tmp_path)
    checkout = front.root / "state/worktrees/task"
    checkout.mkdir(parents=True)
    session = FrontSession(front, "native", None, None)
    frames = await acp_exchange(
        session,
        (1, "session/load", {"sessionId": "old", "cwd": str(tmp_path / "missing")}),
        (2, "session/load", {"sessionId": "old", "cwd": str(checkout)}),
        (3, "session/prompt", {"sessionId": "old", "prompt": [{"type": "text", "text": "hello"}]}),
    )
    assert "Folder moved" in frames[0]["error"]["message"]
    assert frames[-1]["result"] == {"stopReason": "refusal"}
    assert session.thread is None and not front.journal.catalog()
