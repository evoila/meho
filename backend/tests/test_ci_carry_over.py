# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The check ``CI scope`` and the reuse of an earlier full green run (#7104).

``scripts/ci/ci_carry_over.py`` runs here as in CI: in a clone whose HEAD is
the test merge of a pull request, with a stand-in for ``gh`` that answers
from files. The steps of ``ci.yml`` run with their real script text.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

import pytest
import yaml

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT = _REPO_ROOT / "scripts" / "ci" / "ci_carry_over.py"
_REPO = "example/project"
_PR = 7
_CODE = "backend/src/app.py"
_SECRET = "made-up-secret-host.example"
_NONE = "none (only main merged in)"

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")

_FAKE_GH = f"""#!{sys.executable}
import pathlib, sys
here = pathlib.Path(__file__).parent
path = next(arg for arg in sys.argv if arg.startswith("repos/"))
if path.endswith("/runs"):
    if "branch=topic" not in sys.argv or "event=pull_request" not in sys.argv:
        sys.exit("wrong query")
    name = "runs"
elif "/actions/runs/" in path:
    name = "jobs-" + path.split("/")[5]
else:
    name = path.split("/")[-1]
answer = here / (name + ".json")
if not answer.is_file():
    sys.exit("cannot reach {_SECRET}")
print(answer.read_text())
"""


def _full_jobs() -> list[dict[str, Any]]:
    names = [
        "Python lint + typecheck (ruff + mypy)",
        "Python light tests (CI files, chart, docs)",
        *(f"Python unit shard {shard}/6" for shard in range(1, 7)),
        "Python (ruff + mypy + pytest)",
        "Python (integration testcontainers)",
    ]
    jobs = [{"name": name, "conclusion": "success"} for name in names]
    # Seen on real full runs: a job that is not required, and a skipped matrix.
    jobs.append({"name": "Python timing tests (non-blocking)", "conclusion": "failure"})
    jobs.append({"name": "Python unit shard ${{ matrix.shard }}/6", "conclusion": "skipped"})
    return jobs


@dataclass
class _Case:
    """A pull request whose first commit had a full green run (run 100)."""

    root: Path
    old_head: str = ""
    base: object = None
    runs: list[dict[str, Any]] = field(default_factory=list)

    @property
    def origin(self) -> Path:
        return self.root / "origin"

    def git(self, *args: str, cwd: Path | None = None) -> str:
        identity = ("-c", "user.name=t", "-c", "user.email=t@example.com")
        return subprocess.run(
            ["git", *identity, *args],
            cwd=cwd or self.origin,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def commit(self, files: dict[str, str | None]) -> str:
        for name, text in files.items():
            path = self.origin / name
            path.parent.mkdir(parents=True, exist_ok=True)
            if text is None:
                path.unlink()
            else:
                path.write_text(text, encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "change")
        return self.git("rev-parse", "HEAD")

    def main_moves(self, files: dict[str, str | None]) -> None:
        self.git("checkout", "-q", "main")
        self.commit(files)
        self.git("checkout", "-q", "topic")

    def answer(self, name: str, value: object) -> None:
        text = value if isinstance(value, str) else json.dumps(value)
        (self.root / "bin" / f"{name}.json").write_text(text, encoding="utf-8")

    def add_run(self, run_id: int, jobs: list[dict[str, Any]] | None = None, **values: Any) -> None:
        run = {
            "id": run_id,
            "run_number": run_id,
            "event": "pull_request",
            "status": "completed",
            "conclusion": "success",
            "head_sha": self.old_head,
            "head_repository": {"full_name": _REPO},
            "pull_requests": [{"number": _PR}],
        }
        self.runs.append(run | values)
        self.answer("runs", {"workflow_runs": self.runs})
        if jobs is not None:
            self.answer(f"jobs-{run_id}", {"total_count": len(jobs), "jobs": jobs})

    def decide(self, **env: str) -> tuple[dict[str, str], str]:
        """Run the script for the newest commit; return its outputs and its log."""
        head = self.git("rev-parse", "topic")
        if self.base is not None:
            # Only a question about the `main` of this test merge gets an answer.
            self.answer(f"{self.git('rev-parse', 'main')}...{self.old_head}", self.base)
        self.git("checkout", "-q", "-B", "test-merge", "main")
        self.git("merge", "-q", "--no-ff", "-m", "merge", "topic")
        clone = self.root / "clone"
        source = f"file://{self.origin}"
        self.git("clone", "-q", "--depth=2", "-b", "test-merge", source, str(clone), cwd=self.root)
        output = self.root / "output"
        output.write_text("")
        values = {
            "PATH": f"{self.root / 'bin'}:/usr/bin:/bin:/usr/local/bin",
            "HOME": str(self.root),
            "GITHUB_OUTPUT": str(output),
            "GITHUB_REPOSITORY": _REPO,
            "GITHUB_RUN_NUMBER": "200",
            "MEHO_CI_CARRY_OVER": "on",
            "EVENT_NAME": "pull_request",
            "HEAD_REPO": _REPO,
            "HEAD_BRANCH": "topic",
            "HEAD_SHA": head,
            "PR_NUMBER": str(_PR),
            "RUN_ATTEMPT": "1",
        }
        run = subprocess.run(
            [sys.executable, str(_SCRIPT)],
            cwd=clone,
            env=values | env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert run.returncode == 0, run.stderr
        assert _SECRET not in run.stdout + run.stderr
        assert run.stdout.count("\n") == 1, "exactly one line says what was decided"
        lines = output.read_text(encoding="utf-8").splitlines()
        return dict(line.split("=", 1) for line in lines), run.stdout

    def runs_in_full(self, reason: str, **env: str) -> None:
        outputs, log = self.decide(**env)
        assert outputs == {}
        assert log.startswith("::notice title=No earlier result reused::")
        assert reason in log

    def reuses(self, change: str) -> None:
        line = f"carried over from run 100 on commit {self.old_head}; own change since then: "
        outputs, _ = self.decide()
        assert outputs == {"carried_over": "true", "carry_line": line + change}


@pytest.fixture
def case(tmp_path: Path) -> _Case:
    result = _Case(tmp_path)
    (tmp_path / "bin").mkdir()
    result.origin.mkdir()
    gh = tmp_path / "bin" / "gh"
    gh.write_text(_FAKE_GH, encoding="utf-8")
    gh.chmod(0o755)
    result.git("init", "-q", "-b", "main")
    # GitHub serves any commit by its id, also with a partial fetch.
    result.git("config", "uploadpack.allowAnySHA1InWant", "true")
    result.git("config", "uploadpack.allowFilter", "true")
    base = result.commit({_CODE: "a\nb\nc\n", "backend/src/other.py": "1\n", "docs/a.md": "a\n"})
    result.git("checkout", "-q", "-b", "topic")
    result.old_head = result.commit({_CODE: "a\nb\nchanged\n"})
    result.base = {"merge_base_commit": {"sha": base}}
    result.add_run(100, _full_jobs())
    return result


# --- A result is reused -------------------------------------------------------


def test_docs_only_push_reuses_the_full_green_run(case: _Case) -> None:
    case.commit({"docs/a.md": "new\n", "docs/data.json": "{}\n", "deploy/README.md": "x\n"})
    case.reuses("docs only (3 files)")


def test_push_that_only_merged_main_reuses_the_full_green_run(case: _Case) -> None:
    case.main_moves({"backend/src/other.py": "2\n", "backend/src/new.py": "n\n"})
    case.git("merge", "-q", "-m", "merge main", "main")
    case.reuses(_NONE)


def test_same_commit_again_reuses_the_full_green_run(case: _Case) -> None:
    """A pull request that was closed and opened again."""
    case.reuses("none (same commit)")


def test_docs_push_and_merged_main_count_only_the_docs(case: _Case) -> None:
    case.main_moves({"backend/src/other.py": "2\n"})
    case.git("merge", "-q", "-m", "merge main", "main")
    case.commit({"docs/a.md": "new\n"})
    case.reuses("docs only (1 files)")


def test_a_reused_run_is_looked_past_and_never_reused(case: _Case) -> None:
    """Run 101 reused run 100. A third push reuses run 100, not run 101."""
    second = case.commit({"docs/a.md": "new\n"})
    jobs = [job for job in _full_jobs() if "shard" not in job["name"]]
    case.add_run(101, jobs, head_sha=second)
    case.commit({"docs/b.md": "new\n"})
    case.reuses("docs only (2 files)")


# --- The pull request changed something else ----------------------------------


@pytest.mark.parametrize(
    "files",
    [
        {"backend/src/other.py": "2\n"},
        {"docs/a.md": "new\n", "backend/tests/test_new.py": "x\n"},
        {_CODE: "a\nb\nc\n"},  # takes its own change back
        {"backend/tests/pages/page.md": "a test can read this\n"},
        {"docs-old/a.txt": "x\n"},
        {"backend/src/other.py": None, "docs/other.py": "1\n"},  # a rename into docs/
        {'backend/src/caf\u00e9 "x".py': "x\n"},
    ],
    ids=["code", "docs-and-test", "revert", "backend-md", "not-docs", "rename", "quoted"],
)
def test_own_change_that_is_not_docs_runs_in_full(
    case: _Case, files: dict[str, str | None]
) -> None:
    case.commit(files)
    case.runs_in_full("file(s) that are not docs")


def test_file_changed_by_main_and_by_the_pull_request_runs_in_full(case: _Case) -> None:
    """Both changed one file: the merged text was never tested on this branch."""
    case.main_moves({_CODE: "main\na\nb\nc\n"})
    case.git("merge", "-q", "-m", "merge main", "main")
    case.runs_in_full("changed 1 file(s) that are not docs")


def test_merge_that_drops_an_edit_of_main_runs_in_full(case: _Case) -> None:
    """The file has the same text on the branch before and after the merge."""
    case.main_moves({"backend/src/other.py": "2\n"})
    case.git("merge", "-q", "-s", "ours", "-m", "merge main", "main")
    case.runs_in_full("changed 1 file(s) that are not docs")


def test_conflict_solved_with_the_text_of_the_branch_runs_in_full(case: _Case) -> None:
    case.main_moves({_CODE: "a\nb\nfrom main\n"})
    with pytest.raises(subprocess.CalledProcessError):
        case.git("merge", "-q", "-m", "merge main", "main")
    case.git("checkout", "--ours", _CODE)
    case.git("commit", "-q", "-a", "-m", "merge main")
    assert case.git("diff", "--name-only", case.old_head, "topic") == ""
    case.runs_in_full("changed 1 file(s) that are not docs")


def test_docs_push_after_main_edited_a_file_of_the_pull_request_runs_in_full(case: _Case) -> None:
    """The branch did not merge `main`; the test merge mixes both edits."""
    case.main_moves({_CODE: "main\na\nb\nc\n"})
    case.commit({"docs/a.md": "new\n"})
    case.runs_in_full("changed 1 file(s) that are not docs")


def test_main_took_the_edit_of_the_pull_request_and_took_it_back(case: _Case) -> None:
    """Git then drops the edit from the test merge; no commit of the branch shows it."""
    case.main_moves({_CODE: "a\nb\nchanged\n", "backend/src/other.py": "2\n"})
    case.git("merge", "-q", "-m", "merge main", "main")
    case.main_moves({_CODE: "a\nb\nc\n"})
    case.runs_in_full("changed 1 file(s) that are not docs")


# --- The earlier runs do not allow it -----------------------------------------


@pytest.mark.parametrize(
    ("values", "reason"),
    [
        ({"conclusion": "failure"}, "is not green"),
        ({"conclusion": "cancelled"}, "is not green"),
        ({"conclusion": None, "status": "in_progress"}, "is not finished"),
    ],
)
def test_push_after_a_run_that_is_not_green_runs_in_full(
    case: _Case, values: dict[str, Any], reason: str
) -> None:
    case.add_run(101, **values)
    case.commit({"docs/a.md": "new\n"})
    case.runs_in_full(f"the earlier run 101 on commit {case.old_head[:9]} {reason}")


@pytest.mark.parametrize("job", range(10))
def test_run_without_one_of_the_full_jobs_is_not_reused(case: _Case, job: int) -> None:
    jobs = _full_jobs()
    del jobs[job]
    case.answer("jobs-100", {"total_count": len(jobs), "jobs": jobs})
    case.commit({"docs/a.md": "new\n"})
    case.runs_in_full("no earlier full green run")


@pytest.mark.parametrize(
    "values",
    [
        {"pull_requests": [{"number": 8}]},
        {"pull_requests": []},
        {"head_repository": {"full_name": "someone/project"}},
        {"event": "merge_group"},
        {"run_number": 200},
        {"run_number": 201},
    ],
    ids=["other-pull-request", "no-pull-request", "fork", "merge-queue", "this-run", "newer-run"],
)
def test_run_that_is_not_an_earlier_run_of_this_pull_request(
    case: _Case, values: dict[str, Any]
) -> None:
    case.runs.clear()
    case.add_run(100, **values)
    case.commit({"docs/a.md": "new\n"})
    case.runs_in_full("no earlier full green run")


# --- Something cannot be read -------------------------------------------------


@pytest.mark.parametrize(
    ("name", "answer", "reason"),
    [
        ("runs", None, "could not list the earlier runs"),
        ("runs", "<html>", "unexpected data"),
        ("runs", {}, "unexpected data"),
        ("runs", {"workflow_runs": [{"id": 1}]}, "unexpected data"),
        ("runs", {"workflow_runs": []}, "no earlier full green run"),
        ("jobs-100", None, "could not read the jobs of run 100"),
        ("jobs-100", [], "could not read the jobs of run 100"),
        ("jobs-100", {"total_count": 0, "jobs": None}, "unexpected data"),
        ("jobs-100", {"total_count": 101, "jobs": _full_jobs()}, "is not complete"),
        ("base", None, "could not find the base"),
        ("base", {"merge_base_commit": None}, "unexpected data"),
        ("base", {"merge_base_commit": {"sha": "--help"}}, "a commit id is missing"),
        ("base", {"merge_base_commit": {"sha": "0" * 40}}, "could not fetch the commit"),
    ],
)
def test_answer_that_cannot_be_read_runs_in_full(
    case: _Case, name: str, answer: object, reason: str
) -> None:
    if name == "base":
        case.base = answer
    elif answer is None:
        (case.root / "bin" / f"{name}.json").unlink()
    else:
        case.answer(name, answer)
    case.commit({"docs/a.md": "new\n"})
    case.runs_in_full(reason)


@pytest.mark.parametrize(
    ("env", "reason"),
    [
        ({"MEHO_CI_CARRY_OVER": ""}, "is not on"),
        ({"MEHO_CI_CARRY_OVER": "true"}, "is not on"),
        ({"EVENT_NAME": "merge_group"}, "only a pull request run"),
        ({"EVENT_NAME": "schedule"}, "only a pull request run"),
        ({"HEAD_REPO": "someone/project"}, "from a fork"),
        ({"HEAD_REPO": ""}, "from a fork"),
        ({"RUN_ATTEMPT": "2"}, "a re-run"),
        ({"HEAD_SHA": ""}, "a commit id is missing"),
        ({"HEAD_SHA": "0" * 40}, "not the test merge"),
        ({"PR_NUMBER": ""}, "unexpected data"),
    ],
)
def test_run_that_may_not_reuse_a_result(case: _Case, env: dict[str, str], reason: str) -> None:
    case.commit({"docs/a.md": "new\n"})
    case.runs_in_full(reason, **env)


# --- The workflow -------------------------------------------------------------


def _jobs() -> dict[str, Any]:
    text = (_REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    return cast("dict[str, Any]", yaml.safe_load(text)["jobs"])


def _step(job: str, key: str, value: str) -> dict[str, Any]:
    steps = [step for step in _jobs()[job]["steps"] if step.get(key) == value]
    assert len(steps) == 1
    return cast("dict[str, Any]", steps[0])


def test_ci_step_runs_only_with_the_switch_on_a_pull_request_and_cannot_fail_the_job() -> None:
    step = _step("changes", "id", "carry-over")
    condition = " ".join(step["if"].split())
    for part in (
        "vars.MEHO_CI_CARRY_OVER == 'on'",
        "github.event_name == 'pull_request'",
        "github.event.pull_request.head.repo.full_name == github.repository",
        "steps.detect.outputs.docs_only == 'false'",
        "steps.detect.outputs.backend_python == 'true'",
    ):
        assert part in condition.split(" && ")
    assert step["continue-on-error"] is True
    assert "${{" not in step["run"]


def test_ci_reused_result_takes_the_path_of_a_pull_request_with_no_backend_change() -> None:
    """The jobs keep their own ``if:``; only the outputs they read change."""
    carried = "steps.carry-over.outputs.carried_over == 'true'"
    backend = f"${{{{ {carried} && 'false' || steps.detect.outputs.backend_python }}}}"
    outputs = _jobs()["changes"]["outputs"]
    assert outputs["backend_python"] == backend
    assert outputs["carried_over"] == f"${{{{ {carried} && 'true' || 'false' }}}}"
    assert outputs["integration_pr_legs"].startswith(
        "${{ steps.carry-over.outputs.carried_over != 'true' && "
    )
    for pick in ("second-site", "pr-hosted"):
        assert _step("changes", "id", pick)["env"]["BACKEND_PYTHON"] == backend
    assert "steps.carry-over.outputs.carried_over != 'true'" in _step("changes", "id", "map")["if"]
    ids = [step.get("id") for step in _jobs()["changes"]["steps"]]
    assert ids.index("detect") < ids.index("carry-over") < ids.index("map")


def _scope(tmp_path: Path, **env: str) -> tuple[int, str, str]:
    script = _step("ci-scope", "name", "Say what this run tests")["run"]
    assert "${{" not in script
    summary = tmp_path / "summary"
    summary.write_text("")
    values = {
        "PATH": "/usr/bin:/bin",
        "GITHUB_STEP_SUMMARY": str(summary),
        "EVENT_NAME": "pull_request",
        "IS_FORK_PR": "false",
        "CHANGES_RESULT": "success",
        "CARRIED_OVER": "false",
        "CARRY_LINE": "",
        "DOCS_ONLY": "false",
        "BACKEND_PYTHON": "true",
        "SINGLE_CONNECTOR": "",
        "TEST_MAP": "false",
        "TEST_MAP_LINE": "",
    }
    run = subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", script],
        env=values | env,
        capture_output=True,
        text=True,
        check=False,
    )
    return run.returncode, run.stdout, summary.read_text()


_CARRY_LINE = "carried over from run 100 on commit abc; own change since then: " + _NONE
_MAP_LINE = "test map from 2026-12-24 (commit abc1234): 965 of 46,445 tests"


@pytest.mark.parametrize(
    ("env", "line"),
    [
        ({}, "full"),
        ({"TEST_MAP_LINE": "full suite: no test map"}, "full"),
        ({"EVENT_NAME": "merge_group"}, "full"),
        ({"EVENT_NAME": "schedule"}, "full"),
        ({"EVENT_NAME": "workflow_dispatch"}, "full"),
        ({"TEST_MAP": "true", "TEST_MAP_LINE": _MAP_LINE}, _MAP_LINE),
        (
            {"CARRIED_OVER": "true", "BACKEND_PYTHON": "false", "CARRY_LINE": _CARRY_LINE},
            _CARRY_LINE,
        ),
        ({"DOCS_ONLY": "true", "BACKEND_PYTHON": "false"}, "docs only: no Python tests"),
        ({"IS_FORK_PR": "true"}, "pull request from a fork: no Python tests"),
        (
            {"BACKEND_PYTHON": "false"},
            "no backend change: only the Python tests that read files outside backend",
        ),
        ({"SINGLE_CONNECTOR": "nsx"}, "one connector: nsx"),
    ],
)
def test_ci_scope_says_one_line(tmp_path: Path, env: dict[str, str], line: str) -> None:
    assert _scope(tmp_path, **env) == (
        0,
        f"::notice title=CI scope::{line}\n",
        f"CI scope: {line}\n",
    )


@pytest.mark.parametrize(
    "env",
    [
        {"CHANGES_RESULT": "failure"},
        {"CHANGES_RESULT": "cancelled", "EVENT_NAME": "merge_group"},
        {"CHANGES_RESULT": ""},
        {"DOCS_ONLY": ""},
        {"BACKEND_PYTHON": ""},
        {"CARRIED_OVER": "true", "BACKEND_PYTHON": "false"},
        {"TEST_MAP": "true"},
    ],
)
def test_ci_scope_fails_when_the_answer_is_not_known(tmp_path: Path, env: dict[str, str]) -> None:
    code, log, summary = _scope(tmp_path, **env)
    assert code == 1
    assert log.startswith("::error title=CI scope::cannot say what this run tests")
    assert summary == ""


def test_ci_scope_always_runs_under_its_fixed_name() -> None:
    """A required check needs a fixed name, and a skipped one counts as green."""
    job = _jobs()["ci-scope"]
    assert (job["name"], job["if"], job["needs"]) == ("CI scope", "always()", "changes")
    assert "continue-on-error" not in job


def test_the_full_run_jobs_are_the_names_in_ci() -> None:
    """A renamed job must not end the reuse without anybody noticing."""
    names = {name for job in _jobs().values() if "/6" not in (name := job.get("name", ""))}
    assert {job["name"] for job in _full_jobs()[:10] if "/6" not in job["name"]} <= names
    assert "Python unit shard {0}/6" in _jobs()["python-unit-shard"]["name"]
    assert _jobs()["python-unit-shard-hosted"]["name"] == "Python unit shard ${{ matrix.shard }}/6"
