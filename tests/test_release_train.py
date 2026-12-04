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
    assert [step["with"]["packages-dir"] for step in steps[3:]] == ["spine/dist/", "harness/dist/"]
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
        ("new tag", "memory tag v1.2.3 already exists at or above 1.2.3"),
        ("higher tag", "memory tag v1.10.0 already exists at or above 1.2.3"),
        ("higher old version", "nocturne-memory 1.10.0 already exists at or above 1.2.3"),
        ("higher new version", "osimos-harness 1.3.0rc1 already exists at or above 1.2.3"),
        ("missing old project", "Required PyPI project nocturne-memory is missing"),
        ("missing later project", "Required PyPI project osimos-harness is missing"),
        ("project removed after cut", "urllib.error.HTTPError: HTTP Error 404: fixture"),
        ("later cut", ""),
        ("both published", ""),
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
    repo = "Nate0-1999/osimos-harness"
    notes_tag = "v1.1.0" if case == "older notes tag" else "v1.2.0"
    notes_memory = "d" * 40 if case == "different notes commit" else "c" * 40
    urls = {"memory": [], "harness": []}
    sums = []
    with ZipFile(tmp_path / "walked.zip", "w") as archive:
        archive.writestr(
            "notes.md", f"Previous paired release: {notes_tag} {'c' * 40} {notes_memory}\n"
        )
        for folder, product in (("spine", "memory"), ("harness", "harness")):
            for suffix in ("whl", "tar.gz"):
                name = f"osimos_{product}-1.2.3.{suffix}"
                data = name.encode()
                checksum = hashlib.sha256(data).hexdigest()
                path = f"{folder}/dist/{name}"
                archive.writestr(path, data)
                sums.append(f"{checksum}  {path}\n")
                urls[product].append(
                    {"filename": name, "digests": {"sha256": checksum}, "yanked": False}
                )
        archive.writestr("SHA256SUMS", "".join(sums))
    index_cases = {
        "partial upload",
        "both published",
        "foreign file",
        "wrong digest",
        "yanked file",
    }
    if case in index_cases or case.startswith("build occupied"):
        memory_urls = urls["memory"]
        if case == "foreign file":
            memory_urls[0]["filename"] = "unexpected.whl"
        elif case == "wrong digest":
            memory_urls[0]["digests"]["sha256"] = "0" * 64
        elif case == "yanked file":
            memory_urls[0]["yanked"] = True
        product = "harness" if case == "build occupied harness" else "memory"
        (tmp_path / f"osimos-{product}.json").write_text(json.dumps({"urls": urls[product]}))
        if case == "both published":
            (tmp_path / "osimos-harness.json").write_text(json.dumps({"urls": urls["harness"]}))
    later = case in {"later cut", "missing later project", "project removed after cut"}
    for product in urls:
        if not later and (product != "memory" or case != "missing old project"):
            versions = {"1.2.0": []}
            if case == "higher old version" and product == "memory":
                versions["1.10.0"] = []
            (tmp_path / f"nocturne-{product}.history").write_text(
                json.dumps({"releases": versions})
            )
        versions = {"1.2.0": []} if later else {}
        if (tmp_path / f"osimos-{product}.json").exists() and not case.startswith("build occupied"):
            versions["1.2.3"] = []
        if case == "higher new version" and product == "harness":
            versions["1.3.0rc1"] = []
        if versions and not (case == "missing later project" and product == "harness"):
            (tmp_path / f"osimos-{product}.history").write_text(json.dumps({"releases": versions}))
    (tmp_path / "sitecustomize.py").write_text("""
import os, time, urllib.request
from pathlib import Path
from urllib.error import HTTPError
def index(url, **kwargs):
    assert url.startswith('https://pypi.org/pypi/')
    parts = url.removeprefix('https://pypi.org/pypi/').split('/')
    product = parts[0]
    if parts[1:] == ['json']:
        path = Path(product + '.history')
        if (os.environ['CASE'] == 'project removed after cut' and product == 'osimos-harness'
                and Path(product + '.requested').exists()):
            raise HTTPError(url, 404, 'fixture', {}, None)
    else:
        assert product in ('osimos-harness','osimos-memory') and parts[1:] == ['1.2.3','json']
        Path(product + '.requested').touch()
        path = Path(product + '.json')
    if path.exists():
        return path.open('rb')
    raise HTTPError(url, 404, 'fixture', {}, None)
urllib.request.urlopen = index
if os.environ.get('FAST_INDEX_POLL'):
    time.sleep = lambda seconds: None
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
        run["head_repository"] = {"full_name": "fork/osimos-harness"}
    # The build starts with two available version slots and a completed v1.2.0 pair.
    # Only the indicated fixture changes before the publish start.
    reads = r"""
    curl() {
      local project=${!#}
      project=${project%/1.2.3/json}
      if [[ -f ${project##*/}.json ]]; then echo 200; else echo 404; fi
    }
    git() {
      [[ $1 == ls-remote && ${!#} == https://github.com/Nate0-1999/osimos-* ]] || return 90
      echo 'aaa refs/tags/v1.2.0'
      if [[ ${!#} == */osimos-memory ]]; then
        if [[ $CASE == 'new tag' ]]; then echo 'bbb refs/tags/v1.2.3'; fi
        if [[ $CASE == 'higher tag' ]]; then echo 'bbb refs/tags/v1.10.0'; fi
      fi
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
          local tag=v1.2.0 brand=nocturne repo=${2%/releases/latest}
          if [[ $CASE == 'later release' ]]; then tag=v1.3.0; fi
          if [[ $CASE == 'unfinished pair' && $2 == */osimos-memory/* ]]; then tag=v1.1.0; fi
          if [[ $LATER == yes ]]; then brand=osimos; fi
          if [[ ${!#} == .tag_name ]]; then echo "$tag"
          else printf '{"tag_name":"%s","name":"%s-%s %s"}\n' \
            "$tag" "$brand" "${repo##*osimos-}" "${tag#v}"; fi ;;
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
            for key, expression in step["env"].items():
                field = expression.removeprefix("${{ steps.cut.outputs.").removesuffix(" }}")
                scripts.append(
                    f'export {key}=$(sed -n "s/^{field}=//p" "$GITHUB_OUTPUT" | tail -1)'
                )
        scripts.append(step["run"])
    env = dict(
        PATH=str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"],
        PYTHONPATH=str(tmp_path),
        GITHUB_REPOSITORY=repo,
        CANDIDATE_ID="19x" if case == "malformed id" else "19",
        COMPARISON=json.dumps({"status": case if case in {"behind", "diverged"} else "ahead"}),
        CASE=case,
        LATER="yes" if later else "no",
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
    if case in {"walked", "later cut", "partial upload", "both published"}:
        build = execute(jobs["build"]["steps"][0]["run"], build_env)
        if case in {"walked", "later cut"}:
            assert build.returncode == 0, build.stderr
        else:
            occupied = "memory" if case == "partial upload" else "harness"
            assert build.returncode != 0
            assert f"osimos-{occupied} 1.2.3 already exists at or above 1.2.3" in build.stderr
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
        case
        in {
            "walked",
            "later cut",
            "older notes tag",
            "different notes commit",
            "project removed after cut",
        }
        or case in index_cases
    )
    assert (tmp_path / "notes.md").exists() == unpacked
    if case in index_cases:
        assert (tmp_path / "osimos-memory.requested").exists()
    if case == "partial upload":
        assert (tmp_path / "osimos-harness.requested").exists()
    if refusal:
        assert refusal in result.stderr.splitlines(), result.stderr
    if stale:
        assert not (tmp_path / "fetched").exists()
    if case == "walked":
        summary = (tmp_path / "summary").read_text()
        assert "Approval start 21 by gate for version 1.2.3" in summary
        assert env["HARNESS_SHA"] in summary and env["MEMORY_SHA"] in summary
        assert f"Build 17, artifact 19, SHA-256 {digest}" in summary
    if case in {"walked", "partial upload", "both published"}:
        verify, install = jobs["verify"]["steps"][-1]["run"].split("python -m venv")
        poll = dict(env, FAST_INDEX_POLL="1")
        initial = execute(verify, poll)
        assert (initial.returncode == 0) == (case == "both published"), initial.stderr
        if initial.returncode:
            assert "PyPI has not served the exact four candidate files" in initial.stderr
        # Model skip-existing: keep every published byte and fill only the absent project.
        for product, files in urls.items():
            project = tmp_path / f"osimos-{product}.json"
            if not project.exists():
                project.write_text(json.dumps({"urls": files}))
        final = execute(verify, poll)
        assert final.returncode == 0, final.stderr
        assert '"osimos-harness==$VERSION"' in install
        assert '"$RUNNER_TEMP/installed/bin/osimos" --help' in install
        record = execute(
            'gh() { echo "$*" >> recorded; [[ "$1 $2" != "release view" ]]; }\n'
            + jobs["record"]["steps"][-1]["run"],
            env,
        )
        assert record.returncode == 0, record.stderr
        assert (
            "--title osimos-harness 1.2.3 --notes-file notes.md"
            in (tmp_path / "recorded").read_text()
        )
        assert "--repo Nate0-1999/osimos-memory" in record.stdout
        assert "--title 'osimos-memory 1.2.3'" in record.stdout
