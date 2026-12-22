# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Every test file under scripts/tests/ is run by a step of linux-server-test.yml.

A test file that no CI step runs lets a pull request that breaks its script
show green. A step names the files it runs as ``-p '<pattern>'`` of
``unittest discover`` or as plain file names in its ``run:`` text.
"""

from __future__ import annotations

import fnmatch
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github/workflows/linux-server-test.yml"


def run_patterns(workflow: str) -> set[str]:
    """The file patterns the workflow's steps run; comment lines are left out."""
    text = "\n".join(line for line in workflow.splitlines() if not line.lstrip().startswith("#"))
    patterns = set(re.findall(r"-p '([^']+)'", text))
    patterns |= set(re.findall(r"\btest_[\w*]+\.py\b", text))
    return patterns


def not_run(test_files: list[str], workflow: str) -> list[str]:
    patterns = run_patterns(workflow)
    return [name for name in test_files if not any(fnmatch.fnmatch(name, p) for p in patterns)]


class ScriptsTestsRunInCiTests(unittest.TestCase):
    def test_every_test_file_is_run_by_a_step(self) -> None:
        files = sorted(path.name for path in (ROOT / "scripts/tests").glob("test_*.py"))
        self.assertIn("test_mint_review_app_token.py", files)
        self.assertEqual(not_run(files, WORKFLOW.read_text()), [])

    def test_a_change_to_a_set_up_script_or_a_test_starts_the_workflow(self) -> None:
        paths = re.findall(r"^      - '([^']+)'$", WORKFLOW.read_text(), re.MULTILINE)
        for changed in (
            "scripts/setup/mint-review-app-token.sh",
            "scripts/tests/test_mint_review_app_token.py",
            "scripts/ci/hide_proxy_name.py",
            "scripts/ci/install_tool.sh",
            "scripts/pre-pr.sh",
        ):
            with self.subTest(changed=changed):
                self.assertTrue(any(fnmatch.fnmatch(changed, p) for p in paths), paths)

    def test_a_file_named_only_in_a_comment_counts_as_not_run(self) -> None:
        workflow = (
            "# test_new.py is run below\n        run: python -m unittest discover -p 'test_a*.py'\n"
        )
        self.assertEqual(not_run(["test_abc.py", "test_new.py"], workflow), ["test_new.py"])

    def test_a_file_in_a_loop_counts_as_run(self) -> None:
        workflow = "        run: |\n          for p in test_one.py test_two.py; do x; done\n"
        self.assertEqual(
            not_run(["test_one.py", "test_two.py", "test_three.py"], workflow),
            ["test_three.py"],
        )

    def test_no_step_runs_nothing(self) -> None:
        self.assertEqual(not_run(["test_one.py"], ""), ["test_one.py"])


if __name__ == "__main__":
    unittest.main()
