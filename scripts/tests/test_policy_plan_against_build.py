# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests of scripts/release/policy_plan_against_build.py.

Each test runs the script on a made-up repository: the real plan file, a small
snapshot, and one small JUnit file per shard.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from xml.sax.saxutils import quoteattr

ROOT = Path(__file__).resolve().parents[2]
_SPEC = importlib.util.spec_from_file_location(
    "policy_plan_against_build", ROOT / "scripts/release/policy_plan_against_build.py"
)
assert _SPEC is not None and _SPEC.loader is not None
script = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = script
_SPEC.loader.exec_module(script)

VERSION = "v9.8.0"
RUN = "https://github.com/evoila/meho/actions/runs/123"
GRID = "tests/test_policy_doors_grid.py"
CELL = "test_each_cell_through_each_door[safe-person-Reader-console_call-L24]"
# Made-up failure marker; must never reach the written page or script output.
FAILURE_MARKER = "made-up-marker-7f3a"
FAILED = f"<failure message='{FAILURE_MARKER}'>{FAILURE_MARKER}</failure>"


def operation(op_id: str = "box.read", **change: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "op_id": op_id,
        "connector_id": "box-1.x",
        "level_by_table": "safe",
        "level_in_force": {"normal": "safe", "high_risk": "safe", "every_call_waits": False},
        "answer": {"person": "run", "personal_agent": "run", "service_agent": "run"},
    }
    return {**row, **change}


def held(**change: Any) -> dict[str, Any]:
    """An operation with no preview: ``dangerous`` in force, and every call waits."""
    row = operation(
        "box.wipe",
        level_by_table="destructive",
        level_in_force={"normal": "dangerous", "high_risk": "dangerous", "every_call_waits": True},
        answer={"person": "refuse", "personal_agent": "wait", "service_agent": "wait"},
    )
    return {**row, **change}


class PageTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name) / "repo"
        self.junit = Path(folder.name) / "junit"
        self.page = self.root / "docs/releases" / VERSION / "policy-plan-against-build.md"
        plan = self.root / script.PLAN
        plan.parent.mkdir(parents=True)
        shutil.copy(ROOT / script.PLAN, plan)
        (self.root / script.SNAPSHOT).parent.mkdir(parents=True)
        self.git("init", "-q")
        self.snapshot([operation()])
        self.git("tag", "v9.7.0")
        # Every cell test file has one passed test; the files are spread over the shards.
        self.cases: list[list[tuple[str, str, str]]] = [[] for _ in range(script.SHARDS)]
        for number, file in enumerate(script.CELL_TESTS):
            name = CELL if file == GRID else "test_one"
            self.cases[number % script.SHARDS].append((file, name, ""))
        self.write_junit()

    def git(self, *args: str) -> str:
        made_up = ["-c", "user.name=test", "-c", "user.email=test@example.com"]
        off = ["-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false"]
        done = subprocess.run(
            ["git", "-C", str(self.root), *made_up, *off, *args],
            check=True,
            capture_output=True,
            text=True,
        )
        return done.stdout.strip()

    def snapshot(self, rows: Any) -> None:
        (self.root / script.SNAPSHOT).write_text(json.dumps(rows))
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "snapshot")
        self.commit = self.git("rev-parse", "HEAD")

    def write_junit(self) -> None:
        for number, cases in enumerate(self.cases, start=1):
            path = self.junit / f"{script.ARTIFACT}{number}" / script.JUNIT_FILE
            path.parent.mkdir(parents=True, exist_ok=True)
            body = "".join(
                f"<testcase file={quoteattr(file)} name={quoteattr(name)}>{result}</testcase>"
                for file, name, result in cases
            )
            path.write_text(f"<testsuites><testsuite>{body}</testsuite></testsuites>")

    def set_result(self, file: str, result: str) -> None:
        self.cases = [
            [(f, n, result if f == file else r) for f, n, r in cases] for cases in self.cases
        ]
        self.write_junit()

    def run_script(self, **change: str) -> tuple[int, str]:
        """The exit code, and everything the script printed."""
        values = {
            "version": VERSION,
            "commit": self.commit,
            "junit-dir": str(self.junit),
            "ci-run": RUN,
            "test-install-record": "run of 1 January, no fault",
            **change,
        }
        argv = [part for name, value in values.items() for part in (f"--{name}", value)]
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            try:
                code = script.main(argv, self.root)
            except SystemExit as stop:
                code = int(stop.code or 0)
        return code, out.getvalue()

    def assert_no_page(self, says: str, **change: str) -> str:
        code, out = self.run_script(**change)
        self.assertEqual(code, 2, out)
        self.assertIn(says, out)
        self.assertFalse(self.page.exists())
        return out

    def test_no_difference(self) -> None:
        code, out = self.run_script()
        self.assertEqual(code, 0, out)
        page = self.page.read_text()
        self.assertIn(f"no cell differs ({len(script.CELL_TESTS)} tests)", page)
        self.assertNotIn("owner's word", page)
        self.assertIn(self.commit, page)
        self.assertIn(RUN, page)
        self.assertIn("run of 1 January, no fault", page)
        self.assertIn("| call | web console | 3 |", page)
        self.assertIn("| `safe` | 1 | 1 |", page)

    def test_the_page_holds_every_table_of_the_plan(self) -> None:
        self.run_script()
        page = self.page.read_text()
        for title in (*script._TABLE_TITLES.values(), "The rule table"):
            self.assertIn(f"### {title}\n", page)
        blocks = script._plan_writer().render_blocks(script._plan_writer().load_plan())
        self.assertEqual(set(blocks), set(script._TABLE_TITLES))

    def test_a_failed_cell_is_named_without_its_text(self) -> None:
        self.set_result(GRID, FAILED)
        code, out = self.run_script()
        self.assertEqual(code, 3, out)
        page = self.page.read_text()
        self.assertIn(f"`{GRID}::{CELL}` failed", page)
        self.assertIn("more cells can differ", page)
        self.assertIn("owner's word", page)
        self.assertNotIn(FAILURE_MARKER, page + out)

    def test_an_error_and_a_skipped_cell_are_differences(self) -> None:
        for result, says in (("<error/>", "failed"), ("<skipped/>", "was skipped")):
            with self.subTest(result=result):
                self.set_result(GRID, result)
                self.assertEqual(self.run_script()[0], 3)
                self.assertIn(f"`{GRID}::{CELL}` {says}", self.page.read_text())

    def test_a_missing_or_unknown_shard_stops_the_script(self) -> None:
        extra = self.junit / f"{script.ARTIFACT}{script.SHARDS + 1}"
        extra.mkdir()
        self.assert_no_page("Set SHARDS")
        extra.rmdir()
        shutil.rmtree(self.junit / f"{script.ARTIFACT}2")
        self.assert_no_page(f"no JUnit file {script.ARTIFACT}2")
        self.assert_no_page("no JUnit file", **{"junit-dir": str(self.root / "nowhere")})

    def test_a_broken_or_empty_junit_file_stops_the_script(self) -> None:
        path = self.junit / f"{script.ARTIFACT}1" / script.JUNIT_FILE
        dtd_bomb = (
            '<!DOCTYPE testsuites [<!ENTITY x "boom">]>'
            '<testsuites><testsuite><testcase file="a" name="b">&x;</testcase></testsuite>'
            "</testsuites>"
        )
        bare_dtd = (
            "<!DOCTYPE testsuites [<!ELEMENT testsuites ANY>]>"
            '<testsuites><testsuite><testcase file="a" name="b"/></testsuite></testsuites>'
        )
        for text, says in (
            ("<testsuites><tes", "cannot read"),
            ("<testsuites/>", "no test"),
            (dtd_bomb, "DTDForbidden"),
            (bare_dtd, "DTDForbidden"),
        ):
            with self.subTest(text=text):
                path.write_text(text)
                self.assert_no_page(says)

    def test_a_cell_test_file_with_no_result_stops_the_script(self) -> None:
        self.set_result("tests/test_policy_switch_cells.py", "<failure/>")
        self.cases = [[case for case in cases if case[0] != GRID] for cases in self.cases]
        self.write_junit()
        out = self.assert_no_page(f"No result for: {GRID}")
        self.assertIn("Cells that differ: `tests/test_policy_switch_cells.py::test_one`", out)

    def test_another_failed_test_stops_the_script(self) -> None:
        self.cases[0].append(("tests/test_other.py", "test_other", FAILED))
        self.write_junit()
        out = self.assert_no_page("Other tests failed: `tests/test_other.py::test_other`")
        self.assertNotIn(FAILURE_MARKER, out)

    def test_an_operation_below_the_rule_table_is_named(self) -> None:
        runs = {"person": "run", "personal_agent": "wait", "service_agent": "wait"}
        not_always = {**held()["level_in_force"], "every_call_waits": False}
        caution = {**held()["level_in_force"], "normal": "caution"}
        for row in (
            operation("box.wipe", level_by_table="caution"),
            held(answer=runs),
            held(level_in_force=not_always),
            held(level_in_force=caution),
        ):
            with self.subTest(row=row):
                self.snapshot([operation(), row])
                self.assertEqual(self.run_script()[0], 3)
                page = self.page.read_text()
                self.assertIn("Operations below the level of the rule table: 1\n", page)
                self.assertIn("- `box.wipe` (`box-1.x`): the rule table gives", page)

    def test_an_operation_held_at_dangerous_is_counted_and_no_difference(self) -> None:
        self.snapshot([operation(), held()])
        self.assertEqual(self.run_script()[0], 0)
        page = self.page.read_text()
        self.assertIn("Operations with no preview, held at `dangerous`: 1.", page)
        self.assertNotIn("box.wipe", page)

    def test_a_snapshot_with_another_shape_stops_the_script(self) -> None:
        no_level = {key: value for key, value in operation().items() if key != "level_in_force"}
        unknown = operation(level_by_table="harmless")
        bad: list[Any] = [[], {}, None, ["box"], [no_level], [unknown]]
        for rows in [*bad, [operation(level_by_table=None)]]:
            with self.subTest(rows=rows):
                self.snapshot(rows)
                self.assert_no_page("approval_table.json")

    def test_files_of_another_commit_stop_the_script(self) -> None:
        first = self.commit
        self.snapshot([operation(), held()])
        self.assert_no_page("is not the file of commit", commit=first)
        self.assert_no_page("git cannot compare", commit="0" * 40)

    def test_the_page_of_a_released_version_stays(self) -> None:
        self.page.parent.mkdir(parents=True)
        self.page.write_text("old")
        self.git("tag", "-d", "v9.7.0")
        code, out = self.run_script()
        self.assertEqual((code, self.page.read_text()), (2, "old"))
        self.assertIn("no release tags", out)
        self.git("tag", VERSION)
        code, out = self.run_script()
        self.assertEqual((code, self.page.read_text()), (2, "old"))
        self.assertIn(f"{VERSION} is released", out)

    def test_the_page_of_a_version_that_is_not_released_is_written_again(self) -> None:
        self.assertEqual(self.run_script()[0], 0)
        self.page.write_text("old")
        self.assertEqual(self.run_script()[0], 0)
        self.assertIn("no cell differs", self.page.read_text())

    def test_bad_input_is_refused(self) -> None:
        for change in (
            {"version": "../../x"},
            {"version": "9.8.0"},
            {"version": "v9.8.0-rc.1"},
            {"commit": "main"},
            {"ci-run": "https://example.com/1"},
            {"test-install-record": " "},
            {"test-install-record": "one\ntwo"},
        ):
            with self.subTest(change=change):
                self.assert_no_page("error: argument", **change)


class RealFilesTests(unittest.TestCase):
    def test_every_listed_cell_test_file_exists(self) -> None:
        gone = [file for file in script.CELL_TESTS if not (ROOT / "backend" / file).is_file()]
        self.assertEqual(gone, [])

    def test_the_snapshot_of_this_repository_can_be_read(self) -> None:
        levels = script.read_levels(ROOT / script.SNAPSHOT)
        self.assertGreater(sum(levels.normal.values()), 0)

    def test_the_way_in_and_the_front_come_from_the_test_name(self) -> None:
        cells = "tests/test_policy_switch_cells.py"
        table = "tests/test_approve_rule_table.py"
        for file, name, want in (
            (GRID, CELL, ("call", "web console")),
            (GRID, "test_x[safe-mcp_preview]", ("preview", "MCP")),
            (GRID, "test_x", (script._UNNAMED, script._UNNAMED)),
            (cells, "test_x[safe-person-Operator-run-preview]", ("preview", script._GATE)),
            (table, "test_x[Admin-rest]", ("approve or reject", "REST")),
            (table, "", ("approve or reject", script._UNNAMED)),
        ):
            with self.subTest(name=name):
                self.assertEqual(script.way_and_front(file, name), want)


if __name__ == "__main__":
    unittest.main()
