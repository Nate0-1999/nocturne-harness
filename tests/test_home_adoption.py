"""M8ON / SD-170. The one-time cut must keep the owner's original data reachable."""

import io
import os
import signal
import stat
from pathlib import Path

import pytest

from harness import cli, onboarding


def source_home(root: Path, *, restored: bool = False) -> Path:
    source = root / ".nocturne"
    source.mkdir(mode=0o700)
    profile = source / "env"
    # A closed v2 Palace has no volume field. A previously restored v6 home does.
    profile.write_text(
        f'NOCTURNE_CONFIG_VERSION="{6 if restored else 2}"\n'
        'NOCTURNE_BACKUP_GENERATIONS="5"\nNOCTURNE_DB_PASSWORD="fixture"\n'
        'SPINE_TOKEN="fixture"\nOPENROUTER_API_KEY="fixture"\nMACHINE_ID="from-source"\n'
        'PRINCIPAL_ID="local"\nNOCTURNE_PORT="48239"\n'
    )
    if restored:
        with profile.open("a") as handle:
            handle.write(
                'NOCTURNE_POSTGRES_VOLUME="nocturne_restore_00000000000000000000000001"\n'
                'NOCTURNE_PALACE_MODE="local"\n'
            )
    profile.chmod(0o600)
    (source / "journal").write_text("NOCTURNE_HOME is literal user text.")
    return source


@pytest.fixture
def user(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("OSIMOS_HOME", raising=False)
    monkeypatch.setenv("NOCTURNE_HOME", str(tmp_path / "unrelated"))
    return tmp_path


@pytest.mark.parametrize("flags", [[], ["--verification"]])
def test_init_beside_legacy_home_gives_adopt_command_without_writing(user, flags):
    """A-041: a routine init beside a working Palace must not mint another identity."""
    src = source_home(user)
    before = (src / "env").read_bytes()
    err = io.StringIO()
    assert cli.main(["init", "--offline", *flags], stderr=err) == 2
    assert "nocturne adopt" in err.getvalue()
    assert not (user / ".osimos").exists()
    assert (src / "env").read_bytes() == before


def test_unrelated_destination_is_never_merged(user):
    """A-041: another private folder cannot silently become a completed adoption."""
    source_home(user)
    dest = user / ".osimos"
    dest.mkdir()
    (dest / "keep").touch()
    assert cli.main(["adopt"]) == 2
    assert list(dest.iterdir()) == [dest / "keep"]


@pytest.mark.parametrize("edge", ["before", "after"])
def test_killed_adoption_commits_once(user, monkeypatch, edge):
    """A-041: a process killed at either edge of the rename must be safe to retry."""
    from harness import adoption

    src = source_home(user)
    dest = user / ".osimos"
    original = (src / "env").read_bytes()

    def storage(config):
        assert config.compose_project == "nocturne"
        assert config.active_postgres_volume == "nocturne_nocturne_postgres"
        return {"project": config.compose_project, "volume": config.active_postgres_volume}

    monkeypatch.setattr(adoption, "_local_identity", storage)
    rename = os.rename

    def interrupt(a, b):
        if edge == "after":
            rename(a, b)
        os.kill(os.getpid(), signal.SIGKILL)

    pid = os.fork()
    if pid == 0:
        try:
            os.rename = interrupt
            cli.main(["adopt"])
        finally:
            os._exit(1)
    assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == -signal.SIGKILL
    assert dest.exists() == (edge == "after")
    assert cli.main(["adopt"]) == 0
    assert cli.main(["adopt"]) == 0
    assert (src / "env").read_bytes() == original
    assert (dest / "journal").read_bytes() == (src / "journal").read_bytes()
    assert stat.S_IMODE((dest / "env").stat().st_mode) == 0o600


def test_restored_pointer_required_and_never_taken_from_shell(user, monkeypatch):
    """A-041: starting with a missing restored database must not create an empty replacement."""
    from harness import adoption

    src = source_home(user, restored=True)
    volume = "nocturne_restore_" + "0" * 25 + "1"
    monkeypatch.setenv("OSIMOS_HOME", str(user / "custom"))
    monkeypatch.setenv("OSIMOS_POSTGRES_VOLUME", "foreign")
    monkeypatch.setattr(adoption, "_local_identity", lambda c: {"project": c.compose_project})
    config = adoption.adopt(src)
    assert config.active_postgres_volume == volume
    assert config.compose_project == "nocturne"
    assert config.process_environment()["OSIMOS_HOME"] == str(user / "custom")
    assert "NOCTURNE_HOME" not in config.process_environment()
    monkeypatch.setattr(onboarding, "_docker_volume_exists", lambda name: False)
    with pytest.raises(onboarding.OnboardingError, match="volume is missing"):
        onboarding.up_nocturne()
    assert not (config.home / "transcripts").exists()


def test_rollback_and_nested_profile_keep_separate_local_writes(user, monkeypatch):
    """A-041: after selecting an adopted profile, the old profile must still reopen unchanged."""
    from harness import adoption

    src = source_home(user, restored=True)
    mirror = src / "palaces" / "mirror"
    mirror.mkdir(parents=True)
    raw = (src / "env").read_text().replace('MODE="local"', 'MODE="remote"')
    (mirror / "env").write_text(
        raw.replace(
            "nocturne_restore_", adoption._compose_project(mirror, "nocturne") + "_restore_"
        )
        + 'NOCTURNE_PALACE_NAME="mirror"\nSPINE_URL="http://127.0.0.1:41000"\n'
        + 'NOCTURNE_TRANSCRIPT_BACKUP="false"\n'
    )
    (mirror / "env").chmod(0o600)
    (src / "palace-selection").write_text("mirror")
    original = (mirror / "env").read_bytes()

    async def verify_remote(c):
        assert c.spine_url == "http://127.0.0.1:41000"
        return {"url": c.spine_url}

    monkeypatch.setattr(adoption, "_remote_identity", verify_remote)
    monkeypatch.setattr(adoption, "_local_identity", lambda c: {"project": c.compose_project})
    config = adoption.adopt()
    assert config.home == user / ".osimos" / "palaces" / "mirror"
    onboarding.set_transcript_backup(config, True)
    assert onboarding.load_config().transcript_backup
    assert (mirror / "env").read_bytes() == original


def test_live_old_listener_refuses_cut(user, monkeypatch):
    """A-041: the adopted worker must not duplicate work while the old launcher is active."""
    from harness import adoption

    source_home(user)
    monkeypatch.setattr(adoption, "_port_available", lambda unused: False)
    assert cli.main(["adopt"]) == 2
    assert not (user / ".osimos").exists()
