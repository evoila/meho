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
import uuid
from pathlib import Path
from typing import Any
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "acceptance"))

import policy_plan_cases as cases_module
import policy_plan_e2e as runner_module
from policy_plan_e2e_fixture import (
    PLAN,
    SECRET,
    TENANT,
    TOKENS,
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
        after = cases_module.generate(plan)["cases"]
        self.assertGreater(len(after), before)
        self.assertEqual(len(after), len(_cells(plan)))
        extreme = next(c for c in after if c["id"] == "default_policy:extreme:person")
        self.assertEqual((extreme["expect"]["answer"], extreme["expect"]["rule"]), ("wait", None))

    def test_a_changed_cell_keeps_its_case_and_a_missing_answer_stops(self) -> None:
        plan = copy.deepcopy(PLAN)
        row = next(r for r in plan["default_policy"] if r["level"] == "caution")
        row["personal_agent"]["answer"] = "run"
        row["person"]["answer"] = "wait"
        cases = {c["id"]: c for c in cases_module.generate(plan)["cases"]}
        expect = cases["default_policy:caution:personal_agent"]["expect"]
        self.assertEqual((expect["answer"], expect["rule"]), ("run", "model:agent_cell_runs"))
        expect = cases["default_policy:caution:person"]["expect"]
        self.assertEqual((expect["answer"], expect["rule"]), ("wait", None))
        del row["service_agent"]
        with self.assertRaisesRegex(ValueError, "no answer for service_agent at caution"):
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
            "PPE_READER_TOKEN",
            "PPE_PLATFORM_ADMIN_TOKEN",
            "PPE_AGENT_TOKEN",
        ]
        env = {name: f"value-{i}" for i, name in enumerate(names)}
        found = load_stand_in(EXAMPLE, env, Hider(), cases["levels"], rules)
        self.assertEqual(set(found.levels), set(PLAN["levels"]))
        self.assertEqual(found.callers["person"].name, "operator")
        self.assertTrue(all(op.may_run for op in found.levels.values()))
        self.assertEqual(set(found.callers), {"person", "personal_agent", "service_agent"})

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
                # An address with a user name and a password in it, made at run time.
                ("https://" + ":".join(("user", "word")) + "@meho.example.test", False),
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


class HiderTest(unittest.TestCase):
    def test_a_secret_in_any_form_that_json_writes_is_refused(self) -> None:
        hider = Hider()
        hider.add(SECRET)
        value = {"note": f"echo: {SECRET}", "list": [SECRET]}
        text = json.dumps(hider.hide(value))
        self.assertEqual(hider.safe(text), text)
        self.assertEqual(hider.safe(SECRET), "***")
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

    def run_runner(self, *, edit: Any = None) -> tuple[int, str, str, list[dict[str, Any]]]:
        data = json.loads(stand_in_text(self.install.url, str(self.cli)))
        if edit is not None:
            edit(data)
        stand_in = self.folder / "stand-in.yaml"
        stand_in.write_text(json.dumps(data), encoding="utf-8")
        out = self.folder / "results.jsonl"
        stdout, stderr = io.StringIO(), io.StringIO()

        argv = ["--cases", str(self.cases), "--stand-in", str(stand_in), "--out", str(out)]
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = runner_module.main(argv, env=stand_in_env())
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
        self.assertIn("the preview answered HTTP 200 with status error", rule[0]["note"])

    def test_mcp_lines_read_an_answer_sent_as_events(self) -> None:
        code, text, _, lines = self.run_runner()
        self.assertEqual(code, 0, text)
        mcp = [x for x in lines if x["way"] in ("mcp_call", "mcp_preview")]
        mcp = [x for x in mcp if x["note"] != runner_module.COVER_TASK]
        self.assertTrue(mcp)
        self.assertTrue(all(x["result"] == "pass" for x in mcp))

    def test_the_console_way_is_not_covered_and_never_called(self) -> None:
        code, text, _, lines = self.run_runner()
        self.assertEqual(code, 0, text)
        console = [x for x in lines if x["way"] == "console"]
        console += [
            x
            for x in lines
            if x["cell"].startswith("approve:") and x["cell"].endswith((":own", ":other_person"))
        ]
        self.assertTrue(console)
        for line in console:
            self.assertEqual(line["result"], "not covered")
            self.assertEqual(line["note"], runner_module.CONSOLE_WAY)
        self.assertEqual(runner_module.CONSOLE_WAY, "not covered: the console way is Task #7715")
        self.assertNotIn("person", {r["caller_kind"] for r in self.install.rows.values()})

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
        self.install.echo = f"echo of {SECRET} and {TOKENS['agent']}"
        code, text, err, lines = self.run_runner()
        self.assertEqual(code, 1)
        written = (self.folder / "results.jsonl").read_text()
        self.assertTrue(any("(str of length" in x["note"] for x in lines))
        for secret in [*TOKENS.values(), SECRET]:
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
            and x["way"] in ("rest", "mcp_call")
        ]
        self.assertEqual({x["way"] for x in calls}, {"rest", "mcp_call"})
        self.assertTrue(all(x["result"] == "not covered" for x in calls))
        self.assertIn("does not let demo.dangerous run", calls[0]["note"])

    def test_a_missing_list_of_approvers_or_may_approve_fails(self) -> None:
        self.install.no_approvers = True
        self.install.no_may_approve = True
        code, _, _, lines = self.run_runner()
        self.assertEqual(code, 1)
        waits = [
            x
            for x in lines
            if x["way"] == "mcp_preview"
            and x["expected"]["answer"] == "wait"
            and x["note"] != runner_module.COVER_TASK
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
        level = [
            x
            for x in lines
            if x["cell"].startswith("default_policy:caution:") and x["way"] != "console"
        ]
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

    def test_the_tenant_id_goes_with_every_call(self) -> None:
        def tenant(data: dict[str, Any]) -> None:
            data["tenant"] = "lab-test"

        self.install.tenants = {"reader": {TENANT, "another"}}
        code, text, _, _ = self.run_runner(edit=tenant)
        self.assertEqual(code, 0, text)
        sent = list(self.install.log)
        self.assertTrue(any(x["path"] == "/api/v1/policy/explain" for x in sent))
        # The named tenant is asked once; from then on every call sends its ID.
        self.assertEqual(sent[0]["tenant"], "lab-test")
        self.assertEqual({x["tenant"] for x in sent[1:]}, {TENANT})

    def test_without_a_named_tenant_the_admins_tenant_is_used(self) -> None:
        code, text, _, _ = self.run_runner()
        self.assertEqual(code, 0, text)
        sent = list(self.install.log)
        self.assertEqual({x["tenant"] for x in sent[1:]}, {TENANT})

    def test_an_admin_in_several_tenants_needs_the_tenant(self) -> None:
        self.install.tenants = {"admin": {TENANT, "another"}}
        code, _, err, lines = self.run_runner()
        self.assertEqual(code, 2)
        self.assertIn("names no tenant", err)
        self.assertEqual(lines, [])

    def test_a_login_of_another_tenant_stops_the_run_before_any_call(self) -> None:
        self.install.tenants = {"agent": {"another"}}
        code, _, err, lines = self.run_runner()
        self.assertEqual(code, 2)
        self.assertIn(f"the login agent cannot work in the tenant {TENANT}", err)
        self.assertEqual(lines, [])
        self.assertEqual({x["path"] for x in self.install.log}, {"/api/v1/health"})

    def test_a_structured_error_is_hidden_in_the_left_lines(self) -> None:
        self.install.reject_answer = (409, {"detail": {"message": "no", "echo": SECRET}})
        code, text, err, _ = self.run_runner()
        self.assertEqual(code, 1)
        left = [x for x in text.splitlines() if x.startswith("[left]")]
        self.assertEqual(len(left), len(self.install.requests))
        self.assertIn("HTTP 409 (dict of length 2)", left[0])
        forms = {SECRET, repr(SECRET)[1:-1], json.dumps(SECRET)[1:-1]}
        forms.add(json.dumps(SECRET, ensure_ascii=False)[1:-1])
        for form in forms:
            self.assertNotIn(form, text + err)

    def test_one_broken_reject_answer_leaves_one_line_and_cleanup_goes_on(self) -> None:
        self.install.broken_reject_once = True
        code, text, _, _ = self.run_runner()
        self.assertEqual(code, 1)
        left = [x for x in text.splitlines() if x.startswith("[left]")]
        self.assertEqual(len(left), 1, text)
        self.assertIn("HTTP 0", left[0])
        rejected = [r for r in self.install.requests.values() if r["status"] == "rejected"]
        self.assertEqual(len(rejected), len(self.install.requests) - 1)
        self.assertIn(f"rejected at the end: {len(rejected)}", text)

    def test_a_preview_that_is_not_ok_fails_and_sends_no_call(self) -> None:
        self.install.preview_status = {"demo.caution": "rate_limited"}
        code, _, _, lines = self.run_runner()
        self.assertEqual(code, 1)
        self.assertNotIn("demo.caution", {r["op_id"] for r in self.install.rows.values()})
        caution = [
            x
            for x in lines
            if x["cell"].startswith("default_policy:caution:") and x["way"] != "console"
        ]
        self.assertTrue(caution)
        self.assertTrue(all(x["result"] == "fail" for x in caution))
        self.assertIn("status rate_limited", caution[0]["note"])

    def test_a_known_role_limit_is_not_covered(self) -> None:
        code, text, _, lines = self.run_runner()
        self.assertEqual(code, 0, text)
        line = next(x for x in lines if x["cell"] == "approve:Reader:caution:own_agent")
        self.assertEqual(line["result"], "not covered")
        self.assertIn("a known role limit", line["note"])

    def test_a_token_in_a_returned_list_is_hidden_in_the_summary_and_json(self) -> None:
        self.install.approvers_echo = SECRET
        code, text, err, _ = self.run_runner()
        self.assertEqual(code, 1, err)
        fails = [x for x in text.splitlines() if "who may approve" in x]
        self.assertTrue(fails, text)
        self.assertIn("(str of length", fails[0])
        written = (self.folder / "results.jsonl").read_text()
        forms = {SECRET, repr(SECRET)[1:-1], json.dumps(SECRET)[1:-1]}
        forms |= {json.dumps(SECRET, ensure_ascii=False)[1:-1], json.dumps(repr(SECRET))[2:-2]}
        for form in forms:
            self.assertNotIn(form, text + err + written)

    def test_a_preview_that_is_not_good_fails_on_every_way_that_reads_it(self) -> None:
        self.install.mcp_preview_status = "unavailable"
        self.install.preview_status = {"demo.rule.read": "unavailable"}
        code, _, _, lines = self.run_runner()
        self.assertEqual(code, 1)
        mcp = [
            x for x in lines if x["way"] == "mcp_preview" and x["note"] != runner_module.COVER_TASK
        ]
        self.assertTrue(mcp and all(x["result"] == "fail" for x in mcp))
        rule = next(x for x in lines if x["cell"] == "rule_table:read")
        self.assertEqual(rule["result"], "fail")
        self.assertIn("status unavailable", rule["note"])

    def test_a_found_request_without_an_id_gives_a_left_line(self) -> None:
        self.install.no_reply = ("dangerous", "service_agent")
        self.install.lookup_without_id = True
        code, text, _, _ = self.run_runner()
        self.assertEqual(code, 1)
        left = [x for x in text.splitlines() if x.startswith("[left]")]
        self.assertEqual(len(left), 1, text)
        self.assertIn("shows no id", left[0])
        self.assertIn("work reference policy-plan-e2e-", left[0])

    def test_the_console_way_is_decided_before_any_setup_result(self) -> None:
        self.install.preview_fails = {"admin"}
        _, _, _, lines = self.run_runner()
        console = [x for x in lines if x["way"] == "console"]
        self.assertTrue(console)
        for line in console:
            self.assertEqual(
                (line["result"], line["note"]), ("not covered", runner_module.CONSOLE_WAY)
            )

    def test_the_agent_rule_and_grant_cases_are_not_covered(self) -> None:
        code, text, _, lines = self.run_runner()
        self.assertEqual(code, 0, text)
        cover = [x for x in lines if x["cell"].endswith((":agent_rule", ":standing_grant"))]
        self.assertTrue(cover)
        for line in cover:
            self.assertEqual(
                (line["result"], line["note"]), ("not covered", runner_module.COVER_TASK)
            )
        self.assertEqual(
            runner_module.COVER_TASK,
            "not covered: the agent-rule cases and the standing-grant cases are Task #7732",
        )

    def test_a_value_that_is_no_known_secret_never_reaches_an_output(self) -> None:
        # Made at run time, and not a token the runner knows: no hiding can catch it.
        odd = "-".join(("made", "up", "value", uuid.uuid4().hex))
        self.install.override = {
            "preview": {
                "status": odd,
                "policy_verdict": {"x": odd},
                "safety_level": odd,
                "approvers": [odd],
                "extras": {"error_code": odd},
            }
        }
        self.install.reject_answer = (409, {"detail": odd})
        code, text, err, lines = self.run_runner()
        self.assertEqual(code, 1)
        self.assertTrue(any(x["result"] == "fail" for x in lines))
        written = (self.folder / "results.jsonl").read_text()
        self.assertNotIn(odd, text + err + written)
        self.assertIn("(str of length", written)

    def test_a_value_in_a_call_row_or_request_never_reaches_an_output(self) -> None:
        odd = "-".join(("made", "up", "value", uuid.uuid4().hex))
        self.install.override = {
            "call": {"error": odd},
            "row": {"policy_rule": odd, "caller_kind": odd},
            "approval": {"may_approve_reason": odd},
        }
        self.install.wrong_rest_answer = ("caution", "service_agent")
        code, text, err, lines = self.run_runner()
        self.assertEqual(code, 1)
        written = (self.folder / "results.jsonl").read_text()
        self.assertNotIn(odd, text + err + written)
        self.assertTrue(any("audit row rule" in x["note"] for x in lines))

    def test_a_failed_call_keeps_its_audit_id(self) -> None:
        self.install.override = {"call": {"status": "error", "audit_id": None}}
        code, _, _, lines = self.run_runner()
        self.assertEqual(code, 1)
        calls = [x for x in lines if x["way"] in ("rest", "mcp_call") and x["result"] == "fail"]
        self.assertTrue(calls)
        for line in calls:
            self.assertIn("status error", line["note"])
            self.assertIn(line["audit_id"], self.install.rows)

    def test_a_line_is_kept_when_the_next_way_in_crashes(self) -> None:
        real = runner_module.Install.mcp

        def crash(install: Any, token: str, tool: str, arguments: Any, ref: str) -> Any:
            if tool == "call_operation" and arguments.get("op_id") == "demo.safe":
                raise RuntimeError("crash")
            return real(install, token, tool, arguments, ref)

        with mock.patch.object(runner_module.Install, "mcp", crash):
            code, _, err, lines = self.run_runner()
        self.assertEqual(code, 1)
        self.assertIn("the run stopped: RuntimeError", err)
        rest = [x for x in lines if x["cell"] == "default_policy:safe:personal_agent"]
        self.assertEqual([x["way"] for x in rest], ["rest"])
        self.assertTrue(rest[0]["audit_id"])

    def test_a_wrong_rule_in_the_audit_row_fails(self) -> None:
        self.install.wrong_rule = ("caution", "service_agent")
        code, _, _, lines = self.run_runner()
        self.assertEqual(code, 1)
        failed = {(x["cell"], x["way"]) for x in lines if x["result"] == "fail"}
        self.assertEqual(
            failed,
            {("default_policy:caution:service_agent", w) for w in ("rest", "mcp_call")},
        )

    def test_a_crash_still_writes_the_lines_that_ran_hidden(self) -> None:
        def crash(_: Any, case: dict[str, Any]) -> list[Any]:
            raise RuntimeError(f"broke at {case['id']} with {SECRET}")

        with mock.patch.object(runner_module.Runner, "_case_rule_table", crash):
            code, _, err, lines = self.run_runner()
        self.assertEqual(code, 1)
        self.assertIn("the run stopped: RuntimeError", err)
        self.assertNotIn(SECRET, err)
        self.assertTrue(lines)
        self.assertTrue(all(x["result"] != "fail" for x in lines))
        self.assertTrue(
            all(request["status"] == "rejected" for request in self.install.requests.values())
        )

    def test_a_run_with_no_covered_cell_ends_with_an_error_code(self) -> None:
        def nothing(data: dict[str, Any]) -> None:
            data["levels"], data["rules"] = {}, {}
            del data["cli"]

        code, text, _, lines = self.run_runner(edit=nothing)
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
