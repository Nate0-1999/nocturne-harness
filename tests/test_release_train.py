"""The two manual starts share the immutable candidate walked under A-124."""

import hashlib
import json
import os
import subprocess
import sys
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
    assert steps[0] == jobs["build"]["steps"][0]
    assert [step["name"] for step in steps[2:]] == [
        "Verify the original files",
        "Publish Memory",
        "Publish Harness",
    ]
    assert "sha256sum -c SHA256SUMS" in steps[2]["run"]
    assert all(step["with"]["skip-existing"] is True for step in steps[3:])
    assert jobs["verify"]["needs"] == "publish" and jobs["record"]["needs"] == "verify"
    assert jobs["verify"]["steps"][0] == jobs["record"]["steps"][0] == steps[1]
    assert "build_train.sh" not in str(steps)
    assert (
        "required_reviewers" not in WORKFLOW.read_text()
        and "/approvals" not in WORKFLOW.read_text()
    )


@pytest.mark.parametrize(
    ("case", "refusal"),
    [
        ("walked", ""),
        ("other cut", "Artifact belongs to a different cut"),
        ("other workflow", "Build used a different workflow"),
        ("off main", "Build did not run on main"),
        ("failed build", "Build did not succeed"),
        ("changed bytes", "Candidate archive digest differs"),
        ("expired", "Artifact expired or unavailable"),
        ("diverged", "Build commit is outside main"),
        ("behind", "Build commit is outside main"),
        ("push", "Build was not started by hand"),
        ("fork", "Build came from a different repository"),
        ("no digest", "Artifact has no valid SHA-256 digest"),
        ("malformed id", "Invalid candidate ID"),
        ("later release", "Version 1.2.3 must be newer than v1.3.0"),
        ("older notes tag", "Candidate release baseline changed"),
        ("different notes commit", "Candidate release baseline changed"),
        ("new tag", "memory tag v1.2.3 already exists"),
        ("unfinished pair", "Latest releases differ: v1.2.0 and v1.1.0"),
        ("build occupied memory", "Index returned 200 for memory 1.2.3"),
        ("build occupied harness", "Index returned 200 for harness 1.2.3"),
        ("partial upload", ""),
        ("foreign file", "memory: an existing file differs from this candidate"),
        ("wrong digest", "memory: an existing file differs from this candidate"),
        ("yanked file", "memory: an existing file differs from this candidate"),
        ("bad version", "Invalid cut version"),
        ("bad harness", "Invalid Harness commit"),
        ("bad memory", "Invalid Memory commit"),
    ],
)
def test_only_the_walked_archive_reaches_upload(tmp_path, case, refusal):
    """A-122 and A-124 bind the reviewed bytes and audited source to the second start."""
    repo = "Nate0-1999/nocturne-harness"
    notes_tag = "v1.1.0" if case == "older notes tag" else "v1.2.0"
    notes_memory = "d" * 40 if case == "different notes commit" else "c" * 40
    memory_urls = []
    sums = []
    with ZipFile(tmp_path / "walked.zip", "w") as archive:
        archive.writestr(
            "notes.md", f"Previous paired release: {notes_tag} {'c' * 40} {notes_memory}\n"
        )
        for folder, product in (("spine", "memory"), ("harness", "harness")):
            for suffix in ("whl", "tar.gz"):
                name = f"nocturne_{product}-1.2.3.{suffix}"
                data = name.encode()
                checksum = hashlib.sha256(data).hexdigest()
                path = f"{folder}/dist/{name}"
                archive.writestr(path, data)
                sums.append(f"{checksum}  {path}\n")
                if product == "memory":
                    memory_urls.append(
                        {"filename": name, "digests": {"sha256": checksum}, "yanked": False}
                    )
        archive.writestr("SHA256SUMS", "".join(sums))
    index_cases = {"partial upload", "foreign file", "wrong digest", "yanked file"}
    if case in index_cases or case.startswith("build occupied"):
        if case == "foreign file":
            memory_urls[0]["filename"] = "unexpected.whl"
        elif case == "wrong digest":
            memory_urls[0]["digests"]["sha256"] = "0" * 64
        elif case == "yanked file":
            memory_urls[0]["yanked"] = True
        product = "harness" if case == "build occupied harness" else "memory"
        (tmp_path / f"nocturne-{product}.json").write_text(json.dumps({"urls": memory_urls}))
    (tmp_path / "sitecustomize.py").write_text("""
import urllib.request
from pathlib import Path
from urllib.error import HTTPError
def index(url, **kwargs):
    assert url in [f'https://pypi.org/pypi/nocturne-{p}/1.2.3/json' for p in ('memory', 'harness')]
    product = url.split('/')[-3]
    Path(product + '.requested').touch()
    path = Path(product + '.json')
    if path.exists():
        return path.open('rb')
    raise HTTPError(url, 404, 'fixture', {}, None)
urllib.request.urlopen = index
""")
    digest = hashlib.sha256((tmp_path / "walked.zip").read_bytes()).hexdigest()
    artifact = {
        "name": "other" if case == "other cut" else "candidate",
        "expired": case == "expired",
        "workflow_run": {"id": 17},
        "digest": "sha256:" + ("0" * 64 if case == "changed bytes" else digest),
    }
    if case == "no digest":
        del artifact["digest"]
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
    if case == "push":
        run["event"] = "push"
    if case == "fork":
        run["head_repository"] = {"full_name": "fork/nocturne-harness"}
    # The build starts with two available version slots and a completed v1.2.0 pair.
    # Only the indicated fixture changes before the publish start.
    reads = r"""
    curl() {
      local project=${!#}
      project=${project%/1.2.3/json}
      if [[ -f ${project##*/}.json ]]; then echo 200; else echo 404; fi
    }
    git() {
      [[ $1 == ls-remote ]] || return 90
      if [[ $CASE == 'new tag' && $3 == */nocturne-memory ]]; then return 0; fi
      return 2
    }
    gh() {
      case "$2" in
        */actions/artifacts/"$CANDIDATE_ID") touch fetched; echo "$ARTIFACT" ;;
        "repos/$GITHUB_REPOSITORY/actions/runs/17") echo "$RUN" ;;
        "repos/$GITHUB_REPOSITORY/compare/$SOURCE...main") echo "$COMPARISON" ;;
        */commits/refs/tags/v1.2.0) echo cccccccccccccccccccccccccccccccccccccccc ;;
        */compare/*) echo '{"status":"ahead"}' ;;
        */actions/workflows/*)
          printf '{"workflow_runs":[{"head_sha":"%s","conclusion":"success"}]}\n' "${2##*=}" ;;
        */releases/latest)
          if [[ $CASE == 'later release' ]]; then echo v1.3.0
          elif [[ $CASE == 'unfinished pair' && $2 == */nocturne-memory/* ]]; then echo v1.1.0
          else echo v1.2.0; fi ;;
        */actions/artifacts/"$CANDIDATE_ID"/zip) cat walked.zip ;;
        *) return 1 ;;
      esac
    }
    """
    jobs = yaml.safe_load(WORKFLOW.read_text())["jobs"]
    scripts = []
    for step in jobs["publish"]["steps"]:
        if "uses" in step:
            break
        if step.get("env", {}).get("BASELINE") == "${{ steps.cut.outputs.baseline }}":
            scripts.append('export BASELINE=$(sed -n "s/^baseline=//p" "$GITHUB_OUTPUT" | tail -1)')
        scripts.append(step["run"])
    env = dict(
        PATH=str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"],
        PYTHONPATH=str(tmp_path),
        GITHUB_REPOSITORY=repo,
        CANDIDATE_ID="19x" if case == "malformed id" else "19",
        COMPARISON=json.dumps({"status": case if case in {"behind", "diverged"} else "ahead"}),
        CASE=case,
        CANDIDATE_NAME="candidate",
        SOURCE=run["head_sha"],
        RUNNER_TEMP=str(tmp_path),
        ARTIFACT=json.dumps(artifact),
        RUN=json.dumps(run),
        GITHUB_STEP_SUMMARY="summary",
        GITHUB_OUTPUT="outputs",
        GITHUB_RUN_ID="21",
        GITHUB_ACTOR="gate",
        GITHUB_JOB="publish",
        VERSION="1.2" if case == "bad version" else "1.2.3",
        HARNESS_SHA="short" if case == "bad harness" else "a" * 40,
        MEMORY_SHA="short" if case == "bad memory" else "b" * 40,
    )

    def execute(body, environment):
        return subprocess.run(
            ["bash", "-eo", "pipefail", "-c", reads + body],
            env=environment,
            cwd=tmp_path,
            capture_output=True,
            text=True,
        )

    build_env = dict(env, GITHUB_JOB="build", CANDIDATE_ID="")
    if case.startswith("build occupied"):
        result = execute(jobs["build"]["steps"][0]["run"], build_env)
        assert result.returncode != 0 and refusal in result.stderr.splitlines()
        return
    stale = case in {"later release", "new tag", "unfinished pair"}
    if stale:
        initial = execute(jobs["build"]["steps"][0]["run"], dict(build_env, CASE="walked"))
        assert initial.returncode == 0, initial.stderr
    result = execute("\n".join(scripts), env)
    assert (result.returncode == 0) == (not refusal), result.stderr
    unpacked = (
        case in {"walked", "older notes tag", "different notes commit"} or case in index_cases
    )
    assert (tmp_path / "notes.md").exists() == unpacked
    if case in index_cases:
        assert (tmp_path / "nocturne-memory.requested").exists()
    if case == "partial upload":
        assert (tmp_path / "nocturne-harness.requested").exists()
    if refusal:
        assert refusal in result.stderr.splitlines(), result.stderr
    if stale:
        assert not (tmp_path / "fetched").exists()
    if case == "walked":
        summary = (tmp_path / "summary").read_text()
        assert "Approval start 21 by gate for version 1.2.3" in summary
        assert env["HARNESS_SHA"] in summary and env["MEMORY_SHA"] in summary
        assert f"Build 17, artifact 19, SHA-256 {digest}" in summary
