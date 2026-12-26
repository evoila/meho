# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests for the one-connector unit test run (tests/_unit_connector_select.py)."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from tests import _unit_connector_select as picker

BACKEND_DIR = Path(__file__).parent.parent
REPO_ROOT = BACKEND_DIR.parent
CI_YML = REPO_ROOT / ".github" / "workflows" / "ci.yml"

SRC = "backend/src/meho_backplane/connectors"


def _write(root: Path, rel: str, text: str = "") -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A small repository: three connectors, shared code and core code.

    * ``alpha`` is used by no other code.
    * ``beta`` is used by the connector ``gamma`` (relative import).
    * ``delta`` is used by core code (``meho_backplane/core.py``).
    """
    _write(tmp_path, f"{SRC}/__init__.py")
    _write(tmp_path, f"{SRC}/registry.py")
    _write(tmp_path, f"{SRC}/_shared/__init__.py")
    _write(tmp_path, f"{SRC}/adapters/__init__.py")
    _write(tmp_path, f"{SRC}/alpha/__init__.py", "from .ops import run\n")
    _write(tmp_path, f"{SRC}/alpha/ops.py", "from .._shared import helper\n")
    _write(tmp_path, f"{SRC}/beta/__init__.py")
    _write(tmp_path, f"{SRC}/beta/ops.py")
    _write(tmp_path, f"{SRC}/gamma/__init__.py", "from ..beta.ops import thing\n")
    _write(tmp_path, f"{SRC}/delta/__init__.py")
    _write(
        tmp_path,
        "backend/src/meho_backplane/core.py",
        "from meho_backplane.connectors import delta\n",
    )
    _write(tmp_path, "backend/tests/conftest.py", "import meho_backplane.connectors.registry\n")
    _write(
        tmp_path,
        "backend/tests/test_connectors_alpha_ops.py",
        "from meho_backplane.connectors.alpha import run\n",
    )
    _write(tmp_path, "backend/tests/_beta_fixtures.py", "import meho_backplane.connectors.beta\n")
    _write(tmp_path, "backend/tests/test_uses_beta_helper.py", "from tests import _beta_fixtures\n")
    _write(
        tmp_path,
        "backend/tests/test_gamma_patch.py",
        'PATCH = "meho_backplane.connectors.gamma.ops.call"\n',
    )
    _write(tmp_path, "backend/tests/test_unrelated.py", "import os\n")
    for name in picker.CONTRACT_TESTS:
        _write(tmp_path, f"backend/{name}")
    return tmp_path


def _detect(repo: Path, *changed: str) -> str:
    return picker.detect(changed, repo)


def test_one_connector_gives_the_short_run(repo: Path) -> None:
    changed = (
        f"{SRC}/alpha/ops.py",
        "backend/tests/test_connectors_alpha_ops.py",
        "docs/codebase/connectors-alpha.md",
    )

    assert _detect(repo, *changed) == "alpha"


def test_a_file_in_the_connector_test_folder_belongs_to_that_connector(repo: Path) -> None:
    changed = (
        f"{SRC}/alpha/ops.py",
        "backend/tests/connectors/alpha/_helper.py",
        "backend/tests/connectors/alpha/test_any_name.py",
    )

    assert _detect(repo, *changed) == "alpha"


def test_connector_used_only_by_another_connector_gives_the_short_run(repo: Path) -> None:
    assert _detect(repo, f"{SRC}/beta/ops.py", "backend/tests/_beta_fixtures.py") == "beta"


@pytest.mark.parametrize(
    "changed",
    [
        pytest.param((f"{SRC}/alpha/ops.py", f"{SRC}/beta/ops.py"), id="two-connectors"),
        pytest.param((f"{SRC}/alpha/ops.py", f"{SRC}/_shared/helper.py"), id="shared"),
        pytest.param((f"{SRC}/_shared/helper.py",), id="shared-only"),
        pytest.param((f"{SRC}/adapters/http.py",), id="adapters"),
        pytest.param((f"{SRC}/alpha/ops.py", f"{SRC}/registry.py"), id="connectors-core-file"),
        pytest.param((f"{SRC}/alpha/ops.py", "backend/src/meho_backplane/core.py"), id="core"),
        pytest.param((f"{SRC}/alpha/ops.py", ".github/workflows/ci.yml"), id="ci-yml"),
        pytest.param((f"{SRC}/alpha/ops.py", "backend/pyproject.toml"), id="pyproject"),
        pytest.param(
            (f"{SRC}/alpha/ops.py", "backend/tests/test_unrelated.py"), id="other-test-file"
        ),
        pytest.param(
            (f"{SRC}/alpha/ops.py", "backend/tests/test_connectors_beta_x.py"),
            id="other-connector-test",
        ),
        pytest.param(("backend/tests/test_connectors_alpha_ops.py",), id="tests-only"),
        pytest.param(("backend/tests/connectors/alpha/test_x.py",), id="folder-tests-only"),
        pytest.param(
            # The folder decides, not the file name.
            (f"{SRC}/alpha/ops.py", "backend/tests/connectors/beta/test_connectors_alpha_x.py"),
            id="other-connector-folder",
        ),
        pytest.param(
            (f"{SRC}/alpha/ops.py", "backend/tests/connectors/nothing/test_connectors_alpha_x.py"),
            id="folder-of-no-connector",
        ),
        pytest.param(
            (f"{SRC}/alpha/ops.py", "backend/tests/connectors/__init__.py"),
            id="init-of-all-connector-folders",
        ),
        pytest.param(
            (f"{SRC}/alpha/ops.py", "backend/tests/connectors/alpha/data.json"),
            id="data-file-in-connector-folder",
        ),
        pytest.param(
            (f"{SRC}/alpha/ops.py", "backend/tests/cross/test_connectors_alpha_x.py"),
            id="cross-folder",
        ),
        pytest.param((f"{SRC}/delta/__init__.py",), id="used-by-core"),
        pytest.param(("docs/codebase/connectors-alpha.md",), id="docs-only"),
        pytest.param((), id="empty"),
    ],
)
def test_anything_else_gives_the_full_run(repo: Path, changed: tuple[str, ...]) -> None:
    assert _detect(repo, *changed) == ""


def test_connector_named_in_a_conftest_gives_the_full_run(repo: Path) -> None:
    _write(repo, "backend/tests/conftest.py", "from meho_backplane.connectors.alpha import run\n")

    assert _detect(repo, f"{SRC}/alpha/ops.py") == ""


def test_connector_used_through_another_connector_by_core_gives_the_full_run(
    repo: Path,
) -> None:
    _write(repo, "backend/src/meho_backplane/core.py", "import meho_backplane.connectors.gamma\n")

    assert _detect(repo, f"{SRC}/beta/ops.py") == ""


def test_select_picks_the_connector_tests_and_the_contract_set(repo: Path) -> None:
    backend = repo / "backend"
    candidates = sorted(
        str(path.relative_to(backend)) for path in (backend / "tests").rglob("test_*.py")
    )

    selected = picker.select("beta", candidates, backend)

    # beta's own helper user, plus gamma (it imports beta), plus the contract set.
    assert set(selected) == {
        "tests/test_uses_beta_helper.py",
        "tests/test_gamma_patch.py",
        *picker.CONTRACT_TESTS,
    }


def test_select_picks_the_test_folder_and_the_users_of_its_helpers(repo: Path) -> None:
    backend = repo / "backend"
    folder = "backend/tests/connectors"
    _write(repo, f"{folder}/__init__.py")
    for name in ("alpha", "beta"):
        _write(repo, f"{folder}/{name}/__init__.py")
        _write(repo, f"{folder}/{name}/test_{name}_no_import.py", "import os\n")
    # The helper does not import alpha; only its folder says whose it is.
    _write(repo, f"{folder}/alpha/_helper.py", "VALUE = 1\n")
    _write(
        repo,
        "backend/tests/test_flat_user.py",
        "from tests.connectors.alpha._helper import VALUE\n",
    )
    _write(repo, "backend/tests/test_with_init.py", "class A:\n    def __init__(self): ...\n")
    candidates = [
        path.relative_to(backend).as_posix() for path in (backend / "tests").rglob("test_*.py")
    ]

    assert set(picker.select("alpha", candidates, backend)) == {
        "tests/connectors/alpha/test_alpha_no_import.py",
        "tests/test_connectors_alpha_ops.py",
        "tests/test_flat_user.py",
        *picker.CONTRACT_TESTS,
    }


def test_select_refuses_a_connector_used_by_core(repo: Path) -> None:
    backend = repo / "backend"

    with pytest.raises(ValueError, match="outside the connector folders"):
        picker.select("delta", list(picker.CONTRACT_TESTS), backend)


def test_select_refuses_a_missing_contract_file(repo: Path) -> None:
    backend = repo / "backend"

    with pytest.raises(ValueError, match="contract test files not found"):
        picker.select("alpha", ["tests/test_connectors_alpha_ops.py"], backend)


def test_every_contract_test_file_exists() -> None:
    missing = [name for name in picker.CONTRACT_TESTS if not (BACKEND_DIR / name).is_file()]

    assert not missing, "\n".join(
        f"{name} is in CONTRACT_TESTS but does not exist: remove the line "
        f"'    \"{name}\",' from backend/tests/_unit_connector_select.py, "
        "or put in the new name of the file."
        for name in missing
    )


def test_every_listed_tree_walk_exists_and_is_in_one_list_only() -> None:
    listed = picker.WALKS_SOMETHING_ELSE
    gone = [name for name in listed if not (BACKEND_DIR / name).is_file()]

    assert not gone, "remove these lines from WALKS_SOMETHING_ELSE"
    assert not set(listed) & set(picker.CONTRACT_TESTS), "a file belongs in one list only"
    assert all(reason.strip() for reason in listed.values())


@pytest.mark.parametrize("mark", ["root.rglob('*.py')", "os.walk(root)", 'root.glob("**/*.py")'])
def test_a_new_tree_walking_test_always_runs_without_a_list_entry(
    repo: Path, monkeypatch: pytest.MonkeyPatch, mark: str
) -> None:
    backend = _with_folders(repo)
    name = "tests/test_new_walk.py"
    _write(repo, f"backend/{name}", f"{mark}\n")
    # These lanes have their own jobs: the unit shards never run such a file.
    _write(repo, "backend/tests/integration/test_walk.py", f"{mark}\n")
    _write(repo, "backend/tests/migrations/test_walk.py", f"{mark}\n")
    candidates = [name, "tests/test_unrelated.py", *picker.CONTRACT_TESTS]

    assert picker.contract_tests(backend) == {*picker.CONTRACT_TESTS, name}
    assert picker.folder_problems(backend) == []
    for connector in ("alpha", "beta"):
        selected = picker.select(connector, candidates, backend)
        assert name in selected
        assert "tests/test_unrelated.py" not in selected

    monkeypatch.setitem(picker.WALKS_SOMETHING_ELSE, name, "a temp folder")
    assert name not in picker.select("alpha", candidates, backend)


def test_a_tree_walking_test_that_is_not_a_candidate_is_not_picked(repo: Path) -> None:
    """The shard gave a list without the file, so the shard cannot run it."""
    _write(repo, "backend/tests/test_new_walk.py", "root.rglob('*.py')\n")

    selected = picker.select("alpha", list(picker.CONTRACT_TESTS), repo / "backend")

    assert selected == sorted(picker.CONTRACT_TESTS)


def test_real_tree_core_change_gives_the_full_run() -> None:
    changed = ["backend/src/meho_backplane/main.py"]

    assert picker.detect(changed, REPO_ROOT) == ""


def test_ci_wires_the_short_run_into_the_unit_shards() -> None:
    workflow = yaml.safe_load(CI_YML.read_text(encoding="utf-8"))
    jobs = workflow["jobs"]

    changes = jobs["changes"]
    assert changes["outputs"]["single_connector"] == (
        "${{ steps.detect.outputs.single_connector }}"
    )
    detect_step = next(step for step in changes["steps"] if step.get("id") == "detect")
    assert "backend/tests/_unit_connector_select.py detect" in detect_step["run"]

    shard = jobs["python-unit-shard"]
    matrix = shard["strategy"]["matrix"]["shard"]
    assert "needs.changes.outputs.single_connector" in matrix
    assert "[1, 2, 3, 4, 5, 6]" in matrix
    pytest_step = next(step for step in shard["steps"] if step["name"].startswith("Pytest"))
    assert "tests/_unit_connector_select.py select" in pytest_step["run"]
    assert pytest_step["env"]["SINGLE_CONNECTOR"] == (
        "${{ needs.changes.outputs.single_connector }}"
    )


# --- test folders -------------------------------------------------------------


def test_the_real_test_folders_keep_their_rules() -> None:
    assert picker.folder_problems(BACKEND_DIR) == []


def _with_folders(repo: Path) -> Path:
    """Add ``tests/cross/`` and ``tests/connectors/`` to the small repository."""
    _write(repo, "backend/tests/cross/__init__.py")
    _write(repo, "backend/tests/connectors/__init__.py")
    return repo / "backend"


def test_a_clean_connector_folder_has_no_problem(repo: Path) -> None:
    backend = _with_folders(repo)
    _write(repo, "backend/tests/connectors/alpha/__init__.py")
    _write(
        repo,
        "backend/tests/connectors/alpha/test_connectors_alpha_more.py",
        "from meho_backplane.connectors.alpha import run\n",
    )

    assert picker.folder_problems(backend) == []


def test_a_connector_folder_test_that_uses_another_connector_is_a_problem(repo: Path) -> None:
    backend = _with_folders(repo)
    _write(repo, "backend/tests/connectors/alpha/__init__.py")
    _write(
        repo,
        "backend/tests/connectors/alpha/test_two.py",
        "import meho_backplane.connectors.alpha\nimport meho_backplane.connectors.beta\n",
    )

    assert picker.folder_problems(backend) == [
        "tests/connectors/alpha/test_two.py uses other connectors: beta"
    ]


def test_a_connector_folder_test_that_uses_another_connector_through_a_helper_is_a_problem(
    repo: Path,
) -> None:
    backend = _with_folders(repo)
    _write(repo, "backend/tests/connectors/alpha/__init__.py")
    _write(
        repo,
        "backend/tests/connectors/alpha/test_read.py",
        "import meho_backplane.connectors.alpha\nfrom tests._beta_fixtures import make\n",
    )

    assert picker.folder_problems(backend) == [
        "tests/connectors/alpha/test_read.py uses other connectors: beta"
    ]


def test_a_helper_reached_through_another_helper_or_a_relative_import_is_followed(
    repo: Path,
) -> None:
    backend = _with_folders(repo)
    _write(repo, "backend/tests/_outer.py", "from . import _beta_fixtures\n")
    _write(repo, "backend/tests/connectors/alpha/__init__.py")
    _write(repo, "backend/tests/connectors/alpha/_local.py", "from tests import _outer\n")
    _write(repo, "backend/tests/connectors/alpha/test_read.py", "from . import _local\n")

    assert picker.folder_problems(backend) == [
        "tests/connectors/alpha/_local.py uses other connectors: beta",
        "tests/connectors/alpha/test_read.py uses other connectors: beta",
    ]


def test_a_helper_of_the_same_connector_is_no_problem(repo: Path) -> None:
    backend = _with_folders(repo)
    _write(repo, "backend/tests/_alpha_fixtures.py", "import meho_backplane.connectors.alpha\n")
    _write(repo, "backend/tests/connectors/alpha/__init__.py")
    _write(
        repo,
        "backend/tests/connectors/alpha/test_read.py",
        "from tests._alpha_fixtures import make\n",
    )

    assert picker.folder_problems(backend) == []


def test_a_folder_of_a_connector_that_core_code_uses_is_a_problem(repo: Path) -> None:
    backend = _with_folders(repo)
    _write(repo, "backend/tests/connectors/delta/__init__.py")

    assert picker.folder_problems(backend) == ["code outside the connector folders uses 'delta'"]


def test_a_folder_without_init_or_connector_is_a_problem(repo: Path) -> None:
    backend = _with_folders(repo)
    _write(repo, "backend/tests/connectors/alpha/test_x.py")
    _write(repo, "backend/tests/connectors/nothing/__init__.py")

    assert picker.folder_problems(backend) == [
        "tests/connectors/alpha/ has no __init__.py",
        "tests/connectors/nothing/ is not named after a connector",
    ]


def test_the_cross_folder_holds_exactly_the_contract_tests(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = _with_folders(repo)
    (backend / "tests" / "cross" / "__init__.py").unlink()
    _write(repo, "backend/tests/cross/test_extra.py")
    monkeypatch.setattr(
        picker, "CONTRACT_TESTS", (*picker.CONTRACT_TESTS, "tests/test_flat_contract.py")
    )

    assert picker.folder_problems(backend) == [
        "tests/test_flat_contract.py is not in tests/cross/",
        "tests/cross/test_extra.py is not in CONTRACT_TESTS",
        "tests/cross/ has no __init__.py",
    ]


def test_the_connectors_folder_needs_its_init_file(repo: Path) -> None:
    backend = _with_folders(repo)
    (backend / "tests" / "connectors" / "__init__.py").unlink()

    assert picker.folder_problems(backend) == ["tests/connectors/ has no __init__.py"]
