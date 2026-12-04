# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests of the policy plan's case generator and of its runner.

The generator runs on the real data file of the plan. The runner runs
against a made-up install (``policy_plan_e2e_fixture``) that answers as a
build that equals the plan; each test breaks one thing. No real install is
contacted and no secret is used.
"""

from __future__ import annotations

import contextlib
import copy
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "acceptance"))

import policy_plan_cases as cases_module
import policy_plan_e2e as runner_module
from policy_plan_e2e_fixture import (
    PASSWORD,
    PLAN,
    TOKENS,
    FakeConsole,
    FakeInstall,
    stand_in_env,
    stand_in_text,
    write_cli,
)
from policy_plan_install import Hider
from policy_plan_standin import load_stand_in

EXAMPLE = cases_module.ROOT / "scripts/acceptance/policy-plan-e2e.example.yaml"


def _cells(plan: dict[str, Any]) -> set[str]:
    """Every cell of the four tables, read straight from the data file."""
    cells = {
        f"default_policy:{row['level']}:{caller['id']}"
        for row in plan["default_policy"]
        for caller in plan["callers"]
    }
    limit = plan["hard_limit"]
    cells |= {
        f"hard_limit:{limit['level']}:{caller}:{cover}"
        for caller in limit["callers"]
        for cover in cases_module.HARD_LIMIT_COVERS[caller]
    }
    cells |= {
        f"approve:{row['role']}:{row['level']}:{relation['id']}"
        for row in plan["approve"]
        for relation in plan["relations"]
    }
    cells |= {f"rule_table:{row['rule']}" for row in plan["rule_table"]}
    return cells


class GeneratorTest(unittest.TestCase):
    def test_one_case_for_each_cell_of_the_real_data_file(self) -> None:
        cases = cases_module.generate(PLAN)["cases"]
        ids = [case["id"] for case in cases]
        self.assertEqual(len(ids), len(set(ids)), "a cell has two cases")
        self.assertEqual(set(ids), _cells(PLAN))
        self.assertEqual(len(cases), len(_cells(PLAN)))

    def test_one_more_level_gives_more_cases(self) -> None:
        plan = copy.deepcopy(PLAN)
        plan["levels"].append("extreme")
        plan["default_policy"].append(
            {"level": "extreme", **{c["id"]: {"answer": "wait"} for c in plan["callers"]}}
        )
        for role in plan["roles"]:
            plan["approve"].append(
                {"role": role, "level": "extreme", **{r["id"]: "no" for r in plan["relations"]}}
            )
        before = len(cases_module.generate(PLAN)["cases"])
        after = cases_module.generate(plan)["cases"]
        self.assertGreater(len(after), before)
        self.assertEqual(len(after), len(_cells(plan)))

    def test_every_expected_answer_comes_from_the_data_file(self) -> None:
        cases = {c["id"]: c for c in cases_module.generate(PLAN)["cases"]}
        for row in PLAN["default_policy"]:
            for caller in PLAN["callers"]:
                case = cases[f"default_policy:{row['level']}:{caller['id']}"]
                self.assertEqual(case["expect"]["answer"], row[caller["id"]]["answer"])
        for row in PLAN["approve"]:
            for relation in PLAN["relations"]:
                case = cases[f"approve:{row['role']}:{row['level']}:{relation['id']}"]
                self.assertEqual(case["expect"]["may_approve"], row[relation["id"]] == "yes")

    def test_the_command_writes_json(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder) / "cases.json"
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cases_module.main(["--out", str(out)]), 0)
            self.assertEqual(len(json.loads(out.read_text())["cases"]), len(_cells(PLAN)))


class ExampleStandInTest(unittest.TestCase):
    def test_the_example_stand_in_file_reads(self) -> None:
        cases = cases_module.generate(PLAN)
        rules = [c["rule"] for c in cases["cases"] if c["table"] == "rule_table"]
        names = [
            "PPE_ADMIN_TOKEN",
            "PPE_OPERATOR_TOKEN",
            "PPE_OPERATOR_USER",
            "PPE_OPERATOR_PASSWORD",
            "PPE_READER_TOKEN",
            "PPE_PLATFORM_ADMIN_TOKEN",
            "PPE_AGENT_TOKEN",
            "PPE_RULED_AGENT_TOKEN",
            "PPE_GRANTED_SERVICE_TOKEN",
        ]
        env = {name: f"value-{i}" for i, name in enumerate(names)}
        found = load_stand_in(EXAMPLE, env, Hider(), cases["levels"], rules)
        self.assertEqual(set(found.levels), set(PLAN["levels"]))
        self.assertEqual(found.callers["person"].console.username, env["PPE_OPERATOR_USER"])


class RunnerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.install = self.enterContext(FakeInstall())
        self.cases = self.folder / "cases.json"
        self.cases.write_text(json.dumps(cases_module.generate(PLAN)), encoding="utf-8")
        self.cli = write_cli(self.folder)
        self.console = FakeConsole(self.install.url)

    def run_runner(
        self, *, console: bool = True, edit: Any = None
    ) -> tuple[int, str, str, list[dict[str, Any]]]:
        data = json.loads(stand_in_text(self.install.url, str(self.cli), console=console))
        if edit is not None:
            edit(data)
        stand_in = self.folder / "stand-in.yaml"
        stand_in.write_text(json.dumps(data), encoding="utf-8")
        out = self.folder / "results.jsonl"
        stdout, stderr = io.StringIO(), io.StringIO()

        def console_for(found: Any, hider: Any) -> tuple[Any, str]:
            if not console:
                return None, "the stand-in file gives no console login"
            return self.console, ""

        argv = ["--cases", str(self.cases), "--stand-in", str(stand_in), "--out", str(out)]
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = runner_module.main(argv, env=stand_in_env(), console_for=console_for)
        lines = []
        if out.exists():
            lines = [json.loads(x) for x in out.read_text().splitlines()]
        return code, stdout.getvalue(), stderr.getvalue(), lines

    def test_all_cases_pass_on_a_build_that_equals_the_plan(self) -> None:
        code, text, _, lines = self.run_runner()
        self.assertEqual(code, 0, text)
        self.assertNotIn("[FAIL]", text)
        self.assertFalse([x for x in lines if x["result"] == "fail"])
        ways = {x["way"] for x in lines if x["result"] == "pass"}
        for way in (
            "console",
            "rest",
            "mcp_call",
            "mcp_preview",
            "explain",
            "approval_read",
            "rest_preview",
        ):
            self.assertIn(way, ways)
        # Each line names its cell, its way, what was expected and what came.
        for line in lines:
            self.assertEqual(
                set(line), {"cell", "way", "expected", "got", "result", "audit_id", "note"}
            )
        rest = [x for x in lines if x["way"] == "rest" and x["result"] == "pass"]
        self.assertTrue(all(x["audit_id"] for x in rest))

    def test_no_request_of_the_run_waits_at_the_end(self) -> None:
        code, text, _, _ = self.run_runner()
        self.assertEqual(code, 0, text)
        self.assertTrue(self.install.requests)
        for request in self.install.requests.values():
            self.assertEqual(request["status"], "rejected")
            self.assertIn("policy-plan-e2e-", request["reason"])
        self.assertIn("still waiting: 0", text)

    def test_a_wrong_answer_gives_one_fail_line_with_its_audit_row(self) -> None:
        self.install.wrong_rest_answer = ("dangerous", "personal_agent")
        code, text, _, lines = self.run_runner()
        self.assertEqual(code, 1)
        failed = [x for x in lines if x["result"] == "fail"]
        self.assertEqual(len(failed), 1, failed)
        self.assertEqual(failed[0]["cell"], "default_policy:dangerous:personal_agent")
        self.assertEqual(failed[0]["way"], "rest")
        self.assertEqual(failed[0]["got"]["answer"], "run")
        self.assertIn(failed[0]["audit_id"], self.install.rows)
        fail_lines = [x for x in text.splitlines() if x.startswith("[FAIL]")]
        self.assertEqual(len(fail_lines), 1)
        self.assertIn(failed[0]["audit_id"], fail_lines[0])

    def test_a_missing_stand_in_is_not_covered_never_passed(self) -> None:
        def drop(data: dict[str, Any]) -> None:
            del data["levels"]["caution"]
            del data["rules"]["deletes"]

        code, text, _, lines = self.run_runner(edit=drop)
        self.assertEqual(code, 0, text)
        caution = [x for x in lines if x["cell"].startswith("default_policy:caution:")]
        self.assertTrue(caution)
        self.assertTrue(all(x["result"] == "not covered" for x in caution))
        rule = [x for x in lines if x["cell"] == "rule_table:deletes"]
        self.assertEqual([x["result"] for x in rule], ["not covered"])
        self.assertIn("names no operation for the rule deletes", rule[0]["note"])
        self.assertRegex(text, r"not covered: [1-9]")

    def test_a_rule_operation_without_a_level_fails(self) -> None:
        def unknown(data: dict[str, Any]) -> None:
            data["rules"]["deletes"]["op_id"] = "demo.unknown"

        code, _, _, lines = self.run_runner(edit=unknown)
        self.assertEqual(code, 1)
        rule = [x for x in lines if x["cell"] == "rule_table:deletes"]
        self.assertEqual([x["result"] for x in rule], ["fail"])
        self.assertIn("gave no risk level", rule[0]["note"])

    def test_mcp_lines_read_an_answer_sent_as_events(self) -> None:
        code, text, _, lines = self.run_runner()
        self.assertEqual(code, 0, text)
        mcp = [x for x in lines if x["way"] in ("mcp_call", "mcp_preview")]
        self.assertTrue(mcp)
        self.assertTrue(all(x["result"] == "pass" for x in mcp))

    def test_without_a_console_login_the_person_column_is_not_covered(self) -> None:
        code, text, _, lines = self.run_runner(console=False)
        self.assertEqual(code, 0, text)
        console = [x for x in lines if x["way"] == "console"]
        self.assertTrue(console)
        self.assertTrue(all(x["result"] == "not covered" for x in console))
        self.assertEqual(self.console.calls, [])

    def test_it_refuses_an_install_that_is_not_a_test_install(self) -> None:
        self.install.health = {"status": "ok", "sandbox_mode": "off", "yolo_mode": "off"}
        code, _, err, lines = self.run_runner()
        self.assertEqual(code, 2)
        self.assertIn("not a test install", err)
        self.assertEqual(lines, [])
        self.assertEqual([x["path"] for x in self.install.log], ["/api/v1/health"])

    def test_sandbox_mode_counts_while_that_field_exists(self) -> None:
        self.install.health = {"status": "ok", "sandbox_mode": "on"}
        code, text, _, _ = self.run_runner()
        self.assertEqual(code, 0, text)

    def test_no_token_or_password_appears_in_any_output(self) -> None:
        self.install.wrong_rest_answer = ("caution", "service_agent")
        code, text, err, _ = self.run_runner()
        self.assertEqual(code, 1)
        written = (self.folder / "results.jsonl").read_text()
        for secret in [*TOKENS.values(), PASSWORD]:
            for output in (text, err, written):
                self.assertNotIn(secret, output)

    def test_a_missing_token_variable_stops_before_any_call(self) -> None:
        def no_token(data: dict[str, Any]) -> None:
            data["logins"]["admin"]["token_env"] = "PPE_NOT_SET"

        code, _, err, _ = self.run_runner(edit=no_token)
        self.assertEqual(code, 2)
        self.assertIn("PPE_NOT_SET is not set", err)
        self.assertEqual(self.install.log, [])


if __name__ == "__main__":
    unittest.main()
