import os
import shutil
import subprocess

import pytest
from pydantic import ValidationError

from harness import daemon
from harness.checkpoints import CheckpointSkipped, WorkspaceCheckpoints
from harness.config import HarnessSettings


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["add", "commit"])
async def test_stopped_capture_cannot_poison_restore_or_next_capture(tmp_path, monkeypatch, phase):
    """ADR-016: even a hard-killed Git writer must leave earlier and future rewinds usable."""
    work = tmp_path / "project"
    work.mkdir()
    path = str(work)
    note = work / "note"
    note.write_text("original")
    store = WorkspaceCheckpoints(tmp_path / "shadow", timeout_seconds=10)
    good, _ = await store.capture(path, "good")
    note.write_text("changed")
    (work / "build").write_text("temporary")
    git = shutil.which("git")
    wrapper = tmp_path / "git"
    shadow = store._directory(path)
    hold_lock = f'    touch "${{GIT_INDEX_FILE:-{shadow}/index}}.lock"\n' if phase == "add" else ""
    wrapper.write_text(
        f'#!/bin/sh\nfor arg do\n  if [ "$arg" = "{phase}" ]; then\n'
        + '    trap "" TERM\n'
        + hold_lock
        + f'    touch "{tmp_path}/paused"\n    exec sleep 10\n  fi\ndone\nexec "{git}" "$@"\n'
    )
    wrapper.chmod(0o755)
    with monkeypatch.context() as patch:
        patch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
        patch.setattr(store, "timeout_seconds", 1.0)
        with pytest.raises(CheckpointSkipped, match="time limit"):
            await store.capture(path, "interrupted")
    assert (tmp_path / "paused").exists()
    (work / ".gitignore").write_text("build\n")
    if phase == "commit":
        new, _ = await store.capture(path, "after stop")
        assert "build" not in store._git(path, "ls-tree", "--name-only", new).splitlines()
    store.restore(path, good)
    assert note.read_text() == "original"
    assert (await store.capture(path, "next"))[0]


@pytest.mark.asyncio
async def test_other_git_lock_is_preserved(tmp_path):
    """ADR-016: recovering a capture cannot unlink a lock belonging to another Git writer."""
    work = tmp_path / "project"
    work.mkdir()
    store = WorkspaceCheckpoints(tmp_path / "shadow")
    good, _ = await store.capture(str(work), "good")
    lock = store._directory(str(work)) / "index.lock"
    lock.write_text("another writer")
    store.restore(str(work), good)
    assert lock.read_text() == "another writer"


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["count", "alias", "repository", "bytes"])
async def test_folder_limits_identify_the_folder_once(tmp_path, case):
    """ADR-016: a folder limit gives a readable reason once even across aliases and restarts."""
    name = os.fsdecode(b"project-\xff") if case == "bytes" else "project"
    work = tmp_path / name
    try:
        work.mkdir()
    except OSError as exc:
        if case == "bytes":
            pytest.skip(f"filesystem cannot create a non-UTF-8 directory: {exc}")
        raise
    if case == "repository":
        subprocess.run(["git", "init", "-q", tmp_path], check=True)
    for i in range(3):
        (work / str(i)).write_bytes(b"abc")
    store = WorkspaceCheckpoints(tmp_path / "shadow", max_bytes=100 if case == "count" else 1)
    store.max_files = 2
    with pytest.raises(CheckpointSkipped) as first:
        await store.capture(str(work), "first")
    reason = str(first.value)
    reason.encode("utf-8", errors="strict")
    if case == "repository":
        assert reason.startswith("the workspace ")
    else:
        assert ("project-\\xff" if case == "bytes" else str(work)) in reason
    if case == "count":
        assert "file-count limit" in reason
    alias = tmp_path / "alias"
    alias.symlink_to(work, target_is_directory=True)
    with pytest.raises(CheckpointSkipped, match="^the workspace "):
        await store.capture(str(alias) + "/", "second")


def test_checkpoint_limits_reach_the_daemon(tmp_path, monkeypatch):
    """ADR-016: configuration must reject unusable limits and bound the daemon's own store."""
    for field, bad in [
        ("checkpoint_max_bytes", 0),
        ("checkpoint_timeout_seconds", -1),
        ("checkpoint_timeout_seconds", float("inf")),
        ("checkpoint_max_files", 0),
    ]:
        with pytest.raises(ValidationError):
            HarnessSettings(_env_file=None, **{field: bad})
    for name, value in [("MAX_BYTES", "151"), ("TIMEOUT_SECONDS", "0.75"), ("MAX_FILES", "17")]:
        monkeypatch.setenv("CHECKPOINT_" + name, value)
    settings = HarnessSettings(
        _env_file=None,
        osimos_home=tmp_path,
        spine_token="local-fixture",
        chat_model="local:recorded",
    )
    captured = {}

    class Composed(Exception):
        pass

    def observe(*args, **kwargs):
        captured.update(kwargs)
        raise Composed

    monkeypatch.setattr(daemon, "create_app", observe)
    with pytest.raises(Composed):
        daemon.create_dev_app(settings=settings)
    store = captured["run_loop"]._checkpoints
    assert (store.max_bytes, store.timeout_seconds, store.max_files) == (151, 0.75, 17)
