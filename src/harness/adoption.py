"""Adopt one quiesced legacy home without writing into its tree."""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import shutil
import stat
import subprocess
import tempfile
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlsplit

from harness.lifecycle import _fsync_directory, _wait_for_postgres
from harness.onboarding import (
    _LOCAL_STORAGE_KEYS,
    SPINE_URL,
    NocturneConfig,
    OnboardingError,
    _atomic_write_config,
    _compose_project,
    _load_profile,
    _parse_config,
    _parse_port,
    _parse_postgres_volume,
    _port_available,
    load_config,
    osimos_home,
    selected_home,
)
from harness.spine_client import MemoryGraphQuery, SpineClient, SpineClientError

_RECEIPT = "adoption.json"


def _docker(*args: str, sql: str | None = None) -> str:
    try:
        return subprocess.run(
            ["docker", *args], input=sql, capture_output=True, text=True, check=True, timeout=30
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError) as exc:
        raise OnboardingError("Could not verify the original Palace in Docker.") from exc


def _local_identity(config: NocturneConfig) -> dict:
    project = config.compose_project
    volume = config.active_postgres_volume
    ids = _docker(
        "ps",
        "-aq",
        "--no-trunc",
        "--filter",
        f"label=com.docker.compose.project={project}",
        "--filter",
        "label=com.docker.compose.service=postgres",
    ).splitlines()
    if not ids:
        raise OnboardingError(
            f"No original postgres container remains. Run `docker volume inspect {volume}` first. "
            "If it is missing, recover the original volume before continuing. If it exists, "
            "set OLD_COMPOSE_FILE to the docker-compose.yml in the original installation's "
            "harness/resources directory. Start only its database: "
            f"NOCTURNE_POSTGRES_VOLUME={volume} docker compose -p {project} "
            f'--env-file {shlex.quote(str(config.path))} -f "$OLD_COMPOSE_FILE" '
            "up -d --wait --no-deps --pull never postgres. "
            "Leave the old app stopped and run adopt again."
        )
    if len(ids) != 1:
        raise OnboardingError(
            "More than one postgres container has the original Palace project label."
        )
    container = ids[0]
    mounted = _docker(
        "inspect",
        "--format",
        '{{range .Mounts}}{{if eq .Destination "/var/lib/postgresql/data"}}{{.Name}}{{end}}{{end}}',
        container,
    )
    if mounted != volume or _docker("volume", "inspect", "--format", "{{.Name}}", volume) != volume:
        raise OnboardingError("The original container does not mount the selected volume.")
    state = _docker("inspect", "--format", "{{.State.Status}}", container)
    if state not in {"running", "exited"}:
        raise OnboardingError("The original database is not ready to verify.")
    if state == "exited":
        _docker("start", container)
    try:
        if state == "exited":
            _wait_for_postgres(["docker", "exec", container])
        result = _docker(
            "exec",
            "-i",
            container,
            "psql",
            "-XAt",
            "-v",
            "ON_ERROR_STOP=1",
            "-v",
            f"principal={config.principal_id}",
            "-U",
            "spine",
            "-d",
            "spine",
            sql="""SELECT json_build_object(
              'cluster', (SELECT system_identifier::text FROM pg_control_system()),
              'schema', (SELECT version_num FROM alembic_version),
              'row', COALESCE((SELECT sha256 FROM transcript_record WHERE principal_id=:'principal'
                  ORDER BY thread_id, sequence LIMIT 1), (SELECT id::text FROM memory_unit
                  WHERE principal_id=:'principal' ORDER BY id LIMIT 1)));
            """,
        )
        identity = json.loads(result)
        if not all(identity.get(key) for key in ("cluster", "schema", "row")):
            raise OnboardingError("The original Palace needs a schema and a known owner row.")
        return {"project": project, "volume": volume, **identity}
    finally:
        if state == "exited":
            _docker("stop", container)


async def _remote_identity(config: NocturneConfig) -> dict:
    try:
        async with SpineClient(
            config.spine_url, config.spine_token, principal_id=config.principal_id
        ) as client:
            result = await client.transcripts(config.principal_id)
            if result.principal_id == config.principal_id:
                if result.records:
                    return {"url": config.spine_url, "row": result.records[0].sha256}
                graph = await client.memory_graph(
                    MemoryGraphQuery(principal_id=config.principal_id, memory_ids=None)
                )
                if (
                    graph.nodes
                    and (memory := graph.nodes[0].get("memory"))
                    and isinstance(memory, dict)
                    and memory.get("principal_id") == config.principal_id
                    and memory.get("memory_id")
                ):
                    return {"url": config.spine_url, "row": str(memory["memory_id"])}
    except SpineClientError as exc:
        raise OnboardingError(
            "Could not authenticate and read the original remote Palace."
        ) from exc
    raise OnboardingError("The remote Palace did not return a known owner row.")


def _translate(path: Path, source: Path, destination: Path) -> NocturneConfig:
    if stat.S_IMODE(path.stat().st_mode) & 0o077:
        raise OnboardingError("The original Palace profile must be private.")
    values = _parse_config(path)
    version = values.get("NOCTURNE_CONFIG_VERSION")
    if version not in {"1", "2", "3", "4", "5", "6"} or any(
        k.startswith("OSIMOS_") for k in values
    ):
        raise OnboardingError("Expected a single legacy configuration in every Palace profile.")
    translated = {
        k.replace("NOCTURNE_", "OSIMOS_", 1) if k.startswith("NOCTURNE_") else k: v
        for k, v in values.items()
    }
    translated["OSIMOS_HOME"] = str(destination)
    if translated.get("OSIMOS_PALACE_MODE") == "remote":
        for key in _LOCAL_STORAGE_KEYS:
            translated.pop(key, None)
    else:
        project = _compose_project(source, "nocturne")
        default = f"{project}_nocturne_postgres" if version in {"1", "2"} else ""
        volume = _parse_postgres_volume(values.get("NOCTURNE_POSTGRES_VOLUME", default), project)
        translated.update(
            OSIMOS_COMPOSE_PROJECT=project,
            OSIMOS_VOLUME_EXTERNAL="true",
            OSIMOS_POSTGRES_VOLUME=volume,
        )
    # Apply the original v2 volume transition with the source project's default.
    if version in {"1", "2"}:
        if "NOCTURNE_POSTGRES_VOLUME" in values:
            raise OnboardingError("The pre-v3 profile has an ambiguous volume pointer.")
        if version == "1":
            translated["OSIMOS_BACKUP_GENERATIONS"] = "5"
        translated["OSIMOS_CONFIG_VERSION"] = "3"
    _atomic_write_config(path, "".join(f"{k}={json.dumps(v)}\n" for k, v in translated.items()))
    return _load_profile(path.parent, {})


def _copy_home(source: Path, staging: Path) -> None:
    # Copy links without following them. Make internal absolute links relative to the copy.
    for directory, folders, files in os.walk(source):
        for name in (*folders, *files):
            entry = Path(directory) / name
            if entry.is_symlink():
                try:
                    resolved = entry.resolve(strict=True)
                except (RuntimeError, OSError) as exc:
                    raise OnboardingError(
                        "The source home contains a broken or circular link."
                    ) from exc
                if not resolved.is_relative_to(source):
                    raise OnboardingError(
                        "The source home contains a link outside its private tree."
                    )
    shutil.copytree(source, staging, symlinks=True, dirs_exist_ok=True)
    staging.chmod(0o700)
    for directory, folders, files in os.walk(staging):
        for name in (*folders, *files):
            entry = Path(directory) / name
            if entry.is_symlink() and entry.readlink().is_absolute():
                target = (source / entry.relative_to(staging)).resolve()
                entry.unlink()
                entry.symlink_to(
                    os.path.relpath(staging / target.relative_to(source), entry.parent)
                )


def adopt(source: Path | None = None) -> NocturneConfig:
    destination = osimos_home()
    receipt = destination / _RECEIPT
    if receipt.is_file() and not receipt.is_symlink():
        config = load_config(home=destination)
        saved = json.loads(receipt.read_text())
        if source is not None and str(source.expanduser().resolve()) != saved["source"]:
            raise OnboardingError("This home was adopted from a different source.")
        if saved["destination"] != str(destination):
            raise OnboardingError("The adoption receipt belongs to another home.")
        return config
    source = (source or Path.home() / ".nocturne").expanduser().resolve()
    if source.is_relative_to(destination) or destination.is_relative_to(source):
        raise OnboardingError("The source and destination must be separate folders.")
    if destination.exists() and (not destination.is_dir() or any(destination.iterdir())):
        raise OnboardingError("Move the nonempty destination aside before adopting.")
    if not (source / "env").is_file() or (source / _RECEIPT).exists():
        raise OnboardingError("Choose the original Nocturne home with its private env file.")
    for profile in [source / "env", *source.glob("palaces/*/env")]:
        if profile.is_symlink() or (
            profile.parent != source
            and (profile.parent.is_symlink() or profile.parent.parent.is_symlink())
        ):
            raise OnboardingError(
                "A Palace profile must be its own directory and env file, not a link."
            )
        if not profile.resolve().is_relative_to(source):
            raise OnboardingError("The source profile points outside its private tree.")
        values = _parse_config(profile)
        if destination == (Path.home() / ".osimos").resolve() and values.get(
            "PRINCIPAL_ID", ""
        ).startswith("nocturne-verification-"):
            raise OnboardingError(
                "Set OSIMOS_HOME to a disposable folder before adopting a verification home."
            )
        if not _port_available(_parse_port(values.get("NOCTURNE_PORT", "8765"), "NOCTURNE_PORT")):
            raise OnboardingError("Stop the old daemon and its launchers before adopting.")
        if values.get("NOCTURNE_PALACE_MODE", "local") == "local":
            try:
                endpoint = urlsplit(values.get("SPINE_URL", SPINE_URL))
                palace_port = endpoint.port or (443 if endpoint.scheme == "https" else 80)
            except ValueError as exc:
                raise OnboardingError(
                    "The old local Palace SPINE_URL has an invalid port."
                ) from exc
            if not _port_available(palace_port):
                raise OnboardingError(
                    "Stop the old local Palace HTTP service. Keep its postgres container."
                )
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".osimos-adopt-") as temp:
        staging = Path(temp) / "home"
        _copy_home(source, staging)
        profiles = {}
        for path in [staging / "env", *sorted(staging.glob("palaces/*/env"))]:
            relative = path.parent.relative_to(staging)
            config = _translate(path, source / relative, destination / relative)
            if config.palace_mode == "local":
                storage = _local_identity(replace(config, home=source / relative))
            else:
                storage = asyncio.run(_remote_identity(config))
            key = relative.as_posix()
            profiles[key] = {
                "identity": [config.machine_id, config.principal_id],
                "storage": storage,
            }
        profile = selected_home(staging)
        selected = _load_profile(profile, {})
        if selected.home.relative_to(staging).as_posix() not in profiles:
            raise OnboardingError("The selected Palace has no verified profile.")
        record = {"source": str(source), "destination": str(destination), "profiles": profiles}
        _atomic_write_config(staging / _RECEIPT, json.dumps(record) + "\n")
        _fsync_directory(staging)
        os.rename(staging, destination)
        _fsync_directory(destination.parent)
    return load_config(home=destination)
