# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests for the second runner site in CI (#7085).

Unit test shards 5-6 of a pull request can run on a second runner site, in
the job ``python-unit-shard-second-site``. The most important promises:

* nothing changes while the site is off, missing or down;
* a job on the site names no secret, no ``environment`` and no ``id-token``;
* only two places name the site's label;
* the test steps of the two shard jobs are the same.

These tests check those promises, and the failing cases of each part:

* ``scripts/ci/pick_second_site.sh``, which decides if the site is used;
* the shard matrix split, the ``runs-on`` of the new job and the fan-in;
* ``scripts/ci/second_site_watchdog.sh``, which stops a run that waits on a
  dead site;
* ``scripts/ci/second_site_smoke.sh``, the check that runs on the site.

The scripts run for real in bash, with ``gh``, ``curl``, ``docker`` and
``sleep`` replaced by small fakes on ``PATH``. ``jq`` is real, so the tests
skip where it is missing.
"""

from __future__ import annotations

import ast
import datetime as dt
import itertools
import json
import math
import os
import re
import shutil
import stat
import subprocess
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit

import pytest
import yaml

# backend/tests/<this> -> parents[2] == repo root
_REPO_ROOT = Path(__file__).resolve().parents[2]
_WORKFLOWS = _REPO_ROOT / ".github" / "workflows"
_SCRIPTS = _REPO_ROOT / "scripts" / "ci"
_CI = _WORKFLOWS / "ci.yml"
_SMOKE_WORKFLOW = "second-site-smoke.yml"
_SMOKE_JOB = "Smoke check of the second runner site"

_PICK = _SCRIPTS / "pick_second_site.sh"
_WATCHDOG = _SCRIPTS / "second_site_watchdog.sh"
_SMOKE = _SCRIPTS / "second_site_smoke.sh"

_SITE_LABEL = "meho-runners-ci-heavy-site2"
_HEAVY = "meho-runners-ci-heavy"
_NEW_JOB = "python-unit-shard-second-site"
_REPO = "example-org/example-repo"

# The steps of python-unit-shard that read a secret or save a cache, and the
# steps that differ in the new job. Every other step must be the same in both
# jobs.
_SECRET_STEPS = {
    "Read the CI repository secrets",
    "List the required spec-shelf files",
    # YAML reads " #2949)" in this name as a comment, so the name ends at the comma.
    "Checkout vendor spec-shelf (secret-gated,",
    "Verify spec-shelf provisioned the pinned specs",
    "Docker Hub login (for testcontainers pulls)",
    "Embedding-model drift guard (evoila/meho#574)",
    "Hide the proxy name in the test reports",
}
# These save a cache: the new job restores caches and never saves one.
_CACHE_SAVING_STEPS = {
    "Install uv",
    "Cache fastembed model (drift-guard + slow-lane)",
    "Restore the spaCy model from the cache",
    "Save the PHP package files to the cache",
    "Save the GBK locale package files to the cache",
}
_NORMAL_ONLY_STEPS = _SECRET_STEPS | _CACHE_SAVING_STEPS
_SECOND_SITE_ONLY_STEPS = {
    "Check that this runner is on the second site",
    "Use the public test images",
    "Embedding-model drift guard (evoila/meho#574)",
    "Install uv",
    "Restore the fastembed model from the cache",
    "Restore the spaCy model from the cache",
    "Hide the proxy name in the test reports",
}
_HIDE_STEP = "Hide the proxy name in the test reports"
# The alias of the sync step is also in the GitHub-hosted shard job. With the line
# after it, it is found only in the second-site job.
_SYNC_ALIAS = "      - *unit-sync\n"
_SYNC_IN_THE_SECOND_SITE_JOB = _SYNC_ALIAS + "\n      - &site2-fastembed-restore\n"

pytestmark = pytest.mark.skipif(
    shutil.which("jq") is None or shutil.which("bash") is None,
    reason="the scripts need bash and jq",
)


def _workflow(name: str) -> dict[Any, Any]:
    return cast("dict[Any, Any]", yaml.safe_load((_WORKFLOWS / name).read_text()))


def _ci_jobs(text: str | None = None) -> dict[str, Any]:
    workflow = yaml.safe_load(text) if text is not None else _workflow("ci.yml")
    return cast("dict[str, Any]", workflow["jobs"])


def _job_text(name: str) -> str:
    """The raw text of one job of ci.yml, as written in the file."""
    text = _CI.read_text()
    start = text.index(f"\n  {name}:\n")
    following = re.search(r"\n  [a-z][a-z0-9-]*:\n", text[start + 1 :])
    end = start + 1 + following.start() if following else len(text)
    return text[start:end]


def _fake(directory: Path, name: str, body: str) -> None:
    path = directory / name
    path.write_text(f"#!/bin/bash\n{body}\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def _run(
    script: Path, tmp_path: Path, env: dict[str, str], *args: str
) -> subprocess.CompletedProcess[str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    full_env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "GITHUB_REPOSITORY": _REPO,
        **env,
    }
    return subprocess.run(
        ["bash", str(script), *args],
        env=full_env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def _bash_step(script: str, cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """Run a `run:` script the way the runner starts it."""
    path = cwd / "step.sh"
    path.write_text(script)
    return subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", str(path)],
        cwd=cwd,
        env={"PATH": "/usr/bin:/bin", **env},
        capture_output=True,
        text=True,
        check=False,
    )


# --- Expressions: the matrix split and runs-on ---------------------------------


def _dotted(node: ast.expr) -> str:
    if isinstance(node, ast.Attribute):
        return f"{_dotted(node.value)}.{node.attr}"
    assert isinstance(node, ast.Name), f"unexpected node {node!r}"
    return node.id


def _evaluate(node: ast.expr, context: dict[str, Any]) -> Any:
    """Work out the expression the way GitHub does.

    ``&&`` and ``||`` return the operand that decides, so an empty string
    falls through to the part after ``||``.
    """
    if isinstance(node, ast.BoolOp):
        value: Any = None
        for operand in node.values:
            value = _evaluate(operand, context)
            if isinstance(node.op, ast.And) and not value:
                return value
            if isinstance(node.op, ast.Or) and value:
                return value
        return value
    if isinstance(node, ast.Compare):
        left = _evaluate(node.left, context)
        right = _evaluate(node.comparators[0], context)
        operator = node.ops[0]
        if isinstance(operator, ast.Eq):
            return left == right
        if isinstance(operator, ast.NotEq):
            return left != right
        raise AssertionError(f"unexpected operator {operator!r}")
    if isinstance(node, ast.Constant):
        return node.value
    return context[_dotted(node)]


def _expression(text: str, context: dict[str, Any]) -> Any:
    text = text.strip()
    assert text.startswith("${{") and text.endswith("}}"), text
    source = text[3:-2].strip()
    source = source.replace("&&", " and ").replace("||", " or ")
    return _evaluate(ast.parse(source, mode="eval").body, context)


def _outputs(
    second_site: str = "",
    single_connector: str = "",
    test_map: str = "false",
    test_map_matrix: str = "",
) -> dict[str, str]:
    return {
        "needs.changes.outputs.pr_hosted": "",
        "needs.changes.outputs.second_site": second_site,
        "needs.changes.outputs.third_site": "",
        "needs.changes.outputs.second_site_more": "",
        "needs.changes.outputs.third_site_more": "",
        "needs.changes.outputs.single_connector": single_connector,
        "needs.changes.outputs.test_map": test_map,
        "needs.changes.outputs.test_map_matrix": test_map_matrix,
    }


def _shard_matrix(**outputs: str) -> list[int]:
    text = str(_ci_jobs()["python-unit-shard"]["strategy"]["matrix"]["shard"])
    inner = re.fullmatch(r"\$\{\{ fromJSON\((?P<body>.*)\) \}\}", text)
    assert inner is not None, text
    value = _expression("${{ " + inner.group("body") + " }}", _outputs(**outputs))
    return cast("list[int]", json.loads(value))


def _site_matrix(job: str, more: str = "") -> list[int]:
    """The shards of a site job, without or with (``more="on"``) its extra shard."""
    text = str(_ci_jobs()[job]["strategy"]["matrix"]["shard"])
    inner = re.fullmatch(r"\$\{\{ fromJSON\((?P<body>.*)\) \}\}", text)
    assert inner is not None, text
    context = {
        "needs.changes.outputs.second_site_more": more,
        "needs.changes.outputs.third_site_more": more,
    }
    return cast("list[int]", json.loads(_expression("${{ " + inner.group("body") + " }}", context)))


def test_matrix_split_when_the_site_is_on() -> None:
    assert _shard_matrix(second_site="on") == [1, 2, 3, 4]
    assert _site_matrix(_NEW_JOB) == [5, 6]
    assert _site_matrix(_NEW_JOB, more="on") == [3, 5, 6]


def test_matrix_keeps_six_shards_when_the_site_is_off() -> None:
    assert _shard_matrix(second_site="") == [1, 2, 3, 4, 5, 6]


@pytest.mark.parametrize(
    "outputs",
    [{"single_connector": "vault"}, {"test_map": "true", "test_map_matrix": "[1]"}],
    ids=["one-connector", "test-map"],
)
def test_matrix_one_leg_runs_stay_as_today(outputs: dict[str, str]) -> None:
    assert _shard_matrix(**outputs) == [1]


def test_matrix_of_a_test_map_run_has_the_jobs_that_the_pick_asked_for() -> None:
    assert _shard_matrix(test_map="true", test_map_matrix="[1, 2, 3]") == [1, 2, 3]
    # A pick that was not stored runs all six shards, whatever its number of jobs.
    assert _shard_matrix(test_map="false", test_map_matrix="[1, 2, 3]") == [1, 2, 3, 4, 5, 6]


def test_the_normal_shard_job_keeps_its_runner_line() -> None:
    assert _ci_jobs()["python-unit-shard"]["runs-on"] == (
        "${{ github.event_name == 'merge_group' && 'meho-runners-ci-heavy-queue' "
        "|| 'meho-runners-ci-heavy' }}"
    )


@pytest.mark.parametrize(("attempt", "label"), [("1", _SITE_LABEL), ("2", _HEAVY), ("3", _HEAVY)])
def test_new_job_uses_the_site_only_on_the_first_attempt(attempt: str, label: str) -> None:
    runs_on = _ci_jobs()[_NEW_JOB]["runs-on"]
    assert _expression(runs_on, {"github.run_attempt": attempt}) == label


def test_new_job_runs_only_for_a_pull_request_from_this_repository() -> None:
    job = _ci_jobs()[_NEW_JOB]
    condition = " ".join(job["if"].split())
    assert condition == (
        "github.event_name == 'pull_request' && "
        "github.event.pull_request.head.repo.full_name == github.repository && "
        "needs.changes.outputs.second_site == 'on'"
    )
    assert job["needs"] == "changes"
    assert job["name"] == "Python unit shard ${{ matrix.shard }}/6"


def test_required_check_names_did_not_change() -> None:
    jobs = _ci_jobs()
    assert jobs["python-unit-lane"]["name"] == "Python (ruff + mypy + pytest)"
    assert jobs["python-integration"]["name"] == "Python (integration testcontainers)"
    assert "format('Python unit shard {0}/6', matrix.shard)" in jobs["python-unit-shard"]["name"]


# --- No secret on the second site ------------------------------------------------


# The `secrets` context: `secrets.X`, `secrets['X']`, `toJSON(secrets)`. Not
# part of a longer word such as `repo_secrets.sh` or `REQUIRE_SECRETS`.
_SECRETS_CONTEXT = re.compile(r"(?<![\w./-])secrets\b", re.IGNORECASE)


def _without_comments(text: str) -> str:
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))


def _assert_no_secret_environment_or_id_token(text: str) -> None:
    assert _SECRETS_CONTEXT.search(text) is None, _SECRETS_CONTEXT.search(text)
    assert re.search(r"^\s*environment\s*:", text, re.M) is None
    assert "id-token" not in text


def test_new_job_names_no_secret_environment_or_id_token() -> None:
    _assert_no_secret_environment_or_id_token(_without_comments(_job_text(_NEW_JOB)))
    # The job as GitHub reads it: with every alias filled in.
    job = _ci_jobs()[_NEW_JOB]
    _assert_no_secret_environment_or_id_token(yaml.safe_dump(job))
    assert "environment" not in job
    assert job["permissions"] == {"contents": "read"}
    # GitHub gives the workflow-level parts of ci.yml to this job too.
    _assert_ci_outside_jobs_names_no_secret(_CI.read_text())


def _assert_ci_outside_jobs_names_no_secret(text: str) -> None:
    """GitHub gives the workflow-level parts (such as ``env:``) to every job."""
    workflow = yaml.safe_load(text)
    outside = {key: value for key, value in workflow.items() if key != "jobs"}
    assert _SECRETS_CONTEXT.search(yaml.safe_dump(outside)) is None, outside
    # The raw lines of every top-level part that is not `jobs:`, as written.
    raw: list[str] = []
    in_jobs = False
    for line in _without_comments(text).splitlines():
        if line and not line[0].isspace():
            in_jobs = line.startswith("jobs:")
        if not in_jobs:
            raw.append(line)
    found = _SECRETS_CONTEXT.search("\n".join(raw))
    assert found is None, found


def test_ci_outside_the_jobs_names_no_secret() -> None:
    _assert_ci_outside_jobs_names_no_secret(_CI.read_text())


@pytest.mark.parametrize(
    "entry",
    [
        "env:\n  HF_TOKEN: ${{ secrets.HF_TOKEN }}\n",
        "env:\n  ALL: ${{ toJSON(secrets) }}\n",
        "env:\n  T: ${{ secrets['HF_TOKEN'] }}\n",
        "defaults:\n  run:\n    shell: bash\nenv:\n  T: ${{ secrets.X }}\n",
        "env:\n  T: ${{ secrets.SHARED_TOKEN }}\n",
        "env:\n  T: ${{ secrets.SH }}\n",
    ],
)
def test_ci_outside_the_jobs_check_finds_a_secret(entry: str) -> None:
    text = _CI.read_text().replace("\njobs:\n", f"\n{entry}jobs:\n", 1)
    with pytest.raises(AssertionError):
        _assert_ci_outside_jobs_names_no_secret(text)
    # Also when the part comes after `jobs:`.
    with pytest.raises(AssertionError):
        _assert_ci_outside_jobs_names_no_secret(_CI.read_text() + entry)


def test_smoke_workflow_names_no_secret_environment_or_id_token() -> None:
    raw = (_WORKFLOWS / _SMOKE_WORKFLOW).read_text()
    _assert_no_secret_environment_or_id_token(_without_comments(raw))
    workflow = _workflow(_SMOKE_WORKFLOW)
    _assert_no_secret_environment_or_id_token(yaml.safe_dump(workflow))
    assert workflow["permissions"] == {"contents": "read"}
    assert set(workflow["jobs"]["smoke"]) == {
        "name",
        "if",
        "runs-on",
        "cache-mode",
        "timeout-minutes",
        "steps",
    }


def test_smoke_job_has_no_cache_access() -> None:
    """``cache-mode: none``: GitHub gives the job no cache access at all."""
    assert _workflow(_SMOKE_WORKFLOW)["jobs"]["smoke"].get("cache-mode") == "none"


def test_a_secret_in_the_second_site_job_or_the_workflow_env_is_found() -> None:
    text = _CI.read_text()
    secret = "${{ secrets.SHARED_TOKEN }}"
    marker = _SYNC_IN_THE_SECOND_SITE_JOB
    assert text.count(marker) == 1
    extra = f"      - name: Extra\n        run: echo {secret}\n"
    in_step = text.replace(marker, _SYNC_ALIAS + extra + marker.removeprefix(_SYNC_ALIAS), 1)
    job = yaml.safe_load(in_step)["jobs"][_NEW_JOB]
    with pytest.raises(AssertionError):
        _assert_no_secret_environment_or_id_token(yaml.safe_dump(job))
    in_env = text.replace("\njobs:\n", f"\nenv:\n  T: {secret}\njobs:\n", 1)
    assert "\nenv:\n" not in text
    with pytest.raises(AssertionError):
        _assert_ci_outside_jobs_names_no_secret(in_env)


@pytest.mark.parametrize(
    "text",
    [
        "x: ${{ secrets.HF_TOKEN }}",
        "x: ${{ secrets['HF_TOKEN'] }}",
        "x: ${{ toJSON(secrets) }}",
        "if: secrets.A != ''",
        "x: ${{ secrets.SHARED_TOKEN }}",
        "x: ${{ secrets.SH }}",
        "    environment: release",
        "      id-token: write",
    ],
)
def test_the_text_check_finds_each_form(text: str) -> None:
    with pytest.raises(AssertionError):
        _assert_no_secret_environment_or_id_token(text)


def test_the_text_check_allows_names_that_only_look_alike() -> None:
    _assert_no_secret_environment_or_id_token(
        'REQUIRE_SECRETS: "false"\nrun: bash scripts/ci/repo_secrets.sh\n'
        "- name: Sync Python environment (locked)\n"
    )


def test_only_two_places_name_the_site_label() -> None:
    found: dict[str, int] = {}
    for path in sorted(_WORKFLOWS.glob("*.y*ml")):
        count = path.read_text().count(_SITE_LABEL)
        if count:
            found[path.name] = count
    assert set(found) == {"ci.yml", _SMOKE_WORKFLOW}, found
    assert _job_text(_NEW_JOB).count(_SITE_LABEL) == found["ci.yml"], (
        "in ci.yml only the job python-unit-shard-second-site may name the label"
    )
    assert _workflow(_SMOKE_WORKFLOW)["jobs"]["smoke"]["runs-on"] == _SITE_LABEL


def test_smoke_workflow_has_no_pull_request_trigger() -> None:
    workflow = _workflow(_SMOKE_WORKFLOW)
    # PyYAML reads the bare `on:` key as the boolean True.
    assert set(workflow[True]) == {"workflow_dispatch", "schedule"}
    assert "pull_request" not in workflow[True]
    assert "pull_request_target" not in workflow[True]


def test_smoke_workflow_is_safe_by_construction() -> None:
    workflow = _workflow(_SMOKE_WORKFLOW)
    assert workflow[True]["schedule"] == [{"cron": "7,37 * * * *"}]
    assert workflow["concurrency"]["cancel-in-progress"] is True
    job = workflow["jobs"]["smoke"]
    assert "env" not in job, "a private value must stay on the pod, not in the log"
    checkout = job["steps"][0]
    assert checkout["with"] == {"persist-credentials": False}
    for step in job["steps"]:
        assert "env" not in step, "the runner prints a step's env block in the public log"
    args = job["steps"][-1]["run"].split()
    assert args[:3] == ["bash", "scripts/ci/second_site_smoke.sh", "--test-images"]
    assert args[3] == ".github/workflows/ci.yml"
    assert args[4] == "--ubuntu-packages"
    assert args[5] == "https://github.com"
    # --ubuntu-packages checks the archive itself, not as a URL of the list.
    assert not any("ubuntu.com" in arg for arg in args)


@pytest.mark.parametrize("workflow", ["second-site-smoke.yml", "third-site-smoke.yml"])
def test_smoke_schedule_runs_while_the_site_is_switched_off(workflow: str) -> None:
    """A site that was down can show on the schedule that it is back."""
    jobs = _workflow(workflow)["jobs"]
    assert set(jobs) == {"smoke"}
    # Only this repository, so a fork gets no job that waits for a runner.
    assert jobs["smoke"]["if"] == "github.repository == 'evoila/meho'"
    assert "needs" not in jobs["smoke"]
    assert "MEHO_CI_SECOND_SITE" not in (_WORKFLOWS / workflow).read_text()
    assert "MEHO_CI_THIRD_SITE" not in (_WORKFLOWS / workflow).read_text()


def test_upper_case_on_leaves_the_site_off(tmp_path: Path) -> None:
    value, _ = _pick(tmp_path, runs=[_smoke_run(60)], MEHO_CI_SECOND_SITE="ON")
    assert value == ""


def test_smoke_pulls_every_image_of_a_unit_shard_in_the_same_way(tmp_path: Path) -> None:
    """The smoke reads the real ci.yml. The other list is what the shard's own steps pull."""
    github_env = tmp_path / "github_env"
    github_env.touch()
    script = _step(_NEW_JOB, "Use the public test images")["run"]
    env = {"GITHUB_WORKSPACE": str(_REPO_ROOT), "GITHUB_ENV": str(github_env)}
    assert _bash_step(script, tmp_path, {**env, "REQUIRE_SECRETS": "false"}).returncode == 0
    shard = [line.split("=", 1)[1] for line in github_env.read_text().splitlines()]
    assert len(shard) >= 5

    result, calls = _smoke(tmp_path, _ADDRESS, _REACH, images_file=_CI)

    assert result.returncode == 0, result.stdout + result.stderr
    pulled = [call.split()[-1] for call in calls if call.startswith("docker pull")]
    assert sorted(pulled) == sorted(shard)
    assert f"{len(shard)} test image(s) pulled" in result.stdout

    step = _step(_NEW_JOB, "Pull the test images")
    assert _smoke_setting("pull_max_seconds") == step["env"]["PULL_TIME_LIMIT"]
    assert _smoke_setting("pull_step_seconds") == step["timeout-minutes"] * 60
    assert step["run"].endswith('/scripts/ci/pull_test_images.sh"')


def test_only_the_second_site_watchdog_may_cancel_a_run() -> None:
    writers = sorted(
        name
        for name, job in _ci_jobs().items()
        if (job.get("permissions") or {}).get("actions") == "write"
    )
    assert writers == ["second-site-watchdog"]


# --- The same test steps in both shard jobs --------------------------------------


def _step(job: str, name: str) -> dict[str, Any]:
    for step in _ci_jobs()[job]["steps"]:
        if step.get("name") == name:
            return cast("dict[str, Any]", step)
    raise AssertionError(f"no step {name!r} in {job}")


def test_shared_test_steps_are_the_same_in_both_shard_jobs() -> None:
    jobs = _ci_jobs()
    normal = [s for s in jobs["python-unit-shard"]["steps"] if s["name"] not in _NORMAL_ONLY_STEPS]
    new = [s for s in jobs[_NEW_JOB]["steps"] if s["name"] not in _SECOND_SITE_ONLY_STEPS]
    assert [s["name"] for s in normal] == [s["name"] for s in new]
    assert normal == new


def test_shared_test_steps_are_aliases_not_copies() -> None:
    """The new job takes each shared step from python-unit-shard by alias."""
    raw = _job_text(_NEW_JOB)
    aliases = re.findall(r"^      - \*(unit-[a-z0-9-]+)$", raw, re.M)
    normal_raw = _job_text("python-unit-shard")
    anchors = re.findall(r"^      - &(unit-[a-z0-9-]+)$", normal_raw, re.M)
    assert aliases == anchors
    names = [s["name"] for s in _ci_jobs()[_NEW_JOB]["steps"]]
    assert len(aliases) == len(names) - len(_SECOND_SITE_ONLY_STEPS)


def test_the_steps_that_differ_are_in_the_same_order() -> None:
    names = [s["name"] for s in _ci_jobs()[_NEW_JOB]["steps"]]
    assert names[:3] == [
        "Check that this runner is on the second site",
        "Checkout",
        "Use the public test images",
    ]
    normal = [s["name"] for s in _ci_jobs()["python-unit-shard"]["steps"]]
    guard = "Embedding-model drift guard (evoila/meho#574)"
    assert names[names.index(guard) - 1] == "Restore the fastembed model from the cache"
    assert normal[normal.index(guard) - 1] == "Cache fastembed model (drift-guard + slow-lane)"
    assert names[names.index(guard) + 1] == normal[normal.index(guard) + 1]
    for name in ("Install uv", "Restore the spaCy model from the cache"):
        assert names[names.index(name) + 1] == normal[normal.index(name) + 1]
    for steps in (names, normal):
        assert steps[steps.index(_HIDE_STEP) - 2] == "Pytest (unit shard ${{ matrix.shard }}/6)"
        assert steps[steps.index(_HIDE_STEP) - 1] == "Check the skipped tests of this shard"
        assert steps[steps.index(_HIDE_STEP) + 1] == (
            "Upload per-test times (input for the shard split)"
        )


def test_hide_step_is_the_same_as_in_the_normal_job_without_its_env() -> None:
    normal = dict(_step("python-unit-shard", _HIDE_STEP))
    assert set(normal.pop("env")) == {"CI_IMAGE_PROXY"}
    assert _step(_NEW_JOB, _HIDE_STEP) == normal


def test_each_report_upload_of_the_second_site_job_needs_the_hide_step() -> None:
    steps = _ci_jobs()[_NEW_JOB]["steps"]
    names = [s["name"] for s in steps]
    hide = names.index(_HIDE_STEP)
    uploads = [
        i
        for i, s in enumerate(steps)
        if str(s.get("uses", "")).startswith("actions/upload-artifact@")
    ]
    assert uploads
    for index in uploads:
        assert index > hide, names[index]
        assert "steps.hide-proxy-name.outcome == 'success'" in steps[index]["if"]


def test_second_site_job_has_the_time_limit_of_the_normal_job_times_its_factor() -> None:
    # The site is slower than our own pool (tests/test_ci_runner_site_time_factor.py).
    # A later attempt runs on our own pool: no factor, and the normal cap.
    jobs = _ci_jobs()
    normal = jobs["python-unit-shard"]["timeout-minutes"]
    first = {"github.run_attempt": "1"}
    factor = float(_expression(jobs[_NEW_JOB]["env"]["MEHO_CI_SITE_TIME_FACTOR"], first))
    assert _expression(jobs[_NEW_JOB]["timeout-minutes"], first) == math.ceil(normal * factor)
    later = {"github.run_attempt": "2"}
    assert _expression(jobs[_NEW_JOB]["env"]["MEHO_CI_SITE_TIME_FACTOR"], later) == ""
    assert _expression(jobs[_NEW_JOB]["timeout-minutes"], later) == normal


# --- The second-site job restores caches and never saves one ---------------------

# A setup action with a cache option: (the option that turns the cache on, its
# default, the option that turns saving off, or None when it has none).
_SETUP_CACHES: dict[str, tuple[str, str, str | None]] = {
    "astral-sh/setup-uv@": ("enable-cache", "auto", "save-cache"),
    "actions/setup-python@": ("cache", "", None),
    "actions/setup-node@": ("cache", "", None),
    "actions/setup-go@": ("cache", "true", None),
    "actions/setup-java@": ("cache", "", None),
}


def _cache_saving_steps(steps: list[dict[str, Any]]) -> list[str]:
    found: list[str] = []
    for step in steps:
        uses = str(step.get("uses", ""))
        options = step.get("with") or {}
        name = str(step.get("name", uses))
        if uses.startswith(("actions/cache/save@", "actions/cache@")):
            found.append(name)
            continue
        for action, (switch, default, save) in _SETUP_CACHES.items():
            if not uses.startswith(action):
                continue
            cache_on = str(options.get(switch, default)).lower() not in ("false", "")
            save_off = save is not None and str(options.get(save, "")).lower() == "false"
            if cache_on and not save_off:
                found.append(name)
    return found


def _second_site_saving_steps(text: str) -> list[str]:
    # yaml fills in every alias, so a save step in a shared step counts too.
    return _cache_saving_steps(_ci_jobs(text)[_NEW_JOB]["steps"])


def test_second_site_job_has_read_only_cache_access() -> None:
    """``cache-mode: read``: GitHub lets the job's token restore caches, never save one."""
    assert _ci_jobs()[_NEW_JOB].get("cache-mode") == "read"


def test_second_site_job_restores_caches_and_never_saves_one() -> None:
    assert _second_site_saving_steps(_CI.read_text()) == []
    uses = [str(s.get("uses", "")) for s in _ci_jobs()[_NEW_JOB]["steps"]]
    assert sum(u.startswith("actions/cache/restore@") for u in uses) == 4


def test_normal_shard_job_still_saves_its_caches() -> None:
    assert _cache_saving_steps(_ci_jobs()["python-unit-shard"]["steps"]) == [
        "Install uv",
        "Cache fastembed model (drift-guard + slow-lane)",
        "Restore the spaCy model from the cache",
        "Save the PHP package files to the cache",
        "Save the GBK locale package files to the cache",
    ]


_SAVE_STEP = (
    "      - name: Save something to the cache\n"
    "        uses: actions/cache/save@55cc8345863c7cc4c66a329aec7e433d2d1c52a9  # v6.1.0\n"
    "        with:\n"
    "          path: ~/.cache/x\n"
    "          key: x\n"
)


def _with_step_after(text: str, marker: str, step: str) -> str:
    assert text.count(marker) == 1, marker
    return text.replace(marker, marker + step, 1)


def test_save_check_finds_a_save_step_in_the_job() -> None:
    text = _CI.read_text()
    assert text.count(_SYNC_IN_THE_SECOND_SITE_JOB) == 1
    text = text.replace(
        _SYNC_IN_THE_SECOND_SITE_JOB,
        _SYNC_ALIAS + _SAVE_STEP + _SYNC_IN_THE_SECOND_SITE_JOB.removeprefix(_SYNC_ALIAS),
        1,
    )
    assert _second_site_saving_steps(text) == ["Save something to the cache"]


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("uses: actions/cache/restore@", "uses: actions/cache/save@"),
        ("uses: actions/cache/restore@", "uses: actions/cache@"),
    ],
)
def test_save_check_finds_a_save_step_in_a_shared_anchored_step(old: str, new: str) -> None:
    text = _CI.read_text()
    anchor = "      - &unit-php-restore\n"
    start = text.index(anchor)
    end = text.index("\n      - ", start + len(anchor))
    step = text[start:end]
    assert old in step
    text = text[:start] + step.replace(old, new) + text[end:]
    assert _second_site_saving_steps(text) == ["Restore the PHP package files from the cache"]


def test_save_check_finds_an_anchored_save_step_used_by_alias() -> None:
    text = _CI.read_text()
    shared = _SAVE_STEP.replace("      - name:", "      - &unit-extra-save\n        name:")
    text = text.replace("      - &unit-spacy\n", shared + "\n      - &unit-spacy\n", 1)
    text = text.replace(
        "      - *unit-spacy\n", "      - *unit-extra-save\n      - *unit-spacy\n", 1
    )
    assert _second_site_saving_steps(text) == ["Save something to the cache"]


@pytest.mark.parametrize(
    "options",
    [
        {"enable-cache": True},
        {"enable-cache": True, "save-cache": "auto"},
        {},
    ],
)
def test_save_check_finds_a_setup_action_that_saves_its_cache(options: dict[str, Any]) -> None:
    step = {"name": "Install uv", "uses": "astral-sh/setup-uv@abc", "with": options}
    assert _cache_saving_steps([step]) == ["Install uv"]


def test_save_check_allows_a_setup_action_with_its_cache_off_or_its_save_off() -> None:
    steps = [
        {"name": "a", "uses": "astral-sh/setup-uv@abc", "with": {"enable-cache": False}},
        {
            "name": "b",
            "uses": "astral-sh/setup-uv@abc",
            "with": {"enable-cache": True, "save-cache": False},
        },
        {"name": "c", "uses": "actions/setup-python@abc", "with": {"python-version": "3.13"}},
        {"name": "d", "uses": "actions/cache/restore@abc", "with": {"path": "x", "key": "x"}},
    ]
    assert _cache_saving_steps(steps) == []


def test_drift_guard_is_the_same_command_without_the_token() -> None:
    guard = "Embedding-model drift guard (evoila/meho#574)"
    normal = _step("python-unit-shard", guard)
    new = _step(_NEW_JOB, guard)
    assert new["run"] == normal["run"]
    assert new["env"] == {k: v for k, v in normal["env"].items() if k != "HF_TOKEN"}


def test_image_step_uses_the_same_image_lines_with_no_secret() -> None:
    normal = _step("python-unit-shard", "Read the CI repository secrets")["run"]
    new = _step(_NEW_JOB, "Use the public test images")
    assert new["run"] == normal.replace(" CI_IMAGE_PROXY SPEC_SHELF_REPOSITORY", "")
    assert new["env"] == {"REQUIRE_SECRETS": "false"}


def test_image_step_writes_only_public_names(tmp_path: Path) -> None:
    github_env = tmp_path / "github_env"
    github_env.touch()
    script = _step(_NEW_JOB, "Use the public test images")["run"]
    env = {"GITHUB_WORKSPACE": str(_REPO_ROOT), "GITHUB_ENV": str(github_env)}
    result = _bash_step(script, tmp_path, {**env, "REQUIRE_SECRETS": "false"})
    assert result.returncode == 0, result.stdout + result.stderr
    written = dict(line.split("=", 1) for line in github_env.read_text().splitlines())
    assert set(written) == {
        "MEHO_TEST_PGVECTOR_IMAGE",
        "MEHO_TEST_VALKEY_IMAGE",
        "RYUK_CONTAINER_IMAGE",
        "MEHO_TEST_VAULT_IMAGE",
        "MEHO_TEST_OPENBAO_IMAGE",
    }
    for value in written.values():
        assert value.split("/", 1)[0] == "docker.io", value


def test_new_job_has_no_login_and_no_spec_shelf() -> None:
    job = _ci_jobs()[_NEW_JOB]
    names = {s["name"] for s in job["steps"]}
    assert not names & (
        _SECRET_STEPS - {"Embedding-model drift guard (evoila/meho#574)", _HIDE_STEP}
    )
    assert set(job["env"]) == {"MEHO_CONSUMER_DOCS_ROOT", "MEHO_CI_SITE_TIME_FACTOR"}
    assert "HF_TOKEN" not in yaml.safe_dump(job)


@pytest.mark.parametrize(
    ("site", "attempt", "passes"),
    [("site2", "1", True), ("", "1", False), ("other", "1", False), ("SITE2", "1", False)],
)
def test_site_check_fails_off_the_second_site(
    tmp_path: Path, site: str, attempt: str, passes: bool
) -> None:
    step = _ci_jobs()[_NEW_JOB]["steps"][0]
    assert step["if"] == "github.run_attempt == '1'"
    result = _bash_step(step["run"], tmp_path, {"MEHO_CI_SITE": site})
    assert (result.returncode == 0) is passes, result.stdout


# --- The fan-in in both modes -----------------------------------------------------


def _fan_in(
    tmp_path: Path, *, second_site: str, shards: str, site2: str
) -> subprocess.CompletedProcess[str]:
    script = _step("python-unit-lane", "Assert lint + typecheck + every pytest shard passed")["run"]
    assert "${{" not in script
    values = {
        "IS_FORK_PR": "false",
        "CHANGES_RESULT": "success",
        "CHANGES_DOCS_ONLY": "false",
        "CHANGES_BACKEND_PYTHON": "true",
        "CHANGES_SINGLE_CONNECTOR": "",
        "LINT_RESULT": "success",
        "SHARDS_RESULT": shards,
        "CHANGES_SECOND_SITE": second_site,
        "SECOND_SITE_RESULT": site2,
        "CHANGES_THIRD_SITE": "",
        "THIRD_SITE_RESULT": "skipped",
        "CHANGES_PR_HOSTED": "",
        "HOSTED_RESULT": "skipped",
        "OUTSIDE_RESULT": "skipped",
        "LIGHT_RESULT": "success",
        "INTEGRATION_PR_RESULT": "skipped",
    }
    return _bash_step(script, tmp_path, values)


@pytest.mark.parametrize(
    ("second_site", "shards", "site2", "passes"),
    [
        # Site on: both shard jobs must succeed.
        ("on", "success", "success", True),
        ("on", "success", "failure", False),
        ("on", "success", "cancelled", False),
        ("on", "success", "skipped", False),
        ("on", "failure", "success", False),
        ("on", "skipped", "success", False),
        # Site off: the new job must be skipped, the rest as today.
        ("", "success", "skipped", True),
        ("", "failure", "skipped", False),
        ("", "success", "success", False),
        ("", "success", "failure", False),
    ],
)
def test_fan_in_result(
    tmp_path: Path, second_site: str, shards: str, site2: str, passes: bool
) -> None:
    result = _fan_in(tmp_path, second_site=second_site, shards=shards, site2=site2)
    assert (result.returncode == 0) is passes, result.stdout + result.stderr


def test_fan_in_needs_both_shard_jobs() -> None:
    lane = _ci_jobs()["python-unit-lane"]
    assert lane["needs"] == [
        "changes",
        "python-lint",
        "python-unit-shard",
        _NEW_JOB,
        "python-unit-shard-third-site",
        "python-unit-shard-hosted",
        "python-outside-backend",
        "python-light-tests",
        "python-integration-pr",
    ]
    assert lane["if"] == "always()"


# --- The decision: pick_second_site.sh -------------------------------------------


# --- Artifacts of the second site never reach the usual runners --------------

_ARTIFACT_RULE = "# No job on the usual runners runs anything from an artifact of this job."
_TEMPLATE = re.compile(r"\$\{\{.*?\}\}")


def _artifact_steps(job: dict[str, Any], action: str) -> list[dict[str, Any]]:
    return [s for s in job.get("steps", []) if f"actions/{action}-artifact@" in s.get("uses", "")]


def _uploaders(jobs: dict[str, Any], artifact: str) -> set[str]:
    found = set()
    for name, job in jobs.items():
        for step in _artifact_steps(job, "upload"):
            parts = _TEMPLATE.split(step["with"]["name"])
            if re.fullmatch(".+".join(map(re.escape, parts)), artifact):
                found.add(name)
    return found


def _coverage_download_problems(jobs: dict[str, Any]) -> list[str]:
    problems = []
    downloads = _artifact_steps(jobs["python-coverage-combine"], "download")
    if not downloads:
        problems.append("the coverage job downloads nothing")
    for step in downloads:
        artifact = step.get("with", {}).get("name")
        if not artifact or _TEMPLATE.search(artifact) or "pattern" in step["with"]:
            problems.append(f"not one fixed artifact name: {step.get('with')}")
            continue
        uploaders = _uploaders(jobs, artifact)
        if not uploaders:
            problems.append(f"{artifact}: no job uploads it")
        for name in uploaders:
            if name == _NEW_JOB or _SITE_LABEL in str(jobs[name].get("runs-on")):
                problems.append(f"{artifact}: uploaded by {name}")
    return problems


def test_second_site_job_states_the_artifact_rule() -> None:
    assert _ARTIFACT_RULE in _job_text(_NEW_JOB)


def test_coverage_job_downloads_only_artifacts_of_the_usual_runners() -> None:
    assert _coverage_download_problems(_ci_jobs()) == []


def test_coverage_download_check_finds_an_artifact_of_the_second_site() -> None:
    jobs = _ci_jobs()
    step = _artifact_steps(jobs["python-coverage-combine"], "download")[0]
    step["with"]["name"] = "python-unit-shard-junit-4"
    assert _coverage_download_problems(jobs) == [
        f"python-unit-shard-junit-4: uploaded by {_NEW_JOB}"
    ]
    step["with"] = {"pattern": "python-*"}
    assert _coverage_download_problems(jobs) == [
        "not one fixed artifact name: {'pattern': 'python-*'}"
    ]


def _iso(age_seconds: int) -> str:
    moment = dt.datetime.now(dt.UTC) - dt.timedelta(seconds=age_seconds)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _smoke_run(
    age_seconds: int,
    conclusion: str = "success",
    head: str | None = _REPO,
    branch: str = "main",
    repo: str | None = _REPO,
    run_id: int = 4242,
    attempt: int = 1,
    status: str = "completed",
    run_number: int | None = None,
) -> dict[str, Any]:
    run: dict[str, Any] = {
        "id": run_id,
        "run_number": run_id if run_number is None else run_number,
        "run_attempt": attempt,
        "status": status,
        "conclusion": conclusion,
        "head_branch": branch,
        "run_started_at": _iso(age_seconds),
    }
    if head is not None:
        run["head_repository"] = {"full_name": head}
    if repo is not None:
        run["repository"] = {"full_name": repo}
    return run


def _pick(
    tmp_path: Path,
    *,
    runs: list[dict[str, Any]] | None = None,
    jobs: list[dict[str, Any]] | None = None,
    jobs_body: str | None = None,
    site_runs: dict[str, str] | None = None,
    site_jobs: dict[int, str] | None = None,
    gh_body: str | None = None,
    **overrides: str | None,
) -> tuple[str, subprocess.CompletedProcess[str]]:
    """Run the picker.

    ``runs`` and ``jobs`` answer the reads of the newest finished smoke run. ``site_runs``
    answers the run list of a workflow file that uses the site, and
    ``site_jobs`` the jobs of a run by its id. Both are raw ``gh`` answers,
    ``FAIL`` makes ``gh`` fail, and by default a list is empty. A key
    ``"<workflow>.p<page>"`` in ``site_runs`` answers only that page.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    answer = tmp_path / "answer.json"
    answer.write_text(json.dumps({"workflow_runs": runs if runs is not None else []}))
    jobs_answer = tmp_path / "jobs.json"
    jobs_answer.write_text(json.dumps({"jobs": jobs if jobs is not None else [_smoke_job()]}))
    site_dir = tmp_path / "site"
    site_dir.mkdir()
    for workflow, site_answer in (site_runs or {}).items():
        (site_dir / f"runs-{workflow}").write_text(site_answer)
    for run_id, site_answer in (site_jobs or {}).items():
        (site_dir / f"jobs-{run_id}").write_text(site_answer)
    calls = tmp_path / "calls.log"
    jobs_reply = jobs_body if jobs_body is not None else f'cat "{jobs_answer}"'
    body = (
        gh_body
        if gh_body is not None
        else (
            f'echo "$*" >> "{calls}"\n'
            'case "$*" in\n'
            f'  *"status=completed"*) cat "{answer}" ;;\n'
            f'  *"/attempts/"*) {jobs_reply} ;;\n'
            '  *"/actions/workflows/"*)\n'
            '    args="$*"; rest="${args#*/actions/workflows/}"\n'
            f'    file="{site_dir}/runs-${{rest%%/*}}"; empty=\'{{"workflow_runs": []}}\' ;;\n'
            '  *"/actions/runs/"*)\n'
            '    args="$*"; rest="${args#*/actions/runs/}"\n'
            f'    file="{site_dir}/jobs-${{rest%%/*}}"; empty=\'{{"jobs": []}}\' ;;\n'
            "  *) exit 1 ;;\n"
            "esac\n"
            'if [ -n "${file:-}" ]; then\n'
            '  case "$*" in *"&page="*) page="${args##*&page=}"; page="${page%%&*}" ;; '
            "*) page=1 ;; esac\n"
            '  if [ -f "$file.p$page" ]; then file="$file.p$page"; fi\n'
            '  if [ ! -f "$file" ]; then echo "$empty"; exit 0; fi\n'
            '  if [ "$(cat "$file")" = FAIL ]; then exit 1; fi\n'
            '  cat "$file"\n'
            "fi"
        )
    )
    _fake(bin_dir, "gh", body)
    output = tmp_path / "output.txt"
    env: dict[str, str | None] = {
        "GITHUB_OUTPUT": str(output),
        "MEHO_CI_SECOND_SITE": "on",
        "EVENT_NAME": "pull_request",
        "HEAD_REPO": _REPO,
        "ACTOR": "someone",
        "COVERAGE_LABEL": "false",
        "RUN_ATTEMPT": "1",
        "DOCS_ONLY": "false",
        "BACKEND_PYTHON": "true",
        "SINGLE_CONNECTOR": "",
        "TEST_MAP": "false",
        **overrides,
    }
    result = _run(_PICK, tmp_path, {k: v for k, v in env.items() if v is not None})
    assert result.returncode == 0, result.stderr
    # One answer and one notice per site: the second site first, then the third.
    # Each site's extra shard comes right after the answer of the site.
    lines = output.read_text().splitlines()
    assert [line.split("=")[0] for line in lines] == [
        "second_site",
        "second_site_more",
        "third_site",
        "third_site_more",
    ], lines
    notices = [line for line in result.stdout.splitlines() if line.startswith("::notice")]
    assert len(notices) == 2, result.stdout
    assert notices[0].startswith("::notice title=Unit shards 5-6::")
    assert notices[1].startswith("::notice title=Unit shard 4::")
    # The checks below read only the notice of the second site.
    result.stdout = notices[0]
    return lines[0].removeprefix("second_site="), result


def _smoke_job(conclusion: str = "success", name: str = _SMOKE_JOB) -> dict[str, Any]:
    return {"name": name, "conclusion": conclusion}


def _gh_calls(tmp_path: Path) -> list[str]:
    calls = tmp_path / "calls.log"
    return calls.read_text().splitlines() if calls.exists() else []


def test_pick_uses_the_site_after_a_recent_smoke_pass(tmp_path: Path) -> None:
    value, result = _pick(tmp_path, runs=[_smoke_run(600)])
    assert value == "on"
    assert "use the second runner site" in result.stdout
    runs_call, jobs_call, *_ = _gh_calls(tmp_path)
    assert f"repos/{_REPO}/actions/workflows/{_SMOKE_WORKFLOW}/runs?branch=main" in runs_call
    assert "status=completed" in runs_call
    assert f"repos/{_REPO}/actions/runs/4242/attempts/1/jobs" in jobs_call


def test_pick_reads_the_jobs_of_the_newest_pass_and_its_attempt(tmp_path: Path) -> None:
    runs = [_smoke_run(9000, run_id=1), _smoke_run(60, run_id=2, attempt=3), _smoke_run(5000)]
    value, _ = _pick(tmp_path, runs=runs)
    assert value == "on"
    assert f"repos/{_REPO}/actions/runs/2/attempts/3/jobs" in _gh_calls(tmp_path)[1]


def test_smoke_job_name_matches_the_workflow() -> None:
    assert _workflow("second-site-smoke.yml")["jobs"]["smoke"]["name"] == _SMOKE_JOB
    assert f'site2_smoke_job="{_SMOKE_JOB}"' in _PICK.read_text()


@pytest.mark.parametrize(
    "jobs",
    [
        pytest.param([_smoke_job("skipped")], id="smoke-skipped"),
        pytest.param(
            [_smoke_job(name="Check the switch of the second runner site")], id="only-switch"
        ),
        pytest.param([_smoke_job("failure")], id="smoke-failed"),
        pytest.param([_smoke_job("cancelled")], id="smoke-cancelled"),
        pytest.param([], id="no-jobs"),
    ],
)
def test_pick_needs_the_smoke_job_itself_to_pass(
    tmp_path: Path, jobs: list[dict[str, Any]]
) -> None:
    # The workflow run passed, but no runner of the site ran the smoke job.
    switch = _smoke_job(name="Check the switch of the second runner site")
    value, result = _pick(tmp_path, runs=[_smoke_run(60)], jobs=[switch, *jobs])
    assert value == ""
    assert "the smoke job did not pass" in result.stdout


def test_skipped_smoke_job_keeps_all_six_shards_on_the_usual_pool(tmp_path: Path) -> None:
    value, _ = _pick(tmp_path, runs=[_smoke_run(60)], jobs=[_smoke_job("skipped")])
    assert value == ""
    assert _shard_matrix(second_site=value) == [1, 2, 3, 4, 5, 6]


def test_pick_jobs_api_error(tmp_path: Path) -> None:
    value, result = _pick(tmp_path, runs=[_smoke_run(60)], jobs_body="echo 'HTTP 500' >&2; exit 1")
    assert value == ""
    assert "could not read the jobs" in result.stdout


@pytest.mark.parametrize("body", ["echo not-json", "echo '{}'", """echo '{"jobs": "x"}'"""])
def test_pick_odd_jobs_answer(tmp_path: Path, body: str) -> None:
    value, _ = _pick(tmp_path, runs=[_smoke_run(60)], jobs_body=body)
    assert value == ""


@pytest.mark.parametrize("field", ["id", "run_attempt"])
def test_pick_run_without_id_or_attempt(tmp_path: Path, field: str) -> None:
    run = _smoke_run(60)
    del run[field]
    value, _ = _pick(tmp_path, runs=[run])
    assert value == ""


@pytest.mark.parametrize("switch", [None, "", "off", "true", "ON", "on "])
def test_pick_variable_off(tmp_path: Path, switch: str | None) -> None:
    value, result = _pick(tmp_path, runs=[_smoke_run(60)], MEHO_CI_SECOND_SITE=switch)
    assert value == ""
    assert "today's pool: the second runner site is not switched on" in result.stdout
    assert _gh_calls(tmp_path) == []


@pytest.mark.parametrize(
    "event", ["merge_group", "schedule", "push", "workflow_dispatch", "pull_request_target", ""]
)
def test_pick_only_a_pull_request(tmp_path: Path, event: str) -> None:
    value, result = _pick(tmp_path, runs=[_smoke_run(60)], EVENT_NAME=event)
    assert value == ""
    assert "today's pool: only a pull request run" in result.stdout
    assert _gh_calls(tmp_path) == []


@pytest.mark.parametrize("head", ["stranger/fork", "", None])
def test_pick_fork(tmp_path: Path, head: str | None) -> None:
    value, result = _pick(tmp_path, runs=[_smoke_run(60)], HEAD_REPO=head)
    assert value == ""
    assert "fork" in result.stdout


def test_pick_dependabot(tmp_path: Path) -> None:
    value, result = _pick(tmp_path, runs=[_smoke_run(60)], ACTOR="dependabot[bot]")
    assert value == ""
    assert "Dependabot" in result.stdout


_SITE_CASES = [
    pytest.param([600], id="recent-pass"),
    pytest.param([40 * 60], id="pass-near-the-limit"),
    pytest.param([9000, 60], id="newest-of-many"),
]


@pytest.mark.parametrize("ages", _SITE_CASES)
def test_pick_coverage_label_keeps_the_usual_runners(tmp_path: Path, ages: list[int]) -> None:
    # Made here, not at collection time: a slow run must not age a result past the limit.
    runs = [_smoke_run(age, run_id=i, attempt=i) for i, age in enumerate(ages, start=1)]
    (tmp_path / "without").mkdir()
    (tmp_path / "with").mkdir()
    assert _pick(tmp_path / "without", runs=runs)[0] == "on"
    value, result = _pick(tmp_path / "with", runs=runs, COVERAGE_LABEL="true")
    assert value == ""
    assert "ci-coverage-validate" in result.stdout
    assert _gh_calls(tmp_path / "with") == []


@pytest.mark.parametrize("label", ["", "False", None])
def test_pick_unknown_coverage_label_keeps_the_usual_runners(
    tmp_path: Path, label: str | None
) -> None:
    value, result = _pick(tmp_path, runs=[_smoke_run(60)], COVERAGE_LABEL=label)
    assert value == ""
    assert "ci-coverage-validate" in result.stdout


@pytest.mark.parametrize("attempt", ["2", "3", "", None])
def test_pick_attempt_2(tmp_path: Path, attempt: str | None) -> None:
    value, result = _pick(tmp_path, runs=[_smoke_run(60)], RUN_ATTEMPT=attempt)
    assert value == ""
    assert "re-run" in result.stdout


@pytest.mark.parametrize(
    "overrides",
    [
        pytest.param({"DOCS_ONLY": "true"}, id="docs-only"),
        pytest.param({"DOCS_ONLY": ""}, id="docs-only-unknown"),
        pytest.param({"BACKEND_PYTHON": "false"}, id="no-backend-change"),
        pytest.param({"BACKEND_PYTHON": ""}, id="backend-unknown"),
        pytest.param({"SINGLE_CONNECTOR": "vault"}, id="one-connector"),
        pytest.param({"TEST_MAP": "true"}, id="test-map"),
    ],
)
def test_pick_only_when_six_shards_run(tmp_path: Path, overrides: dict[str, Any]) -> None:
    value, result = _pick(tmp_path, runs=[_smoke_run(60)], **overrides)
    assert value == ""
    assert "does not run all six unit shards" in result.stdout


def test_pick_counts_a_pass_just_inside_the_limit(tmp_path: Path) -> None:
    value, _ = _pick(tmp_path, runs=[_smoke_run(45 * 60 - 120)])
    assert value == "on"


def test_pick_old_smoke_run(tmp_path: Path) -> None:
    value, result = _pick(tmp_path, runs=[_smoke_run(45 * 60 + 120)])
    assert value == ""
    assert "old" in result.stdout


def test_pick_no_smoke_run(tmp_path: Path) -> None:
    value, result = _pick(tmp_path, runs=[])
    assert value == ""
    assert "no finished smoke run" in result.stdout


def test_pick_uses_the_newest_pass_in_any_order(tmp_path: Path) -> None:
    value, _ = _pick(tmp_path, runs=[_smoke_run(9000), _smoke_run(60), _smoke_run(5000)])
    assert value == "on"


@pytest.mark.parametrize("conclusion", ["failure", "cancelled", "timed_out"])
def test_pick_a_newer_failed_smoke_run_after_an_older_pass_keeps_the_site_off(
    tmp_path: Path, conclusion: str
) -> None:
    """The site stops at once when its newest smoke run fails, not 45 minutes later."""
    runs = [_smoke_run(1200, run_id=1), _smoke_run(60, conclusion=conclusion, run_id=2)]
    value, result = _pick(tmp_path, runs=runs)
    assert value == ""
    assert f"the newest finished smoke run did not pass (it ended as {conclusion})" in (
        result.stdout
    )
    # The jobs of the older pass are not read.
    assert not any("/attempts/" in call for call in _gh_calls(tmp_path))


def test_pick_a_newer_passed_smoke_run_after_an_older_failure_uses_the_site(
    tmp_path: Path,
) -> None:
    runs = [_smoke_run(60, run_id=2), _smoke_run(1200, conclusion="failure", run_id=1)]
    value, result = _pick(tmp_path, runs=runs)
    assert value == "on"
    assert "a smoke check passed there" in result.stdout
    assert f"repos/{_REPO}/actions/runs/2/attempts/1/jobs" in _gh_calls(tmp_path)[1]


@pytest.mark.parametrize("failed_first", [True, False])
@pytest.mark.parametrize("newer", ["failure", "success"])
def test_pick_breaks_a_tie_of_the_start_second_by_the_run_number(
    tmp_path: Path, newer: str, failed_first: bool
) -> None:
    """Two runs that started in the same second: the higher run number is the newest."""
    older = "success" if newer == "failure" else "failure"
    new_run = _smoke_run(60, conclusion=newer, run_id=2, run_number=2)
    old_run = _smoke_run(60, conclusion=older, run_id=1, run_number=1)
    old_run["run_started_at"] = new_run["run_started_at"]
    runs = [new_run, old_run] if (newer == "failure") == failed_first else [old_run, new_run]
    value, result = _pick(tmp_path, runs=runs)
    if newer == "failure":
        assert value == ""
        assert "the newest finished smoke run did not pass (it ended as failure)" in (result.stdout)
    else:
        assert value == "on"
        assert f"repos/{_REPO}/actions/runs/2/attempts/1/jobs" in _gh_calls(tmp_path)[1]


def test_pick_skips_a_run_that_has_not_finished(tmp_path: Path) -> None:
    runs = [_smoke_run(1200, run_id=1), _smoke_run(60, status="in_progress", run_id=2)]
    value, _ = _pick(tmp_path, runs=runs)
    assert value == "on"
    assert f"repos/{_REPO}/actions/runs/1/attempts/1/jobs" in _gh_calls(tmp_path)[1]


def test_pick_reads_a_finished_run_without_a_conclusion_as_not_passed(tmp_path: Path) -> None:
    run = _smoke_run(60)
    del run["conclusion"]
    value, result = _pick(tmp_path, runs=[run])
    assert value == ""
    assert "it ended as unknown" in result.stdout


@pytest.mark.parametrize(
    "run",
    [
        pytest.param({"conclusion": "failure"}, id="failed"),
        pytest.param({"head": "stranger/fork"}, id="other-repository"),
        pytest.param({"branch": "feature"}, id="other-branch"),
        pytest.param({"head": None, "repo": None}, id="both-names-missing"),
        pytest.param({"head": None}, id="head-name-missing"),
        pytest.param({"repo": None}, id="repository-name-missing"),
        pytest.param({"head": "other/repo", "repo": "other/repo"}, id="both-another-repository"),
    ],
)
def test_pick_ignores_a_run_that_does_not_count(tmp_path: Path, run: dict[str, Any]) -> None:
    value, _ = _pick(tmp_path, runs=[_smoke_run(60, **run)])
    assert value == ""


def test_pick_treats_a_future_time_as_unknown(tmp_path: Path) -> None:
    value, _ = _pick(tmp_path, runs=[_smoke_run(-7200)])
    assert value == ""


def test_pick_api_error(tmp_path: Path) -> None:
    value, result = _pick(tmp_path, gh_body="echo 'HTTP 500' >&2; exit 1")
    assert value == ""
    assert "could not read the smoke runs" in result.stdout


@pytest.mark.parametrize(
    "body",
    [
        "echo not-json",
        "echo '{}'",
        "echo '[]'",
        """echo '{"workflow_runs": [{"conclusion": "success"}]}'""",
        """echo '{"workflow_runs": "x"}'""",
    ],
)
def test_pick_odd_answer(tmp_path: Path, body: str) -> None:
    value, _ = _pick(tmp_path, gh_body=body)
    assert value == ""


def test_pick_unreadable_time(tmp_path: Path) -> None:
    run = _smoke_run(60)
    run["run_started_at"] = "soon"
    value, _ = _pick(tmp_path, runs=[run])
    assert value == ""


# --- The picker keeps a full site free ---


def _open_runs(*run_ids: int | str, status: str = "in_progress") -> str:
    return json.dumps(
        {"workflow_runs": [{"id": i, "status": status, "event": "pull_request"} for i in run_ids]}
    )


def _site_waiting_jobs(
    count: int,
    *,
    label: str = _SITE_LABEL,
    status: str = "queued",
    other: int = 0,
    started: int = 1,
) -> str:
    """``count`` jobs with ``label`` and ``status``, ``started`` site jobs that run,
    and ``other`` jobs that wait for our own pool."""
    jobs = [{"name": "Python unit shard 5/6", "status": status, "labels": [label]}] * count
    jobs += [
        {"name": "Python unit shard 6/6", "status": "in_progress", "labels": [_SITE_LABEL]}
    ] * started
    jobs += [{"name": "Python unit shard 1/6", "status": "queued", "labels": [_HEAVY]}] * other
    return json.dumps({"jobs": jobs})


def _pick_with_queue(
    tmp_path: Path,
    site_runs: dict[str, str],
    site_jobs: dict[int, str],
) -> tuple[str, subprocess.CompletedProcess[str]]:
    return _pick(tmp_path, runs=[_smoke_run(600)], site_runs=site_runs, site_jobs=site_jobs)


def _pick_script_value(name: str) -> str:
    match = re.search(rf"^ *{name}=(.+)$", _PICK.read_text(), re.MULTILINE)
    assert match is not None, name
    return match.group(1)


def test_pick_skips_a_site_without_free_runners(tmp_path: Path) -> None:
    # Jobs in both workflows add up: in a run of ci.yml 3 wait and 3 run, in a
    # smoke run 1 waits and 1 runs. 8 jobs and shards 5-6 are more than 9 runners.
    value, result = _pick_with_queue(
        tmp_path,
        {"ci.yml": _open_runs(7), _SMOKE_WORKFLOW: _open_runs(8, status="queued")},
        {7: _site_waiting_jobs(3, started=3), 8: _site_waiting_jobs(1)},
    )
    assert value == ""
    assert (
        "today's pool: the second runner site has no free runner for this run: 4 jobs wait"
        " there, 4 jobs run there, and the site has 9 runners"
    ) in result.stdout


def test_pick_uses_a_site_where_three_jobs_wait(tmp_path: Path) -> None:
    value, result = _pick_with_queue(
        tmp_path,
        {"ci.yml": _open_runs(7, 9), _SMOKE_WORKFLOW: _open_runs(8)},
        {7: _site_waiting_jobs(2), 8: _site_waiting_jobs(1), 9: _site_waiting_jobs(0)},
    )
    assert value == "on"
    assert "and 3 jobs wait there" in result.stdout


@pytest.mark.parametrize("status", ["queued", "waiting", "requested", "pending"])
def test_pick_counts_every_waiting_status(tmp_path: Path, status: str) -> None:
    value, _ = _pick_with_queue(
        tmp_path, {"ci.yml": _open_runs(7)}, {7: _site_waiting_jobs(7, status=status)}
    )
    assert value == ""


@pytest.mark.parametrize(
    "jobs",
    [
        _site_waiting_jobs(0, other=5),
        _site_waiting_jobs(5, label=_HEAVY),
        _site_waiting_jobs(5, status="in_progress"),
        _site_waiting_jobs(5, status="completed"),
    ],
    ids=["other-label", "pool-label", "in-progress", "completed"],
)
def test_pick_counts_only_jobs_that_wait_for_the_site(tmp_path: Path, jobs: str) -> None:
    value, result = _pick_with_queue(tmp_path, {"ci.yml": _open_runs(7)}, {7: jobs})
    assert value == "on"
    assert "and 0 jobs wait there" in result.stdout


def test_pick_reads_only_the_runs_that_are_not_completed(tmp_path: Path) -> None:
    runs = json.dumps(
        {
            "workflow_runs": [
                {"id": 7, "status": "completed", "event": "pull_request"},
                {"id": 8, "status": "queued", "event": "pull_request"},
            ]
        }
    )
    value, _ = _pick_with_queue(
        tmp_path, {"ci.yml": runs}, {7: _site_waiting_jobs(9), 8: _site_waiting_jobs(1)}
    )
    assert value == "on"
    job_reads = [call for call in _gh_calls(tmp_path) if "/runs/" in call and "/jobs" in call]
    assert [call for call in job_reads if "/attempts/" not in call] == [
        f"api repos/{_REPO}/actions/runs/8/jobs?per_page=100&filter=all&page=1"
    ]


def test_pick_reads_a_second_page_of_ci_runs(tmp_path: Path) -> None:
    """A full first page of 100 runs means the list may go on: page 2 is read."""
    first = json.dumps(
        {"workflow_runs": [{"id": i, "status": "completed"} for i in range(100, 200)]}
    )
    value, result = _pick_with_queue(
        tmp_path,
        {"ci.yml.p1": first, "ci.yml.p2": _open_runs(7)},
        {7: _site_waiting_jobs(7)},
    )
    assert value == ""
    assert "has no free runner for this run: 7 jobs wait there" in result.stdout


_FULL_PAGE = json.dumps({"workflow_runs": [{"id": 1, "status": "completed"}] * 100})


@pytest.mark.parametrize(
    ("site_runs", "site_jobs"),
    [
        ({"ci.yml": _FULL_PAGE}, {}),
        ({_SMOKE_WORKFLOW: _FULL_PAGE}, {}),
        ({"ci.yml": _open_runs(7)}, {7: _site_waiting_jobs(99)}),
    ],
    ids=["ci-runs-go-on-after-page-2", "smoke-runs-go-on-after-page-1", "jobs-go-on-after-page-1"],
)
def test_pick_keeps_today_s_pool_when_a_list_goes_on_after_its_last_page(
    tmp_path: Path, site_runs: dict[str, str], site_jobs: dict[int, str]
) -> None:
    value, result = _pick_with_queue(tmp_path, site_runs, site_jobs)
    assert value == ""
    assert "could not count the jobs that wait for the second runner site" in result.stdout
    run_reads = [call for call in _gh_calls(tmp_path) if "created=" in call]
    assert len([call for call in run_reads if "/ci.yml/" in call]) <= 2
    assert len([call for call in run_reads if f"/{_SMOKE_WORKFLOW}/" in call]) <= 1


def test_pick_reads_the_runs_of_every_site_workflow_of_the_last_three_hours(
    tmp_path: Path,
) -> None:
    _pick_with_queue(tmp_path, {}, {})
    reads = [call for call in _gh_calls(tmp_path) if "created=" in call]
    assert [call.split("/actions/workflows/")[1].split("/")[0] for call in reads] == [
        "ci.yml",
        _SMOKE_WORKFLOW,
    ]
    for call in reads:
        assert call.startswith(f"api repos/{_REPO}/"), call
        assert call.endswith("&page=1"), call
        assert ("&event=pull_request&" in call) == ("/ci.yml/" in call), call
        created = call.split("created=%3E%3D")[1].split("&")[0]
        since = dt.datetime.strptime(created, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.UTC)
        hours = (dt.datetime.now(dt.UTC) - since).total_seconds() / 3600
        assert 2.9 < hours < 3.1, call


@pytest.mark.parametrize(
    ("site_runs", "site_jobs"),
    [
        ({"ci.yml": "FAIL"}, {}),
        ({_SMOKE_WORKFLOW: "FAIL"}, {}),
        ({"ci.yml": "not json"}, {}),
        ({"ci.yml": "{}"}, {}),
        ({"ci.yml": '{"workflow_runs": "x"}'}, {}),
        ({"ci.yml": _open_runs("x", status="queued")}, {}),
        ({"ci.yml": _open_runs(7, status="queued")}, {7: "FAIL"}),
        ({"ci.yml": _open_runs(7, status="queued")}, {7: "not json"}),
        ({"ci.yml": _open_runs(7, status="queued")}, {7: "{}"}),
        (
            {"ci.yml": _open_runs(7, status="queued")},
            {7: '{"jobs": [{"status": "queued", "labels": "x"}]}'},
        ),
        ({"ci.yml": '{"workflow_runs": {}}'}, {}),
        ({"ci.yml": _open_runs(7, status="queued")}, {7: '{"jobs": {}}'}),
        (
            {"ci.yml": _open_runs(7, status="queued")},
            {7: json.dumps({"jobs": [{"labels": [_SITE_LABEL]}]})},
        ),
    ],
    ids=[
        "ci-runs-fail",
        "smoke-runs-fail",
        "runs-not-json",
        "runs-empty-object",
        "runs-not-a-list",
        "run-id-not-a-number",
        "jobs-fail",
        "jobs-not-json",
        "jobs-empty-object",
        "labels-not-a-list",
        "runs-an-object",
        "jobs-an-object",
        "site-job-without-status",
    ],
)
def test_pick_keeps_today_s_pool_when_the_queue_cannot_be_counted(
    tmp_path: Path, site_runs: dict[str, str], site_jobs: dict[int, str]
) -> None:
    value, result = _pick_with_queue(tmp_path, site_runs, site_jobs)
    assert value == ""
    assert "could not count the jobs that wait for the second runner site" in result.stdout


@pytest.mark.parametrize("site", ["site2", "site3"])
def test_pick_and_watchdog_name_the_same_site_and_workflows(site: str) -> None:
    assert _pick_script_value(f"{site}_label") == _script_value(f"{site}_label")
    smoke = _pick_script_value(f"{site}_smoke_workflow").strip('"')
    assert _script_value(f"{site}_workflows") == f"(ci.yml {smoke})"
    assert _pick_script_value("max_open_runs") == "8"


def test_pick_has_the_runners_of_each_site_and_their_variables() -> None:
    assert _pick_script_value("site2_runners") == "9"
    assert _pick_script_value("site3_runners") == "6"
    assert _pick_script_value("site2_runners_variable") == '"MEHO_CI_SECOND_SITE_RUNNERS"'
    assert _pick_script_value("site3_runners_variable") == '"MEHO_CI_THIRD_SITE_RUNNERS"'
    env = _step("changes", "Pick the runner sites for unit shards 2-6")["env"]
    for name in ("MEHO_CI_SECOND_SITE_RUNNERS", "MEHO_CI_THIRD_SITE_RUNNERS"):
        assert env[name] == f"${{{{ vars.{name} }}}}"


def _dated_runs(runs: dict[int, int]) -> str:
    """Open pull request runs of ci.yml: run id -> minutes since it was created."""
    return json.dumps(
        {
            "workflow_runs": [
                {
                    "id": run_id,
                    "status": "queued",
                    "event": "pull_request",
                    "created_at": _iso(minutes * 60),
                }
                for run_id, minutes in runs.items()
            ]
        }
    )


def _job_reads(tmp_path: Path) -> list[int]:
    return [
        int(call.split("/actions/runs/")[1].split("/")[0])
        for call in _gh_calls(tmp_path)
        if "/jobs?per_page=100&filter=all" in call
    ]


# 16 open runs, the newest first in id order: 11 is 1 minute old, 26 is 16.
_SIXTEEN = {run_id: run_id - 10 for run_id in range(11, 27)}
_NEWEST_EIGHT = set(range(11, 19))


@pytest.mark.parametrize("order", ["newest-first", "oldest-first"])
def test_pick_with_many_open_runs_reads_the_newest_eight(tmp_path: Path, order: str) -> None:
    runs = dict(sorted(_SIXTEEN.items(), reverse=order == "oldest-first"))
    # Jobs wait only in the older runs, which are not read.
    value, result = _pick_with_queue(
        tmp_path,
        {"ci.yml": _dated_runs(runs)},
        {
            run_id: _site_waiting_jobs(0, started=0)
            if run_id in _NEWEST_EIGHT
            else _site_waiting_jobs(4)
            for run_id in runs
        },
    )
    assert value == "on"
    assert (
        "and 0 jobs wait there, 0 jobs run there, and the site has 9 runners;"
        " 16 runs that can use the site are open (pull request runs"
        " of ci.yml and smoke runs), the jobs of the newest 8 were read"
    ) in result.stdout
    assert set(_job_reads(tmp_path)) == _NEWEST_EIGHT
    assert len(_job_reads(tmp_path)) == 8


def test_pick_with_many_open_runs_keeps_today_s_pool_when_jobs_wait_in_the_newest(
    tmp_path: Path,
) -> None:
    waiting_runs = {12, 14, 16, 18}
    # Each run also has one job that runs at the site.
    value, result = _pick_with_queue(
        tmp_path,
        {"ci.yml": _dated_runs(_SIXTEEN)},
        {run_id: _site_waiting_jobs(int(run_id in waiting_runs)) for run_id in _SIXTEEN},
    )
    assert value == ""
    assert "the second runner site has no free runner for this run" in result.stdout
    assert "the count stopped early" in result.stdout
    assert len(_job_reads(tmp_path)) <= 8
    assert set(_job_reads(tmp_path)) <= _NEWEST_EIGHT


def test_pick_reads_at_most_thirteen_times(tmp_path: Path) -> None:
    """The fixed upper limit of one pick.

    1 list of finished smoke runs, 1 job list of the newest run, 2 pages of ci.yml
    runs, 1 page of smoke runs, and 8 job lists.
    """
    first = json.dumps(
        {"workflow_runs": [{"id": i, "status": "completed"} for i in range(100, 200)]}
    )
    smoke = json.dumps(
        {"workflow_runs": [{"id": 9, "status": "in_progress", "created_at": _iso(30)}]}
    )
    value, _ = _pick_with_queue(
        tmp_path,
        {"ci.yml.p1": first, "ci.yml.p2": _dated_runs(_SIXTEEN), _SMOKE_WORKFLOW: smoke},
        {},
    )
    assert value == "on"
    assert len(_gh_calls(tmp_path)) == 13
    # The smoke run is one of the 8 newest open runs, so it takes one of the 8 reads.
    assert set(_job_reads(tmp_path)) == {9} | set(range(11, 18))


@pytest.mark.parametrize("created", [None, "not a time", 7], ids=["missing", "odd", "not-text"])
def test_pick_with_many_open_runs_needs_the_time_of_every_run(
    tmp_path: Path, created: object
) -> None:
    runs = json.loads(_dated_runs(_SIXTEEN))
    if created is None:
        del runs["workflow_runs"][3]["created_at"]
    else:
        runs["workflow_runs"][3]["created_at"] = created
    value, result = _pick_with_queue(tmp_path, {"ci.yml": json.dumps(runs)}, {})
    assert value == ""
    assert "could not count the jobs that wait for the second runner site" in result.stdout
    assert _job_reads(tmp_path) == []


# Each of the 5 runs has one job that runs at the site: 5 + 2 waiting + shards 5-6 = 9.
@pytest.mark.parametrize(("waiting", "expected"), [(0, "on"), (2, "on"), (3, "")])
def test_pick_with_five_open_runs_reads_them_all_as_before(
    tmp_path: Path, waiting: int, expected: str
) -> None:
    # At or below the limit no created_at is needed, as before.
    run_ids = range(11, 16)
    value, result = _pick_with_queue(
        tmp_path,
        {"ci.yml": _open_runs(*run_ids)},
        {run_id: _site_waiting_jobs(waiting if run_id == 15 else 0) for run_id in run_ids},
    )
    assert value == expected
    assert _job_reads(tmp_path) == list(run_ids)
    assert "5 runs that can use the site are open" in result.stdout
    assert "the jobs of the newest 5 were read" in result.stdout


def test_pick_counts_only_the_pull_request_runs_of_ci(tmp_path: Path) -> None:
    runs = json.dumps(
        {
            "workflow_runs": [
                {"id": i, "status": "queued", "event": "merge_group"} for i in range(11, 20)
            ]
            + [{"id": 7, "status": "queued", "event": "pull_request"}]
        }
    )
    value, result = _pick_with_queue(tmp_path, {"ci.yml": runs}, {7: _site_waiting_jobs(1)})
    assert value == "on"
    assert "and 1 jobs wait there" in result.stdout


@pytest.mark.parametrize("event", [None, "", 7], ids=["missing", "empty", "not-text"])
def test_pick_keeps_today_s_pool_when_an_open_ci_run_has_no_event(
    tmp_path: Path, event: object
) -> None:
    run: dict[str, Any] = {"id": 7, "status": "queued"}
    if event is not None:
        run["event"] = event
    value, result = _pick_with_queue(
        tmp_path, {"ci.yml": json.dumps({"workflow_runs": [run]})}, {7: _site_waiting_jobs(4)}
    )
    assert value == ""
    assert "could not count the jobs that wait for the second runner site" in result.stdout


def test_pick_step_can_never_break_the_changes_job() -> None:
    changes = _ci_jobs()["changes"]
    (step,) = [s for s in changes["steps"] if s.get("id") == "second-site"]
    # Only the pick step of the GitHub-hosted unit shards comes after it.
    assert step is changes["steps"][-2]
    assert changes["steps"][-1]["id"] == "pr-hosted"
    assert step["continue-on-error"] is True
    assert step["timeout-minutes"] <= 2
    assert step["run"] == "bash scripts/ci/pick_second_site.sh"
    assert step["env"]["MEHO_CI_SECOND_SITE"] == "${{ vars.MEHO_CI_SECOND_SITE }}"
    assert step["env"]["TEST_MAP"] == changes["outputs"]["test_map"]
    assert step["env"]["RUN_ATTEMPT"] == "${{ github.run_attempt }}"
    assert step["env"]["ACTOR"] == "${{ github.actor }}"
    assert step["env"]["COVERAGE_LABEL"] == (
        "${{ contains(github.event.pull_request.labels.*.name, 'ci-coverage-validate')"
        " && 'true' || 'false' }}"
    )
    # The token only needs to read the run history, which the job could already.
    assert changes["permissions"] == {"contents": "read", "actions": "read"}
    assert changes["outputs"]["second_site"] == "${{ steps.second-site.outputs.second_site }}"


# --- The watchdog: second_site_watchdog.sh ---------------------------------------


def _shards(**statuses: str) -> str:
    """An answer of the jobs API. Keys are like ``s5``; other jobs are added.

    Shards 1 and 4 run on today's pool and wait there, so the watchdog must
    leave them out.
    """
    jobs = [
        {"name": "Detect migration + docs-only changes", "status": "completed"},
        {"name": "Python unit shard 1/6", "status": "queued"},
        {"name": "Python unit shard 4/6", "status": "queued"},
    ]
    for key, status in statuses.items():
        jobs.append({"name": f"Python unit shard {key[1:]}/6", "status": status})
    return json.dumps({"jobs": jobs})


def _no_status(*keys: str, **statuses: str) -> str:
    """Like ``_shards``, but the shards in ``keys`` have no status field."""
    answer = json.loads(_shards(**statuses))
    answer["jobs"] += [{"name": f"Python unit shard {key[1:]}/6"} for key in keys]
    return json.dumps(answer)


def _ago(minutes: float) -> str:
    return _iso(int(minutes * 60))


def _site_runs(*runs: tuple[int, str, float]) -> str:
    """A list of runs: (id, status, minutes since its last update)."""
    return json.dumps(
        {
            "workflow_runs": [
                {"id": run_id, "status": status, "updated_at": _ago(minutes)}
                for run_id, status, minutes in runs
            ]
        }
    )


def _site_jobs(
    started_minutes_ago: float,
    *,
    label: str = _SITE_LABEL,
    status: str = "in_progress",
    runner: str = "runner-a",
) -> str:
    """The jobs of another run: one job of the site, and one of today's pool."""
    return json.dumps(
        {
            "jobs": [
                {
                    "name": "Python unit shard 1/6",
                    "status": "in_progress",
                    "labels": ["meho-runners-ci-heavy"],
                    "runner_name": "runner-b",
                    "started_at": _ago(1),
                },
                {
                    "name": "Python unit shard 4/6",
                    "status": status,
                    "labels": [label],
                    "runner_name": runner,
                    "started_at": _ago(started_minutes_ago),
                },
            ]
        }
    )


def _watch(
    tmp_path: Path,
    answers: list[str],
    cancel_exit: int = 0,
    runs: dict[str, str] | None = None,
    jobs: dict[int, str] | None = None,
    latest_jobs: dict[int, str] | None = None,
    run_parts: dict[str, list[str]] | None = None,
    site: str | None = None,
    more: str | None = None,
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    """Run the watchdog.

    Reads of this run's jobs give ``answers`` in turn; the last repeats.
    ``runs`` answers the run list of a workflow file, and ``jobs`` the jobs of
    every attempt of another run (``filter=all``). Without ``filter=all``,
    ``latest_jobs`` answers instead, when given. ``run_parts`` answers the
    run list of a workflow file per ``created`` part, in the order they are
    read, before ``runs``. All default to an empty list. ``FAIL`` makes
    ``gh`` fail. ``site`` is the value given to the script, if any, and
    ``more`` the second value.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    answer_dir = tmp_path / "answers"
    answer_dir.mkdir()
    for index, answer in enumerate(answers):
        (answer_dir / str(index)).write_text(answer)
    site_dir = tmp_path / "site"
    site_dir.mkdir()
    for workflow, answer in (runs or {}).items():
        (site_dir / f"runs-{workflow}").write_text(answer)
    for run_id, answer in (jobs or {}).items():
        (site_dir / f"jobs-{run_id}").write_text(answer)
    for run_id, answer in (latest_jobs or {}).items():
        (site_dir / f"jobs-{run_id}-latest").write_text(answer)
    for workflow, parts in (run_parts or {}).items():
        for index, answer in enumerate(parts):
            (site_dir / f"runs-{workflow}-part{index}").write_text(answer)
    calls = tmp_path / "calls.log"
    count = tmp_path / "count"
    count.write_text("0")
    last = len(answers) - 1
    _fake(
        bin_dir,
        "gh",
        f"""echo "$*" >> "{calls}"
if [ "$1" = run ]; then exit {cancel_exit}; fi
args="$*"
case "$args" in
  */attempts/*)
    n=$(cat "{count}"); echo $((n + 1)) > "{count}"
    if [ "$n" -gt {last} ]; then n={last}; fi
    file="{answer_dir}/$n"; empty='{{}}' ;;
  */actions/workflows/*)
    rest="${{args#*/actions/workflows/}}"
    file="{site_dir}/runs-${{rest%%/*}}"; empty='{{"workflow_runs": []}}'
    part=$(cat "$file-count" 2>/dev/null || echo 0); echo $((part + 1)) > "$file-count"
    if [ -f "$file-part$part" ]; then file="$file-part$part"; fi ;;
  */actions/runs/*)
    rest="${{args#*/actions/runs/}}"
    file="{site_dir}/jobs-${{rest%%/*}}"; empty='{{"jobs": []}}'
    case "$args" in
      *filter=all*) ;;
      *) if [ -f "$file-latest" ]; then file="$file-latest"; fi ;;
    esac ;;
  *) exit 1 ;;
esac
if [ ! -f "$file" ]; then echo "$empty"; exit 0; fi
if [ "$(cat "$file")" = FAIL ]; then exit 1; fi
cat "$file"
""",
    )
    _fake(bin_dir, "sleep", "exit 0")
    result = _run(
        _WATCHDOG,
        tmp_path,
        {"GITHUB_RUN_ID": "42", "GITHUB_RUN_ATTEMPT": "1", "GH_TOKEN": "x"},
        *([site] if site is not None else []),
        *([more] if more is not None else []),
    )
    return result, calls.read_text().splitlines()


def _shard_reads(calls: list[str]) -> list[str]:
    return [call for call in calls if "/attempts/" in call]


def _site_reads(calls: list[str]) -> list[str]:
    return [call for call in calls if call.startswith("api") and "/attempts/" not in call]


def _cancels(calls: list[str]) -> list[str]:
    return [call for call in calls if call.startswith("run cancel")]


_WAITING = _shards(s5="queued", s6="queued")
_STARTED = _shards(s5="in_progress", s6="in_progress")
# The watchdog reads the jobs once a minute for 30 minutes.
_POLLS = 30


def _assert_read_right_before_each_cancel(calls: list[str]) -> None:
    """Right before each cancel: a read of this run, with no read of the site between."""
    for index, call in enumerate(calls):
        if call.startswith("run cancel"):
            assert index > 0, calls
            assert "/attempts/" in calls[index - 1], calls


_UNDECIDED = "the watchdog cannot tell if unit shards still wait"
_HAND_CANCEL = "Could not cancel this run. It may wait on the second site"


def _assert_cancelled_undecided(result: subprocess.CompletedProcess[str], calls: list[str]) -> None:
    """It could not decide, so it cancelled the run, and ended right after."""
    assert result.returncode == 0, result.stdout
    assert len(_cancels(calls)) == 1, calls
    assert calls[-1].startswith("run cancel"), calls
    assert _UNDECIDED in result.stdout
    assert "Cancel request accepted." in result.stdout


def _watchdog_shard_names(site: str = "site2", more: str = "") -> str:
    """The name pattern the watchdog builds from its shard list, as bash builds it."""
    lines = [f"site_shards={_script_value(f'{site}_shards')}"]
    if more == "on":
        lines.append(f"site_more={_script_value(f'{site}_more')}")
        lines.append('site_shards+=("${site_more[@]}")')
    lines.append(f"shard_names={_script_value('shard_names')}")
    result = subprocess.run(
        ["bash", "-c", "\n".join([*lines, 'printf %s "${shard_names}"'])],
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout


@pytest.mark.parametrize("more", ["", "on"], ids=["first-shards", "with-extra-shard"])
def test_watchdog_reads_the_shard_names_of_the_new_job(more: str) -> None:
    shards = _site_matrix(_NEW_JOB, more)
    pattern = _watchdog_shard_names(more=more)
    for shard in range(1, 7):
        assert bool(re.search(pattern, f"Python unit shard {shard}/6")) == (shard in shards)
    assert "test($names)" in _WATCHDOG.read_text()


def test_watchdog_watches_the_shards_of_the_new_job() -> None:
    shards = _site_matrix(_NEW_JOB)
    assert _script_value("site2_shards") == f"({' '.join(str(shard) for shard in shards)})"
    extra = sorted(set(_site_matrix(_NEW_JOB, "on")) - set(shards))
    assert _script_value("site2_more") == f"({' '.join(str(shard) for shard in extra)})"
    assert _script_value("expected") == "${#site_shards[@]}"


def test_watchdog_leaves_out_a_shard_that_waits_on_today_s_pool(tmp_path: Path) -> None:
    """Shard 4 waits on today's pool. The two site shards started, so it ends."""
    answer = _shards(s5="in_progress", s6="completed")
    assert '"Python unit shard 4/6", "status": "queued"' in answer
    result, calls = _watch(tmp_path, [answer])
    assert result.returncode == 0
    assert _cancels(calls) == []
    assert "Nothing left to watch." in result.stdout
    assert len(calls) == 1


def test_watchdog_ends_when_every_shard_has_a_runner(tmp_path: Path) -> None:
    result, calls = _watch(tmp_path, [_shards(s5="in_progress", s6="completed")])
    assert result.returncode == 0
    assert _cancels(calls) == []
    assert len(calls) == 1


def test_watchdog_stops_a_run_that_waits_too_long(tmp_path: Path) -> None:
    result, calls = _watch(tmp_path, [_WAITING])
    assert result.returncode == 0
    assert _cancels(calls) == [f"run cancel 42 --repo {_REPO}"]
    assert "2 unit shard(s) waited 30 minutes" in result.stdout
    assert "MEHO_CI_SECOND_SITE" in result.stdout


def test_watchdog_waits_for_a_shard_that_starts_late(tmp_path: Path) -> None:
    result, calls = _watch(tmp_path, [_WAITING, _WAITING, _STARTED])
    assert result.returncode == 0
    assert _cancels(calls) == []


@pytest.mark.parametrize("status", ["pending", "requested", "waiting"])
def test_watchdog_treats_other_statuses_as_waiting(tmp_path: Path, status: str) -> None:
    result, calls = _watch(tmp_path, [_shards(s5=status, s6="queued")])
    assert result.returncode == 0
    assert len(_cancels(calls)) == 1


def test_watchdog_reads_the_jobs_right_before_it_cancels(tmp_path: Path) -> None:
    result, calls = _watch(tmp_path, [_WAITING])
    assert result.returncode == 0
    assert len(_cancels(calls)) == 1
    assert len(_shard_reads(calls)) == _POLLS + 2, "the polls, a read before and after the site"
    assert len(_site_reads(calls)) == 1 + _SMOKE_PARTS, "the run lists of the site's workflows"
    _assert_read_right_before_each_cancel(calls)


def test_watchdog_leaves_shards_that_started_during_the_last_wait(tmp_path: Path) -> None:
    result, calls = _watch(tmp_path, [_WAITING] * _POLLS + [_STARTED])
    assert result.returncode == 0
    assert _cancels(calls) == []
    assert "has a runner now" in result.stdout


@pytest.mark.parametrize("answer", ["FAIL", "not json"])
def test_watchdog_cancels_when_the_last_reads_fail(tmp_path: Path, answer: str) -> None:
    """It cannot tell if shards still wait, so the run must not wait on the site."""
    result, calls = _watch(tmp_path, [_WAITING] * _POLLS + [answer])
    _assert_cancelled_undecided(result, calls)
    assert len(_shard_reads(calls)) == _POLLS + 3, "three fresh reads before it gives up"


def test_watchdog_failed_reads_during_the_wait_do_not_count(tmp_path: Path) -> None:
    result, calls = _watch(tmp_path, [_WAITING] + ["FAIL"] * (_POLLS - 1) + [_STARTED])
    assert result.returncode == 0
    assert _cancels(calls) == []


def test_watchdog_tries_the_last_read_again(tmp_path: Path) -> None:
    result, calls = _watch(tmp_path, [_WAITING] * _POLLS + ["FAIL", _WAITING])
    assert result.returncode == 0
    assert len(_cancels(calls)) == 1
    _assert_read_right_before_each_cancel(calls)


def test_watchdog_cancels_when_every_api_call_fails(tmp_path: Path) -> None:
    runs = {"ci.yml": "FAIL", "second-site-smoke.yml": "FAIL"}
    result, calls = _watch(tmp_path, ["FAIL"], runs=runs)
    _assert_cancelled_undecided(result, calls)
    assert _site_reads(calls) == [], "the site is read only after a read of this run"


def test_watchdog_reports_when_the_cancel_after_failed_reads_fails(tmp_path: Path) -> None:
    result, calls = _watch(tmp_path, ["FAIL"], cancel_exit=1)
    assert result.returncode == 1
    assert len(_cancels(calls)) == 3
    assert calls[-3:] == _cancels(calls), "it ends right after the last cancel"
    assert _HAND_CANCEL in result.stdout


_ALL_WAIT = _shards(s3="queued", s5="queued", s6="queued")
_ALL_RUN = _shards(s3="in_progress", s5="in_progress", s6="in_progress")


@pytest.mark.parametrize(
    "answer",
    [_shards(s3="queued", s5="queued"), _no_status("s6", s3="queued", s5="queued")],
    ids=["missing-shard", "shard-without-status"],
)
@pytest.mark.parametrize("before", [_POLLS, _POLLS + 1], ids=["first-read", "final-read"])
def test_watchdog_reads_again_when_the_state_of_a_shard_is_not_known(
    tmp_path: Path, answer: str, before: int
) -> None:
    """The third shard may be running, so the site may be up."""
    answers = [_ALL_WAIT] * before + [answer, _ALL_RUN]
    result, calls = _watch(tmp_path, answers, site="site2", more="on")
    assert result.returncode == 0
    assert _cancels(calls) == []
    assert "has a runner now" in result.stdout


def test_watchdog_cancels_undecided_when_a_shard_stays_missing(tmp_path: Path) -> None:
    result, calls = _watch(tmp_path, [_WAITING] * _POLLS + [_shards(s5="queued")])
    _assert_cancelled_undecided(result, calls)
    assert len(_shard_reads(calls)) == _POLLS + 3, "the same count as for failed reads"


def test_watchdog_cancels_on_shards_with_no_status(tmp_path: Path) -> None:
    """An incomplete answer: two shards, none with a status."""
    result, calls = _watch(tmp_path, [_no_status("s5", "s6")])
    _assert_cancelled_undecided(result, calls)
    assert len(calls) == _POLLS + 3 + 1, "the polls go on, then three fresh reads, then the cancel"


def test_watchdog_does_not_end_early_on_shards_with_no_status(tmp_path: Path) -> None:
    result, calls = _watch(tmp_path, [_no_status("s6", s5="in_progress")])
    _assert_cancelled_undecided(result, calls)
    assert "Nothing left to watch" not in result.stdout


def test_watchdog_cancels_when_no_listed_shard_waits_and_one_is_missing(tmp_path: Path) -> None:
    result, calls = _watch(tmp_path, [_shards(s5="completed")])
    _assert_cancelled_undecided(result, calls)


def test_watchdog_reports_when_it_cannot_stop_the_run(tmp_path: Path) -> None:
    result, calls = _watch(tmp_path, [_WAITING], cancel_exit=1)
    assert result.returncode == 1
    assert len(_cancels(calls)) == 3, "no more tries after three failed ones"
    _assert_read_right_before_each_cancel(calls)
    assert _HAND_CANCEL in result.stdout
    assert _UNDECIDED not in result.stdout


def test_watchdog_tries_the_cancel_at_most_three_times_in_all(tmp_path: Path) -> None:
    # One cancel fails after a read, then the reads fail: the last-resort
    # cancel uses only the tries that are left.
    result, calls = _watch(tmp_path, [_WAITING] * (_POLLS + 2) + ["FAIL"], cancel_exit=1)
    assert result.returncode == 1
    assert len(_cancels(calls)) == 3, calls
    assert _HAND_CANCEL in result.stdout


def test_watchdog_reads_again_when_a_read_fails_after_the_stop_reason(tmp_path: Path) -> None:
    # The failed reads before the stop reason do not count for the read after it.
    result, calls = _watch(
        tmp_path, [_WAITING] * _POLLS + ["FAIL", "FAIL", _WAITING, "FAIL", _STARTED]
    )
    assert result.returncode == 0, result.stdout
    assert _cancels(calls) == []
    assert "Nothing to stop." in result.stdout


def test_watchdog_a_failed_cancel_does_not_count_as_a_failed_read(tmp_path: Path) -> None:
    answers = [_WAITING] * (_POLLS + 1) + ["FAIL", _WAITING, "FAIL", _STARTED]
    result, calls = _watch(tmp_path, answers, cancel_exit=1)
    assert result.returncode == 0, result.stdout
    assert len(_cancels(calls)) == 1, calls
    assert "Nothing to stop." in result.stdout


def test_watchdog_failed_cancels_do_not_use_up_the_read_tries(tmp_path: Path) -> None:
    answers = [_WAITING] * (_POLLS + 3) + ["FAIL", "FAIL", _STARTED]
    result, calls = _watch(tmp_path, answers, cancel_exit=1)
    assert result.returncode == 0, result.stdout
    assert len(_cancels(calls)) == 2, calls
    assert "Nothing to stop." in result.stdout


def test_watchdog_reads_only_this_attempt(tmp_path: Path) -> None:
    _, calls = _watch(tmp_path, [_shards(s5="completed", s6="completed")])
    assert calls[0] == f"api repos/{_REPO}/actions/runs/42/attempts/1/jobs?per_page=100"


# --- The watchdog tells a busy site from a down one ---

# The site is busy for this many polls after the limit, then the run stops.
_BUSY_POLLS = 40
# The smoke runs of 30 days are read in parts of 5 days.
_SMOKE_PARTS = 6
_ONE_STARTED = _shards(s5="in_progress", s6="queued")
_CI_RUNS = {"ci.yml": _site_runs((7, "in_progress", 1))}


def test_watchdog_keeps_waiting_when_the_site_started_a_job_lately(tmp_path: Path) -> None:
    """A shard waits 31 minutes, and the site started a job 5 minutes ago."""
    answers = [_WAITING] * (_POLLS + 1) + [_STARTED]
    result, calls = _watch(tmp_path, answers, runs=_CI_RUNS, jobs={7: _site_jobs(5)})
    assert result.returncode == 0
    assert _cancels(calls) == []
    assert "It is busy, not down, so the watchdog keeps waiting" in result.stdout
    assert "has a runner now" in result.stdout


def test_watchdog_stops_the_run_when_the_site_started_no_job(tmp_path: Path) -> None:
    """A shard waits 31 minutes, and the site started no job for 31 minutes."""
    result, calls = _watch(tmp_path, [_WAITING], runs=_CI_RUNS, jobs={7: _site_jobs(31)})
    assert result.returncode == 0
    assert len(_cancels(calls)) == 1
    _assert_read_right_before_each_cancel(calls)
    assert "the site started no job in that time, so it looks down" in result.stdout
    assert "2 unit shard(s) waited 30 minutes" in result.stdout


@pytest.mark.parametrize(
    ("runs", "jobs"),
    [
        pytest.param({"ci.yml": "FAIL"}, {}, id="run-list"),
        pytest.param({"second-site-smoke.yml": "FAIL"}, {}, id="smoke-run-list"),
        pytest.param(_CI_RUNS, {7: "FAIL"}, id="jobs-of-a-run"),
        pytest.param({"ci.yml": "not json"}, {}, id="odd-answer"),
    ],
)
def test_watchdog_stops_the_run_when_it_cannot_read_other_runs(
    tmp_path: Path, runs: dict[str, str], jobs: dict[int, str]
) -> None:
    result, calls = _watch(tmp_path, [_WAITING], runs=runs, jobs=jobs)
    assert result.returncode == 0
    assert len(_cancels(calls)) == 1
    assert len(_shard_reads(calls)) == _POLLS + 2, "it stops right after the limit"
    assert "the jobs of the other runs could not be read" in result.stdout


def test_watchdog_stops_a_busy_wait_at_the_time_limit_of_the_shard(tmp_path: Path) -> None:
    result, calls = _watch(tmp_path, [_WAITING], runs=_CI_RUNS, jobs={7: _site_jobs(5)})
    assert result.returncode == 0
    assert len(_cancels(calls)) == 1
    _assert_read_right_before_each_cancel(calls)
    assert len(_shard_reads(calls)) == _POLLS + _BUSY_POLLS + 2
    assert "waited 70 minutes for a runner of the second site. The site is busy" in result.stdout


def test_watchdog_keeps_waiting_when_the_last_read_shows_a_started_shard(
    tmp_path: Path,
) -> None:
    """The site started no job lately, but one shard of this run started: it is up."""
    answers = [_WAITING] * _POLLS + [_ONE_STARTED, _ONE_STARTED, _STARTED]
    result, calls = _watch(tmp_path, answers)
    assert result.returncode == 0
    assert _cancels(calls) == []
    assert "1 unit shard(s) of this run started on the second site" in result.stdout
    assert "has a runner now" in result.stdout


@pytest.mark.parametrize("status", ["in_progress", "completed"])
def test_watchdog_never_stops_a_run_with_a_started_shard(tmp_path: Path, status: str) -> None:
    """One shard started and two wait until the longest wait is over."""
    one_started = _shards(s3=status, s5="queued", s6="queued")
    answers = [_ALL_WAIT] * _POLLS + [one_started]
    result, calls = _watch(tmp_path, answers, site="site2", more="on")
    assert result.returncode == 0
    assert _cancels(calls) == []
    assert len(_shard_reads(calls)) == _POLLS + _BUSY_POLLS + 3
    assert "::warning title=Second runner site::2 unit shard(s) waited 70 minutes" in result.stdout
    assert "looks down" not in result.stdout


def test_watchdog_asks_for_the_cancel_at_most_three_times_across_a_busy_wait(
    tmp_path: Path,
) -> None:
    # The started shard waits again: an odd answer, but the count of three holds.
    answers = [_WAITING] * (_POLLS + 2) + [_ONE_STARTED, _WAITING]
    result, calls = _watch(tmp_path, answers, cancel_exit=1)
    assert result.returncode == 1
    assert len(_cancels(calls)) == 3, calls
    assert _HAND_CANCEL in result.stdout


def test_watchdog_asks_for_the_cancel_at_most_three_times_from_the_start(
    tmp_path: Path,
) -> None:
    answers = [_WAITING] * (_POLLS + 3) + [_ONE_STARTED, _WAITING]
    result, calls = _watch(tmp_path, answers, cancel_exit=1)
    assert result.returncode == 1
    assert len(_cancels(calls)) == 3, calls
    assert _HAND_CANCEL in result.stdout


def test_watchdog_cancels_when_reads_fail_during_a_busy_wait(tmp_path: Path) -> None:
    answers = [_WAITING] * (_POLLS + 1) + ["FAIL"]
    result, calls = _watch(tmp_path, answers, runs=_CI_RUNS, jobs={7: _site_jobs(5)})
    assert "It is busy, not down" in result.stdout
    _assert_cancelled_undecided(result, calls)
    assert len(_shard_reads(calls)) == _POLLS + 1 + 3, "three failed reads in a row"


def test_watchdog_reads_the_site_again_only_when_its_last_job_is_old(tmp_path: Path) -> None:
    """A job that started 5 minutes ago proves the site busy for 25 more minutes."""
    _, calls = _watch(tmp_path, [_WAITING], runs=_CI_RUNS, jobs={7: _site_jobs(5)})
    assert len(_site_reads(calls)) == 2, "one run list and the jobs of the first run"


@pytest.mark.parametrize(
    "jobs",
    [
        pytest.param(_site_jobs(5, status="queued", runner=""), id="queued-job-no-runner"),
        pytest.param(_site_jobs(5, runner=""), id="no-runner-name"),
        pytest.param(_site_jobs(5, label="meho-runners-ci-heavy"), id="other-label"),
        pytest.param(json.dumps({"jobs": []}), id="no-jobs"),
    ],
)
def test_watchdog_counts_only_jobs_a_site_runner_started(tmp_path: Path, jobs: str) -> None:
    result, calls = _watch(tmp_path, [_WAITING], runs=_CI_RUNS, jobs={7: jobs})
    assert len(_cancels(calls)) == 1
    assert "so it looks down" in result.stdout


def test_watchdog_reads_the_smoke_runs_too(tmp_path: Path) -> None:
    runs = {"second-site-smoke.yml": _site_runs((9, "completed", 2))}
    answers = [_WAITING] * (_POLLS + 1) + [_STARTED]
    result, calls = _watch(tmp_path, answers, runs=runs, jobs={9: _site_jobs(3)})
    assert _cancels(calls) == []
    assert "It is busy, not down" in result.stdout


def test_watchdog_reads_every_page_of_runs_and_jobs(tmp_path: Path) -> None:
    """``gh api --paginate`` prints one answer per page, one after the other."""
    runs = {"ci.yml": _site_runs((8, "completed", 40)) + "\n" + _site_runs((7, "in_progress", 1))}
    jobs = {7: json.dumps({"jobs": []}) + "\n" + _site_jobs(5)}
    answers = [_WAITING] * (_POLLS + 1) + [_STARTED]
    result, calls = _watch(tmp_path, answers, runs=runs, jobs=jobs)
    assert _cancels(calls) == []
    assert "It is busy, not down" in result.stdout


def test_watchdog_skips_runs_that_ended_before_the_window(tmp_path: Path) -> None:
    runs = {"ci.yml": _site_runs((8, "completed", 31))}
    _, calls = _watch(tmp_path, [_WAITING], runs=runs, jobs={8: _site_jobs(5)})
    assert not any("/runs/8/jobs" in call for call in calls)
    assert len(_cancels(calls)) == 1


def _created_hours_ago(call: str) -> float:
    match = re.search(r"&created=%3E%3D(\S+)", call)
    assert match is not None, call
    moment = dt.datetime.strptime(match.group(1), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.UTC)
    return (dt.datetime.now(dt.UTC) - moment).total_seconds() / 3600


def _created_part(call: str) -> tuple[dt.datetime, dt.datetime | None]:
    """The start and end of the ``created`` filter of a run list; no end for ``>=``."""
    match = re.search(r"&created=(\S+)", call)
    assert match is not None, call
    value = match.group(1)

    def moment(text: str) -> dt.datetime:
        return dt.datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.UTC)

    if value.startswith("%3E%3D"):
        return moment(value.removeprefix("%3E%3D")), None
    start, end = value.split("..")
    return moment(start), moment(end)


def test_watchdog_asks_only_for_runs_that_can_hold_a_recent_site_job(tmp_path: Path) -> None:
    """ci.yml: the last 3 hours. Smoke check: 30 days, as a re-run can come that late."""
    _, calls = _watch(tmp_path, [_WAITING])
    lists = _site_reads(calls)
    assert [call.split("?")[0] for call in lists] == [
        f"api --paginate repos/{_REPO}/actions/workflows/ci.yml/runs"
    ] + [f"api --paginate repos/{_REPO}/actions/workflows/second-site-smoke.yml/runs"] * (
        _SMOKE_PARTS
    )
    assert 2.9 < _created_hours_ago(lists[0]) < 3.1
    oldest_start, _ = _created_part(lists[-1])
    oldest_hours = (dt.datetime.now(dt.UTC) - oldest_start).total_seconds() / 3600
    assert 30 * 24 - 0.1 < oldest_hours < 30 * 24 + 0.1


def test_watchdog_reads_the_smoke_runs_in_parts_with_no_gap(tmp_path: Path) -> None:
    """GitHub gives at most 1,000 runs for a search with ``created``, also page by page."""
    _, calls = _watch(tmp_path, [_WAITING])
    parts = [_created_part(call) for call in _site_reads(calls) if "second-site-smoke" in call]
    assert len(parts) == _SMOKE_PARTS
    assert parts[0][1] is None, "the newest part has no end"
    for (newer_start, _), (older_start, older_end) in itertools.pairwise(parts):
        assert older_end == newer_start - dt.timedelta(seconds=1), "no gap and no overlap"
        # Twice an hour: at most 240 scheduled runs in a part, far below 1,000.
        assert newer_start - older_start <= dt.timedelta(days=5)


def test_watchdog_finds_a_site_job_in_the_oldest_part_of_the_smoke_runs(tmp_path: Path) -> None:
    """A smoke run from 4 weeks ago, behind more than 1,000 newer runs, re-run lately."""
    empty = json.dumps({"workflow_runs": []})
    parts = [empty] * (_SMOKE_PARTS - 1) + [_site_runs((9, "completed", 2))]
    answers = [_WAITING] * (_POLLS + 1) + [_STARTED]
    result, calls = _watch(
        tmp_path, answers, run_parts={"second-site-smoke.yml": parts}, jobs={9: _site_jobs(5)}
    )
    assert any("/runs/9/jobs" in call for call in calls)
    assert _cancels(calls) == []
    assert "It is busy, not down" in result.stdout


def test_watchdog_counts_a_re_run_of_an_old_smoke_run(tmp_path: Path) -> None:
    """A smoke run from yesterday, re-run 5 minutes ago: its job counts."""
    runs = {"second-site-smoke.yml": _site_runs((9, "completed", 2))}
    answers = [_WAITING] * (_POLLS + 1) + [_STARTED]
    result, calls = _watch(tmp_path, answers, runs=runs, jobs={9: _site_jobs(5)})
    smoke_list = next(call for call in calls if "second-site-smoke.yml/runs" in call)
    assert _created_hours_ago(smoke_list) > 24
    assert _cancels(calls) == []
    assert "It is busy, not down" in result.stdout


def test_a_re_run_of_ci_never_uses_the_site() -> None:
    """Why the watchdog reads ci.yml runs of the last 3 hours only."""
    runs_on = _ci_jobs()[_NEW_JOB]["runs-on"]
    assert runs_on == (
        f"${{{{ github.run_attempt == '1' && '{_SITE_LABEL}' || 'meho-runners-ci-heavy' }}}}"
    )


def test_watchdog_reads_the_jobs_of_every_attempt(tmp_path: Path) -> None:
    """A site job of attempt 1 counts when attempt 2 ran on today's pool."""
    attempt_2 = json.dumps(
        {
            "jobs": [
                {
                    "name": "Python unit shard 4/6",
                    "status": "in_progress",
                    "labels": ["meho-runners-ci-heavy"],
                    "runner_name": "runner-c",
                    "started_at": _ago(2),
                }
            ]
        }
    )
    both = json.loads(_site_jobs(10))
    both["jobs"] = json.loads(attempt_2)["jobs"] + both["jobs"]
    answers = [_WAITING] * (_POLLS + 1) + [_STARTED]
    result, calls = _watch(
        tmp_path, answers, runs=_CI_RUNS, jobs={7: json.dumps(both)}, latest_jobs={7: attempt_2}
    )
    assert any(call.endswith("/runs/7/jobs?per_page=100&filter=all") for call in calls), calls
    assert _cancels(calls) == []
    assert "It is busy, not down" in result.stdout


def test_watchdog_does_not_cancel_when_the_last_shard_starts_during_the_site_read(
    tmp_path: Path,
) -> None:
    """The shard starts after the fresh read, and the site read then fails."""
    answers = [_WAITING] * (_POLLS + 1) + [_STARTED]
    result, calls = _watch(tmp_path, answers, runs={"ci.yml": "FAIL"})
    assert result.returncode == 0
    assert _cancels(calls) == []
    assert "has a runner now" in result.stdout


def _script_value(name: str) -> str:
    match = re.search(rf"^{name}=(.+)$", _WATCHDOG.read_text(), re.MULTILINE)
    assert match is not None, name
    return match.group(1)


def test_watchdog_knows_the_site_label_and_every_workflow_that_names_it() -> None:
    assert _script_value("site2_label") == f'"{_SITE_LABEL}"'
    users = sorted(
        path.name for path in _WORKFLOWS.glob("*.y*ml") if _SITE_LABEL in path.read_text()
    )
    assert _script_value("site2_workflows") == f"({' '.join(users)})"


def test_watchdog_busy_wait_matches_the_time_limit_of_the_shard() -> None:
    # The cap of a shard on our own pool. A site job may run longer, by its
    # time factor; the watchdog keeps its wait.
    jobs = _ci_jobs()
    assert int(_script_value("busy_minutes")) == jobs["python-unit-shard"]["timeout-minutes"]
    total = int(_script_value("limit_minutes")) + int(_script_value("busy_minutes"))
    assert jobs["second-site-watchdog"]["timeout-minutes"] > total


def test_watchdog_job_runs_only_when_the_site_was_picked() -> None:
    job = _ci_jobs()["second-site-watchdog"]
    condition = " ".join(job["if"].split())
    assert condition == (
        "github.event_name == 'pull_request' && "
        "github.event.pull_request.head.repo.full_name == github.repository && "
        "(needs.changes.outputs.second_site == 'on' || "
        "needs.changes.outputs.third_site == 'on') && "
        "github.run_attempt == '1'"
    )
    assert job["runs-on"] == "ubuntu-latest"
    assert job["permissions"] == {"contents": "read", "actions": "write"}
    step = job["steps"][-1]
    assert step["run"] == 'bash scripts/ci/second_site_watchdog.sh "${SITE}" "${MORE}"'
    assert step["env"]["SITE"] == "${{ matrix.site }}"
    for site, second_more, third_more, expected in [
        ("site2", "on", "", "on"),
        ("site2", "", "on", ""),
        ("site3", "", "on", "on"),
        ("site3", "on", "", ""),
        ("site2", "", "", ""),
    ]:
        context = {
            "matrix.site": site,
            "needs.changes.outputs.second_site_more": second_more,
            "needs.changes.outputs.third_site_more": third_more,
        }
        assert _expression(step["env"]["MORE"], context) == expected


# --- The smoke check: second_site_smoke.sh ---------------------------------------

_REACH = "https://reach.example"
_IMAGE = "docker.io/valkey/valkey:8"
_IMAGE_NAME = "valkey/valkey:8"
_IMAGE_LINE = f"MEHO_TEST_VALKEY_IMAGE: PROXY/{_IMAGE_NAME}"
_ADDRESS = "secret.example"
_ADDRESS_URL = f"https://{_ADDRESS}/"


def _images_step(*lines: str) -> str:
    """The step with the test image list, as ``ci.yml`` has it, and another list."""
    body = "\n".join(f"          {line}" for line in lines)
    return (
        "      - name: Another step\n        run: |\n          x <<'IMAGES'\n"
        "          MEHO_TEST_OTHER_IMAGE: PROXY/example/other:1\n          IMAGES\n"
        "      - &site2-public-images\n        name: Use the public test images\n"
        f"        run: |\n          x <<'IMAGES'\n{body}\n          IMAGES\n"
    )


def _smoke(
    tmp_path: Path,
    deny: str | None,
    *reach: str,
    images: tuple[str, ...] = (_IMAGE_LINE,),
    images_file: Path | None = None,
    site: str = "site2",
    site_flag: str | None = None,
    exits: dict[str, int] | None = None,
    pull_exit: int = 0,
    resolved: str = "0.000100",
    connected: str = "0.000000",
    statuses: dict[str, str] | None = None,
    try_exits: dict[str, list[int]] | None = None,
    pull_exits: list[int] | None = None,
    pull_hangs: bool = False,
    pull_takes: int = 0,
    script: Path = _SMOKE,
    packages: bool = False,
    php: bool = False,
    locale_files: tuple[str, ...] = (),
    os_release: str | None = "VERSION_CODENAME=noble\nUBUNTU_CODENAME=noble\n",
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    """Run the smoke check with a fake curl, docker and sleep.

    ``exits`` gives the exit code for a URL, ``statuses`` the HTTP status of
    a reach check. By default a reach check gets 200 and a deny check times
    out. ``try_exits`` gives the exit code of each call to a URL in turn, and
    ``pull_exits`` that of each pull; the last code then stays. The fake
    sleep writes its argument to ``sleep.log`` and returns at once.
    ``images`` are the lines of the test image list in a small ``ci.yml``, and
    ``images_file`` is another workflow file. No image is on the runner.
    ``pull_hangs`` makes each pull hang. A fake ``timeout`` then writes the
    limit of a pull to ``timeout.log`` and runs it with a limit of 1 second.
    ``pull_takes`` is the time of each pull in seconds, and ``script`` another
    copy of the smoke script.
    ``packages`` adds ``--ubuntu-packages``. Then PATH holds only the fakes
    and the few real tools they need, so the runner's own php does not
    count. ``php`` adds a fake ``php`` and ``localedef``, and
    ``locale_files`` are made in a temporary i18n folder. ``os_release`` is
    the text of the runner's os-release file; ``None`` means there is no file.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    calls = tmp_path / "curl.log"
    rules = "\n".join(f'  "{url}") code={code} ;;' for url, code in (exits or {}).items())
    rules += "\n" + "\n".join(
        f'  "{url}") codes=({" ".join(map(str, codes))}) ;;'
        for url, codes in (try_exits or {}).items()
    )
    status_rules = "\n".join(
        f'  "{url}") status={code} ;;' for url, code in (statuses or {}).items()
    )
    _fake(
        bin_dir,
        "curl",
        f"""echo "$*" >> "{calls}"
for url; do :; done
code=0
status=200
case "$url" in
{status_rules}
esac
if [[ "$*" == *--noproxy* ]]; then
  code=28; printf '%s %s' '{resolved}' '{connected}'
else
  printf '%s' "$status"
fi
codes=()
case "$url" in
{rules}
esac
if [[ ${{#codes[@]}} -gt 0 ]]; then
  n=$(awk -v u="$url" '$NF == u' "{calls}" | wc -l)
  (( n > ${{#codes[@]}} )) && n=${{#codes[@]}}
  code=${{codes[n - 1]}}
fi
exit "$code"
""",
    )
    pull_codes = " ".join(map(str, pull_exits or [pull_exit]))
    hang = ""
    if pull_hangs:
        hang = f"exec {shutil.which('sleep')} 600"
        _fake(
            bin_dir,
            "timeout",
            f'[[ "$2" == docker ]] || exec {shutil.which("timeout")} "$@"\n'
            f'echo "$1" >> "{tmp_path / "timeout.log"}"\n'
            f'shift\nexec {shutil.which("timeout")} --kill-after=1 1 "$@"',
        )
    if pull_takes:
        hang = f"{shutil.which('sleep')} {pull_takes}"
    _fake(
        bin_dir,
        "docker",
        f"""[[ "$1" == image ]] && exit 1
echo "docker $*" >> "{calls}"
echo "error from cache.{_ADDRESS}" >&2
{hang}
codes=({pull_codes})
n=$(grep -c '^docker ' "{calls}")
(( n > ${{#codes[@]}} )) && n=${{#codes[@]}}
exit "${{codes[n - 1]}}"
""",
    )
    _fake(bin_dir, "sleep", f'echo "$*" >> "{tmp_path / "sleep.log"}"')
    env = {"MEHO_CI_SITE": site}
    if deny is not None:
        env["MEHO_CI_DENY_PROBE_HOSTS"] = deny
    args = ["--site", site_flag] if site_flag is not None else []
    if images_file is None:
        images_file = tmp_path / "ci.yml"
        images_file.write_text(_images_step(*images))
    args += ["--test-images", str(images_file)]
    if packages:
        args.append("--ubuntu-packages")
        tools = tmp_path / "tools"
        tools.mkdir(exist_ok=True)
        for tool in ("bash", "timeout", "awk", "wc", "grep", "dirname", "sort"):
            real = shutil.which(tool)
            assert real, tool
            (tools / tool).symlink_to(real)
        if php:
            _fake(bin_dir, "php", "exit 0")
            _fake(bin_dir, "localedef", "exit 0")
        i18n = tmp_path / "i18n"
        for name in locale_files:
            (i18n / name).parent.mkdir(parents=True, exist_ok=True)
            (i18n / name).touch()
        env["MEHO_CI_I18N_DIR"] = str(i18n)
        release_file = tmp_path / "os-release"
        if os_release is not None:
            release_file.write_text(os_release)
        env["MEHO_CI_OS_RELEASE"] = str(release_file)
        env["PATH"] = f"{bin_dir}{os.pathsep}{tools}"
    result = _run(script, tmp_path, env, *args, *reach)
    return result, calls.read_text().splitlines() if calls.exists() else []


def _assert_private(result: subprocess.CompletedProcess[str], *secrets: str) -> None:
    """The ``::add-mask::`` lines are the only ones that may hold an address.

    The runner reads those as a command and hides the value in the log.
    """
    text = "\n".join(
        line
        for line in (result.stdout + result.stderr).splitlines()
        if not line.startswith("::add-mask::")
    )
    for secret in secrets:
        assert secret not in text, f"{secret!r} was printed"


def test_smoke_passes_when_every_address_times_out(tmp_path: Path) -> None:
    result, calls = _smoke(tmp_path, f"{_ADDRESS},second.example:8443", _REACH)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "address 1 of 2: exit code 28" in result.stdout
    assert "address 2 of 2: exit code 28" in result.stdout
    assert f"Pulled {_IMAGE_NAME} (try 1 of 3)." in result.stdout
    assert "passed" in result.stdout
    assert f"docker pull --quiet {_IMAGE}" in calls
    _assert_private(result, _ADDRESS, "second.example")


@pytest.mark.parametrize(
    "code",
    [
        pytest.param(0, id="success"),
        pytest.param(7, id="refused"),
        pytest.param(60, id="certificate-error"),
        pytest.param(35, id="tls-error"),
        pytest.param(6, id="name-not-found"),
        pytest.param(52, id="empty-reply"),
    ],
)
def test_smoke_timeout_only(tmp_path: Path, code: int) -> None:
    result, _ = _smoke(tmp_path, _ADDRESS, _REACH, exits={_ADDRESS_URL: code})
    assert result.returncode == 1
    assert f"Address 1 of 1: exit code {code}" in result.stdout
    assert "passed" not in result.stdout
    _assert_private(result, _ADDRESS)


def test_smoke_fails_on_a_timeout_after_the_connection_was_made(tmp_path: Path) -> None:
    result, _ = _smoke(tmp_path, _ADDRESS, _REACH, connected="0.031000")
    assert result.returncode == 1
    assert "connection was made" in result.stdout
    _assert_private(result, _ADDRESS)


def test_smoke_dns_timeout_is_a_fail(tmp_path: Path) -> None:
    """curl ends with 28 here too, but no connection was tried."""
    result, _ = _smoke(tmp_path, _ADDRESS, _REACH, resolved="0.000000")
    assert result.returncode == 1
    assert "Address 1 of 1: exit code 28" in result.stdout
    assert "never resolved" in result.stdout
    assert "passed" not in result.stdout
    _assert_private(result, _ADDRESS)


def test_smoke_fails_when_curl_reports_no_times(tmp_path: Path) -> None:
    result, _ = _smoke(tmp_path, _ADDRESS, _REACH, resolved="", connected="")
    assert result.returncode == 1
    assert "never resolved" in result.stdout


@pytest.mark.parametrize("resolved", ["0.000014", "0.000331", "0.115978"])
def test_smoke_passes_on_a_timeout_after_the_lookup(tmp_path: Path, resolved: str) -> None:
    """The measured times: an IP address, a hosts file name, a real DNS name."""
    result, _ = _smoke(tmp_path, _ADDRESS, _REACH, resolved=resolved)
    assert result.returncode == 0, result.stdout


def test_smoke_checks_every_address(tmp_path: Path) -> None:
    deny = f"{_ADDRESS}, second.example:8443 ,third.example"
    result, calls = _smoke(tmp_path, deny, _REACH, exits={"https://second.example:8443/": 7})
    assert result.returncode == 1
    assert "address 1 of 3: exit code 28" in result.stdout
    assert "Address 2 of 3: exit code 7" in result.stdout
    assert "address 3 of 3: exit code 28" in result.stdout
    assert len(calls) == 5, "one reach check, one pull and three deny checks"
    _assert_private(result, _ADDRESS, "second.example", "third.example")


def test_smoke_reads_a_list_that_wraps_onto_a_new_line(tmp_path: Path) -> None:
    """The second address is reachable, so the check must fail."""
    deny = f"{_ADDRESS},\nsecond.example\r\nthird.example"
    result, calls = _smoke(tmp_path, deny, _REACH, exits={"https://second.example/": 7})
    assert result.returncode == 1
    assert "address 1 of 3: exit code 28" in result.stdout
    assert "Address 2 of 3: exit code 7" in result.stdout
    assert "address 3 of 3: exit code 28" in result.stdout
    assert calls[-1].split()[-1] == "https://third.example/"
    _assert_private(result, _ADDRESS, "second.example", "third.example")


@pytest.mark.parametrize("status", ["502", "404", "403", "301", "000"])
def test_smoke_needs_a_2xx_answer_to_count_a_url_as_reached(tmp_path: Path, status: str) -> None:
    """A proxy that cannot reach the server answers 502, and curl ends with 0."""
    result, calls = _smoke(tmp_path, _ADDRESS, _REACH, statuses={_REACH: status})
    assert result.returncode == 1
    assert f"Cannot reach {_REACH} (HTTP status {status})" in result.stdout
    assert "reached" not in result.stdout
    # Three tries of the URL, then no other check.
    assert calls == [calls[0]] * 3, "no other check runs when a reach check fails"


def test_smoke_reach_check_follows_redirects_and_reads_the_status(tmp_path: Path) -> None:
    result, calls = _smoke(tmp_path, _ADDRESS, _REACH)
    assert result.returncode == 0, result.stdout
    assert f"reached {_REACH} (HTTP status 200)" in result.stdout
    reach_call = calls[0]
    assert reach_call.split()[-1] == _REACH
    assert "--location" in reach_call
    assert "%{http_code}" in reach_call


def test_smoke_masks_each_address_before_it_is_used(tmp_path: Path) -> None:
    result, _ = _smoke(tmp_path, f"{_ADDRESS},second.example:8443", _REACH)
    lines = result.stdout.splitlines()
    first_probe = next(i for i, line in enumerate(lines) if line.startswith("reached"))
    assert f"::add-mask::{_ADDRESS}" in lines[:first_probe]
    assert "::add-mask::second.example:8443" in lines[:first_probe]
    assert "::add-mask::second.example" in lines[:first_probe]


def test_smoke_deny_probe_has_the_right_flags(tmp_path: Path) -> None:
    _, calls = _smoke(tmp_path, _ADDRESS, _REACH)
    deny_call = calls[-1]
    assert deny_call.endswith(_ADDRESS_URL)
    assert "--connect-timeout 5" in deny_call
    assert "--noproxy *" in deny_call
    assert "%{time_namelookup} %{time_connect}" in deny_call
    for call in calls:
        assert "--insecure" not in call
        assert " -k " not in call


@pytest.mark.parametrize("deny", [None, "", "   ", ",", " , ,"])
def test_smoke_empty_list_is_a_fail(tmp_path: Path, deny: str | None) -> None:
    result, calls = _smoke(tmp_path, deny, _REACH)
    assert result.returncode == 1
    assert "is empty" in result.stdout
    assert calls == []


@pytest.mark.parametrize("site", ["", "other", "extra", "SITE2"])
def test_smoke_fails_on_the_wrong_site(tmp_path: Path, site: str) -> None:
    result, calls = _smoke(tmp_path, _ADDRESS, _REACH, site=site)
    assert result.returncode == 1
    assert "MEHO_CI_SITE" in result.stdout
    assert calls == []


def test_smoke_fails_without_a_url_to_reach(tmp_path: Path) -> None:
    result, calls = _smoke(tmp_path, _ADDRESS)
    assert result.returncode == 1
    assert calls == []


@pytest.mark.parametrize(
    "line",
    [
        "",
        "MEHO_TEST_X_IMAGE:",
        "MEHO_TEST_X_IMAGE: valkey/valkey:8",
        "MEHO_TEST_X_IMAGE: mirror.example/valkey/valkey:8",
        "MEHO_TEST_X_IMAGE: PROXY/valkey/valkey",
        "MEHO_TEST_X_IMAGE: PROXY_ONLY/valkey/valkey:8",
        "MEHO_TEST_X_IMAGE: PROXY/valkey/valkey:8 $(touch x)",
        "valkey/valkey:8",
    ],
)
def test_smoke_refuses_an_image_line_it_cannot_read(tmp_path: Path, line: str) -> None:
    result, calls = _smoke(tmp_path, _ADDRESS, _REACH, images=(_IMAGE_LINE, line))
    assert result.returncode == 1
    assert "Line 2 of the test image list (--test-images) is not" in result.stdout
    assert calls == []


@pytest.mark.parametrize(
    "text",
    [
        None,
        "",
        "jobs:\n",
        "      - &site2-public-images\n        run: echo hello\n",
        "      - &site2-public-images\n        run: x\n"
        f"      - &other\n        run: |\n          x <<'IMAGES'\n          {_IMAGE_LINE}\n"
        "          IMAGES\n",
        f"      - &other\n          x <<'IMAGES'\n          {_IMAGE_LINE}\n          IMAGES\n",
        f"      - &site2-public-images\n          x <<'IMAGES'\n          {_IMAGE_LINE}\n",
        "      - &site2-public-images\n          x <<'IMAGES'\n          IMAGES\n",
    ],
    ids=[
        "no-file",
        "empty-file",
        "no-step",
        "step-with-no-list",
        "list-of-the-next-step",
        "list-of-another-step",
        "list-with-no-end",
        "empty-list",
    ],
)
def test_smoke_fails_without_a_list_of_test_images(tmp_path: Path, text: str | None) -> None:
    workflow = tmp_path / "other.yml"
    if text is not None:
        workflow.write_text(text)
    result, calls = _smoke(tmp_path, _ADDRESS, _REACH, images_file=workflow)
    assert result.returncode == 1
    assert "--test-images" in result.stdout
    assert calls == []


def test_smoke_fails_when_one_of_two_images_does_not_arrive(tmp_path: Path) -> None:
    """The image that the smoke pulled alone is fast; another one is too slow."""
    images = (_IMAGE_LINE, "MEHO_TEST_X_IMAGE: PROXY/example/slow:1")
    result, _ = _smoke(tmp_path, _ADDRESS, _REACH, images=images, pull_exits=[0, 124])
    assert result.returncode == 1
    assert "The test image example/slow:1 did not arrive in 3 tries" in result.stdout
    for attempt in (1, 2, 3):
        assert re.search(
            rf"Pull of example/slow:1 failed with exit code 124 after \d+ s \(try {attempt} of 3\)",
            result.stdout,
        )
    assert "docker.io" not in result.stdout, "a line names the image without its registry host"
    assert "passed" not in result.stdout


def test_smoke_stops_at_the_time_limit_of_all_images(tmp_path: Path) -> None:
    """Each image arrives inside its own limit, but all together take too long."""
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    shutil.copy(_SCRIPTS / "pull_test_images.sh", scripts)
    short = scripts / _SMOKE.name
    limit = f"pull_step_seconds={_smoke_setting('pull_step_seconds')}\n"
    assert limit in _SMOKE.read_text()
    short.write_text(_SMOKE.read_text().replace(limit, "pull_step_seconds=1\n"))
    result, calls = _smoke(tmp_path, _ADDRESS, _REACH, pull_takes=30, script=short)
    assert result.returncode == 1
    assert f"The test image {_IMAGE_NAME} did not arrive: all test images together" in result.stdout
    assert not any(call.endswith(_ADDRESS_URL) for call in calls), "no deny check after it"
    _assert_private(result, _ADDRESS)


def test_smoke_fails_when_the_image_pull_fails(tmp_path: Path) -> None:
    result, calls = _smoke(tmp_path, _ADDRESS, _REACH, pull_exit=1)
    assert result.returncode == 1
    assert f"Pull of {_IMAGE_NAME} failed with exit code 1 after " in result.stdout
    assert calls.count(f"docker pull --quiet {_IMAGE}") == 3
    assert not any(call.endswith(_ADDRESS_URL) for call in calls), "no deny check after it"
    # docker's own error text is dropped: it can name the cache.
    _assert_private(result, _ADDRESS)


def test_smoke_fails_when_a_needed_url_is_out_of_reach(tmp_path: Path) -> None:
    result, calls = _smoke(tmp_path, _ADDRESS, _REACH, exits={_REACH: 28})
    assert result.returncode == 1
    assert f"Cannot reach {_REACH} (curl exit code 28)" in result.stdout
    # Three tries of the URL, then no other check.
    assert calls == [calls[0]] * 3, "no other check runs when a reach check fails"
    _assert_private(result, _ADDRESS)


def test_smoke_passes_when_a_needed_url_answers_on_the_third_try(tmp_path: Path) -> None:
    """A public server that is slow for a moment does not switch the site off."""
    result, calls = _smoke(tmp_path, _ADDRESS, _REACH, try_exits={_REACH: [28, 28, 0]})
    assert result.returncode == 0, result.stdout
    assert f"try 1 of 3: cannot reach {_REACH} (curl exit code 28)" in result.stdout
    assert f"try 2 of 3: cannot reach {_REACH} (curl exit code 28)" in result.stdout
    assert f"reached {_REACH} (HTTP status 200) on try 3 of 3, after a retry" in result.stdout
    assert [call.split()[-1] for call in calls].count(_REACH) == 3
    assert (tmp_path / "sleep.log").read_text().split() == ["10", "10"]
    _assert_private(result, _ADDRESS)


def test_smoke_retries_a_needed_url_that_gives_an_error_answer(tmp_path: Path) -> None:
    result, _ = _smoke(
        tmp_path, _ADDRESS, _REACH, try_exits={_REACH: [0]}, statuses={_REACH: "502"}
    )
    assert result.returncode == 1
    for attempt in (1, 2, 3):
        assert f"try {attempt} of 3: cannot reach {_REACH} (HTTP status 502)" in result.stdout


def test_smoke_tries_each_needed_url_on_its_own(tmp_path: Path) -> None:
    other = "https://other.example/file"
    result, calls = _smoke(
        tmp_path, _ADDRESS, _REACH, other, try_exits={_REACH: [28, 0], other: [7, 0]}
    )
    assert result.returncode == 0, result.stdout
    assert f"reached {_REACH} (HTTP status 200) on try 2 of 3, after a retry" in result.stdout
    assert f"reached {other} (HTTP status 200) on try 2 of 3, after a retry" in result.stdout
    assert [call.split()[-1] for call in calls[:4]] == [_REACH, _REACH, other, other]


def test_smoke_passes_on_one_try_without_a_pause(tmp_path: Path) -> None:
    result, calls = _smoke(tmp_path, _ADDRESS, _REACH)
    assert result.returncode == 0, result.stdout
    assert "try 1 of 3: " not in result.stdout
    assert "retry" not in result.stdout
    assert len(calls) == 3, "one reach check, one pull and one deny check"
    assert not (tmp_path / "sleep.log").exists()


@pytest.mark.parametrize("code", [0, 7])
def test_smoke_tries_an_address_that_must_not_be_reached_only_once(
    tmp_path: Path, code: int
) -> None:
    """One answer fails the check. No second request may turn it into a pass."""
    result, calls = _smoke(tmp_path, _ADDRESS, _REACH, try_exits={_ADDRESS_URL: [code, 28, 28]})
    assert result.returncode == 1
    assert f"Address 1 of 1: exit code {code}" in result.stdout
    assert [call.split()[-1] for call in calls].count(_ADDRESS_URL) == 1
    assert not (tmp_path / "sleep.log").exists()
    _assert_private(result, _ADDRESS)


def test_smoke_pulls_the_image_again_after_a_failed_pull(tmp_path: Path) -> None:
    result, calls = _smoke(tmp_path, _ADDRESS, _REACH, pull_exits=[1, 0])
    assert result.returncode == 0, result.stdout
    assert f"Pull of {_IMAGE_NAME} failed with exit code 1 after " in result.stdout
    assert f"Pulled {_IMAGE_NAME} (try 2 of 3)." in result.stdout
    assert calls.count(f"docker pull --quiet {_IMAGE}") == 2
    assert (tmp_path / "sleep.log").read_text().split() == ["10"]


def _smoke_setting(name: str) -> int:
    match = re.search(rf"^{name}=(\d+)$", _SMOKE.read_text(), re.MULTILINE)
    assert match, name
    return int(match.group(1))


def test_smoke_stops_a_pull_that_hangs_at_the_limit(tmp_path: Path) -> None:
    result, calls = _smoke(tmp_path, _ADDRESS, _REACH, pull_hangs=True)
    assert result.returncode == 1
    assert f"Pull of {_IMAGE_NAME} failed with exit code 124 after " in result.stdout
    assert calls.count(f"docker pull --quiet {_IMAGE}") == 3
    limit = str(_smoke_setting("pull_max_seconds"))
    assert (tmp_path / "timeout.log").read_text().splitlines() == [limit] * 3
    _assert_private(result, _ADDRESS)


_ARCHIVE_ROOT = "http://archive.ubuntu.com/ubuntu/"
_ARCHIVE = f"{_ARCHIVE_ROOT}dists/noble/InRelease"
_LOCALE_FILES = ("locales/zh_CN", "charmaps/GBK.gz", "charmaps/GB18030.gz")
_NO_PACKAGES = (
    "::error title=Second runner site smoke::php or the GBK locale data are missing in the "
    f"runner image and the Ubuntu archive {_ARCHIVE} did not answer (curl exit code 28), so a "
    "unit test shard whose package cache misses cannot install them, and this site must not "
    "count as online."
)


def test_smoke_passes_when_php_and_the_locale_data_are_in_the_image(tmp_path: Path) -> None:
    result, calls = _smoke(
        tmp_path,
        _ADDRESS,
        _REACH,
        packages=True,
        php=True,
        locale_files=_LOCALE_FILES,
        exits={_ARCHIVE: 28},
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Ubuntu packages: php and the locale data are in the runner image" in result.stdout
    assert "Ubuntu packages from the runner image" in result.stdout
    assert not any(call.endswith(_ARCHIVE) for call in calls)


def test_smoke_passes_without_php_when_the_archive_answers(tmp_path: Path) -> None:
    result, calls = _smoke(tmp_path, _ADDRESS, _REACH, packages=True, locale_files=_LOCALE_FILES)
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"Ubuntu packages: the archive {_ARCHIVE} answered" in result.stdout
    assert "Ubuntu packages from the archive" in result.stdout
    assert [call for call in calls if call.endswith(_ARCHIVE)] == [
        f"--silent --head --location --connect-timeout 5 --max-time 30 --output /dev/null "
        f"--write-out %{{http_code}} {_ARCHIVE}"
    ]


@pytest.mark.parametrize("missing", _LOCALE_FILES)
def test_smoke_with_a_locale_file_missing_needs_the_archive(tmp_path: Path, missing: str) -> None:
    files = tuple(name for name in _LOCALE_FILES if name != missing)
    result, _ = _smoke(tmp_path, _ADDRESS, _REACH, packages=True, php=True, locale_files=files)
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"Ubuntu packages: the archive {_ARCHIVE} answered" in result.stdout
    assert "in the runner image" not in result.stdout


def test_smoke_fails_with_one_sentence_without_php_and_the_archive(tmp_path: Path) -> None:
    result, calls = _smoke(
        tmp_path, _ADDRESS, _REACH, packages=True, locale_files=_LOCALE_FILES, exits={_ARCHIVE: 28}
    )
    assert result.returncode == 1
    errors = [line for line in result.stdout.splitlines() if line.startswith("::error")]
    assert errors == [_NO_PACKAGES]
    assert sum(call.endswith(_ARCHIVE) for call in calls) == 3
    assert f"try 3 of 3: cannot reach {_ARCHIVE} (curl exit code 28)" in result.stdout
    assert (tmp_path / "sleep.log").read_text().split() == ["10", "10"]
    assert "passed" not in result.stdout


def test_smoke_passes_when_the_archive_answers_on_a_later_try(tmp_path: Path) -> None:
    result, _ = _smoke(tmp_path, _ADDRESS, _REACH, packages=True, try_exits={_ARCHIVE: [28, 0]})
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"Ubuntu packages: the archive {_ARCHIVE} answered" in result.stdout
    assert (tmp_path / "sleep.log").read_text().split() == ["10"]


def test_smoke_counts_only_a_2xx_answer_of_the_archive(tmp_path: Path) -> None:
    result, _ = _smoke(tmp_path, _ADDRESS, _REACH, packages=True, statuses={_ARCHIVE: "502"})
    assert result.returncode == 1
    assert f"cannot reach {_ARCHIVE} (HTTP status 502)" in result.stdout
    assert "did not answer (HTTP status 502)" in result.stdout


def _archive_urls(calls: list[str]) -> list[str]:
    """The addresses of the curl calls whose host is the Ubuntu archive."""
    urls = [call.split()[-1] for call in calls if call.split()]
    return [url for url in urls if urlsplit(url).hostname == "archive.ubuntu.com"]


@pytest.mark.parametrize(
    "os_release",
    ["VERSION_CODENAME='jammy'\n", 'VERSION_CODENAME="jammy"\n', "VERSION_CODENAME=jammy\n"],
)
def test_smoke_reads_the_release_name_in_each_quote_style(tmp_path: Path, os_release: str) -> None:
    result, calls = _smoke(
        tmp_path, _ADDRESS, _REACH, packages=True, locale_files=_LOCALE_FILES, os_release=os_release
    )
    assert result.returncode == 0, result.stdout + result.stderr
    url = f"{_ARCHIVE_ROOT}dists/jammy/InRelease"
    assert _archive_urls(calls) == [url]
    assert f"Ubuntu packages: the archive {url} answered" in result.stdout


@pytest.mark.parametrize(
    ("os_release", "release"),
    [
        ("VERSION_CODENAME=noble\nUBUNTU_CODENAME=noble\n", "noble"),
        ('NAME="Ubuntu"\nVERSION_CODENAME="jammy"\n', "jammy"),
        ("VERSION_CODENAME=wilma\nUBUNTU_CODENAME=noble", "noble"),
    ],
)
def test_smoke_asks_the_archive_for_the_inrelease_file_of_the_release(
    tmp_path: Path, os_release: str, release: str
) -> None:
    result, calls = _smoke(
        tmp_path, _ADDRESS, _REACH, packages=True, locale_files=_LOCALE_FILES, os_release=os_release
    )
    assert result.returncode == 0, result.stdout + result.stderr
    url = f"http://archive.ubuntu.com/ubuntu/dists/{release}/InRelease"
    assert _archive_urls(calls) == [url]
    assert f"Ubuntu packages: the archive {url} answered" in result.stdout


def test_smoke_passes_when_the_archive_refuses_the_folder_but_serves_the_file(
    tmp_path: Path,
) -> None:
    result, calls = _smoke(
        tmp_path, _ADDRESS, _REACH, packages=True, statuses={_ARCHIVE_ROOT: "403"}
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert not any(call.endswith(_ARCHIVE_ROOT) for call in calls)


def test_smoke_fails_when_the_archive_refuses_the_file(tmp_path: Path) -> None:
    result, calls = _smoke(tmp_path, _ADDRESS, _REACH, packages=True, statuses={_ARCHIVE: "403"})
    assert result.returncode == 1
    assert sum(call.endswith(_ARCHIVE) for call in calls) == 3
    assert f"Ubuntu archive {_ARCHIVE} did not answer (HTTP status 403)" in result.stdout


@pytest.mark.parametrize("os_release", [None, 'NAME="Ubuntu"\n', "VERSION_CODENAME=no/ble\n"])
def test_smoke_fails_without_a_release_name(tmp_path: Path, os_release: str | None) -> None:
    result, calls = _smoke(tmp_path, _ADDRESS, _REACH, packages=True, os_release=os_release)
    assert result.returncode == 1
    assert _archive_urls(calls) == []
    assert f"Ubuntu archive {_ARCHIVE_ROOT} did not answer (no Ubuntu release name in" in (
        result.stdout
    )


@pytest.mark.parametrize("workflow", ["second-site-smoke.yml", "third-site-smoke.yml"])
def test_smoke_worst_case_fits_the_job_time_limit(workflow: str) -> None:
    """All tries and pauses of the URLs, and all the pulls, at their limits, end in time.

    At least one minute is left for the checkout and for the one try of up to
    ``deny_max_seconds`` of each address this runner must not reach.
    """
    job = _workflow(workflow)["jobs"]["smoke"]
    step = next(s for s in job["steps"] if "second_site_smoke.sh" in s.get("run", ""))
    urls = [word for word in step["run"].split() if word.startswith(("http://", "https://"))]
    tries = _smoke_setting("tries")
    pauses = (tries - 1) * _smoke_setting("pause_seconds")
    # --ubuntu-packages may ask the Ubuntu archive: one more URL.
    assert "--ubuntu-packages" in step["run"].split()
    urls.append(_ARCHIVE)
    reach = len(urls) * (tries * _smoke_setting("reach_max_seconds") + pauses)
    pull = _smoke_setting("pull_step_seconds") + 5
    assert reach + pull + 60 <= job["timeout-minutes"] * 60, (reach, pull)


@pytest.mark.parametrize(
    "entry",
    ["bad/value", "bad value!", "host:notaport", "$(touch /tmp/x)"],
)
def test_smoke_refuses_an_entry_of_the_wrong_shape(tmp_path: Path, entry: str) -> None:
    result, calls = _smoke(tmp_path, entry, _REACH)
    assert result.returncode == 1
    assert "Entry 1 of MEHO_CI_DENY_PROBE_HOSTS" in result.stdout
    assert calls == []
    _assert_private(result, entry)


def test_smoke_puts_an_ipv6_address_in_brackets(tmp_path: Path) -> None:
    deny = "2001:db8::1"
    result, calls = _smoke(tmp_path, deny, _REACH)
    assert result.returncode == 0, result.stdout
    assert calls[-1].endswith(f"https://[{deny}]/")
    _assert_private(result, deny)
