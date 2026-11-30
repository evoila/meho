# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Test-only connector classes of one test file stay out of the version-range test.

``test_connectors_http_change_rule_by_package.py`` and
``test_connector_kit_login_request.py`` place test classes in a made-up
connector folder. The version-range test walks every connector class in
``meho_backplane.connectors.``. When such a file and the version-range file
run in one process, the version-range test must not see the test classes.
Each test here runs one such file and the version-range file in one new
process, in the order that failed in CI, and checks that every test passes.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

_BACKEND = Path(__file__).resolve().parents[1]
_VERSION_RANGES = "tests/test_connector_version_ranges.py"

# The child run is a plain pytest run: no xdist worker name, no coverage, and
# no CI progress or timing files that would overwrite the files of this run.
_PARENT_ONLY_ENV = (
    "COVERAGE_PROCESS_START",
    "MEHO_CI_PROGRESS_DIR",
    "MEHO_FIXTURE_TIMING_FILE",
    "MEHO_LIFESPAN_TIMING",
)


def _child_env() -> dict[str, str]:
    return {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("PYTEST_") and key not in _PARENT_ONLY_ENV
    }


def _run_in_one_process(*files: str) -> None:
    run = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "-o",
            "tmp_path_retention_policy=failed",
            *files,
        ],
        cwd=_BACKEND,
        env=_child_env(),
        capture_output=True,
        text=True,
        check=False,
        timeout=600,
    )

    assert run.returncode == 0, run.stdout[-4000:] + run.stderr[-4000:]
    assert " passed" in run.stdout


def test_the_version_range_test_passes_after_the_package_rule_file() -> None:
    _run_in_one_process("tests/test_connectors_http_change_rule_by_package.py", _VERSION_RANGES)


def test_the_version_range_test_passes_after_the_kit_login_file() -> None:
    _run_in_one_process("tests/test_connector_kit_login_request.py", _VERSION_RANGES)
