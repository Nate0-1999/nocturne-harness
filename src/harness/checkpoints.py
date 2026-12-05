"""ADR-016: a shadow git directory over the workspace, outside its real history."""

import asyncio
import hashlib
import os
import signal
import subprocess
import sys
from contextlib import suppress
from pathlib import Path

DEFAULT_MAX_BYTES = 64 * 1024 * 1024
DEFAULT_TIMEOUT_SECONDS = 2.0


class CheckpointSkipped(Exception):
    """A turn can proceed without a rewind point."""


class WorkspaceCheckpoints:
    def __init__(
        self,
        root: Path,
        max_bytes: int = DEFAULT_MAX_BYTES,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        self.root = root
        self.max_bytes = max_bytes
        self.timeout_seconds = timeout_seconds

    def _directory(self, workspace: str) -> Path:
        return self.root / hashlib.sha256(os.fsencode(workspace)).hexdigest()

    def _git(self, workspace: str, *arguments: str) -> str:
        result = subprocess.run(
            [
                "git",
                f"--git-dir={self._directory(workspace)}",
                f"--work-tree={workspace}",
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "commit.gpgsign=false",
                "-c",
                "gc.auto=0",
                "-c",
                "user.name=Osimos checkpoints",
                "-c",
                "user.email=checkpoint@localhost",
                *arguments,
            ],
            cwd=workspace,
            capture_output=True,
            check=True,
        )
        return os.fsdecode(result.stdout).removesuffix("\n")

    async def capture(self, workspace: str, message: str) -> tuple[str, str | None]:
        """One deadline covers enumeration, filesystem reads, Git and its clean filters."""
        child = await asyncio.create_subprocess_exec(
            sys.executable,
            "-IS",
            __file__,
            str(self.root),
            workspace,
            message,
            str(self.max_bytes),
            stdout=subprocess.PIPE,
            start_new_session=True,
        )
        try:
            stdout, _ = await asyncio.wait_for(child.communicate(), self.timeout_seconds)
        except (TimeoutError, asyncio.CancelledError) as exc:
            # Git handles TERM by releasing its index lock. Include any filter descendants.
            for sig in (signal.SIGTERM, signal.SIGKILL):
                try:
                    os.killpg(child.pid, sig)
                except ProcessLookupError:
                    break
                if sig == signal.SIGTERM:
                    await asyncio.sleep(0.05)
            # A filesystem stalled in the kernel must not hold the turn during reaping.
            with suppress(TimeoutError):
                await asyncio.wait_for(child.wait(), 0.1)
            if isinstance(exc, asyncio.CancelledError):
                raise
            raise CheckpointSkipped(
                f"the {self.timeout_seconds:g}-second time limit expired."
            ) from exc
        if child.returncode == 2 and stdout:
            raise CheckpointSkipped(os.fsdecode(stdout).strip())
        if child.returncode or not stdout.strip():
            raise CheckpointSkipped("Git could not save the workspace.")
        commit, _, head = stdout.decode().strip().partition(" ")
        return commit, head or None

    def _check_size(self, workspace: str) -> None:
        paths = self._git(workspace, "ls-files", "-zco", "--exclude-standard")
        size = 0
        for path in paths.split("\0"):
            if not path:
                continue
            try:
                size += os.lstat(os.path.join(workspace, path)).st_size
            except (FileNotFoundError, NotADirectoryError):
                continue  # A tracked deletion has no bytes to stage.
            if size > self.max_bytes:
                break
        else:
            return
        folder = "the workspace"
        if not (Path(workspace) / ".git").exists():
            with suppress(FileExistsError):
                (self._directory(workspace) / "size-warning").touch(exist_ok=False)
                folder = " ".join(workspace.splitlines())
        raise CheckpointSkipped(f"{folder} exceeds the checkpoint size limit.")

    def _snapshot(self, workspace: str, message: str, *, bounded: bool = False) -> str:
        """Preserve nonignored file state without moving the real repo's HEAD or index."""
        self.root.mkdir(parents=True, exist_ok=True)
        self._git(workspace, "init", "--quiet")
        if bounded:
            self._check_size(workspace)
        self._git(workspace, "add", "--all", "--", ".")
        self._git(workspace, "commit", "--quiet", "--allow-empty", "-m", message)
        return self._git(workspace, "rev-parse", "HEAD")

    def restore(self, workspace: str, checkpoint: str) -> str:
        """Retain the abandoned file state before restoring the selected turn."""
        abandoned = self._snapshot(workspace, "Before rewind")
        self._git(workspace, "read-tree", "--reset", "-u", checkpoint)
        return abandoned

    @staticmethod
    def repository_head(workspace: str) -> str | None:
        """M3W6B-49: the real repository's HEAD, so a rewind can name commits it leaves in place."""
        result = subprocess.run(
            ["git", "-C", workspace, "rev-parse", "--verify", "--quiet", "HEAD"],
            capture_output=True,
            text=True,
        )
        return result.stdout.strip() or None if result.returncode == 0 else None

    @staticmethod
    def commits_since(workspace: str, head: str) -> list[str]:
        """The real repository's commits after `head`, newest first, as `<short sha> <subject>`."""
        result = subprocess.run(
            ["git", "-C", workspace, "log", "--format=%h %s", f"{head}..HEAD"],
            capture_output=True,
            text=True,
        )
        return result.stdout.splitlines() if result.returncode == 0 else []


if __name__ == "__main__":
    root, workspace, message, limit = sys.argv[1:]
    store = WorkspaceCheckpoints(Path(root), int(limit))
    try:
        commit = store._snapshot(workspace, message, bounded=True)
        print(commit, store.repository_head(workspace) or "")
    except CheckpointSkipped as exc:
        print(exc)
        sys.exit(2)
