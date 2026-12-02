"""M8WA: exercise the manager tools with a scripted model and real request journal."""

import asyncio
import inspect
from types import SimpleNamespace

import pytest

from harness import swarm
from harness.transcript import TranscriptJournal


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "before_skill",
        "second_plan",
        "dependency",
        "write",
        "duplicate_id",
        "unknown",
        "already_sent",
        "different_step",
        "unreturned",
        "twice",
        "no_evidence",
        "empty_failure",
        "failed_check",
        "both_failed_then_plan",
        "mixed_checks_then_plan",
        "failed_then_delegate",
        "missing_check",
        "success",
    ],
)
async def test_manager_accepts_only_two_independently_checked_returns(tmp_path, monkeypatch, case):
    """A-090: a manager cannot deliver work outside the approved cut or without both checks."""
    request = swarm.SwarmRequest(
        {"thread_id": "t", "run_id": "r", "request": {"sender": "local"}},
        TranscriptJournal(tmp_path),
    )
    first = swarm.Piece(
        id="a",
        brief="Rehearsal source",
        private_check="secret rehearsal criterion",
        waits_on=[],
        may_write=[],
    )
    second = swarm.Piece(
        id="b",
        brief="Guide source",
        private_check="secret guide criterion",
        waits_on=[],
        may_write=[],
    )
    sent = []

    async def worker(brief, *, worker_id):
        sent.append((worker_id, brief))
        return "" if case == "empty_failure" else "evidence"

    class Model:
        def __init__(self, *, tools, **kwargs):
            self.tools = {tool.__name__: tool for tool in tools}

        async def run(self, prompt, **kwargs):
            async def call(name, *args):
                value = self.tools[name](*args)
                return await value if inspect.isawaitable(value) else value

            if case != "before_skill":
                await call("choose_skill", "enhanced-planning")
            if case == "dependency":
                first.waits_on = ["b"]
            if case == "write":
                first.may_write = ["file"]
            if case == "duplicate_id":
                second.id = "a"
            await call("save_plan", first, second)
            if case == "second_plan":
                await call("save_plan", first, second)
            if case == "unreturned":
                await call("check_piece", "a", True, "proof")
                pytest.fail("The manager accepted a check before dispatch.")
            ctx = SimpleNamespace(run_step=3)
            await call("delegate_task", ctx, "other" if case == "unknown" else "a")
            if case == "different_step":
                ctx.run_step += 1
            await call("delegate_task", ctx, "a" if case == "already_sent" else "b")
            await call(
                "check_piece",
                "a",
                case
                not in {
                    "empty_failure",
                    "failed_check",
                    "both_failed_then_plan",
                    "mixed_checks_then_plan",
                    "failed_then_delegate",
                },
                "" if case == "no_evidence" else "original result",
            )
            if case == "failed_then_delegate":
                await call("delegate_task", ctx, "a")
            if case != "missing_check":
                await call(
                    "check_piece",
                    "a" if case == "twice" else "b",
                    case != "both_failed_then_plan",
                    "second result",
                )
            if case in {"both_failed_then_plan", "mixed_checks_then_plan"}:
                await call("save_plan", first, second)
            return SimpleNamespace(output="joined answer")

    monkeypatch.setattr(swarm, "Agent", Model)
    if case == "success":
        await request.manage("two notes", worker)
        assert request.answer == "joined answer"
        assert [brief for _, brief in sent] == [first.brief, second.brief]
        assert len({key for key, _ in sent}) == 2
    else:
        if case in {"before_skill", "second_plan", "dependency", "write", "duplicate_id"}:
            reason = "independent text-only pieces"
        elif case in {"unknown", "already_sent", "different_step"}:
            reason = "Dispatch both distinct pieces"
        elif case in {"unreturned", "twice", "no_evidence"}:
            reason = "Check each returned piece once"
        elif case in {"empty_failure", "failed_check"}:
            reason = "Failed piece checks"
        elif case == "both_failed_then_plan":
            reason = "^Failed piece checks: a: original result; b: second result$"
        elif case in {"mixed_checks_then_plan", "failed_then_delegate"}:
            reason = "^Failed piece checks: a: original result$"
        else:
            reason = "did not accept both"
        with pytest.raises(ValueError, match=reason):
            await request.manage("two notes", worker)
        assert request.answer is None
    if case in ("empty_failure", "failed_check"):
        import json

        rows = [
            json.loads(s)["edge"]
            for s in request.journal.path_for_thread("t").read_text().splitlines()
        ]
        assert [(e["piece_id"], e["outcome"]) for e in rows if e["kind"] == "check"] == [
            ("a", "failed"),
            ("b", "passed"),
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize("worker_fails", [False, True])
async def test_native_worker_context_and_sibling_cleanup(tmp_path, worker_fails):
    """A-090: each worker gets its brief; its sibling must stop before the manager ends."""
    import json

    from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart
    from pydantic_ai.models.function import FunctionModel
    from test_compaction import _delegate_turn

    from tests.test_agent_runtime import context

    deps = context()
    tid = str(deps.thread_id)
    journal = TranscriptJournal(tmp_path / "journal")
    request = swarm.SwarmRequest(
        {"thread_id": tid, "run_id": "request", "request": {"sender": "owner"}}, journal
    )
    a, b = "rehearsal-public-source", "guide-public-source"
    private = ["manager-only-alpha", "manager-only-beta"]
    pieces = [
        dict(id=id, brief=brief, waits_on=[], may_write=[], private_check=criterion)
        for id, brief, criterion in zip(("a", "b"), (a, b), private, strict=True)
    ]
    started = asyncio.Event()
    stopped = asyncio.Event()
    workers = []

    def tool(name, args, id):
        return ToolCallPart(name, args, tool_call_id=id)

    async def model(messages, info):
        names = {t.name for t in info.function_tools}
        if "choose_skill" not in names:
            assert not names
            history = str(messages)
            assert not any(check in history for check in private)
            assert (a in history) != (b in history)
            workers.append(history)
            if worker_fails:
                if a in history:
                    started.set()
                    try:
                        await asyncio.Event().wait()
                    finally:
                        stopped.set()
                await started.wait()
                raise ValueError("worker failed")
            return ModelResponse([TextPart("checked worker return")])
        called = {p.tool_name for m in messages for p in m.parts if isinstance(p, ToolReturnPart)}
        if "choose_skill" not in called:
            parts = [tool("choose_skill", {"name": "enhanced-planning"}, "choose")]
        elif "save_plan" not in called:
            parts = [tool("save_plan", dict(first=pieces[0], second=pieces[1]), "save")]
        elif "delegate_task" not in called:
            parts = [tool("delegate_task", dict(piece_id=id), "worker-" + id) for id in ("a", "b")]
        elif "check_piece" not in called:
            parts = [
                tool(
                    "check_piece",
                    dict(piece_id=id, passed=True, evidence="reviewed"),
                    "check-" + id,
                )
                for id in ("a", "b")
            ]
        else:
            parts = [TextPart("joined answer")]
        return ModelResponse(parts)

    token = swarm.current.set(request)
    try:
        await asyncio.wait_for(
            _delegate_turn(
                tmp_path,
                FunctionModel(function=model),
                deps=deps,
                ends="error" if worker_fails else "end_turn",
            ),
            10,
        )
    finally:
        swarm.current.reset(token)
    assert len(workers) == 2
    rows = [json.loads(line) for line in journal.path_for_thread(tid).read_text().splitlines()]
    edges = [r["edge"] for r in rows if r["record_type"] == "swarm_action"]
    assert [e["seq"] for e in edges] == list(range(1, len(edges) + 1))
    assert edges[-1]["kind"] == "manager" and edges[-1]["phase"] == "end"
    if worker_fails:
        assert stopped.is_set() and request.answer is None
    else:
        histories = [str(r["history"]) for r in rows if r["record_type"] == "worker_return"]
        assert len(histories) == 2
        for history in histories:
            assert not any(check in history for check in private)
            assert (a in history) != (b in history)
