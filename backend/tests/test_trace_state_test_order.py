# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Two test files that share a worker give the same result in this order.

``test_secret_move_approved_targets.py`` turns trace capture on for its tenant
and points the broadcast client at a stand-in. It once left two things behind
for the rest of the test process: the result store, built from the stand-in,
and the cached capture setting of the tenant. A later test in the same worker
then got one extra trace link on its result
(``test_flight_recorder_capture_dispatch.py``). This test runs the two in that
order in one child process.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

_BACKEND_DIR = Path(__file__).resolve().parent.parent

_FIRST = (
    "tests/test_secret_move_approved_targets.py"
    "::test_a_planted_value_is_in_no_answer_log_or_stored_row"
)
_SECOND = (
    "tests/test_flight_recorder_capture_dispatch.py"
    "::test_composite_returning_error_result_writes_parent_row"
)


def test_capture_dispatch_passes_after_the_secret_move_test_in_one_process() -> None:
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
    proc = subprocess.run(
        [
            sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
            "-o", "tmp_path_retention_policy=failed", "-n", "0",
            "--rootdir", str(_BACKEND_DIR), _FIRST, _SECOND,
        ],
        cwd=_BACKEND_DIR,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )  # fmt: skip
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, out
    # Both params of the first test, then the second test, in that order.
    assert "3 passed" in out, out
