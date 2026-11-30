"""Adapt one local ACP connection to the daemon's ordinary, journaled run."""

import asyncio
import json
from pathlib import Path
from urllib.parse import quote
from uuid import NAMESPACE_URL, uuid4, uuid5

from harness.commands import move_command_text
from harness.envelope import ImageInput, StopReason
from harness.project_path import repository_root
from harness.t3_client import T3Error

MODELS = {
    "models": {
        "currentModelId": "default",
        "availableModels": [{"modelId": "default", "name": "Nocturne home strategy"}],
    }
}
CLEARED = "T3 cleared its own context. Start a new thread in Nocturne for a fresh conversation."
IMAGE_GUIDE = "Choose one PNG, JPEG, WebP or GIF image, up to 5 MiB."


def prompt_image(attachments, blocks):
    # T3 prepends missed images on recovery. Only the active message owns the final image.
    if not attachments:
        return None
    if len(attachments) != 1:
        raise ValueError(IMAGE_GUIDE)
    attachment = attachments[0]
    block = next((b for b in reversed(blocks) if b.get("type") != "text"), {})
    if (
        attachment.get("type") != "image"
        or block.get("type") != "image"
        or block.get("mimeType") != attachment.get("mimeType")
    ):
        raise ValueError(IMAGE_GUIDE)
    image = ImageInput(
        kind="image", media_type=block.get("mimeType"), data_base64=block.get("data")
    )
    if attachment.get("sizeBytes") is not None and attachment["sizeBytes"] != len(
        image.decoded_bytes()
    ):
        raise ValueError(IMAGE_GUIDE)
    return image


def captured_prompts(journal, thread, users):
    bindings = journal.front_prompts(thread)
    active = {m["message_id"] for m in users}
    if all(prompt in active for prompt in bindings.values()):
        return bindings
    # A binding may precede a failed submit. A captured prompt survives even a journal rewind.
    captured = {
        m["message_id"]
        for m in journal.read_messages(thread, exclude_unstarted=True)
        if m["role"] == "user"
    }
    return {native: prompt for native, prompt in bindings.items() if prompt in captured}


def journal_prompt_id(item, bindings):
    native = item["messageId"]
    if native.startswith("nocturne-journal-"):
        return native.removeprefix("nocturne-journal-")
    return bindings.get(native)


class FrontSession:
    def __init__(self, front, native, reader, writer):
        self.front, self.reader, self.writer = front, reader, writer
        self.native = native
        self.session = None
        self.cwd = None
        self.worktree_refused = False
        self.workspace_root = None
        self.turn = None
        self.thread = None
        self.run = None
        self.stopping = False
        self.cancel_sent = False
        self.card = None
        self.card_answered = False
        self.node = None
        self.native_run = None
        self.turn_client = None
        self.events = None
        self.superseded = False
        self.pending_interrupt = False
        self.can_show_compaction = False

    async def send(self, **message):
        self.writer.write(json.dumps({"jsonrpc": "2.0", **message}).encode() + b"\n")
        await self.writer.drain()

    async def update(self, **fields):
        await self.send(
            method="session/update", params={"sessionId": self.session, "update": fields}
        )

    async def cancel(self):
        self.stopping = True
        if self.run and not self.cancel_sent and not self.superseded:
            self.cancel_sent = True
            await self.front.loop.cancel(thread_id=self.thread, run_id=self.run)

    async def window_cancel(self):
        # T3 commits the replacement attempt before it interrupts the old provider.
        if self.turn and not self.turn.done() and not self.native_run:
            self.pending_interrupt = True
            return
        if self.native_run and self.node:
            try:
                projection = await self.turn_client.call(
                    "orchestration.getThreadProjection", {"threadId": self.native}
                )
            except (T3Error, TimeoutError, OSError):
                # On shutdown the original client may already be gone. Never start a new server.
                await self.cancel()
                return
            run = next((r for r in projection["runs"] if r["id"] == self.native_run), None)
            attempts = [a for a in projection["attempts"] if a["runId"] == self.native_run]
            if (
                run
                and any(
                    a.get("rootNodeId") == self.node and a["status"] == "superseded"
                    for a in attempts
                )
                and any(
                    a["id"] == run["activeAttemptId"] and a["reason"] == "steering_restart"
                    for a in attempts
                )
            ):
                # Release this T3 prompt. Its replacement enters the ordinary FIFO via submit().
                self.superseded = True
                if self.events is not None:
                    self.events.put_nowait(None)
                return
        await self.cancel()

    async def serve(self):
        try:
            while raw := await self.reader.readline():
                request = json.loads(raw)
                method = request.get("method")
                if method is None:
                    # A T3 acknowledgement never decides a Deck card.
                    if request.get("id") == self.card:
                        self.card_answered = True
                    continue
                params = request.get("params", {})
                rid = request.get("id")
                if method == "initialize":
                    session_caps = (params.get("clientCapabilities") or {}).get("session") or {}
                    self.can_show_compaction = isinstance(session_caps.get("compaction"), dict)
                    result = {
                        "protocolVersion": 1,
                        "agentCapabilities": {
                            "loadSession": True,
                            "promptCapabilities": {"image": True},
                            "sessionCapabilities": {"list": {}},
                        },
                        "authMethods": [],
                        "agentInfo": {"name": "Nocturne", "version": "1"},
                    }
                elif method == "session/list":
                    cwd = params.get("cwd")
                    sessions = [
                        {
                            "sessionId": row.thread_id,
                            "cwd": row.workspace_root or str(self.front.default_root),
                            "title": row.title,
                            "updatedAt": row.updated_at,
                        }
                        for row in self.front.journal.catalog()
                        if not row.archived
                        and (not cwd or (row.workspace_root or str(self.front.default_root)) == cwd)
                    ]
                    start = int(params.get("cursor") or 0)
                    result = {"sessions": sessions[start : start + 256]}
                    if start + 256 < len(sessions):
                        result["nextCursor"] = str(start + 256)
                elif method in {"session/new", "session/load"}:
                    try:
                        cwd = Path(params["cwd"]).resolve(strict=True)
                    except (FileNotFoundError, NotADirectoryError):
                        await self.send(
                            id=rid,
                            error={
                                "code": -32602,
                                "message": "Folder moved. Choose its new location in Nocturne.",
                            },
                        )
                        continue
                    root = getattr(self.front, "root", None)
                    self.worktree_refused = root is not None and cwd.is_relative_to(
                        (root / "state/worktrees").resolve()
                    )
                    if self.worktree_refused:
                        # T3 hides session-open errors. Keep only an ACP id to display the refusal.
                        self.cwd = self.workspace_root = self.thread = None
                        self.session = (
                            params["sessionId"] if method == "session/load" else str(uuid4())
                        )
                        result = dict(MODELS)
                        if method == "session/new":
                            result["sessionId"] = self.session
                        await self.send(id=rid, result=result)
                        continue
                    self.cwd = cwd
                    self.workspace_root = str(self.cwd)
                    journal_id = None
                    if self.native:
                        client = await self.front.client()
                        journal_id = str(
                            uuid5(
                                NAMESPACE_URL, f"nocturne:t3:{client.environment_id}/{self.native}"
                            )
                        )
                        if (
                            self.front.journal.current_thread(self.native) is not None
                            and self.front.journal.front_thread(self.native, client.environment_id)
                            == self.native
                        ):
                            journal_id = self.native
                    if method == "session/new":
                        self.thread = journal_id
                        self.session = str(uuid4())
                        if journal_id:
                            self.session = f"{journal_id}/{self.session}"
                            existing = self.front.journal.current_thread(journal_id)
                            if existing:
                                self.workspace_root = existing.workspace_root
                        result = {**MODELS, "sessionId": self.session}
                    else:
                        requested = params["sessionId"]
                        belongs = journal_id is not None and (
                            requested in {self.native, journal_id}
                            or requested.startswith(journal_id + "/")
                        )
                        key = journal_id if belongs else requested
                        transcript = self.front.journal.current_thread(key)
                        if (belongs and transcript is None) or (
                            transcript is not None
                            and (
                                not transcript.workspace_root
                                or Path(transcript.workspace_root)
                                in {self.cwd, repository_root(self.cwd)}
                            )
                        ):
                            self.thread = key
                            self.session = requested
                            if transcript:
                                self.workspace_root = transcript.workspace_root
                            for item in transcript.messages if transcript else ():
                                role = item["role"]
                                content = item.get("content", "")
                                if role == "user" and item.get("image") and not content.strip():
                                    content = "Attached image"
                                if role in {"user", "assistant"} and content:
                                    await self.update(
                                        sessionUpdate="user_message_chunk"
                                        if role == "user"
                                        else "agent_message_chunk",
                                        messageId=item["message_id"],
                                        content={"type": "text", "text": content},
                                    )
                            result = dict(MODELS)
                        else:
                            await self.send(
                                id=rid,
                                error={
                                    "code": -32602,
                                    "message": "Unknown conversation in this project.",
                                },
                            )
                            continue
                elif self.session is None or params.get("sessionId") != self.session:
                    if rid is not None:
                        await self.send(
                            id=rid, error={"code": -32602, "message": "Unknown conversation."}
                        )
                    continue
                elif method == "session/cancel":
                    await self.window_cancel()
                    continue
                elif method == "session/prompt":
                    if self.worktree_refused:
                        await self.text(
                            "A worktree conversation is unavailable here. "
                            "Use the project's own folder."
                        )
                        await self.send(id=rid, result={"stopReason": "refusal"})
                        continue
                    if self.turn is not None and self.superseded:
                        await self.turn  # T3 can already see its reply while detach is finishing.
                    if self.turn is not None and not self.turn.done():
                        await self.send(
                            id=rid, error={"code": -32600, "message": "A turn is already running."}
                        )
                    else:
                        self.stopping = self.cancel_sent = self.superseded = False
                        self.pending_interrupt = False
                        self.turn = asyncio.create_task(self.prompt(rid, params.get("prompt", [])))
                    continue
                elif method == "session/set_model" and params.get("modelId") == "default":
                    result = {}
                else:
                    if rid is not None:
                        await self.send(
                            id=rid, error={"code": -32601, "message": "Unsupported method."}
                        )
                    continue
                await self.send(id=rid, result=result)
                if method in {"session/new", "session/load"}:
                    await self.update(
                        sessionUpdate="available_commands_update",
                        availableCommands=[
                            {
                                "name": "compact",
                                "description": "Compact this conversation in Nocturne",
                            }
                        ],
                    )
        finally:
            if self.turn is not None:
                if not self.turn.done():
                    await self.window_cancel()
                await asyncio.gather(self.turn, return_exceptions=True)

    async def admission_reason(self, client, projection, message_id):
        if projection["thread"].get("deletedAt"):
            return "T3 deleted this thread. Open the conversation in Nocturne."
        if projection["thread"].get("archivedAt"):
            return "T3 archived this thread. Restore it in T3 before sending a message."
        if projection["thread"].get("forkedFrom"):
            return "This fork has T3-only history. Open the original conversation in Nocturne."
        transcript = await client.orchestration_get(
            f"threads/{quote(self.native, safe='')}/transcript"
        )
        through_current = []
        for row in transcript["items"]:
            item = row["item"]
            if item["type"] != "user_message":
                continue
            if item.get("freshContext"):
                return CLEARED
            through_current.append(item)
            if not isinstance(item.get("messageId"), str):
                return "T3 could not identify the earlier message. Open this thread in Nocturne."
            if item["messageId"] == message_id:
                break
        else:
            return "This message has not appeared in T3’s transcript. Open the thread in Nocturne."
        journal = self.front.journal
        history = journal.current_thread(self.thread)
        users = [m for m in history.messages if m["role"] == "user"] if history else []
        bindings = captured_prompts(journal, self.thread, users)
        captured = [
            (prompt, item)
            for item in through_current
            if (prompt := journal_prompt_id(item, bindings))
        ]
        active = [m["message_id"] for m in users]
        if bindings.get(message_id) in active:
            users = users[: active.index(bindings[message_id]) + 1]
        if len(captured) != len(users) or any(
            prompt != m["message_id"] or item.get("text", m["content"]) != m["content"]
            for (prompt, item), m in zip(captured, users, strict=True)
        ):
            return "The thread history changed. Open the thread in Nocturne to continue."
        return None

    async def refuse(self, rid, reason):
        await self.text(reason)
        await self.send(id=rid, result={"stopReason": "refusal"})

    async def finish(self, rid, state, run, text, show_compactions=False):
        manual = text.strip().lower() == "/compact"
        if manual or (show_compactions and self.can_show_compaction):
            records = [
                r for r in self.front.journal.compaction_records(self.thread) if r["run_id"] == run
            ]
            if state == "end_turn" and manual and not records:
                # A completed ACP prompt for /compact would tell T3 it discarded old context.
                state = "refusal"
            if self.can_show_compaction:
                for record in records:
                    await self.update(
                        sessionUpdate="compaction_update",
                        compactionId=record["event_uid"],
                        status="completed",
                    )
        await self.send(id=rid, result={"stopReason": state})

    async def prompt(self, rid, blocks):
        loop = self.front.loop
        events = asyncio.Queue()
        sink = events.put
        try:
            if not self.native or self.cwd is None:
                raise T3Error("Open a project conversation and send a prompt.")
            client = await self.front.client()
            projection = await client.call(
                "orchestration.getThreadProjection", {"threadId": self.native}
            )
            self.thread = self.thread or self.session
            if any(r.thread_id == self.thread and r.archived for r in self.front.journal.catalog()):
                return await self.refuse(
                    rid, "Nocturne archived this thread. Start a new thread to send a message."
                )
            runs = [
                r for r in projection["runs"] if r["status"] in {"starting", "running", "waiting"}
            ]
            if len(runs) != 1 or runs[0]["providerInstanceId"] != "nocturne":
                return await self.refuse(
                    rid,
                    "T3 could not match this turn. Open the thread in Nocturne to continue.",
                )
            message_id = runs[0]["userMessageId"]
            self.node = runs[0].get("rootNodeId")
            self.native_run = runs[0].get("id")
            self.turn_client = client
            steering = any(
                a["id"] == runs[0].get("activeAttemptId") and a["reason"] == "steering_restart"
                for a in projection.get("attempts", [])
            )
            if self.pending_interrupt:
                if steering:
                    # ACP supplies no attempt ID to distinguish this replacement.
                    self.superseded = True
                    return await self.refuse(
                        rid,
                        "The turn changed before Nocturne could identify it. "
                        "Check the journal and resend the missing message.",
                    )
                await self.window_cancel()
            message = next(m for m in projection["messages"] if m["id"] == message_id)
            if message["role"] != "user":
                raise T3Error("T3 could not match the user message for this turn.")
            if not blocks and not message.get("attachments"):
                raise T3Error("Open a project conversation and send a prompt.")
            replay = message_id.startswith("nocturne-journal-")
            if replay:
                # Display an existing answer without selecting a thread or creating a model run.
                history = self.front.journal.current_thread(self.thread)
                messages = history.messages if history else ()
                prompt_id = message_id.removeprefix("nocturne-journal-")
            else:
                if runs[0].get("freshContext"):
                    return await self.refuse(rid, CLEARED)
                reason = await self.admission_reason(client, projection, message_id)
                if reason:
                    return await self.refuse(rid, reason)
                try:
                    image = prompt_image(message.get("attachments", []), blocks)
                except ValueError:
                    # The explanation completes the ACP exchange without starting a model turn.
                    await self.text(IMAGE_GUIDE)
                    await self.send(id=rid, result={"stopReason": "end_turn"})
                    return
                text = message.get("text")
                if not isinstance(text, str) or not text.strip():
                    await self.text(
                        "Add a message describing what to do with the image."
                        if image
                        else "Enter a message to continue."
                    )
                    await self.send(id=rid, result={"stopReason": "end_turn"})
                    return
                compact = text.strip().lower() == "/compact"
                if image and (
                    compact or text.startswith("/compact ") or move_command_text(text) is not None
                ):
                    await self.text(
                        "Send this command without an image, or describe what to do with the image."
                    )
                    await self.send(id=rid, result={"stopReason": "end_turn"})
                    return
                if compact and text != "/compact":
                    return await self.refuse(
                        rid, "Type /compact on its own to compact this conversation."
                    )
                await loop.request_snapshot(self.thread, sink, workspace_root=self.workspace_root)
                snapshot = (await events.get()).payload
                messages = snapshot.messages
                prompt_id = self.front.journal.bind_front_prompt(
                    self.thread, client.environment_id, self.native, message_id
                )
            prior = next(
                (m for m in messages if m["message_id"] == prompt_id and m["role"] == "user"), None
            )
            if replay and (prior is None or prior["content"] != message["text"]):
                raise T3Error("The journal entry changed before T3 could display it.")
            if prior is not None:
                answer = next(
                    (
                        m
                        for m in messages
                        if m["role"] == "assistant" and m.get("run_id") == prior["run_id"]
                    ),
                    None,
                )
                state = prior.get("state")
                if answer and state in StopReason:
                    await self.text(answer.get("content", ""))
                    if state in {"end_turn", "cancelled"}:
                        await self.finish(rid, state, prior["run_id"], message["text"], True)
                        return
                    raise T3Error(f"The Nocturne journal records this turn as {state}.")
                raise T3Error("Nocturne already accepted this turn. Open its journal to review it.")
            run = await loop.submit(
                thread_id=self.thread,
                prompt_id=prompt_id,
                prompt=message["text"],
                image=image,
                sink=sink,
            )
            self.events = events
            if self.superseded:
                events.put_nowait(None)
            elif getattr(snapshot, "active_run", None) or steering:
                await self.text(
                    "Open this conversation in Nocturne for the earlier turn’s full answer "
                    "and any requests awaiting review.\n\n"
                )
                if getattr(snapshot, "open_gate", None):
                    await self.show_card("Review the memories in Nocturne’s window")
            compacted = False
            while True:
                envelope = await events.get()
                if envelope is None:
                    self.card = None  # T3 cancels this attempt’s pending requests on replacement.
                    self.run = None
                    await self.send(id=rid, result={"stopReason": "cancelled"})
                    return
                payload = envelope.payload
                ours = getattr(payload, "run_id", None) == run
                if not ours and (
                    self.run
                    or envelope.type not in {"run.delta", "gate.open", "gate.dismiss", "run.done"}
                ):
                    continue
                if envelope.type == "run.started":
                    # submit() also returns queued IDs. Stop can act once this run is active.
                    self.run = run
                    if self.stopping:
                        await self.cancel()
                elif envelope.type == "run.delta":
                    if ours and payload.kind == "text":
                        await self.text(payload.text)
                    elif (
                        ours
                        and payload.kind == "event"
                        and payload.event.get("event_kind") == "compaction_completed"
                    ):
                        compacted = True
                    elif (
                        payload.kind == "event"
                        and payload.event.get("event_kind") == "boundary_card"
                    ):
                        if payload.event.get("decision") == "owner_action":
                            await self.show_card("Answer the crossing in Nocturne’s window")
                        else:
                            await self.dismiss_card(client)
                elif envelope.type == "gate.open":
                    await self.show_card("Review the memories in Nocturne’s window")
                elif envelope.type == "gate.dismiss":
                    await self.dismiss_card(client)
                elif envelope.type == "run.done":
                    await self.dismiss_card(client)
                    if not ours:
                        continue
                    if payload.stop_reason not in {"cancelled", "end_turn"}:
                        self.run = None
                        raise T3Error(payload.error_message or "Nocturne stopped the turn.")
                    await self.finish(rid, payload.stop_reason, run, message["text"], compacted)
                    self.run = None
                    break
        except (ConnectionError, asyncio.CancelledError):
            await self.cancel()
            raise
        except Exception as exc:
            await self.cancel()
            await self.send(
                id=rid,
                error={
                    "code": -32603,
                    "message": str(exc)
                    if isinstance(exc, T3Error)
                    else "Nocturne could not confirm the conversation turn.",
                },
            )
        finally:
            self.run = None
            self.native_run = self.events = self.turn_client = None
            await loop.detach(sink)

    async def text(self, value):
        if value:
            await self.update(
                sessionUpdate="agent_message_chunk", content={"type": "text", "text": value}
            )

    async def show_card(self, title):
        if self.card is not None:
            return
        call_id = str(uuid4())
        self.card = call_id
        self.card_answered = False
        call = {"toolCallId": call_id, "title": title, "kind": "other"}
        await self.update(sessionUpdate="tool_call", **call, status="pending")
        await self.send(
            id=call_id,
            method="elicitation/create",
            params={
                "sessionId": self.session,
                "mode": "form",
                "message": title,
                "requestedSchema": {
                    "type": "object",
                    "properties": {
                        "review": {
                            "type": "string",
                            "title": "Nocturne",
                            "description": title,
                            "enum": ["Answer in Nocturne’s window"],
                        }
                    },
                    "required": ["review"],
                },
            },
        )

    async def dismiss_card(self, client):
        if self.card is None:
            return
        call_id = self.card
        for _ in range(12):
            if self.card_answered:
                break
            projection = await client.call(
                "orchestration.getThreadProjection", {"threadId": self.native}
            )
            card = next(
                (
                    request
                    for request in projection["runtimeRequests"]
                    if request["kind"] == "user_input"
                    and request["nodeId"] == self.node
                    and request["status"] == "pending"
                ),
                None,
            )
            if card is not None:
                # No answers: cancel only this run's informational form after the Deck decides.
                await client.dispatch(self.native, "runtime-request.respond", requestId=card["id"])
                break
            await asyncio.sleep(0.1)
        await self.update(sessionUpdate="tool_call_update", toolCallId=call_id, status="completed")
        self.card = None
