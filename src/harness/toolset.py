"""Harness-owned boundary for the adopted standard coding toolset."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol

from harness.envelope import generate_ulid

if TYPE_CHECKING:
    from harness.bundle import SealedTools


class ToolsetError(RuntimeError):
    """The adopted toolset could not satisfy the Harness-owned contract."""


class WorkspaceBoundaryError(ValueError):
    """A refusal by an existing owner-file, credential, or remote-state wall. [ADR-015]"""

    def __init__(self, message: str, wall: str, target: Path | None = None) -> None:
        super().__init__(message)
        self.wall = wall
        self.target = target  # F198: the folder a workspace card would let the agent write


class PermissionJudge:
    """Apply the trusted ADR-015 boundary list; never let model text widen a grant."""

    @staticmethod
    def needs_owner(wall: str) -> bool:
        if wall == "location":
            return False  # Moving within the workspace already has authority.
        if wall in {"workspace", "credentials", "remote"}:
            return True
        raise ValueError(f"Unknown workspace wall: {wall}")


@dataclass(slots=True)
class Crossings:
    """What the owner let this thread cross from a boundary card, for the current request
    (Allow once) or for every request in the thread (Allow for this thread): a wall
    ("remote", "credentials") or one outside folder the agent may write. [ADR-015, F198]"""

    turn: set[str] = field(default_factory=set)
    thread: set[str] = field(default_factory=set)
    journaled: Callable[[], set[str]] | None = None
    # A-084: a saved job's bundle tools; running one is the owner's code, not a crossing.
    tools: SealedTools | None = None

    @staticmethod
    def entry(wall: str, folder: Path | None = None) -> str:
        return f"workspace:{folder}" if wall == "workspace" and folder is not None else wall

    def entries(self) -> set[str]:
        return self.turn | self.thread | (self.journaled() if self.journaled else set())

    def allowed(self, wall: str) -> bool:
        return wall in self.entries()

    def folders(self) -> tuple[Path, ...]:
        return tuple(
            Path(entry.removeprefix("workspace:"))
            for entry in sorted(self.entries())
            if entry.startswith("workspace:")
        )

    def writable(self, path: Path) -> bool:
        return any(path == folder or path.is_relative_to(folder) for folder in self.folders())


@dataclass(frozen=True, slots=True)
class AgentLocation:
    """The one current place from which an agent's file tools may act."""

    agent_id: str
    machine_id: str
    session_id: str
    workspace_root: Path
    cwd: Path
    fence_reads: bool


@dataclass(frozen=True, slots=True)
class PresenceEvent:
    """One ADR-006-compatible observation emitted by the location adapter."""

    agent_id: str
    machine_id: str
    session_id: str
    event: Literal["spawn", "cwd_change", "read", "write", "idle", "exit"]
    path: Path
    ts: datetime


type PresenceSink = Callable[[PresenceEvent], None]


type ToolName = Literal[
    "read",
    "edit",
    "write",
    "grep",
    "find",
    "ls",
    "bash",
    "start_shell",
    "read_shell",
    "stop_shell",
    "move",
    "navigate",
    "click",
    "type",
    "read_page",
    "screenshot",
]


@dataclass(frozen=True, slots=True)
class ToolExecutionResult:
    """One bounded result returned by the adopted tool implementation."""

    tool_name: ToolName
    content: str
    success: bool
    image: bytes | None = None
    media_type: str | None = None
    boundary: str | None = None
    boundary_target: Path | None = None


class StandardToolset(Protocol):
    """Nocturne's current toolset seam; extend only when a packet first uses more."""

    def location(self) -> AgentLocation: ...

    def presence_events(self) -> tuple[PresenceEvent, ...]: ...

    async def move(self, path: Path) -> AgentLocation: ...

    async def execute(
        self,
        tool_name: ToolName,
        arguments: Mapping[str, object],
    ) -> ToolExecutionResult: ...

    async def close(self) -> None: ...


async def open_standard_toolset(
    *,
    cwd: Path | None = None,
    home: Path | None = None,
    workspace_root: Path | None = None,
    agent_id: str = "harness-agent",
    machine_id: str = "local-machine",
    session_id: str | None = None,
    fence_reads: bool = False,
    presence_sink: PresenceSink | None = None,
    crossings: Crossings | None = None,
) -> StandardToolset:
    """Open the selected standard toolset without leaking its protocol to callers."""

    from harness.pydantic_harness_adapter import PydanticHarnessToolset

    return await PydanticHarnessToolset.open(
        home=home,
        cwd=cwd,
        workspace_root=workspace_root,
        agent_id=agent_id,
        machine_id=machine_id,
        session_id=session_id or generate_ulid(),
        fence_reads=fence_reads,
        presence_sink=presence_sink,
        crossings=crossings,
    )
