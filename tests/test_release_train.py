"""The two manual starts share the immutable candidate walked under A-124."""

import hashlib
import json
import os
import subprocess
from pathlib import Path
from zipfile import ZipFile

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/release.yml"


def test_build_cannot_reach_a_publisher():
    """A-124 leaves a watched walk between the only build and either PyPI upload."""
    workflow = yaml.safe_load(WORKFLOW.read_text())
    jobs = workflow["jobs"]
    # PyYAML reads the unquoted GitHub key 'on' as a YAML 1.1 boolean.
    assert set(workflow[True]) == {"workflow_dispatch"}
    assert jobs["build"]["if"] == "github.ref == 'refs/heads/main' && inputs.candidate_id == ''"
    assert jobs["publish"]["if"] == "github.ref == 'refs/heads/main' && inputs.candidate_id != ''"
    assert workflow["env"]["CANDIDATE_NAME"] == (
        "release-candidate-${{ inputs.version }}-${{ inputs.harness_sha }}-${{ inputs.memory_sha }}"
    )
    assert jobs["build"]["steps"][-2]["with"]["name"] == "${{ env.CANDIDATE_NAME }}"
    steps = jobs["publish"]["steps"]
    assert [step["name"] for step in steps[1:]] == [
        "Verify the original files",
        "Publish Memory",
        "Publish Harness",
    ]
    assert "sha256sum -c SHA256SUMS" in steps[1]["run"]
    assert jobs["verify"]["needs"] == "publish" and jobs["record"]["needs"] == "verify"
    assert jobs["verify"]["steps"][0] == jobs["record"]["steps"][0] == steps[0]
    assert "build_train.sh" not in str(steps)
    assert (
        "required_reviewers" not in WORKFLOW.read_text()
        and "/approvals" not in WORKFLOW.read_text()
    )


@pytest.mark.parametrize(
    "case", ["walked", "other cut", "other workflow", "off main", "failed build", "changed bytes"]
)
def test_only_the_walked_archive_reaches_upload(tmp_path, case):
    """A-122 and A-124 bind the reviewed bytes and audited source to the second start."""
    repo = "Nate0-1999/nocturne-harness"
    with ZipFile(tmp_path / "walked.zip", "w") as archive:
        archive.writestr("notes.md", "walked candidate")
    digest = hashlib.sha256((tmp_path / "walked.zip").read_bytes()).hexdigest()
    artifact = {
        "name": "other" if case == "other cut" else "candidate",
        "expired": False,
        "workflow_run": {"id": 17},
        "digest": "sha256:" + ("0" * 64 if case == "changed bytes" else digest),
    }
    run = {
        "head_repository": {"full_name": repo},
        "path": ".github/workflows/release.yml",
        "head_sha": "f" * 40,
        "head_branch": "main",
        "event": "workflow_dispatch",
        "conclusion": "success",
    }
    if case == "other workflow":
        run["path"] = ".github/workflows/ci.yml"
    if case == "off main":
        run["head_branch"] = "development"
    if case == "failed build":
        run["conclusion"] = "failure"
    # Only these four reads exist in the scratch host. No token or upload step is used.
    reads = """
    gh() {
      case "$2" in
        "repos/$GITHUB_REPOSITORY/actions/artifacts/19") echo "$ARTIFACT" ;;
        "repos/$GITHUB_REPOSITORY/actions/runs/17") echo "$RUN" ;;
        "repos/$GITHUB_REPOSITORY/compare/$SOURCE...main") echo '{"status":"ahead"}' ;;
        "repos/$GITHUB_REPOSITORY/actions/artifacts/19/zip") cat walked.zip ;;
        *) return 1 ;;
      esac
    }
    """
    script = yaml.safe_load(WORKFLOW.read_text())["jobs"]["publish"]["steps"][0]["run"]
    env = dict(
        PATH=os.environ["PATH"],
        GITHUB_REPOSITORY=repo,
        CANDIDATE_ID="19",
        CANDIDATE_NAME="candidate",
        SOURCE=run["head_sha"],
        RUNNER_TEMP=str(tmp_path),
        ARTIFACT=json.dumps(artifact),
        RUN=json.dumps(run),
        GITHUB_STEP_SUMMARY="summary",
        GITHUB_RUN_ID="21",
        GITHUB_ACTOR="gate",
        GITHUB_JOB="publish",
        VERSION="1.2.3",
        HARNESS_SHA="a" * 40,
        MEMORY_SHA="b" * 40,
    )
    result = subprocess.run(
        ["bash", "-eo", "pipefail", "-c", reads + script], env=env, cwd=tmp_path
    )
    assert (result.returncode == 0) == (case == "walked")
    assert (tmp_path / "notes.md").exists() == (case == "walked")
    if case == "walked":
        summary = (tmp_path / "summary").read_text()
        assert "Approval start 21 by gate for version 1.2.3" in summary
        assert env["HARNESS_SHA"] in summary and env["MEMORY_SHA"] in summary
        assert f"Build 17, artifact 19, SHA-256 {digest}" in summary
