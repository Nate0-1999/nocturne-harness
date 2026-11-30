"""SPEC D.2 101/144/153: the one memory creation event preserves live work."""

import asyncio
import json
import re
from dataclasses import replace

import pytest
from pydantic_ai.capabilities import Capability
from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.function import DeltaToolCall, FunctionModel
from pydantic_ai.tools import Tool
from pydantic_ai_harness.compaction import pin
from spine.tokens import cl100k_token_count

from harness.agent import HarnessAgent
from harness.agent_runtime import PydanticAITurnRunner, _configure_compaction
from harness.context_window import (
    OverwhelmTracker,
    cut_notice,
    send_back_instruction,
    shorten_by,
)
from harness.extraction import ExtractionService
from harness.model_policy import ThreadModelResolution
from harness.pydantic_harness_adapter import CompactionPolicy
from harness.spine_client import ExtractionResponse
from harness.transcript import TranscriptJournal
from tests.test_agent_runtime import RecordingEmitter, context, settings


@pytest.mark.asyncio
async def test_extraction_retries_a_label_that_exceeds_the_palace_limit():
    """SPEC C.4 / F130: structured-output retry repairs the label before admission."""
    calls = []

    def extract(messages, info):
        calls.append(messages)
        return ModelResponse(
            [
                TextPart(
                    json.dumps(
                        {
                            "working_summary": "Finish the notebook.",
                            "open_loops": [],
                            "candidates": [
                                {
                                    "label": "x" * 74 if len(calls) == 1 else "Notebook",
                                    "body": "The notebook is copper.",
                                    "kind": "fact",
                                    "keywords": ["notebook", "copper"],
                                }
                            ],
                        }
                    )
                )
            ]
        )

    agent = HarnessAgent(settings(), model=FunctionModel(function=extract))
    draft = await agent.extract_thread("One notebook fact.")
    assert draft.candidates[0].label == "Notebook"
    assert len(calls) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("corrected", [True, False])
async def test_over_cap_fact_is_repaired_or_saved_within_the_cap(corrected):
    """SPEC C.6 / v2.133 / SD-083: an over-cap fact goes back through the same prompt with the
    owner's words, up to three rounds; then its shortest valid form is kept, never dropped."""
    calls = []
    receipts = []

    def extract(messages, info):
        calls.append(messages)
        assert info.model_settings["temperature"] == 0
        assert info.model_settings["openrouter_usage"] == {"include": True}
        fact = {"label": "Notebook", "kind": "fact", "keywords": ["notebook", "copper"]}
        if len(calls) == 1:
            output = {
                "working_summary": "Finish the notebook.",
                "open_loops": [],
                "candidates": [{**fact, "body": "copper " * 200}],
            }
        else:
            prompt = messages[-1].parts[-1].content
            assert prompt.startswith(
                "This memory is too long; shorten one claim, split only independent claims."
            )
            body = "The notebook is copper." if corrected else "copper " * 200
            output = {"candidates": [{**fact, "body": body}]}
        return ModelResponse([TextPart(json.dumps(output))])

    async def receipt(messages):
        receipts.append(messages)

    agent = HarnessAgent(settings(), model=FunctionModel(function=extract))
    draft = await agent.extract_thread("One notebook fact.", on_result=receipt)
    [candidate] = draft.candidates
    if corrected:
        assert candidate.body == "The notebook is copper."
    else:
        assert cl100k_token_count(candidate.body) <= 128
        assert candidate.body.startswith("copper copper")
    assert len(calls) == len(receipts) == (2 if corrected else 4)


@pytest.mark.asyncio
@pytest.mark.parametrize("strategy", ["truncate", "memories-then-drop", "human-and-final-only"])
async def test_real_runner_compacts_once_and_keeps_resumable_history(tmp_path, strategy):
    """SPEC D.2 153 / v2.133: triage removes old content without losing the next response; the
    default keeps the last share word for word and records the span beside its facts."""
    summaries = []
    requests = []

    def summarize(messages, info):
        summaries.append(messages)
        return ModelResponse(
            parts=[
                TextPart(
                    json.dumps(
                        {
                            "working_summary": "## Intent\nFinish the copper notebook.",
                            "open_loops": ["Check the final page."],
                            "candidates": [],
                        }
                    )
                )
            ]
        )

    async def answer(messages, info):
        requests.append(messages)
        yield "The final page is checked."

    class Palace:
        async def notify_compaction(self, event_uid, thread_id, *, record=None):
            pass

        async def create_extraction(self, request):
            return ExtractionResponse(cards=[], duplicate_count=0)

    model = FunctionModel(function=summarize, stream_function=answer)
    agent = HarnessAgent(settings(), model=model)
    deps = context()
    journal = TranscriptJournal(tmp_path / "journal")
    journal.append_thread_context(str(deps.thread_id), "project-1")
    journal.append_compaction_policy(
        str(deps.thread_id), CompactionPolicy(strategy=strategy, keep=0.5).model_dump()
    )
    service = ExtractionService(
        journal=journal,
        agent=agent,
        spine=Palace(),
        principal_id="principal-1",
        machine_id="machine-1",
    )
    runner = PydanticAITurnRunner(agent, lambda _: deps, extraction=service)
    history = (
        ModelRequest([pin("Pinned task: finish the notebook.")]),
        *tuple(
            message
            for i in range(12)
            for message in (
                ModelRequest([UserPromptPart(f"Page {i}: " + "old detail " * 100)]),
                ModelResponse([TextPart("Page checked.")]),
            )
        ),
    )
    emit = RecordingEmitter()
    outcome = await runner.run(
        thread_id=str(deps.thread_id),
        prompt="Check the final page.",
        message_history=history,
        emit=emit,
        model_resolution=ThreadModelResolution(
            model=settings().chat_model, context_tokens=2000, policy="pinned"
        ),
    )
    assert outcome.stop_reason.value == "end_turn", outcome.error_message
    assert len(summaries) == 1
    assert len(outcome.message_history) < len(history)
    assert outcome.assistant_text == "The final page is checked."
    assert any(e["event_kind"] == "compaction_completed" for e in emit.events)
    assert ("Finish the copper notebook" in str(requests[0])) == (strategy == "memories-then-drop")
    assert ("Page 0:" in str(requests[0])) == (strategy == "human-and-final-only")
    if strategy == "memories-then-drop":
        prompts = [
            part.content
            for message in requests[0]
            if isinstance(message, ModelRequest)
            for part in message.parts
            if isinstance(part, UserPromptPart)
        ]
        assert "Page 11: " + "old detail " * 100 in prompts
        [record] = journal.compaction_records(str(deps.thread_id))
        kept = {
            page.group(): entry["kept"]
            for entry in record["span"]
            if (page := re.search(r"Page \d+", entry["text"]))
        }
        assert record["run_id"] == emit.run_id and record["facts"] == []
        assert kept["Page 0"] is False and kept["Page 11"] is True
    assert "Pinned task: finish the notebook." in str(requests[0])
    assert "History before this point" in str(requests[0])
    restored = journal.hydrate_threads()[0]
    assert emit.run_id in restored.compaction_histories


def _delegating_parent(parent_returns, json_args='{"task":"Report evidence"}'):
    async def parent(messages, info):
        returned = [
            part
            for message in messages
            if isinstance(message, ModelRequest)
            for part in message.parts
            if isinstance(part, ToolReturnPart)
        ]
        if returned:
            parent_returns.extend(returned)
            yield "The worker result is recorded."
        else:
            yield {
                0: DeltaToolCall(
                    name="delegate_task", json_args=json_args, tool_call_id="worker-call"
                )
            }

    return parent


async def _delegate_turn(
    tmp_path,
    model,
    *,
    context_tokens=2000,
    deps=None,
    spend=None,
    ends="end_turn",
    stop=None,
    **limits,
):
    agent = HarnessAgent(settings(**limits), model=model)
    deps = deps or context()
    journal = TranscriptJournal(tmp_path / "journal")
    journal.append_thread_context(str(deps.thread_id), "project-1")
    service = ExtractionService(
        journal=journal,
        agent=agent,
        spine=object(),
        principal_id="principal-1",
        machine_id="machine-1",
    )
    tracker = OverwhelmTracker(agent.return_share_bounds)
    runner = PydanticAITurnRunner(
        agent, lambda _: deps, spend, extraction=service, overwhelm=tracker
    )
    emit = RecordingEmitter()
    turn = asyncio.ensure_future(
        runner.run(
            thread_id=str(deps.thread_id),
            prompt="Delegate the evidence.",
            message_history=(),
            emit=emit,
            model_resolution=ThreadModelResolution(
                model=settings().chat_model, context_tokens=context_tokens, policy="pinned"
            ),
        )
    )
    if stop is not None:  # the owner's Stop, pressed once the worker is at work
        await stop.wait()
        turn.cancel()
    outcome = await turn
    assert outcome.stop_reason.value == ends, outcome.error_message
    rows = [
        json.loads(line)
        for line in journal.path_for_thread(str(deps.thread_id)).read_text().splitlines()
    ]
    return emit, rows, tracker.snapshot(str(deps.thread_id))


@pytest.mark.asyncio
async def test_a_sent_back_worker_cannot_write(tmp_path):
    """M3W6B-18: a sub-agent sent back to shorten wrote a new file into the project although
    told not to; a send-back runs with the worker's tools off. [SPEC D.2 153]"""
    from harness.toolset import open_standard_toolset

    project = tmp_path / "project"
    project.mkdir()
    toolset = await open_standard_toolset(cwd=project, workspace_root=project)

    def worker(messages, info):
        if isinstance(messages[-1].parts[-1], ToolReturnPart):
            return ModelResponse([TextPart("short")])
        if _last_prompt(messages).startswith("Your return is"):
            write = {"path": "bulk.txt", "content": "bulk"}
            return ModelResponse([ToolCallPart("write", write, tool_call_id="bulk")])
        return ModelResponse([TextPart("worker evidence " * 6000)])

    try:
        model = FunctionModel(function=worker, stream_function=_delegating_parent([]))
        emit, _rows, _snapshot = await _delegate_turn(
            tmp_path, model, deps=context(toolset=toolset)
        )
    finally:
        await toolset.close()

    worker_event = next(event for event in emit.events if event["event_kind"] == "worker_return")
    assert worker_event["send_backs"] == 1
    assert not (project / "bulk.txt").exists()


@pytest.mark.asyncio
async def test_a_sub_agent_announces_its_start_and_each_tool_step_before_it_returns(tmp_path):
    """SD-098 / A-093: nothing was announced while a sub-agent worked, so a run's profile could
    not show it until it had returned. Its start, with the task, instructions and tools its
    first request carries, and each tool step reach the run's events before its return."""
    from harness.toolset import open_standard_toolset

    project = tmp_path / "project"
    project.mkdir()
    (project / "note.txt").write_text("evidence\n")
    toolset = await open_standard_toolset(cwd=project, workspace_root=project)

    def worker(messages, info):
        if isinstance(messages[-1].parts[-1], ToolReturnPart):
            return ModelResponse([TextPart("read it")])
        return ModelResponse([ToolCallPart("read", {"path": "note.txt"}, tool_call_id="r1")])

    try:
        model = FunctionModel(function=worker, stream_function=_delegating_parent([]))
        emit, _rows, _snapshot = await _delegate_turn(
            tmp_path, model, deps=context(toolset=toolset)
        )
    finally:
        await toolset.close()

    announced = [event for event in emit.events if event["event_kind"].startswith("worker_")]
    assert [event["event_kind"] for event in announced] == [
        "worker_started",
        "worker_step",
        "worker_step",
        "worker_return",
    ]
    started, call, result, returned = announced
    assert len({event["worker_id"] for event in announced}) == 1
    assert started["task"] == "Report evidence"
    assert started["instructions"].startswith("Complete only the delegated task.")
    assert "read" in started["tools"] and "delegate_task" not in started["tools"]
    assert (call["tool"], call["call_id"], call["state"]) == ("read", "r1", "started")
    assert (result["tool"], result["call_id"], result["state"]) == ("read", "r1", "finished")
    assert returned["returned_bytes"] == len("read it")
    measured = returned["context_observation"]["aggregate"]
    assert measured["used_tokens"] > 0
    assert measured["context_tokens"] > measured["used_tokens"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["provider", "stall", "folder"])
async def test_a_failed_worker_answers_its_parent_and_the_run_goes_on(tmp_path, failure):
    """F247 / A-090: a sub-agent that failed ended its parent's whole run ("Run ended: error").
    It answers its parent with what failed and the run goes on; the failure is journaled with
    the work the worker had done, and what it had spent is receipted."""
    from pydantic_ai import ModelHTTPError

    from harness.openrouter_runtime import ModelStalled
    from harness.toolset_runtime import LazyStandardToolset
    from tests.test_agent_runtime import RecordingSpend

    def worker(messages, info):
        if failure == "stall":
            raise ModelStalled("openai/gpt-4.1-mini", quiet_seconds=60, waited_seconds=60)
        if isinstance(messages[-1].parts[-1], ToolReturnPart):
            raise ModelHTTPError(
                500, "openai/gpt-4.1-mini", {"error": {"message": "Upstream fell"}}
            )
        return ModelResponse([ToolCallPart("ls", {"path": "."}, tool_call_id="look")])

    deps = context()
    if failure == "folder":  # the folder the parent stands in is gone when the worker starts
        project = tmp_path / "project"
        project.mkdir()
        deps = context(
            toolset=LazyStandardToolset(
                cwd=project, workspace_root=project, agent_id="agent-1", machine_id="machine-1"
            )
        )
        project.rmdir()
    parent_returns, spend = [], RecordingSpend()
    model = FunctionModel(function=worker, stream_function=_delegating_parent(parent_returns))
    emit, rows, _snapshot = await _delegate_turn(tmp_path, model, deps=deps, spend=spend)

    what = {
        "provider": "the provider refused its request: Upstream fell",
        "stall": "openai/gpt-4.1-mini stopped answering: nothing arrived for 1 min",
        "folder": "No such file or directory",
    }[failure]
    (told,) = parent_returns
    assert told.outcome == "failed"
    assert told.content.startswith("The sub-agent failed and returned nothing. What failed: ")
    assert what in told.content
    assert told.content.endswith("Its work so far is kept in the journal.")
    (record,) = [row for row in rows if row["record_type"].startswith("worker")]
    assert record["record_type"] == "worker_failure" and what in record["result"]
    # A-093 announces the start and steps; the ending is still the one failure event.
    (event,) = [
        event for event in emit.events if event["event_kind"] in {"worker_return", "worker_failed"}
    ]
    assert event["event_kind"] == "worker_failed" and event["reason"] == record["result"]
    worker_receipts = [
        event
        for request in spend.requests
        for event in request.events
        if event.origin_agent != "agent-1"
    ]
    if failure == "provider":  # one answered request before the provider fell
        assert [part["part_kind"] for part in record["history"][-1]["parts"]] == ["tool-return"]
        assert worker_receipts and {e.origin_agent for e in worker_receipts} == {
            f"agent-1/{record['worker_id']}"
        }
    else:
        assert not worker_receipts


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", ["cancel", "limit"])
async def test_an_owners_stop_inside_a_worker_still_ends_the_run(tmp_path, stop):
    """A-090: only a worker's own failure is answered. A cancel, and the run's request limit
    reached inside the worker, end the run as before; neither is journaled as a failure."""
    at_work = asyncio.Event()

    async def worker(messages, info):
        if stop == "cancel":
            at_work.set()
            await asyncio.sleep(60)
        return ModelResponse(
            [ToolCallPart("ls", {"path": "."}, tool_call_id=f"ls-{len(messages)}")]
        )

    model = FunctionModel(function=worker, stream_function=_delegating_parent([]))
    emit, rows, _snapshot = await _delegate_turn(
        tmp_path,
        model,
        ends="cancelled" if stop == "cancel" else "budget_exceeded",
        stop=at_work if stop == "cancel" else None,
        run_request_limit=4,
    )
    assert not [row for row in rows if row["record_type"].startswith("worker")]
    assert not [
        event for event in emit.events if event["event_kind"] in {"worker_return", "worker_failed"}
    ]


def _last_prompt(messages):
    return next(
        part.content
        for message in reversed(messages)
        if isinstance(message, ModelRequest)
        for part in message.parts
        if isinstance(part, UserPromptPart)
    )


@pytest.mark.asyncio
async def test_large_worker_return_is_sent_back_twice_then_cut_with_a_head(tmp_path):
    """SPEC D.2 153 / FL-198: a return over its share is told the exact shorten-by, twice,
    then delivered as an error with a brief head; every full return stays in the journal."""
    full_return = "worker evidence " * 6000
    parent_returns = []
    worker_prompts = []

    def worker(messages, info):
        assert not {"save_memory", "search_memory", "edit_memory"} & {
            tool.name for tool in info.function_tools
        }
        worker_prompts.append(_last_prompt(messages))
        return ModelResponse([TextPart(full_return)])

    model = FunctionModel(function=worker, stream_function=_delegating_parent(parent_returns))
    emit, rows, snapshot = await _delegate_turn(tmp_path, model)

    share = snapshot.shares[snapshot.selected_thread_id]
    assert (share.percent, share.limit_tokens, share.tokens) == (10.0, 1600, 160)
    size = cl100k_token_count(full_return)
    expected_d = shorten_by(size, share, thread_id="t", agent_id="a")
    assert expected_d == size - 160 + cl100k_token_count(
        cut_notice(snapshot.cuts[-1], "", journaled=True)
    )
    assert [cut.action for cut in snapshot.cuts] == ["send_back", "send_back", "cut"]
    assert [cut.shorten_by for cut in snapshot.cuts] == [expected_d, expected_d, None]
    assert len(worker_prompts) == 3
    assert worker_prompts[1] == worker_prompts[2] == send_back_instruction(snapshot.cuts[0])
    assert f"shortened by exactly {expected_d:,} tokens" in worker_prompts[1]

    assert len(parent_returns) == 1
    delivered = parent_returns[0].content
    assert delivered.startswith(
        f"Not delivered for its size: this sub-agent return is {size:,} tokens; its share is "
        "160 tokens "
        "(10% of the 1,600-token compaction limit). The full text is in the conversation "
        "journal.\nHead:\n"
    )
    assert delivered.endswith("\n[the rest was not delivered for its size]")
    assert cl100k_token_count(delivered) < 160
    assert not any(event["event_kind"].startswith("compaction") for event in emit.events)
    worker_event = next(event for event in emit.events if event["event_kind"] == "worker_return")
    assert (worker_event["capped"], worker_event["send_backs"]) == (True, 2)
    assert [event["action"] for event in emit.events if event["event_kind"] == "context_cut"] == [
        "send_back",
        "send_back",
        "cut",
    ]
    assert [row["result"] for row in rows if row["record_type"] == "worker_return"] == [
        full_return
    ] * 3
    cuts = [row for row in rows if row["record_type"] == "return_cut"]
    assert [row["cut"]["action"] for row in cuts] == ["send_back", "send_back", "cut"]
    assert all(row["result"] == full_return for row in cuts)


@pytest.mark.asyncio
async def test_worker_that_shortens_on_request_is_delivered_whole(tmp_path):
    """SPEC D.2 153 / FL-198: one send-back, a compliant return under the share, delivered
    untouched — worker bulk never forces the main thread to compact."""
    full_return = "worker evidence " * 6000
    parent_returns = []

    def worker(messages, info):
        if _last_prompt(messages).startswith("Your return is"):
            return ModelResponse([TextPart("Short evidence.")])
        return ModelResponse([TextPart(full_return)])

    model = FunctionModel(function=worker, stream_function=_delegating_parent(parent_returns))
    emit, rows, snapshot = await _delegate_turn(tmp_path, model)

    assert parent_returns[0].content == "Short evidence."
    assert [cut.action for cut in snapshot.cuts] == ["send_back"]
    worker_event = next(event for event in emit.events if event["event_kind"] == "worker_return")
    assert (worker_event["capped"], worker_event["send_backs"]) == (False, 1)
    assert [row["result"] for row in rows if row["record_type"] == "worker_return"] == [
        full_return,
        "Short evidence.",
    ]


@pytest.mark.asyncio
async def test_sender_picks_a_share_inside_the_system_bounds(tmp_path):
    """SPEC D.2 153 / FL-198: the delegating agent chooses the share per call and the
    system bounds clamp it, so no sender can exceed the compaction protection."""
    parent_returns = []

    def worker(messages, info):
        return ModelResponse([TextPart("worker evidence " * 6000)])

    model = FunctionModel(
        function=worker,
        stream_function=_delegating_parent(
            parent_returns, json_args='{"task":"Report evidence","share_percent":90}'
        ),
    )
    _, _, snapshot = await _delegate_turn(tmp_path, model)
    assert snapshot.bounds.max_percent == 25.0
    assert {(cut.share.percent, cut.share.tokens) for cut in snapshot.cuts} == {(25.0, 400)}


@pytest.mark.asyncio
async def test_query_result_over_its_share_is_refused_with_a_brief_head():
    """SPEC D.2 153 / FL-198: a tool result over the share is not delivered; the agent gets
    the error and the library's head, and the full text goes to the journal through record_cut."""
    seen = []

    def model(messages, info):
        returned = [
            part
            for message in messages
            if isinstance(message, ModelRequest)
            for part in message.parts
            if isinstance(part, ToolReturnPart)
        ]
        if returned:
            seen.extend(returned)
            return ModelResponse([TextPart("done")])
        return ModelResponse([ToolCallPart(tool_name="probe", args={}, tool_call_id="c1")])

    def probe() -> str:
        return "page text " * 2000

    recorded = []

    async def record(cut, text):
        recorded.append((cut, text))

    share = HarnessAgent(settings()).return_share_bounds.share(1600)
    deps = replace(context(), return_share=share, record_cut=record)
    agent = HarnessAgent(settings(), model=FunctionModel(function=model))
    await agent.chat_agent.run(
        "go", deps=deps, capabilities=[Capability(id="probe", tools=[Tool(probe)])]
    )
    assert seen[0].content == cut_notice(recorded[0][0], "page text " * 2000, journaled=True)
    assert seen[0].content.startswith(
        "Not delivered for its size: this result is 4,001 tokens; its share is 160 tokens "
        "(10% of the 1,600-token compaction limit). The full text is in the conversation "
        "journal.\nHead:\npage text page text"
    )
    assert seen[0].content.endswith("\n[the rest was not delivered for its size]")
    assert (recorded[0][0].kind, recorded[0][0].source, recorded[0][1]) == (
        "query",
        "probe",
        "page text " * 2000,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_admission", [False, True])
async def test_failure_keeps_the_correct_history_before_or_after_admission(
    tmp_path, fail_admission
):
    """SPEC D.2 101: queue failure keeps history; later failure retains admitted compaction."""

    def extract(messages, info):
        return ModelResponse(
            [
                TextPart(
                    json.dumps(
                        {
                            "working_summary": "The notebook is nearly done.",
                            "open_loops": [],
                            "candidates": [],
                        }
                    )
                )
            ]
        )

    async def fail(messages, info):
        yield "The partial answer."
        raise RuntimeError("provider stopped")

    class Palace:
        async def create_extraction(self, request):
            if fail_admission:
                raise RuntimeError("queue unavailable")
            return ExtractionResponse(cards=[], duplicate_count=0)

        async def notify_compaction(self, event_uid, thread_id, *, record=None):
            pass

    model = FunctionModel(function=extract, stream_function=fail)
    agent = HarnessAgent(settings(), model=model)
    deps = context()
    journal = TranscriptJournal(tmp_path / "journal")
    journal.append_thread_context(str(deps.thread_id), "project-1")
    service = ExtractionService(
        journal=journal,
        agent=agent,
        spine=Palace(),
        principal_id="principal-1",
        machine_id="machine-1",
    )
    runner = PydanticAITurnRunner(agent, lambda _: deps, extraction=service)
    history = tuple(
        message
        for i in range(8)
        for message in (
            ModelRequest([UserPromptPart(f"Page {i}")]),
            ModelResponse([TextPart("old details " * 200)]),
        )
    )
    emit = RecordingEmitter()
    outcome = await runner.run(
        thread_id=str(deps.thread_id),
        prompt="Continue.",
        message_history=history,
        emit=emit,
        model_resolution=ThreadModelResolution(
            model=settings().chat_model, context_tokens=1000, policy="pinned"
        ),
    )
    assert outcome.stop_reason.value == "error"
    checkpoint = journal.hydrate_threads()[0].compaction_histories.get(emit.run_id)
    if fail_admission:
        assert checkpoint is None
        assert all(message in outcome.message_history for message in history)
        assert "Continue." in str(outcome.message_history)
    else:
        assert checkpoint is not None
        assert len(outcome.message_history) < len(history)
        assert "History before this point" in str(outcome.message_history)


@pytest.mark.asyncio
async def test_policy_commands_survive_restart_and_manual_compaction_bypasses_fill(tmp_path):
    """SPEC D.2 153: manual controls are per-thread durable and work below the automatic line."""

    with pytest.raises(ValueError, match="Unknown compaction control"):
        _configure_compaction(CompactionPolicy(), "unsupported setting")
    # Owner 2026-10-07: summarize and the default are one strategy under one name.
    with pytest.raises(ValueError):
        _configure_compaction(CompactionPolicy(), "strategy summarize")
    legacy = TranscriptJournal(tmp_path / "legacy")
    legacy.append_compaction_policy("thread-1", {"strategy": "summarize"})
    assert legacy.compaction_policy("thread-1") == {"strategy": "memories-then-drop"}

    def extract(messages, info):
        return ModelResponse(
            [
                TextPart(
                    json.dumps(
                        {
                            "working_summary": "Continue the notebook.",
                            "open_loops": [],
                            "candidates": [],
                        }
                    )
                )
            ]
        )

    class Palace:
        async def create_extraction(self, request):
            return ExtractionResponse(cards=[], duplicate_count=0)

        async def notify_compaction(self, event_uid, thread_id, *, record=None):
            pass

    agent = HarnessAgent(settings(), model=FunctionModel(function=extract))
    deps = context()
    journal = TranscriptJournal(tmp_path / "journal")
    journal.append_thread_context(str(deps.thread_id), "project-1")
    service = ExtractionService(
        journal=journal,
        agent=agent,
        spine=Palace(),
        principal_id="principal-1",
        machine_id="machine-1",
    )
    for command in (
        "/compact policy cost 0.45",
        "/compact keep 30%",
        "/compact strategy human-and-final-only",
    ):
        runner = PydanticAITurnRunner(agent, lambda _: deps, extraction=service)
        outcome = await runner.run(
            thread_id=str(deps.thread_id),
            prompt=command,
            message_history=(),
            emit=RecordingEmitter(),
        )
        assert outcome.stop_reason.value == "end_turn"
        assert outcome.model_visible is False
    restored = TranscriptJournal(tmp_path / "journal").compaction_policy(str(deps.thread_id))
    assert restored["policy"] == "cost"
    assert restored["fraction"] == 0.45
    assert restored["strategy"] == "human-and-final-only"
    # v2.133: the kept share of the conversation is the owner's setting, 20% unless changed.
    assert restored["keep"] == 0.3 and CompactionPolicy().keep == 0.2
    history = (
        ModelRequest([UserPromptPart("First")]),
        ModelResponse([TextPart("Old answer")]),
        ModelRequest([UserPromptPart("Second")]),
        ModelResponse([TextPart("Final answer")]),
    )
    outcome = await runner.run(
        thread_id=str(deps.thread_id),
        prompt="/compact",
        message_history=history,
        emit=RecordingEmitter(),
    )
    assert outcome.stop_reason.value == "end_turn", outcome.error_message
    assert "Old answer" not in str(outcome.message_history)
    assert "Final answer" in str(outcome.message_history)
    repeated = await runner.run(
        thread_id=str(deps.thread_id),
        prompt="/compact",
        message_history=outcome.message_history,
        emit=RecordingEmitter(),
    )
    assert repeated.assistant_text == "No older context to compact yet."


@pytest.mark.asyncio
async def test_plan_compaction_keeps_history_until_answer_after_restart(tmp_path):
    """SPEC D.2 177 / PLAN M6CP: model clarification cannot drop a plan before its answer."""
    from harness.pydantic_harness_adapter import MemoryCompaction, PlanCompactionQuestions

    class Agent:
        async def compaction_questions(self, *args, **kwargs):
            return ["Which decision must survive?", "What remains open?"]

    class Palace:
        async def notify_compaction(self, *args, **kwargs):
            pass

    class Service:
        _agent, _spine, _machine_id = Agent(), Palace(), "studio"

        async def triage(self, thread_id, transcript, **kwargs):
            assert "Keep the copper notebook" in transcript
            from harness.extraction import ThreadEndResult

            return ThreadEndResult(thread_id, "", "Keep the copper notebook.", [], [], 0, False)

    deps = context()
    service = Service()
    service._journal = TranscriptJournal(tmp_path)
    history = [
        ModelRequest([UserPromptPart("Plan the notebook.")]),
        ModelResponse([TextPart("copper " * 1000)]),
        ModelRequest([UserPromptPart("Continue the plan.")]),
    ]
    compaction = MemoryCompaction(service, RecordingEmitter(), policy=CompactionPolicy(plan=True))
    from pydantic_ai.usage import RunUsage

    with pytest.raises(PlanCompactionQuestions):
        await compaction.manual(
            history, model=FunctionModel(function=lambda *_: None), deps=deps, usage=RunUsage()
        )
    assert not compaction.completed
    assert compaction.original_history == history
    service._journal = TranscriptJournal(tmp_path)
    pending = service._journal.plan_compaction(str(deps.thread_id))
    assert pending["status"] == "waiting" and len(pending["questions"]) == 2
    service._journal.append_plan_compaction(
        str(deps.thread_id),
        status="answered",
        questions=pending["questions"],
        answer="Keep the copper notebook",
    )
    resumed = MemoryCompaction(service, RecordingEmitter(), policy=CompactionPolicy(plan=True))
    await resumed.manual(
        history, model=FunctionModel(function=lambda *_: None), deps=deps, usage=RunUsage()
    )
    assert resumed.completed
    assert service._journal.plan_compaction(str(deps.thread_id))["status"] == "completed"
    record = service._journal.compaction_records(str(deps.thread_id))[-1]
    assert record["plan_clarification"]["answer"] == "Keep the copper notebook"


@pytest.mark.asyncio
async def test_compaction_memories_are_born_in_the_folders_their_facts_were_worked(tmp_path):
    """ADR-010 (SD-072): at compaction each memory carries the folder the agent stood in for
    the messages it came from — read from each request's workspace context, or a restored
    turn's stamp — never the one folder the thread happens to be in at compaction time."""
    import re

    from harness.progressive_prompt import render_workspace_context
    from harness.spine_client import SearchResponse
    from harness.toolset import AgentLocation

    root = tmp_path / "repo"
    web, docs, lib = root / "web", root / "docs", root / "lib"
    for folder in (web, docs, lib):
        folder.mkdir(parents=True)

    def standing_in(folder):
        return render_workspace_context(
            AgentLocation("agent-1", "machine-1", "session-1", root, folder, False)
        )

    def summarize(messages, info):
        prompt = messages[-1].parts[-1].content
        if prompt.startswith("Candidate:"):
            return ModelResponse(parts=[TextPart('{"verdict": "new", "target_ids": []}')])

        def fact(label, said):
            source = re.search(r"\[(m\d+)\]\nUser: " + said, prompt).group(1)
            keywords = ["build", label.lower()]
            return {"label": label, "body": said, "kind": "fact", "keywords": keywords,
                    "source_message_ids": [source]}  # fmt: skip

        draft = {
            "working_summary": "## Intent\nFinish the notebook.",
            "open_loops": [],
            "candidates": [
                fact("Lib", "The lib uses cffi."),
                fact("Web", "The web build uses Vite."),
                fact("Docs", "The docs build uses mkdocs."),
            ],
        }
        return ModelResponse(parts=[TextPart(json.dumps(draft))])

    async def answer(messages, info):
        yield "Noted."

    class Palace:
        def __init__(self):
            self.requests = []

        async def notify_compaction(self, event_uid, thread_id, *, record=None):
            pass

        async def search(self, request):
            return SearchResponse(results=[])

        async def create_extraction(self, request):
            self.requests.append(request)
            return ExtractionResponse(
                cards=[],
                duplicate_count=0,
                outcomes=[
                    {"candidate_id": key, "status": "refused", "reason": "fixture refusal"}
                    for key in request.candidate_ids
                ],
            )

    model = FunctionModel(function=summarize, stream_function=answer)
    agent = HarnessAgent(settings(), model=model)
    deps = context()
    journal = TranscriptJournal(tmp_path / "journal")
    journal.append_thread_context(
        str(deps.thread_id), str(root), workspace_root=str(root), current_location=str(root)
    )
    palace = Palace()
    service = ExtractionService(
        journal=journal, agent=agent, spine=palace, principal_id="p", machine_id="m"
    )
    runner = PydanticAITurnRunner(agent, lambda _: deps, extraction=service)
    filler = " old detail" * 100
    history = (
        # A turn restored after a restart carries its journal stamp, not instructions.
        ModelRequest(
            [UserPromptPart("The lib uses cffi." + filler)], metadata={"location": str(lib)}
        ),
        ModelResponse([TextPart("Noted.")]),
        ModelRequest(
            [UserPromptPart("The web build uses Vite." + filler)], instructions=standing_in(web)
        ),
        ModelResponse([TextPart("Noted.")]),
        ModelRequest(
            [UserPromptPart("The docs build uses mkdocs." + filler)], instructions=standing_in(docs)
        ),
        ModelResponse([TextPart("Noted.")]),
        *(
            message
            for i in range(10)
            for message in (
                ModelRequest([UserPromptPart(f"Page {i}:" + filler)]),
                ModelResponse([TextPart("Page checked.")]),
            )
        ),
    )
    outcome = await runner.run(
        thread_id=str(deps.thread_id),
        prompt="Check the final page.",
        message_history=history,
        emit=RecordingEmitter(),
        model_resolution=ThreadModelResolution(
            model=settings().chat_model, context_tokens=2000, policy="pinned"
        ),
    )

    assert outcome.stop_reason.value == "end_turn", outcome.error_message
    assert [
        (request.origin_location, [candidate.label for candidate in request.candidates])
        for request in palace.requests
    ] == [(str(lib), ["Lib"]), (str(web), ["Web"]), (str(docs), ["Docs"])]
