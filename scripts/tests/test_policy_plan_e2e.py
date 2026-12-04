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
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "acceptance"))

import policy_plan_cases as cases_module
import policy_plan_e2e as runner_module
from policy_plan_console import may_type_password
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
from policy_plan_install import Hider, Install, SecretLeftError
from policy_plan_standin import StandInError, load_stand_in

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
        with self.assertRaisesRegex(ValueError, "answer wait of person at extreme"):
            cases_module.generate(plan)
        known = {("extreme", p, "wait"): "model:destructive_waits" for p in (True, False)}
        with mock.patch.dict(cases_module._DEFAULT_RULES, known):
            after = cases_module.generate(plan)["cases"]
        self.assertGreater(len(after), before)
        self.assertEqual(len(after), len(_cells(plan)))

    def test_a_changed_cell_gets_its_own_rule_or_stops_the_generator(self) -> None:
        plan = copy.deepcopy(PLAN)
        row = next(r for r in plan["default_policy"] if r["level"] == "caution")
        row["personal_agent"]["answer"] = "run"
        cases = {c["id"]: c for c in cases_module.generate(plan)["cases"]}
        expect = cases["default_policy:caution:personal_agent"]["expect"]
        self.assertEqual((expect["answer"], expect["rule"]), ("run", "model:agent_cell_runs"))
        row["person"]["answer"] = "wait"
        with self.assertRaisesRegex(ValueError, "answer wait of person at caution"):
            cases_module.generate(plan)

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
            "PPE_RULED_PERSON_TOKEN",
            "PPE_RULED_AGENT_TOKEN",
            "PPE_GRANTED_SERVICE_TOKEN",
        ]
        env = {name: f"value-{i}" for i, name in enumerate(names)}
        found = load_stand_in(EXAMPLE, env, Hider(), cases["levels"], rules)
        self.assertEqual(set(found.levels), set(PLAN["levels"]))
        self.assertEqual(found.callers["person"].console.username, env["PPE_OPERATOR_USER"])
        self.assertTrue(all(op.may_run for op in found.levels.values()))
        self.assertEqual(found.problems, {})
        # Without the console block the person login still reads.
        with tempfile.TemporaryDirectory() as folder:
            text = EXAMPLE.read_text(encoding="utf-8")
            start = text.index("    console:\n")
            end = text.index("  reader:\n")
            edited = Path(folder) / "stand-in.yaml"
            edited.write_text(text[:start] + text[end:], encoding="utf-8")
            found = load_stand_in(edited, env, Hider(), cases["levels"], rules)
        self.assertIsNone(found.callers["person"].console)

    def test_the_install_address_must_be_https_or_loopback(self) -> None:
        env = {"T": "value"}
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "stand-in.yaml"
            for url, good in (
                ("https://meho.example.test", True),
                ("http://127.0.0.1:8000", True),
                ("http://localhost:8000", True),
                ("http://meho.example.test", False),
                ("ftp://meho.example.test", False),
                ("https://user:word@meho.example.test", False),
            ):
                data = {
                    "install": url,
                    "admin": "a",
                    "logins": {"a": {"kind": "person", "role": "Admin", "token_env": "T"}},
                }
                path.write_text(json.dumps(data), encoding="utf-8")
                if good:
                    load_stand_in(path, env, Hider(), list(PLAN["levels"]), [])
                else:
                    with self.assertRaisesRegex(StandInError, "install:"):
                        load_stand_in(path, env, Hider(), list(PLAN["levels"]), [])

    def test_the_browser_types_a_password_only_on_a_known_host(self) -> None:
        install = "https://meho.example.test"
        self.assertTrue(may_type_password(f"{install}/ui/", install, None))
        self.assertTrue(
            may_type_password("https://login.example.test/x", install, "login.example.test")
        )
        self.assertFalse(
            may_type_password("https://evil.example.test/x", install, "login.example.test")
        )
        self.assertFalse(may_type_password("about:blank", install, None))


class HiderTest(unittest.TestCase):
    def test_a_secret_in_any_form_that_json_writes_is_refused(self) -> None:
        hider = Hider()
        hider.add(PASSWORD)
        value = {"note": f"echo: {PASSWORD}", "list": [PASSWORD]}
        text = json.dumps(hider.hide(value))
        self.assertEqual(hider.safe(text), text)
        self.assertEqual(hider.safe(PASSWORD), "***")
        for left in (json.dumps(value), json.dumps(value, ensure_ascii=False)):
            with self.assertRaises(SecretLeftError):
                hider.safe(left)


class RedirectTest(unittest.TestCase):
    def test_no_call_follows_a_redirect(self) -> None:
        with FakeInstall() as install, FakeInstall() as elsewhere:
            client = Install(install.url, Hider(), "run-1")
            for code in (301, 302, 303, 307, 308):
                install.redirect = (code, f"{elsewhere.url}/api/v1/health")
                for method, body in (("GET", None), ("POST", {})):
                    reply = client.rest(method, "/api/v1/health", TOKENS["admin"], body)
                    self.assertEqual(reply.code, code)
            self.assertEqual(elsewhere.log, [])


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
        self.assertIn("may still wait: 0", text)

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
        self.install.echo = f"echo of {PASSWORD} and {TOKENS['agent']}"
        code, text, err, lines = self.run_runner()
        self.assertEqual(code, 1)
        written = (self.folder / "results.jsonl").read_text()
        self.assertTrue(any("echo of ***" in x["note"] for x in lines))
        for secret in [*TOKENS.values(), PASSWORD]:
            forms = {secret, json.dumps(secret)[1:-1], json.dumps(secret, ensure_ascii=False)[1:-1]}
            for output in (text, err, written, json.dumps(lines, ensure_ascii=False)):
                for form in forms:
                    self.assertNotIn(form, output)

    def test_a_redirect_at_the_start_sends_no_token_elsewhere(self) -> None:
        with FakeInstall() as elsewhere:
            self.install.redirect = (302, f"{elsewhere.url}/api/v1/health")
            code, _, err, lines = self.run_runner()
            self.assertEqual(elsewhere.log, [])
        self.assertEqual(code, 2)
        self.assertIn("HTTP 302", err)
        self.assertEqual(lines, [])

    def test_a_call_without_may_run_is_never_sent(self) -> None:
        def no_run(data: dict[str, Any]) -> None:
            del data["levels"]["dangerous"]["may_run"]

        code, text, _, lines = self.run_runner(edit=no_run)
        self.assertEqual(code, 0, text)
        self.assertNotIn("demo.dangerous", {row["op_id"] for row in self.install.rows.values()})
        calls = [
            x
            for x in lines
            if x["cell"].startswith("default_policy:dangerous:")
            and x["way"] in ("rest", "mcp_call", "console")
        ]
        self.assertEqual({x["way"] for x in calls}, {"rest", "mcp_call", "console"})
        self.assertTrue(all(x["result"] == "not covered" for x in calls))
        self.assertIn("does not let demo.dangerous run", calls[0]["note"])

    def test_a_missing_list_of_approvers_or_may_approve_fails(self) -> None:
        self.install.no_approvers = True
        self.install.no_may_approve = True
        code, _, _, lines = self.run_runner()
        self.assertEqual(code, 1)
        waits = [
            x for x in lines if x["way"] == "mcp_preview" and x["expected"]["answer"] == "wait"
        ]
        self.assertTrue(waits)
        self.assertTrue(all(x["result"] == "fail" for x in waits))
        self.assertIn("no list of who may approve", waits[0]["note"])
        reads = [x for x in lines if x["way"] == "approval_read" and x["result"] != "not covered"]
        self.assertTrue(reads)
        for x in reads:
            if "HTTP 403" not in str(x["got"].get("reason")):
                self.assertEqual(x["result"], "fail", x)

    def test_a_failed_preview_at_the_start_fails_its_level(self) -> None:
        self.install.preview_fails = {"admin"}
        code, _, _, lines = self.run_runner()
        self.assertEqual(code, 1)
        level = [x for x in lines if x["cell"].startswith("default_policy:caution:")]
        self.assertTrue(level)
        self.assertTrue(all(x["result"] == "fail" for x in level))
        self.assertIn("answered HTTP 500", level[0]["note"])

    def test_a_failed_preview_before_a_call_fails_that_line(self) -> None:
        self.install.preview_fails = {"agent"}
        code, _, _, lines = self.run_runner()
        self.assertEqual(code, 1)
        line = next(
            x
            for x in lines
            if x["cell"] == "default_policy:safe:service_agent" and x["way"] == "rest"
        )
        self.assertEqual(line["result"], "fail")
        self.assertIn("preview answered HTTP 500", line["note"])

    def test_a_call_with_no_answer_is_looked_up_and_its_request_rejected(self) -> None:
        self.install.no_reply = ("dangerous", "service_agent")
        code, text, _, lines = self.run_runner()
        self.assertEqual(code, 1)
        line = next(
            x
            for x in lines
            if x["cell"] == "default_policy:dangerous:service_agent" and x["way"] == "rest"
        )
        self.assertEqual(line["result"], "fail")
        self.assertTrue(self.install.requests)
        for request in self.install.requests.values():
            self.assertEqual(request["status"], "rejected")
        self.assertIn("may still wait: 0", text)

    def test_a_reject_that_answers_409_is_not_counted_as_clean(self) -> None:
        self.install.approved_first = True
        code, text, _, _ = self.run_runner()
        self.assertEqual(code, 1)
        self.assertIn("requests of this run rejected at the end: 0", text)
        left = [x for x in text.splitlines() if x.startswith("[left]")]
        self.assertEqual(len(left), len(self.install.requests))
        self.assertIn("HTTP 409 approval_request_already_approved", left[0])

    def test_the_tenant_goes_with_every_call(self) -> None:
        def tenant(data: dict[str, Any]) -> None:
            data["tenant"] = "lab-test"

        self.install.several_tenants = {"reader"}
        code, text, _, _ = self.run_runner(edit=tenant)
        self.assertEqual(code, 0, text)
        sent = [x for x in self.install.log if x["path"] != "/fake/console"]
        self.assertTrue(any(x["path"] == "/api/v1/policy/explain" for x in sent))
        self.assertEqual({x["tenant"] for x in sent}, {"lab-test"})

    def test_a_login_in_several_tenants_needs_the_tenant(self) -> None:
        self.install.several_tenants = {"reader"}
        code, _, err, lines = self.run_runner()
        self.assertEqual(code, 2)
        self.assertIn("the login reader is in several tenants", err)
        self.assertEqual(lines, [])

    def test_a_wrong_rule_in_the_audit_row_fails(self) -> None:
        self.install.wrong_rule = ("caution", "service_agent")
        code, _, _, lines = self.run_runner()
        self.assertEqual(code, 1)
        failed = {(x["cell"], x["way"]) for x in lines if x["result"] == "fail"}
        self.assertEqual(
            failed,
            {("default_policy:caution:service_agent", w) for w in ("rest", "mcp_call")},
        )

    def test_one_login_for_a_caller_with_and_without_the_agent_rule_is_not_covered(self) -> None:
        def shared(data: dict[str, Any]) -> None:
            data["callers"]["personal_agent_with_agent_rule"] = "operator"

        code, text, _, lines = self.run_runner(edit=shared)
        self.assertEqual(code, 0, text)
        ruled = [
            x for x in lines if x["cell"] == "hard_limit:destructive:personal_agent:agent_rule"
        ]
        self.assertTrue(ruled)
        self.assertTrue(all(x["result"] == "not covered" for x in ruled))
        self.assertIn("they need different logins", ruled[0]["note"])
        self.assertTrue(any(x["result"] == "pass" for x in lines))

    def test_a_person_without_a_console_block_leaves_only_the_console_lines(self) -> None:
        def no_console(data: dict[str, Any]) -> None:
            data["callers"]["person"] = "reader"

        code, text, _, lines = self.run_runner(edit=no_console)
        self.assertEqual(code, 0, text)
        console = [x for x in lines if x["way"] == "console"]
        self.assertTrue(console)
        self.assertTrue(all(x["result"] == "not covered" for x in console))
        self.assertIn("has no console block", console[0]["note"])

    def test_a_crash_still_writes_the_lines_that_ran_hidden(self) -> None:
        def crash(_: Any, case: dict[str, Any]) -> list[Any]:
            raise RuntimeError(f"broke at {case['id']} with {PASSWORD}")

        with mock.patch.object(runner_module.Runner, "_case_rule_table", crash):
            code, _, err, lines = self.run_runner()
        self.assertEqual(code, 1)
        self.assertIn("the run stopped: RuntimeError", err)
        self.assertNotIn(PASSWORD, err)
        self.assertTrue(lines)
        self.assertTrue(all(x["result"] != "fail" for x in lines))
        self.assertTrue(
            all(request["status"] == "rejected" for request in self.install.requests.values())
        )

    def test_a_run_with_no_covered_cell_ends_with_an_error_code(self) -> None:
        def nothing(data: dict[str, Any]) -> None:
            data["levels"], data["rules"] = {}, {}
            del data["cli"]

        code, text, _, lines = self.run_runner(console=False, edit=nothing)
        self.assertEqual(code, 1)
        self.assertTrue(all(x["result"] == "not covered" for x in lines))
        self.assertIn("[FAIL] no cell was covered", text)

    def test_a_missing_token_variable_stops_before_any_call(self) -> None:
        def no_token(data: dict[str, Any]) -> None:
            data["logins"]["admin"]["token_env"] = "PPE_NOT_SET"

        code, _, err, _ = self.run_runner(edit=no_token)
        self.assertEqual(code, 2)
        self.assertIn("PPE_NOT_SET is not set", err)
        self.assertEqual(self.install.log, [])


if __name__ == "__main__":
    unittest.main()
