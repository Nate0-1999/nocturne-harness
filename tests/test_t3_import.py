import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from harness.run_loop import RunLoop
from harness.t3_client import T3Error
from harness.t3_import import check_original, history
from harness.transcript import TranscriptJournal


@pytest.mark.asyncio
async def test_blank_title_preserves_import_binding_and_never_dispatches_history(tmp_path):
    """A-095, SD-130: even an untitled import must keep its model and open as history."""
    from harness.t3_front import FrontServer

    tid = str(uuid4())
    source = "subscription:codex/fixture"
    journal = TranscriptJournal(tmp_path / "journal")
    item = dict(
        type="user_message",
        text="Historical prompt",
        runId=None,
        startedAt="2026-11-28T00:00:00Z",
        messageId="native-prompt",
    )
    # A settled exchange is eligible for ordinary front sync.
    reply = {
        **item,
        "type": "assistant_message",
        "text": "Historical reply",
        "messageId": "native-reply",
    }
    journal.adopt_subscription(
        tid,
        {"location": str(tmp_path), "source": source},
        str(tmp_path),
        "",
        history([item, reply]),
    )
    restored = journal.current_thread(tid)
    assert restored.imported_title == "" and restored.resolved_model == source
    front = FrontServer(tmp_path, None, journal, tmp_path)
    client = AsyncMock(environment_id="front")
    client.call.side_effect = [{"threadId": "front-thread"}, {"thread": {"title": ""}, "runs": []}]
    transcripts = iter(({"items": [{"item": item}, {"item": reply}]}, {"items": []}))

    def read_transcript(path):
        assert path == "threads/front-thread/transcript", "Untitled import opened as a fresh thread"
        return next(transcripts)

    client.orchestration_get.side_effect = read_transcript
    assert not await front.sync_thread(client, journal.catalog()[0])
    assert client.call.await_args_list[0].args[0] == "server.importAcpRegistrySession"
    client.message.assert_not_awaited()


def test_reopening_an_imported_thread_reads_memory_scores_without_embedding(tmp_path):
    """A-095, SD-130: opening an adopted conversation with visible memories must cost nothing."""
    from fastapi.testclient import TestClient
    from test_daemon import PanelGateSpine, fixture_resolver, frame, receive_until

    from harness.config import HarnessSettings
    from harness.daemon import create_dev_app

    tid = str(uuid4())
    journal = TranscriptJournal(tmp_path / "transcripts")
    binding = {
        "native_session": str(uuid4()),
        "source": "subscription:codex/fixture",
        "location": str(tmp_path),
    }
    spine = PanelGateSpine()
    spine.restore_injection = AsyncMock(return_value=None)
    settings = HarnessSettings(
        nocturne_home=tmp_path, model_context_tokens=8192, principal_id="principal-test"
    )
    app = create_dev_app(
        tmp_path,
        settings=settings,
        spine=spine,
        transcript_journal=journal,
        model_resolver_override=fixture_resolver(settings),
    )
    with TestClient(app) as client, client.websocket_connect("/ws") as socket:
        journal.adopt_subscription(tid, binding, str(tmp_path), "Old", [])
        for previous in (None, SimpleNamespace(injected=spine.cards, near_misses=[])):
            spine.restore_injection.return_value = (
                SimpleNamespace(prepared=previous) if previous else None
            )
            socket.send_json(frame("memory.panel.update", {"action": "refresh"}, thread_id=tid))
            panel, _ = receive_until(socket, "memory.panel.update")
            assert [item["score"] for item in panel["payload"]["items"]] == [
                card.score if previous else None for card in spine.cards
            ]
    assert not spine.score_requests


def test_raced_and_restarted_adoptions_keep_only_visible_history(tmp_path):
    """A-095, SD-130: reopening cannot resend a prompt, grant permission or book a turn."""
    tid = str(uuid4())
    items = [
        dict(
            type=kind,
            text=text,
            message=text,
            ordinal=index,
            runId=None,
            startedAt="2026-11-28T00:00:00Z",
        )
        for index, (kind, text) in enumerate(
            [
                ("system_notice", "Earlier messages were omitted."),
                ("user_message", "Old prompt"),
                ("runtime_request", "allowed_thread"),
                ("assistant_message", "Old reply"),
            ]
        )
    ]
    messages = history(items)
    assert all(m["message_id"] == m["run_id"] for m in messages if m["role"] == "assistant")
    # Exercise a journal written by the first M8TN build as well as the current importer.
    messages[-1]["run_id"] = messages[0]["run_id"]
    binding = {
        "source": "subscription:codex/example/fixture",
        "location": str(tmp_path),
        "native_session": str(uuid4()),
    }
    root = tmp_path / "journal"

    def adopt(_):
        return TranscriptJournal(root).adopt_subscription(
            tid, binding, str(tmp_path), "A title", messages
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert sum(pool.map(adopt, range(8))) == 1
    restarted = TranscriptJournal(root)
    path = restarted.path_for_thread(tid)
    before = path.read_bytes()
    assert not adopt(None) and path.read_bytes() == before
    transcript = restarted.current_thread(tid)
    assert transcript.conversation_title() == "A title"
    assert all(
        m["message_id"] == m["run_id"] for m in transcript.messages if m["role"] == "assistant"
    )
    assert [m["content"] for m in transcript.messages] == [
        "Earlier messages were omitted.",
        "Old prompt",
        "Old reply",
    ]
    assert all(m.get("imported") is True for m in transcript.messages)
    assert "permission" not in restarted.subscription_binding(tid)
    assert b"allowed_thread" not in before and b"subscription.turn" not in before
    # The leading omission notice shifts pair boundaries unless display history is filtered.
    from harness.envelope import generate_ulid

    parent = transcript.messages[-1]["message_id"]
    for role, text in (("user", "Local question"), ("assistant", "Local answer")):
        mid = generate_ulid()
        restarted.append_message(
            tid,
            {
                "message_id": mid,
                "role": role,
                "content": text,
                "state": "end_turn",
                "partial": False,
            },
            parent_id=parent,
        )
        parent = mid
    model_history = RunLoop._rehydrate_model_history(restarted.current_thread(tid))
    assert [part.content for message in model_history for part in message.parts] == [
        "Local question",
        "Local answer",
    ]


def test_first_new_prompt_waits_for_review_after_an_import(tmp_path):
    """A-095, SD-130: imported messages cannot consume the first review or enter model input."""
    from fastapi.testclient import TestClient
    from test_daemon import frame, receive_until
    from test_memory_gate import THREAD_ID, RecordingSpine, context_factory

    from harness.daemon import create_app
    from harness.envelope import EnvelopeFactory, StopReason, generate_ulid
    from harness.memory_gate import MemoryGateTurnRunner
    from harness.run_protocol import TurnOutcome

    journal = TranscriptJournal(tmp_path / "journal")
    # A truncated native transcript need not consist of prompt/reply pairs.
    old = history(
        [
            dict(
                type="user_message",
                text="Historical question",
                runId=None,
                startedAt="2026-11-28T00:00:00Z",
            )
        ]
    )
    journal.adopt_subscription(
        THREAD_ID,
        {"location": str(tmp_path), "source": "subscription:codex/fixture"},
        str(tmp_path),
        "Old conversation",
        old,
    )

    async def answer(*, emit, message_history, **kwargs):
        await emit.text("New reply")
        return TurnOutcome(StopReason.END_TURN, tuple(message_history), assistant_text="New reply")

    spine = RecordingSpine()
    delegate = SimpleNamespace(run=AsyncMock(side_effect=answer))
    runner = MemoryGateTurnRunner(
        delegate, spine, context_factory(spine), model_context_tokens=8192
    )
    for index, prompt in enumerate(("First new question", "Second new question")):
        # Reload the journal before the second submit, retaining the reviewed gate context.
        if index:
            spine.prepare_response = spine.prepare_response.model_copy(
                update={"final_block": spine.commit_response.final_block}
            )
        factory = EnvelopeFactory(machine_id="test-daemon")
        loop = RunLoop(runner, factory, transcript_journal=journal)
        app = create_app(run_loop=loop, envelope_factory=factory)
        with TestClient(app) as client, client.websocket_connect("/ws") as socket:
            socket.send_json(
                frame(
                    "prompt.submit",
                    {"prompt": prompt},
                    thread_id=THREAD_ID,
                    message_id=generate_ulid(),
                )
            )
            if index == 0:
                gate, _ = receive_until(socket, "gate.open")
                assert not delegate.run.await_count and spine.prepare_requests[0].prompt == prompt
                socket.send_json(
                    frame(
                        "gate.commit",
                        {
                            "run_id": gate["payload"]["run_id"],
                            "injection_id": gate["payload"]["injection_id"],
                            "removed": [],
                            "added_back": [],
                        },
                        thread_id=THREAD_ID,
                        message_id=generate_ulid(),
                    )
                )
            for _ in range(20):
                msg = socket.receive_json()
                assert msg["type"] not in ("error", "gate.open"), msg["payload"]
                if msg["type"] == "run.done":
                    break
            else:
                pytest.fail("The submitted turn did not finish")
        call = delegate.run.await_args.kwargs
        assert call["prompt"] == prompt
        assert [part.content for msg in call["message_history"] for part in msg.parts] == (
            ["First new question", "New reply"] if index else []
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "variable"), [("codex", "CODEX_HOME"), ("claudeAgent", "CLAUDE_CONFIG_DIR")]
)
async def test_original_session_uses_the_scanners_provider_home(
    tmp_path, monkeypatch, tool, variable
):
    """A-095, SD-130: a session T3 can find in a nondefault home must resume there."""
    import hashlib

    from harness.t3_client import T3Client
    from harness.t3_server import T3Server

    sid = str(uuid4())
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv(variable, str(tmp_path / "from-environment"))
    server = T3Server(tmp_path / "nocturne")
    settings = {
        "providerInstances": {
            "codex": {"config": {"binaryPath": "codex"}},
            "claudeAgent": {"config": {}},
        }
    }
    monkeypatch.setattr(T3Client, "authenticate", AsyncMock())
    client = await server._authenticate(23001, settings, server._home_environment(), "")
    monkeypatch.setattr(server, "client", AsyncMock(return_value=client))
    projection = {"thread": {"activeProviderThreadId": sid, "runtimeMode": "approval-required"}}
    client.call = AsyncMock(
        side_effect=lambda method, _: settings if method == "server.getSettings" else projection
    )
    monkeypatch.setattr("harness.t3_import.resolve_offer", AsyncMock())
    binding = dict(
        tool=tool,
        native_session=sid,
        source="fixture",
        native_thread=sid,
        provider_thread=sid,
        location=str(tmp_path),
        environment=hashlib.sha256(b"").hexdigest(),
    )
    relative = (
        Path("sessions/2026/11/28", f"rollout-test-{sid}.jsonl.zst")
        if tool == "codex"
        else Path("projects/proof", f"{sid}.jsonl")
    )
    for name in ("from-environment", "from-instance", "configured"):
        instance = settings["providerInstances"][tool]
        if name == "from-instance":
            instance["environment"] = [{"name": variable, "value": "~/" + name}]
        elif name == "configured":
            instance["config"]["homePath"] = "~/" + name
        with pytest.raises(T3Error, match="session is missing"):
            await check_original(server, binding, str(tmp_path))
        session = tmp_path / name / relative
        session.parent.mkdir(parents=True)
        session.touch()
        await check_original(server, binding, str(tmp_path))


@pytest.mark.asyncio
async def test_archive_extracts_only_the_turns_written_after_adoption(tmp_path):
    """A-095, SD-130: an archive or idle pass cannot send imported history for extraction."""
    import json

    from test_extraction import FakeAgent, FakeSpine

    from harness.extraction import ExtractionService

    tid = uuid4()
    journal = TranscriptJournal(tmp_path / "journal")
    old = history(
        [
            dict(type=role + "_message", text=text, runId=None, startedAt="2026-11-28T00:00:00Z")
            for role, text in (("user", "Old question"), ("assistant", "Old reply"))
        ]
    )
    journal.adopt_subscription(
        str(tid),
        {"location": str(tmp_path), "source": "fixture"},
        str(tmp_path),
        "Old conversation",
        old,
    )
    agent, spine = FakeAgent(), FakeSpine()
    service = ExtractionService(
        journal=journal, agent=agent, spine=spine, principal_id="fixture", machine_id="fixture"
    )
    result = await service.archive(tid)
    assert result.final_post == "Old reply" and not result.cards
    assert not agent.calls and not spine.requests
    journal.append_message(
        str(tid),
        {"role": "user", "message_id": "01K1M2A0000000000000000001", "content": "New question"},
        parent_id=old[-1]["message_id"],
    )
    await service.archive(tid)
    assert [[m["content"] for m in json.loads(call)] for call in agent.calls] == [["New question"]]
    assert len(journal.read_messages(str(tid))) == 3


@pytest.fixture
def picker(tmp_path, monkeypatch):
    """Exercise the real HTTP and socket handlers with just the private T3 transport replaced."""
    from fastapi.testclient import TestClient
    from test_daemon import GateSpine

    from harness.config import HarnessSettings
    from harness.daemon import create_dev_app
    from harness.model_policy import ThreadModelResolution
    from harness.t3_server import T3Server

    folder = tmp_path / "project"
    folder.mkdir()
    sid = str(uuid4())
    native = "import:claudeAgent:" + sid
    session = tmp_path / ".claude/projects/project" / (sid + ".jsonl")
    session.parent.mkdir(parents=True)
    session.write_text(
        json.dumps(
            {
                "type": "user",
                "sessionId": sid,
                "message": {"role": "user", "content": "An old question"},
            }
        )
        + "\n"
    )
    row = {"id": native, "projectId": "chosen", "providerInstanceId": "claudeAgent"}
    scan = {
        "candidates": [
            {"path": str(folder), "sources": ["claudeAgent"], "threadCount": 1},
            {"path": str(tmp_path / "unsupported"), "sources": ["pi"], "threadCount": 2},
        ]
    }
    projection = {
        "thread": {
            "historyOrigin": "v1_import",
            "projectId": "chosen",
            "title": "Proof",
            "modelSelection": {"model": "fixture"},
            "activeProviderThreadId": (
                "provider-thread:provider:claudeAgent:"
                f"provider-instance:claudeAgent:native-thread:{sid}"
            ),
        }
    }

    def rpc(method, args):
        if method == "orchestration.getThreadProjection":
            assert args == {"threadId": native}
            return projection
        if method == "agentSessions.import":
            assert args == {"projectId": "chosen", "expectedWorkspaceRoot": str(folder)}
            return {"skippedCount": 0}
        return {
            "agentSessions.scan": scan,
            "server.getSettings": {"providerInstances": {}},
            "server.getConfig": {"providers": []},
        }[method]

    def get(path):
        if path == "shell":
            return {
                "threads": [
                    {**row, "projectId": "other", "id": "import:claudeAgent:" + str(uuid4())},
                    row,
                ]
            }
        from urllib.parse import unquote

        assert unquote(path) == f"threads/{native}/transcript"
        return {
            "items": [
                {
                    "item": {
                        "type": "user_message",
                        "runId": None,
                        "startedAt": "2026-11-28T00:00:00Z",
                        "text": json.loads(session.read_text())["message"]["content"],
                    }
                }
            ]
        }

    private = SimpleNamespace(
        environment_id="local",
        native_env={"HOME": str(tmp_path)},
        call=AsyncMock(side_effect=rpc),
        orchestration_get=AsyncMock(side_effect=get),
        workspace_project=AsyncMock(return_value="chosen"),
        dispatch=AsyncMock(),
    )
    monkeypatch.setattr(T3Server, "client", AsyncMock(return_value=private))
    settings = HarnessSettings(nocturne_home=tmp_path, model_context_tokens=8192)
    spine = GateSpine()
    journal = TranscriptJournal(tmp_path / "journal")
    resolution = ThreadModelResolution(
        model="subscription:claudeAgent/fixture",
        policy="pinned",
        context_tokens=8192,
        price_sorted=False,
    )
    app = create_dev_app(
        tmp_path,
        settings=settings,
        spine=spine,
        transcript_journal=journal,
        model_resolver_override=SimpleNamespace(
            resolve=AsyncMock(return_value=resolution),
            resolve_hydrated=AsyncMock(return_value=resolution),
        ),
    )
    origin = "http://127.0.0.1:48801"
    with closing(TestClient(app, base_url=origin, headers={"origin": origin})) as client:
        yield SimpleNamespace(
            client=client,
            private=private,
            folder=folder,
            session=session,
            journal=journal,
            spine=spine,
        )


def test_projects_route_lists_supported_projects_without_adopting(picker):
    """A-095, SD-130: discovery lists native project counts without creating conversations."""
    response = picker.client.post("/v1/t3/projects", json={})
    assert response.status_code == 200
    assert response.json() == {
        "projects": [{"folder": str(picker.folder), "tools": ["Claude Code"], "count": 1}]
    }
    assert not picker.journal.catalog()
    picker.private.call.assert_awaited_once_with("agentSessions.scan", {})


def test_bring_project_route_adopts_only_the_chosen_project_once(picker):
    """A-095, SD-130: repeat import must keep one thread and respect the chosen project."""
    body = {"folder": str(picker.folder)}
    before = picker.session.read_bytes()
    response = picker.client.post("/v1/t3/projects", json=body)
    assert response.status_code == 200
    [tid] = response.json()["threads"]
    journal = picker.journal.path_for_thread(tid).read_bytes()
    assert picker.client.post("/v1/t3/projects", json=body).json() == response.json()
    assert [r.thread_id for r in picker.journal.catalog()] == [tid]
    assert [m["content"] for m in picker.journal.current_thread(tid).messages] == [
        "An old question"
    ]
    assert (
        picker.journal.path_for_thread(tid).read_bytes() == journal
        and picker.session.read_bytes() == before
    )


@pytest.mark.parametrize("error", [TimeoutError(), OSError("synthetic transport failure")])
def test_project_scan_failure_can_be_retried(picker, error):
    """A-095, SD-130: an interrupted scan must show a readable failure and allow a retry."""
    previous = picker.private.call.side_effect
    picker.private.call.side_effect = error
    response = picker.client.post("/v1/t3/projects", json={})
    assert response.status_code == 409 and response.json() == {
        "detail": "T3 could not read the project. Refresh the project list."
    }
    picker.private.call.side_effect = previous
    assert picker.client.post("/v1/t3/projects", json={}).status_code == 200


@pytest.mark.parametrize(
    ("fault", "reason"),
    [
        ("missing", "The original tool session is missing."),
        ("moved", "The original conversation folder has moved."),
        ("model", "This tool, account and model are unavailable on the signed-in subscription."),
        ("timeout", "The original subscription server is unavailable."),
        ("disconnected", "The original subscription server is unavailable."),
    ],
)
def test_submit_refuses_broken_import_before_starting(picker, fault, reason):
    """A-095, SD-130: a broken original must stop a submit before review or dispatch."""
    from test_daemon import frame

    response = picker.client.post("/v1/t3/projects", json={"folder": str(picker.folder)})
    [tid] = response.json()["threads"]
    if fault == "missing":
        picker.session.unlink()
    elif fault == "moved":
        picker.folder.rename(picker.folder.with_name("moved"))
    elif fault in ("timeout", "disconnected"):
        picker.private.call.side_effect = (
            TimeoutError() if fault == "timeout" else OSError("synthetic disconnect")
        )
    # An empty provider inventory makes the originally bound model unavailable.
    before = picker.journal.read_messages(tid)
    with picker.client.websocket_connect("/ws") as socket:
        for _ in range(2):
            socket.send_json(frame("prompt.submit", {"prompt": "New question"}, thread_id=tid))
            msg = socket.receive_json()
            assert msg["type"] == "error" and msg["payload"]["message"] == reason, msg["type"]
    assert not picker.spine.prepare_requests and picker.journal.read_messages(tid) == before
    picker.private.dispatch.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["location", "source"])
async def test_imported_codex_resumes_once_without_replaying_or_archiving(
    tmp_path, monkeypatch, change
):
    """A-095, SD-130: continuing a native session must preserve the owner's history."""
    import hashlib

    from pydantic_ai.messages import ModelRequest, UserPromptPart

    from harness.model_policy import ThreadModelResolution
    from harness.t3_turn import NativeTurn, SubscriptionTurns

    key = "subscription:codex/account/fixture"
    resolution = ThreadModelResolution(
        model=key, policy="pinned", price_sorted=False, context_tokens=8192
    )
    binding = dict(
        source="subscription:codex/fixture",
        environment=hashlib.sha256(b"local").hexdigest(),
        location=str(tmp_path),
        native_thread="imported-id",
        native_session=str(uuid4()),
    )
    journal = TranscriptJournal(tmp_path / "journal")
    journal.bind_subscription("imported", binding)
    projection = dict(thread={"archivedAt": None}, runs=[])
    client = SimpleNamespace(
        environment_id="local",
        call=AsyncMock(return_value=projection),
        message=AsyncMock(return_value={"sequence": 1}),
        launch=AsyncMock(),
        workspace_project=AsyncMock(return_value="replacement-project"),
        archive_codex=AsyncMock(),
    )
    server = SimpleNamespace(client=AsyncMock(return_value=client))
    offer = AsyncMock(return_value=(key, {"tool": "codex", "name": "Codex"}, {"id": "fixture"}))
    monkeypatch.setattr("harness.t3_turn.resolve_offer", offer)

    async def completed(observer, after):
        observer.answer = "New answer"
        observer.transitions.finished = True
        return "completed"

    monkeypatch.setattr(NativeTurn, "observe", completed)
    workspace = tmp_path
    turns = SubscriptionTurns(None, server, journal, lambda _: workspace)
    args = dict(
        thread_id="imported",
        prompt="New question",
        message_history=(ModelRequest(parts=[UserPromptPart("Old question")]),),
        emit=AsyncMock(),
        model_resolution=resolution,
    )
    await turns.run(**args)
    assert journal.subscription_binding("imported")["source"] == key
    assert client.message.await_args.args[0] == "imported-id"
    assert client.message.await_args.args[2] == "New question"
    if change == "location":
        workspace = tmp_path / "moved"
        workspace.mkdir()
    else:
        offer.return_value = ("subscription:codex/other/fixture", *offer.return_value[1:])
    with pytest.raises(T3Error, match="original tool session or conversation folder has changed"):
        await turns.run(**args)
    client.message.assert_awaited_once()
    client.workspace_project.assert_not_awaited()
    client.launch.assert_not_awaited()
    client.archive_codex.assert_not_awaited()


def test_linked_worktree_import_can_reopen_after_restart(picker):
    """A-095, SD-130: importing a sibling worktree must leave the whole journal readable."""
    import subprocess

    root = picker.folder
    tree = root.with_name("linked")
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture",
            "commit",
            "--allow-empty",
            "-qm",
            "fixture",
        ],
        check=True,
    )
    subprocess.run(["git", "-C", str(root), "worktree", "add", "--detach", str(tree)], check=True)
    original = picker.private.call.side_effect

    def rpc(method, args):
        value = original(method, args)
        if method == "orchestration.getThreadProjection":
            value["thread"]["worktreePath"] = str(tree)
        return value

    picker.private.call.side_effect = rpc
    response = picker.client.post("/v1/t3/projects", json={"folder": str(root)})
    [tid] = response.json()["threads"]
    [restored] = TranscriptJournal(picker.journal.root).hydrate_threads()
    assert restored.thread_id == tid and restored.project_key == str(root)
    assert restored.workspace_root == restored.current_location == str(tree)
    assert restored.messages[0]["content"] == "An old question"

    # A prior build published this exact pair of records before registration failed.
    legacy = TranscriptJournal(picker.folder.parent / "old-journal")
    binding = {
        "source": restored.resolved_model,
        "location": str(tree),
        "native_session": str(uuid4()),
    }
    legacy.append_thread_context(
        tid, str(root), workspace_root=str(root), current_location=str(tree)
    )
    legacy.bind_subscription(tid, {**binding, "imported_title": "Proof"})
    before = legacy.path_for_thread(tid).read_bytes()
    assert legacy.hydrate_threads()[0].workspace_root == str(tree)
    assert before == legacy.path_for_thread(tid).read_bytes()
    unrelated = root.with_name("unrelated")
    unrelated.mkdir()
    with pytest.raises(
        ValueError, match="The original worktree is no longer linked to this project."
    ):
        legacy.adopt_subscription(
            "unrelated", {**binding, "location": str(unrelated)}, str(root), "", []
        )
    assert not legacy.path_for_thread("unrelated").exists()


@pytest.mark.asyncio
async def test_front_prompt_resumes_only_the_checked_import(tmp_path):
    """A-095, SD-130: the imported editor resumes its checked original session."""
    from test_run_loop import (
        Ids,
        RecordingResolver,
        ResolutionRecordingRunner,
        Sink,
        _wait_for_done_count,
        factory,
    )

    from harness.envelope import MessageType
    from harness.model_policy import ThreadModelResolution

    journal = TranscriptJournal(tmp_path / "journal")
    model = ThreadModelResolution(
        model="subscription:codex/account/model",
        context_tokens=4096,
        policy="pinned",
        price_sorted=False,
    )
    offline = "subscription:codex/model"
    binding = dict(location=str(tmp_path), source=offline, native_session=str(uuid4()))
    journal.adopt_subscription("front", binding, str(tmp_path), "Imported", [])
    assert journal.current_thread("front").resolved_model == offline
    prompt_id = journal.bind_front_prompt("front", "server", "native", "new")
    checked = AsyncMock()
    runner = ResolutionRecordingRunner()
    loop = RunLoop(
        runner,
        factory(Ids()),
        transcript_journal=journal,
        check_import=checked,
        model_resolver=RecordingResolver({"front": model}, {offline: model}),
    )
    try:
        sink = Sink()
        await loop.submit(thread_id="front", prompt_id=prompt_id, prompt="Continue", sink=sink)
        await _wait_for_done_count(sink, 1)
        done = next(m.payload for m in sink.messages if m.type is MessageType.RUN_DONE)
        checked.assert_awaited_once()
        assert done.error_message is None
        assert runner.resolutions == [model]
        assert TranscriptJournal(journal.root).current_thread("front").resolved_model == model.model
        checked.side_effect = lambda *_: journal.bind_subscription(
            "front", {**binding, "native_session": str(uuid4())}
        )
        next_id = journal.bind_front_prompt("front", "server", "native", "next")
        await loop.submit(thread_id="front", prompt_id=next_id, prompt="Again", sink=sink)
        await _wait_for_done_count(sink, 2)
        completed = [m.payload for m in sink.messages if m.type is MessageType.RUN_DONE]
        assert completed[-1].error_message == "The original tool session has changed."
        assert runner.resolutions == [model]
    finally:
        await loop.close()


def test_import_transport_failure_has_a_picker_line(picker):
    """A-095, SD-130: an interrupted transcript fetch should leave the picker usable for a retry."""
    import httpx

    fetch = picker.private.orchestration_get
    original = fetch.side_effect
    fetch.side_effect = httpx.ReadError("synthetic")
    request = {"folder": str(picker.folder)}
    response = picker.client.post("/v1/t3/projects", json=request)
    assert response.status_code == 409 and response.json()["detail"].endswith(
        "Refresh the project list."
    )
    assert not picker.journal.catalog()
    fetch.side_effect = original
    assert picker.client.post("/v1/t3/projects", json=request).status_code == 200


def test_unknown_import_context_refuses_only_that_prompt_before_capture(picker, monkeypatch):
    """A-095, SD-130: missing model metadata cannot leave a queued prompt for automatic replay."""
    from test_daemon import frame

    from harness.envelope import generate_ulid
    from harness.model_policy import NamedModelResolutionError

    [tid] = picker.client.post("/v1/t3/projects", json={"folder": str(picker.folder)}).json()[
        "threads"
    ]
    before = picker.journal.read_messages(tid)
    monkeypatch.setattr("harness.daemon.check_original", AsyncMock())
    error = NamedModelResolutionError("The tool did not report a context size.")
    monkeypatch.setattr(RunLoop, "_resolution_for_thread", AsyncMock(side_effect=error))
    with picker.client.websocket_connect("/ws") as socket:
        for _ in range(2):
            mid = generate_ulid()
            socket.send_json(
                frame("prompt.submit", {"prompt": "Hello"}, thread_id=tid, message_id=mid)
            )
            result = socket.receive_json()
            assert result["type"] == "error" and result["payload"]["prompt_id"] == mid
            assert result["payload"]["message"] == str(error)
    assert before == picker.journal.read_messages(tid)


@pytest.mark.asyncio
async def test_acp_import_then_sync_preserves_streamed_answer(tmp_path):
    """A-095, SD-130: opening the editor mid-turn must not strand its question without an answer."""
    import asyncio
    from unittest.mock import Mock

    from harness.t3_front import FrontServer
    from harness.t3_front_session import FrontSession

    j = TranscriptJournal(tmp_path / "journal")
    tid = str(uuid4())
    j.adopt_subscription(
        tid,
        {"source": "subscription:codex/fixture", "location": str(tmp_path)},
        str(tmp_path),
        "Fixture",
        [],
    )
    q = {
        "role": "user",
        "message_id": "question",
        "run_id": "reply",
        "content": "New question",
        "state": "running",
    }
    a = {
        "role": "assistant",
        "message_id": "reply",
        "run_id": "reply",
        "content": "",
        "partial": True,
    }
    j.append_message(tid, q, parent_id=None)
    j.append_message(tid, a, parent_id="question")
    reader = asyncio.StreamReader()
    reader.feed_data(
        json.dumps(
            {"id": 1, "method": "session/load", "params": {"cwd": str(tmp_path), "sessionId": tid}}
        ).encode()
        + b"\n"
    )
    reader.feed_eof()
    writer = Mock(drain=AsyncMock())
    await FrontSession(SimpleNamespace(journal=j), None, reader, writer).serve()
    assert b"New question" not in b"".join(c.args[0] for c in writer.write.call_args_list)
    front = FrontServer(tmp_path, None, j, tmp_path)
    client = AsyncMock(environment_id="front")
    client.call.side_effect = [{"threadId": "native"}, {"runs": [], "thread": {"title": "Fixture"}}]
    client.orchestration_get.return_value = {"items": []}
    assert not await front.sync_thread(client, j.catalog()[0])
    client.message.assert_not_awaited()
    j.append_message(tid, {**q, "state": "end_turn"}, parent_id=None, advance_tail=False)
    j.append_message(
        tid, {**a, "content": "Settled answer", "partial": False}, parent_id="question"
    )
    assert not await front.sync_thread(client, j.catalog()[0])
    assert client.message.await_args.args[:3] == (
        "native",
        "nocturne-journal-question",
        "New question",
    )


@pytest.mark.asyncio
async def test_empty_imported_question_does_not_block_the_next_editor_turn(tmp_path):
    """A-095, SD-130: an invisible old prompt cannot block later editor turns."""
    from harness.t3_front import FrontServer
    from harness.t3_front_session import FrontSession

    j = TranscriptJournal(tmp_path / "journal")
    tid = str(uuid4())
    old = dict(
        role="user",
        message_id="blank",
        run_id="r1",
        state="end_turn",
        content="",
        imported=True,
        model_visible=False,
    )
    j.adopt_subscription(
        tid,
        {"source": "subscription:codex/fixture", "location": str(tmp_path)},
        str(tmp_path),
        "Fixture",
        [old],
    )
    j.bind_front_window(tid, "front", native="native")
    row = j.catalog()[0]
    front = FrontServer(tmp_path, None, j, tmp_path)
    client = AsyncMock(environment_id="front")
    client.call.return_value = {"runs": [], "thread": {"title": "Fixture"}}
    client.orchestration_get.return_value = {
        "items": [{"item": {"type": "user_message", "messageId": "fresh"}}]
    }
    session = FrontSession(front, "native", None, None)
    session.thread = tid
    assert await session.admission_reason(client, {"thread": {}}, "fresh") is None
    j.append_message(
        tid,
        {"role": "user", "message_id": "local", "content": "New question", "state": "end_turn"},
        parent_id="blank",
    )
    j.append_message(
        tid,
        {"role": "assistant", "message_id": "reply", "content": "New answer", "partial": False},
        parent_id="local",
    )
    client.orchestration_get.return_value = {"items": []}
    assert not await front.sync_thread(client, row)
    assert client.message.await_args.args[1:3] == ("nocturne-journal-local", "New question")


def test_imported_front_address_selects_the_bound_journal_thread(tmp_path):
    """A-095, SD-130: an encoded T3 import address must select the same thread in Stage."""
    from urllib.parse import quote

    from harness.t3_front import FrontServer
    from harness.t3_passthrough import shown_thread

    tid = str(uuid4())
    native = f"thread:provider:acpRegistry:provider-instance:nocturne:native-thread:{tid}"
    origin = "http://127.0.0.1:9444"
    referer = f"{origin}/front/{quote(native, safe='')}".encode()
    j = TranscriptJournal(tmp_path / "journal")
    j.adopt_subscription(
        tid,
        {"source": "subscription:codex/fixture", "location": str(tmp_path)},
        str(tmp_path),
        "Fixture",
        [],
    )
    j.bind_front_window(tid, "front", native=native)
    front = FrontServer(tmp_path, None, j, tmp_path)
    front._client = SimpleNamespace(environment_id="front")
    front.through.thread = shown_thread([(b"Referer", referer)], origin, "front")
    assert front.open_thread() == tid


def test_model_browser_reports_original_when_import_cannot_resolve(picker, monkeypatch):
    """A-095, SD-130: the owner can see which original model is unavailable."""
    from harness.model_policy import NamedModelResolutionError

    picker.spine.spend_table = AsyncMock(return_value=None)

    [tid] = picker.client.post("/v1/t3/projects", json={"folder": str(picker.folder)}).json()[
        "threads"
    ]
    monkeypatch.setattr(
        RunLoop,
        "parameter_snapshot",
        AsyncMock(side_effect=NamedModelResolutionError("Unavailable")),
    )
    r = picker.client.get("/v1/models", params={"thread_id": tid})
    assert r.status_code == 200
    assert r.json()["current"]["model"] == picker.journal.current_thread(tid).resolved_model
