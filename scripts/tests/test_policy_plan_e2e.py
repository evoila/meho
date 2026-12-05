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
import os
import sys
import tempfile
import unittest
import unittest.mock
import uuid
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "acceptance"))

import policy_plan_cases as cases_module
import policy_plan_console
import policy_plan_e2e as runner_module
from policy_plan_e2e_fixture import (
    CLIENT_ID,
    LOGINS,
    PASSWORDS,
    PLAN,
    REFRESH,
    SECRET,
    TENANT,
    TOKEN_PATH,
    TOKENS,
    USERNAMES,
    FakeConsole,
    FakeInstall,
    stand_in_env,
    stand_in_text,
    with_renewal,
    write_cli,
)
from policy_plan_install import Hider, Install, Key, Renewal, RenewalError, SecretLeftError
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
            "PPE_LONE_AGENT_TOKEN",
            "PPE_OPERATOR_USER",
            "PPE_OPERATOR_PASSWORD",
        ]
        env = {name: f"value-{i}" for i, name in enumerate(names)}
        found = load_stand_in(EXAMPLE, env, Hider(), cases["levels"], rules)
        self.assertIsNotNone(found.logins["operator"].console)
        self.assertIsNone(found.logins["admin"].console)
        self.assertEqual(found.sign_in, "https://sso.example.test")
        self.assertEqual(set(found.levels), set(PLAN["levels"]))
        self.assertEqual(found.callers["person"].name, "operator")
        self.assertTrue(all(op.may_run for op in found.levels.values()))
        self.assertEqual(set(found.callers), {"person", "personal_agent", "service_agent"})
        self.assertEqual(found.requesters["unknown_requester"].name, "lone-agent")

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
        self.console = FakeConsole(self.install)

    def run_runner(
        self, *, edit: Any = None, console_for: Any = None
    ) -> tuple[int, str, str, list[dict[str, Any]]]:
        data = json.loads(stand_in_text(self.install.url, str(self.cli)))
        if edit is not None:
            edit(data)
        stand_in = self.folder / "stand-in.yaml"
        stand_in.write_text(json.dumps(data), encoding="utf-8")
        out = self.folder / "results.jsonl"
        stdout, stderr = io.StringIO(), io.StringIO()

        argv = ["--cases", str(self.cases), "--stand-in", str(stand_in), "--out", str(out)]
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = runner_module.main(
                argv,
                env=stand_in_env(),
                console_for=console_for or (lambda _: (self.console, "")),
            )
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

    def test_the_console_lines_pass_and_run_as_a_person(self) -> None:
        code, text, _, lines = self.run_runner()
        self.assertEqual(code, 0, text)
        console = [x for x in lines if x["way"] == "console"]
        own = [x for x in lines if x["cell"].startswith("approve:") and x["cell"].endswith(":own")]
        other = [x for x in lines if x["cell"].endswith(":other_person")]
        self.assertTrue(console and own and other)
        for line in console:
            self.assertEqual(line["result"], "pass", line)
            self.assertEqual(line["got"]["caller_kind"], "person")
            self.assertIn(line["audit_id"], self.install.rows)
        # A safe call runs, so no request waits; a Reader may make no call.
        for group in (own, other):
            self.assertIn("pass", {x["result"] for x in group})
            self.assertNotIn("fail", {x["result"] for x in group})
        self.assertIn("person", {r["caller_kind"] for r in self.install.rows.values()})
        via = {r["via"] for r in self.install.requests.values()}
        self.assertEqual(via, {"console", "token"})
        # Every run is in the run's one tenant, with a work reference of this run.
        self.assertEqual({c[3] for c in self.console.calls}, {TENANT})
        self.assertTrue(all(c[2].startswith("policy-plan-e2e-") for c in self.console.calls))
        self.assertTrue(self.console.closed)

    def test_a_person_without_a_console_block_leaves_only_console_cells_not_covered(
        self,
    ) -> None:
        def no_console(data: dict[str, Any]) -> None:
            del data["logins"]["operator"]["console"]

        code, text, _, lines = self.run_runner(edit=no_console)
        self.assertEqual(code, 0, text)
        console = [x for x in lines if x["way"] == "console"]
        self.assertTrue(console)
        for line in console:
            self.assertEqual(
                (line["result"], line["note"]),
                ("not covered", "not covered: the login operator has no console block"),
            )
        explain = [x for x in lines if x["cell"].endswith(":person") and x["way"] == "explain"]
        self.assertIn("pass", {x["result"] for x in explain})
        self.assertNotIn("fail", {x["result"] for x in explain})
        self.assertNotIn("operator", {c[0] for c in self.console.calls})

    def test_without_playwright_the_console_lines_are_not_covered(self) -> None:
        data = json.loads(stand_in_text(self.install.url, str(self.cli)))
        stand_in = self.folder / "stand-in.yaml"
        stand_in.write_text(json.dumps(data), encoding="utf-8")
        out = self.folder / "results.jsonl"
        argv = ["--cases", str(self.cases), "--stand-in", str(stand_in), "--out", str(out)]
        missing = unittest.mock.patch.dict(sys.modules, {"playwright": None})
        with missing, contextlib.redirect_stdout(io.StringIO()) as stdout:
            code = runner_module.main(argv, env=stand_in_env())
        self.assertEqual(code, 0, stdout.getvalue())
        lines = [json.loads(x) for x in out.read_text().splitlines()]
        console = [x for x in lines if x["way"] == "console"]
        self.assertTrue(console)
        for line in console:
            self.assertEqual(
                (line["result"], line["note"]), ("not covered", runner_module.NO_PLAYWRIGHT)
            )

    def test_a_console_run_without_may_run_is_never_sent(self) -> None:
        def no_run(data: dict[str, Any]) -> None:
            del data["levels"]["caution"]["may_run"]

        code, text, _, lines = self.run_runner(edit=no_run)
        self.assertEqual(code, 0, text)
        line = next(
            x
            for x in lines
            if x["cell"] == "default_policy:caution:person" and x["way"] == "console"
        )
        self.assertEqual(line["result"], "not covered")
        self.assertIn("does not let demo.caution run", line["note"])
        self.assertNotIn("demo.caution", {c[1] for c in self.console.calls})
        self.assertTrue(self.console.calls)

    def test_a_console_stop_stops_the_run_writes_the_lines_and_cleans_up(self) -> None:
        self.console.stop = runner_module.ConsoleStopError(
            f"the console refused the tenant {TENANT} for the login operator"
        )
        self.console.stop_after = 1
        code, text, err, lines = self.run_runner()
        self.assertEqual(code, 1)
        self.assertIn(f"the run stopped: the console refused the tenant {TENANT}", err)
        # The line of the first run is written; no case starts after the stop.
        self.assertEqual(len(self.console.calls), 1)
        self.assertEqual(len([x for x in lines if x["way"] == "console"]), 1)
        self.assertFalse([x for x in lines if x["cell"].startswith("rule_table:")])
        # The run button was never clicked: no work reference stays open.
        self.assertNotIn("no clear answer", text)
        self.assertTrue(self.console.closed)
        for request in self.install.requests.values():
            self.assertEqual(request["status"], "rejected")

    def test_a_console_fault_fails_its_line_with_only_its_kind(self) -> None:
        self.console.error = "TimeoutError"
        code, text, _, lines = self.run_runner()
        self.assertEqual(code, 1)
        console = [x for x in lines if x["way"] == "console" and x["result"] == "fail"]
        self.assertTrue(console)
        self.assertIn("(TimeoutError)", console[0]["note"])
        # A run with no clear answer is looked up at the end, never rejected.
        self.assertIn("no clear answer", text)

    def _console_lines_fail_and_the_rest_runs(
        self, code: int, text: str, err: str, lines: list[dict[str, Any]], note: str
    ) -> None:
        self.assertEqual(code, 1, text)
        console = [x for x in lines if x["way"] == "console"]
        self.assertTrue(console)
        for line in console:
            self.assertEqual((line["result"], line["note"]), ("fail", note))
        self.assertIn("pass", {x["result"] for x in lines if x["way"] == "rest"})
        self.assertIn("pass", {x["result"] for x in lines if x["way"] == "mcp_call"})
        self.assertNotIn("Traceback", err)
        written = (self.folder / "results.jsonl").read_text()
        for output in (text, err, written):
            for password in PASSWORDS.values():
                self.assertNotIn(password, output)

    def test_a_debug_setting_of_the_browser_tool_fails_only_the_console_lines(self) -> None:
        load = unittest.mock.patch("importlib.import_module")
        setting = unittest.mock.patch.dict(os.environ, {"DEBUGP": "1"})
        with load as loaded, setting:
            result = self.run_runner(console_for=runner_module._console_for)
        loaded.assert_not_called()
        self._console_lines_fail_and_the_rest_runs(
            *result,
            "not run: the debug setting DEBUGP of the browser tool is on: the console way "
            "does not start, because the browser tool would print what it types",
        )

    def test_a_browser_that_cannot_start_fails_only_the_console_lines(self) -> None:
        def launch() -> None:
            raise OSError(f"no browser, {next(iter(PASSWORDS.values()))}")

        started = unittest.mock.Mock()
        started.chromium.launch.side_effect = launch
        api = unittest.mock.Mock()
        api.sync_playwright.return_value.start.return_value = started
        load = unittest.mock.patch("importlib.import_module", return_value=api)
        with load, unittest.mock.patch.dict(os.environ):
            for name in policy_plan_console.DEBUG_SETTINGS:
                os.environ.pop(name, None)
            result = self.run_runner(console_for=runner_module._console_for)
        self._console_lines_fail_and_the_rest_runs(
            *result, "not run: the browser did not start (OSError)"
        )
        started.stop.assert_called_once()

    def test_a_browser_that_cannot_close_still_writes_every_line(self) -> None:
        self.console.close_error = RuntimeError("closing")
        code, text, err, lines = self.run_runner()
        self.assertEqual(code, 0, text)
        self.assertIn("the browser did not close (RuntimeError)", err)
        self.assertTrue([x for x in lines if x["way"] == "console" and x["result"] == "pass"])

    def test_a_console_fault_before_the_run_click_leaves_no_open_call(self) -> None:
        self.console.stop = policy_plan_console.ConsoleNotSentError(
            "the console run was not sent (TimeoutError)"
        )
        code, text, _, lines = self.run_runner()
        self.assertEqual(code, 1)
        console = [x for x in lines if x["way"] == "console"]
        self.assertTrue(console)
        for line in console:
            self.assertEqual(
                (line["result"], line["note"]),
                ("fail", "not sent: the console run was not sent (TimeoutError)"),
            )
        self.assertNotIn("no clear answer", text)

    def test_a_console_stop_after_the_run_click_is_looked_up(self) -> None:
        self.console.stop = runner_module.ConsoleStopError("a redirect was refused", sent=True)
        code, text, err, _ = self.run_runner()
        self.assertEqual(code, 1)
        self.assertIn("the run stopped: a redirect was refused", err)
        self.assertIn("no clear answer", text)

    def test_no_console_user_name_or_password_reaches_any_output(self) -> None:
        self.install.wrong_rest_answer = ("caution", "service_agent")
        self.install.echo = " ".join(["echo of", *PASSWORDS.values(), *USERNAMES.values()])
        code, text, err, lines = self.run_runner()
        self.assertEqual(code, 1)
        written = (self.folder / "results.jsonl").read_text()
        for secret in [*PASSWORDS.values(), *USERNAMES.values()]:
            forms = {secret, json.dumps(secret)[1:-1], json.dumps(secret, ensure_ascii=False)[1:-1]}
            forms.add(repr(secret)[1:-1])
            for output in (text, err, written, json.dumps(lines, ensure_ascii=False)):
                for form in forms:
                    self.assertNotIn(form, output)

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
        self.assertTrue(any(x["result"] == "fail" for x in lines))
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
            if x["got"].get("reason") != "insufficient_role":
                self.assertEqual(x["result"], "fail", x)

    def test_a_failed_preview_at_the_start_fails_its_level(self) -> None:
        self.install.preview_fails = {"admin"}
        code, _, _, lines = self.run_runner()
        self.assertEqual(code, 1)
        level = [
            x
            for x in lines
            if x["cell"].startswith("default_policy:caution:")
            and x["note"] != runner_module.EXPLAIN_PARAMS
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

    def test_a_call_with_no_answer_is_looked_up_never_rejected_and_left(self) -> None:
        self.install.no_reply = ("dangerous", "service_agent")
        code, text, _, lines = self.run_runner()
        self.assertEqual(code, 1)
        line = next(
            x
            for x in lines
            if x["cell"] == "default_policy:dangerous:service_agent" and x["way"] == "rest"
        )
        self.assertEqual(line["result"], "fail")
        # Its request came from no answer of the run: the run does not reject it.
        unanswered = [
            r
            for r in self.install.requests.values()
            if r["login"] == "agent" and r["level"] == "dangerous" and r["status"] == "pending"
        ]
        self.assertEqual(len(unanswered), 1)
        left = [x for x in text.splitlines() if x.startswith("[left]") and "login agent" in x]
        self.assertEqual(len(left), 1, text)
        self.assertIn(f"check by hand: request {unanswered[0]['id']}", left[0])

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
            if x["cell"].startswith("default_policy:caution:")
            and x["note"] != runner_module.EXPLAIN_PARAMS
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
        self.install.mcp_preview_status = "rate_limited"
        self.install.preview_status = {"demo.rule.read": "error"}
        code, _, _, lines = self.run_runner()
        self.assertEqual(code, 1)
        mcp = [
            x for x in lines if x["way"] == "mcp_preview" and x["note"] != runner_module.COVER_TASK
        ]
        self.assertTrue(mcp and all(x["result"] == "fail" for x in mcp))
        rule = next(x for x in lines if x["cell"] == "rule_table:read")
        self.assertEqual(rule["result"], "fail")
        self.assertIn("status error", rule["note"])

    def test_a_found_request_without_an_id_gives_a_left_line(self) -> None:
        self.install.no_reply = ("dangerous", "service_agent")
        self.install.lookup_without_id = True
        code, text, _, _ = self.run_runner()
        self.assertEqual(code, 1)
        left = [x for x in text.splitlines() if x.startswith("[left]") and "login agent" in x]
        self.assertEqual(len(left), 1, text)
        self.assertIn("shows no id", left[0])
        self.assertIn("work reference policy-plan-e2e-", left[0])

    def test_a_missing_console_block_is_decided_before_any_setup_result(self) -> None:
        def no_console(data: dict[str, Any]) -> None:
            del data["logins"]["operator"]["console"]

        self.install.preview_fails = {"admin"}
        _, _, _, lines = self.run_runner(edit=no_console)
        console = [x for x in lines if x["way"] == "console"]
        self.assertTrue(console)
        for line in console:
            self.assertEqual(line["result"], "not covered")
            self.assertIn("has no console block", line["note"])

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

        with unittest.mock.patch.object(runner_module.Install, "mcp", crash):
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

        with unittest.mock.patch.object(runner_module.Runner, "_case_rule_table", crash):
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
        self.assertIn("logins (entry 1).token_env: the variable it names is not set", err)
        self.assertNotIn("PPE_NOT_SET", err)
        self.assertEqual(self.install.log, [])

    # --- round one of the review ---------------------------------------------

    def _cases_with(self, edit: Any) -> None:
        data = json.loads(self.cases.read_text(encoding="utf-8"))
        edit(data)
        self.cases.write_text(json.dumps(data), encoding="utf-8")

    def test_a_request_id_of_another_work_ref_is_never_rejected(self) -> None:
        # A request that is not this run's: someone else's, still waiting.
        other = str(uuid.uuid4())
        self.install.requests[other] = {
            "id": other,
            "status": "pending",
            "level": "dangerous",
            "login": "operator",
            "via": "token",
            "column": "personal_agent",
            "work_ref": "someone-else",
        }
        self.install.call_gives_request = other
        code, text, _, _ = self.run_runner()
        self.assertEqual(code, 1)
        self.assertEqual(self.install.requests[other]["status"], "pending")
        self.assertIn("requests of this run rejected at the end: 0", text)
        left = [x for x in text.splitlines() if x.startswith("[left]")]
        self.assertTrue(any(f"request {other}" in x and "not rejected" in x for x in left), text)

    def test_an_empty_lookup_after_no_answer_is_a_left_line(self) -> None:
        self.install.no_reply = ("dangerous", "service_agent")
        self.install.lookup_empty = True
        code, text, _, _ = self.run_runner()
        self.assertEqual(code, 1)
        left = [x for x in text.splitlines() if x.startswith("[left]") and "login agent" in x]
        self.assertEqual(len(left), 1, text)
        self.assertIn("no request found yet, one may still be made", left[0])

    def test_a_reject_answer_that_does_not_confirm_is_a_left_line(self) -> None:
        self.install.reject_answer = (200, {})
        code, text, _, _ = self.run_runner()
        self.assertEqual(code, 1)
        self.assertIn("requests of this run rejected at the end: 0", text)
        left = [x for x in text.splitlines() if x.startswith("[left]")]
        self.assertEqual(len(left), len(self.install.requests), text)
        self.assertIn("does not confirm the reject", left[0])

    def test_a_reject_that_a_read_does_not_confirm_is_a_left_line(self) -> None:
        self.install.reject_does_nothing = True
        code, text, _, _ = self.run_runner()
        self.assertEqual(code, 1)
        self.assertIn("requests of this run rejected at the end: 0", text)
        left = [x for x in text.splitlines() if x.startswith("[left]")]
        self.assertEqual(len(left), len(self.install.requests), text)
        self.assertIn("does not show it rejected (HTTP 200, status pending)", left[0])

    def test_a_failed_command_line_gives_its_exit_code_and_one_sentence(self) -> None:
        marker = "-".join(("made", "up", "marker", uuid.uuid4().hex))
        cli = self.folder / "meho-broken"
        cli.write_text(
            f"#!{sys.executable}\nimport sys\nsys.stderr.write({marker!r})\nsys.exit(3)\n",
            encoding="utf-8",
        )
        cli.chmod(0o755)

        def broken(data: dict[str, Any]) -> None:
            data["cli"] = str(cli)

        code, text, err, lines = self.run_runner(edit=broken)
        self.assertEqual(code, 1)
        explain = [x for x in lines if x["way"] == "explain" and x["result"] == "fail"]
        self.assertTrue(explain)
        for line in explain:
            self.assertIn("the meho command line ended with an error (exit code 3)", line["note"])
        written = (self.folder / "results.jsonl").read_text()
        self.assertNotIn(marker, text + err + written)

    def test_a_yaml_error_does_not_repeat_the_line(self) -> None:
        marker = "-".join(("made", "up", "marker", uuid.uuid4().hex))
        path = self.folder / "broken.yaml"
        path.write_text(f"install: [{marker}\n", encoding="utf-8")
        with self.assertRaises(StandInError) as caught:
            load_stand_in(path, {}, Hider(), list(PLAN["levels"]), [])
        self.assertNotIn(marker, str(caught.exception))
        self.assertIn("the stand-in file cannot be used", str(caught.exception))

    def test_an_error_code_that_meho_does_not_define_is_not_written(self) -> None:
        odd = "made_up_" + "".join(chr(ord("a") + int(c, 16) % 26) for c in uuid.uuid4().hex)
        self.install.wrong_rest_answer = ("caution", "service_agent")
        self.install.override = {"call": {"extras": {"error_code": odd}}}
        code, text, err, lines = self.run_runner()
        self.assertEqual(code, 1)
        written = (self.folder / "results.jsonl").read_text()
        self.assertNotIn(odd, text + err + written)
        failed = [x for x in lines if x["result"] == "fail" and x["way"] == "rest"]
        self.assertTrue(any("(str of length" in x["note"] for x in failed), failed)

    def test_the_relation_is_checked_only_where_the_stand_in_file_states_it(self) -> None:
        code, text, _, lines = self.run_runner()
        self.assertEqual(code, 0, text)
        unknown = [
            x
            for x in lines
            if x["cell"].endswith(":unknown_requester") and x["result"] != "not covered"
        ]
        self.assertTrue(unknown)
        self.assertTrue(all(x["result"] == "pass" for x in unknown), unknown)
        operator = next(
            x for x in unknown if x["cell"] == "approve:Operator:caution:unknown_requester"
        )
        self.assertEqual(operator["got"]["may_approve"], False)

        def no_requesters(data: dict[str, Any]) -> None:
            del data["requesters"]

        code, text, _, lines = self.run_runner(edit=no_requesters)
        self.assertEqual(code, 0, text)
        stated = [x for x in lines if x["cell"].endswith((":any_agent", ":unknown_requester"))]
        self.assertTrue(stated)
        for line in stated:
            self.assertEqual(line["result"], "not covered")
            self.assertIn("names no login for requesters.", line["note"])

    def test_a_request_that_says_otherwise_than_the_stand_in_file_fails(self) -> None:
        self.install.people_behind_known = {"agent": False, "lone": False}
        code, _, _, lines = self.run_runner()
        self.assertEqual(code, 1)
        any_agent = [
            x for x in lines if x["cell"].endswith(":any_agent") and x["result"] != "not covered"
        ]
        self.assertTrue(any_agent)
        for line in any_agent:
            if line["got"].get("reason") != "insufficient_role":
                self.assertEqual(line["result"], "fail", line)
                self.assertIn("people_behind_known: false", line["note"])

    def test_only_insufficient_role_passes_a_may_not_approve_check(self) -> None:
        self.install.reader_403_detail = "tenant_not_member"
        code, _, _, lines = self.run_runner()
        self.assertEqual(code, 1)
        reader = [
            x
            for x in lines
            if x["cell"].startswith("approve:Reader:") and x["result"] != "not covered"
        ]
        self.assertTrue(reader)
        for line in reader:
            self.assertEqual(line["result"], "fail", line)
            self.assertIn("HTTP 403 tenant_not_member", line["note"])

    def test_a_failed_audit_lookup_keeps_the_calls_audit_id_and_fails(self) -> None:
        self.install.audit_show_code = 503
        code, _, _, lines = self.run_runner()
        self.assertEqual(code, 1)
        calls = [
            x for x in lines if x["way"] in ("rest", "mcp_call") and x["result"] != "not covered"
        ]
        self.assertTrue(calls)
        for line in calls:
            self.assertEqual(line["result"], "fail", line)
            self.assertIn(line["audit_id"], self.install.rows)
            self.assertIn("the audit row could not be read (HTTP 503)", line["note"])

    def test_an_unavailable_preview_is_good_where_the_plan_allows_it(self) -> None:
        self.install.preview_status = {"demo.safe": "unavailable"}
        code, text, _, lines = self.run_runner()
        self.assertEqual(code, 0, text)
        safe = [
            x
            for x in lines
            if x["cell"] == "default_policy:safe:service_agent" and x["way"] in ("rest", "explain")
        ]
        self.assertEqual({x["result"] for x in safe}, {"pass"}, safe)

    def test_an_unavailable_preview_fails_where_the_plan_asks_for_a_preview(self) -> None:
        self.install.preview_status = {"demo.safe": "unavailable"}

        def preview_needed(data: dict[str, Any]) -> None:
            data["preview_may_be_unavailable"]["safe"] = False

        self._cases_with(preview_needed)
        code, _, _, lines = self.run_runner()
        self.assertEqual(code, 1)
        safe = [
            x
            for x in lines
            if x["cell"] == "default_policy:safe:service_agent" and x["way"] == "rest"
        ]
        self.assertEqual([x["result"] for x in safe], ["fail"])
        self.assertIn("status unavailable", safe[0]["note"])

    def test_an_explain_line_of_an_operation_with_params_is_not_covered(self) -> None:
        code, text, _, lines = self.run_runner()
        self.assertEqual(code, 0, text)
        explain = [x for x in lines if x["way"] == "explain"]
        with_params = [
            x
            for x in explain
            if ":safe:" not in x["cell"] and x["note"] != runner_module.COVER_TASK
        ]
        self.assertTrue(with_params)
        for line in with_params:
            self.assertEqual(
                (line["result"], line["note"]), ("not covered", runner_module.EXPLAIN_PARAMS)
            )
        safe = [x for x in explain if x["cell"].startswith("default_policy:safe:")]
        self.assertTrue(safe)
        self.assertEqual({x["result"] for x in safe}, {"pass"})
        self.assertEqual(
            runner_module.EXPLAIN_PARAMS,
            "not covered: meho policy explain cannot send the call's parameters",
        )

    def test_the_cases_say_where_a_preview_may_be_unavailable(self) -> None:
        cases = cases_module.generate(PLAN)
        self.assertEqual(set(cases["preview_may_be_unavailable"]), set(PLAN["levels"]))
        plan = copy.deepcopy(PLAN)
        next(r for r in plan["default_policy"] if r["level"] == "destructive")["preview"] = True
        found = cases_module.generate(plan)["preview_may_be_unavailable"]
        self.assertIs(found["destructive"], False)
        self.assertIs(found["safe"], PLAN["default_policy"][0].get("preview") is not True)

    # --- round two of the review ---------------------------------------------

    def test_a_marker_in_any_place_of_the_stand_in_file_reaches_no_output(self) -> None:
        marker = "mk" + uuid.uuid4().hex
        base = "install: https://meho.example.test\nadmin: a\n"
        login = "  a: {kind: person, role: Admin, token_env: PPE_T}\n"
        files = {
            # A parse error, with the marker as a value and as a key.
            "parse error, value": ("ParserError", f"install: [{marker}\n"),
            "parse error, key": ("ParserError", f"{marker}: [\n"),
            # A tag the parser does not know.
            "tag": ("ConstructorError", f"install: !{marker} x\n"),
            # A value-conversion error.
            "conversion": (
                "ValueError",
                f"{base}logins:\n{login}levels:\n  safe:\n    params: {{n: !!int {marker}}}\n",
            ),
            # Schema errors: a login name, a key, a variable name, values.
            "login name": (
                "StandInError",
                f"{base}logins:\n  {marker}: {{kind: bogus, role: Admin, token_env: PPE_T}}\n",
            ),
            "key": ("StandInError", f"{base}logins:\n{login}callers:\n  {marker}: a\n"),
            "level key": (
                "StandInError",
                f"{base}logins:\n{login}levels:\n  {marker}: {{connector: c, op_id: o}}\n",
            ),
            "variable name": (
                "StandInError",
                f"{base}logins:\n  a: {{kind: person, role: Admin, token_env: {marker}}}\n",
            ),
            "value of a login": (
                "StandInError",
                f"{base}logins:\n{login}callers:\n  person: {marker}\n",
            ),
            "value of a kind": (
                "StandInError",
                f"{base}logins:\n  a: {{kind: {marker}, role: Admin, token_env: PPE_T}}\n",
            ),
            "value of the address": (
                "StandInError",
                f"install: {marker}\nadmin: a\nlogins:\n{login}",
            ),
        }
        env = {"PPE_T": "-".join(("made", "up", uuid.uuid4().hex))}
        for place, (kind, text) in files.items():
            with self.subTest(place=place):
                stand_in = self.folder / "stand-in.yaml"
                stand_in.write_text(text, encoding="utf-8")
                out = self.folder / "results.jsonl"
                out.unlink(missing_ok=True)
                argv = ["--cases", str(self.cases), "--stand-in", str(stand_in), "--out", str(out)]
                stdout, stderr = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                    code = runner_module.main(argv, env=env)
                self.assertEqual(code, 2)
                written = out.read_text() if out.exists() else ""
                self.assertNotIn(marker, stdout.getvalue() + stderr.getvalue() + written)
                self.assertIn("the stand-in file cannot be used", stderr.getvalue())
                self.assertIn(f"({kind}", stderr.getvalue())
        self.assertEqual(self.install.log, [])

    def test_a_stand_in_fault_names_its_place_by_position(self) -> None:
        path = self.folder / "stand-in.yaml"
        path.write_text(
            "install: https://meho.example.test\nadmin: a\nlogins:\n"
            "  a: {kind: person, role: Admin, token_env: PPE_T}\n"
            "  b: {kind: person, role: Admin, token_env: PPE_T}\n"
            "  c: {kind: bogus, role: Admin, token_env: PPE_T}\n",
            encoding="utf-8",
        )
        with self.assertRaises(StandInError) as caught:
            load_stand_in(path, {"PPE_T": "x"}, Hider(), list(PLAN["levels"]), [])
        self.assertIn("logins (entry 3).kind: one of", str(caught.exception))
        path.write_text("install: [x\n\n  y: [\n", encoding="utf-8")
        with self.assertRaises(StandInError) as caught:
            load_stand_in(path, {}, Hider(), list(PLAN["levels"]), [])
        self.assertRegex(str(caught.exception), r"\(\w+Error, line \d+\)$")

    def test_a_failed_call_that_names_its_saved_request_is_rejected_at_the_end(self) -> None:
        self.install.audit_commit_failed = ("dangerous", "agent")
        code, text, _, lines = self.run_runner()
        self.assertEqual(code, 1)
        failed = [
            x
            for x in lines
            if x["cell"] == "default_policy:dangerous:service_agent" and x["way"] == "rest"
        ]
        self.assertEqual([x["result"] for x in failed], ["fail"])
        self.assertIn("status error", failed[0]["note"])
        saved = [
            r
            for r in self.install.requests.values()
            if r["login"] == "agent" and r["level"] == "dangerous"
        ]
        self.assertTrue(saved)
        for request in saved:
            self.assertEqual(request["status"], "rejected")
        self.assertIn("may still wait: 0", text)
        self.assertNotIn("[left]", text)

    def test_a_line_that_can_never_be_tested_is_not_covered_whatever_follows(self) -> None:
        # Every setup preview fails; caution has params; dangerous has no may_run.
        self.install.preview_fails = {"admin"}

        def no_run(data: dict[str, Any]) -> None:
            del data["levels"]["dangerous"]["may_run"]

        code, _, _, lines = self.run_runner(edit=no_run)
        self.assertEqual(code, 1)
        explain = [
            x
            for x in lines
            if x["cell"].startswith("default_policy:caution:") and x["way"] == "explain"
        ]
        self.assertTrue(explain)
        for line in explain:
            self.assertEqual(
                (line["result"], line["note"]), ("not covered", runner_module.EXPLAIN_PARAMS)
            )
        calls = [
            x
            for x in lines
            if x["cell"].startswith("default_policy:dangerous:")
            and x["way"] in ("rest", "mcp_call")
        ]
        self.assertTrue(calls)
        approve = [x for x in lines if x["cell"].startswith("approve:Admin:dangerous:")]
        self.assertTrue(approve)
        for line in calls + approve:
            self.assertEqual(line["result"], "not covered", line)
            self.assertIn("does not let demo.dangerous run", line["note"])
        # A line that can be tested keeps its failure.
        caution = [
            x
            for x in lines
            if x["cell"] == "default_policy:caution:service_agent" and x["way"] == "rest"
        ]
        self.assertEqual([x["result"] for x in caution], ["fail"])

    def test_explain_without_a_command_line_is_not_covered_whatever_follows(self) -> None:
        self.install.preview_fails = {"admin"}

        def no_cli(data: dict[str, Any]) -> None:
            del data["cli"]

        _, _, _, lines = self.run_runner(edit=no_cli)
        explain = [
            x
            for x in lines
            if x["way"] == "explain" and x["cell"].startswith("default_policy:safe:")
        ]
        self.assertTrue(explain)
        for line in explain:
            self.assertEqual(line["result"], "not covered", line)
            self.assertIn("names no meho command line", line["note"])


if __name__ == "__main__":
    unittest.main()


#: The paths of the calls that make a case. None of them may follow a failed renewal.
_CASE_PATHS = (
    "/api/v1/operations/preview",
    "/api/v1/operations/call",
    "/mcp",
    "/api/v1/policy/explain",
)


class RenewalTest(unittest.TestCase):
    """A login with a refresh token renews its token during a long run."""

    setUp = RunnerTest.setUp
    run_runner = RunnerTest.run_runner

    def renewing_run(self) -> tuple[int, str, str, list[dict[str, Any]]]:
        return self.run_runner(edit=with_renewal(self.install.url))

    def test_a_run_longer_than_the_token_life_passes_with_renewals(self) -> None:
        # Each token ends after 20 calls: the run is much longer than that.
        self.install.token_uses = 20
        code, text, _, lines = self.renewing_run()
        self.assertEqual(code, 0, text)
        self.assertFalse([x for x in lines if x["result"] == "fail"])
        self.assertGreater(self.install.unauthorized, 0)
        # One renewal at the first use of each login, and more after a token ended.
        self.assertGreater(len(self.install.renewals), len(LOGINS))

    def test_the_same_run_without_a_refresh_token_fails(self) -> None:
        self.install.token_uses = 20
        code, text, _, _ = self.run_runner()
        self.assertEqual(code, 1, text)
        self.assertEqual(self.install.renewals, [])

    def test_it_renews_before_the_token_ends(self) -> None:
        # A clock that moves one second at each look: a token lives 16 seconds.
        ticks = iter(range(10**9))
        self.install.expires_in = 16
        self.install.token_uses = 30
        with unittest.mock.patch("policy_plan_install._now", lambda: float(next(ticks))):
            code, text, _, _ = self.renewing_run()
        self.assertEqual(code, 0, text)
        self.assertEqual(self.install.unauthorized, 0)
        self.assertGreater(len(self.install.renewals), len(LOGINS))

    def test_after_renewals_the_cleanup_renews_first_and_rejects_every_request(self) -> None:
        self.install.token_uses = 20
        code, text, _, _ = self.renewing_run()
        self.assertEqual(code, 0, text)
        self.assertTrue(self.install.requests)
        for request in self.install.requests.values():
            self.assertEqual(request["status"], "rejected")
        self.assertIn(f"rejected at the end: {len(self.install.requests)}; may still wait: 0", text)
        paths = [x["path"] for x in self.install.log]
        first_reject = next(i for i, path in enumerate(paths) if path.endswith("/reject"))
        before = self.install.log[first_reject - 1]
        self.assertEqual((before["path"], before.get("renewed")), (TOKEN_PATH, "admin"))

    def test_a_failed_renewal_stops_the_cases_and_still_tries_the_cleanup(self) -> None:
        self.install.token_uses = 20
        self.install.fail_renewals_after = 8
        code, text, err, lines = self.renewing_run()
        self.assertEqual(code, 1, text)
        self.assertIn("could not be renewed (HTTP 400)", err)
        self.assertTrue(lines)
        self.assertEqual(len(self.install.renewals), 8)
        paths = [x["path"] for x in self.install.log]
        # The ninth renewal is the first that fails: in the middle of the cases.
        first_failed = [i for i, path in enumerate(paths) if path == TOKEN_PATH][8]
        after = paths[first_failed + 1 :]
        self.assertFalse([path for path in after if path in _CASE_PATHS], after)
        # The cleanup still tried: the admin's renewal and a reject came after it.
        self.assertTrue([path for path in after if path.endswith("/reject")])
        waiting = [r for r in self.install.requests.values() if r["status"] == "pending"]
        self.assertTrue(waiting)
        left = "\n".join(x for x in text.splitlines() if x.startswith("[left]"))
        for request in waiting:
            self.assertTrue(request["id"] in left or request["work_ref"] in left, request)

    def test_no_token_or_refresh_token_reaches_any_output(self) -> None:
        for fail_after in (None, 8):
            with self.subTest(fail_after=fail_after):
                self.install.token_uses = 20
                self.install.fail_renewals_after = fail_after
                self.install.all_expired = False
                code, text, err, _ = self.renewing_run()
                self.assertEqual(code, 0 if fail_after is None else 1, text)
                written = (self.folder / "results.jsonl").read_text()
                secrets = [*TOKENS.values(), *REFRESH.values(), *self.install.issued]
                secrets += self.install.given_refresh
                self.assertGreater(len(secrets), len(TOKENS) + len(REFRESH))
                for secret in secrets:
                    for output in (text, err, written):
                        self.assertNotIn(secret, output)
        # The refresh token goes in the body of the request, never in its address.
        self.assertEqual(set(self.install.token_paths), {TOKEN_PATH})

    def test_a_refresh_token_needs_the_token_address_and_a_safe_address(self) -> None:
        def no_renew(data: dict[str, Any]) -> None:
            with_renewal(self.install.url)(data)
            del data["renew"]

        code, _, err, _ = self.run_runner(edit=no_renew)
        self.assertEqual(code, 2)
        self.assertIn("refresh_token_env: needs renew (token_url and client_id)", err)

        def plain_http(data: dict[str, Any]) -> None:
            with_renewal(self.install.url)(data)
            data["renew"]["token_url"] = "http://sso.example.test/token"

        code, _, err, _ = self.run_runner(edit=plain_http)
        self.assertEqual(code, 2)
        self.assertIn("renew.token_url: must be https://", err)
        self.assertEqual(self.install.log, [])

    def test_the_token_address_is_used_as_written(self) -> None:
        def with_slash(data: dict[str, Any]) -> None:
            with_renewal(self.install.url)(data)
            data["renew"]["token_url"] += "/"

        code, text, _, _ = self.run_runner(edit=with_slash)
        self.assertEqual(code, 0, text)
        self.assertEqual(set(self.install.token_paths), {TOKEN_PATH + "/"})

    def test_a_broken_answer_at_the_cleanup_renewal_still_rejects_and_fails_the_run(self) -> None:
        # Each login renews once, at its first use. The clean-up's renewal of the
        # admin's token then gets an HTTP 503 whose body breaks off.
        self.install.broken_renewals_after = len(LOGINS)
        code, text, err, _ = self.renewing_run()
        self.assertEqual(len(self.install.renewals), len(LOGINS))
        self.assertEqual(self.install.token_paths.count(TOKEN_PATH), len(LOGINS) + 1)
        self.assertTrue(self.install.requests)
        for request in self.install.requests.values():
            self.assertEqual(request["status"], "rejected")
        self.assertIn(f"rejected at the end: {len(self.install.requests)}; may still wait: 0", text)
        self.assertNotIn("[left]", text)
        # Every request is rejected, but the failed renewal still fails the run.
        self.assertEqual(code, 1, text)
        self.assertIn(
            "the clean-up could not renew a token: "
            "the token of the login admin could not be renewed (HTTP 503)",
            err,
        )

    def test_a_failed_cleanup_renewal_still_rejects_with_the_token_in_hand(self) -> None:
        # Each token lives 300 seconds. At the clean-up it is 151 seconds old, so its
        # renewal is due, but it still works. The token address answers HTTP 503.
        clock = [0.0]
        self.install.expires_in = 300
        real_reject_all = runner_module.Runner.reject_all
        fake = self.install

        def reject_all(runner: Any) -> None:
            clock[0] = 151.0
            fake.token_answer = (503, {"error": "temporarily_unavailable"})
            real_reject_all(runner)

        with (
            unittest.mock.patch("policy_plan_install._now", lambda: clock[0]),
            unittest.mock.patch.object(runner_module.Runner, "reject_all", reject_all),
        ):
            code, text, err, _ = self.renewing_run()
        self.assertEqual(len(self.install.renewals), len(LOGINS))
        self.assertTrue(self.install.requests)
        for request in self.install.requests.values():
            self.assertEqual(request["status"], "rejected")
        self.assertIn(f"rejected at the end: {len(self.install.requests)}; may still wait: 0", text)
        self.assertNotIn("[left]", text)
        self.assertEqual(code, 1, text)
        self.assertIn("could not be renewed (HTTP 503)", err)

    def test_a_later_failed_renewal_in_the_cleanup_still_rejects_with_the_token_in_hand(
        self,
    ) -> None:
        # Each token lives 300 seconds. The clean-up's first renewal works. Then the
        # next renewal falls due, the token address answers HTTP 503, and the token
        # in hand still works.
        clock = [0.0]
        self.install.expires_in = 300
        real_reject = runner_module.Runner._reject
        fake = self.install

        def reject(runner: Any, request: str, name: str) -> None:
            clock[0] = 400.0
            fake.token_answer = (503, {"error": "temporarily_unavailable"})
            real_reject(runner, request, name)

        with (
            unittest.mock.patch("policy_plan_install._now", lambda: clock[0]),
            unittest.mock.patch.object(runner_module.Runner, "_reject", reject),
        ):
            code, text, err, _ = self.renewing_run()
        # One renewal per login at its first use, and the clean-up's first renewal.
        self.assertEqual(self.install.renewals[-1], "admin")
        self.assertEqual(len(self.install.renewals), len(LOGINS) + 1)
        self.assertTrue(self.install.requests)
        for request in self.install.requests.values():
            self.assertEqual(request["status"], "rejected")
        self.assertIn(f"rejected at the end: {len(self.install.requests)}; may still wait: 0", text)
        self.assertNotIn("[left]", text)
        self.assertEqual(code, 1, text)
        self.assertIn(
            "the clean-up could not renew a token: "
            "the token of the login admin could not be renewed (HTTP 503)",
            err,
        )

    def test_a_reject_with_http_401_and_a_broken_body_renews_and_retries_once(self) -> None:
        self.install.broken_reject_401_once = True
        code, text, _, _ = self.renewing_run()
        self.assertEqual(code, 0, text)
        # One renewal per login at its first use, the clean-up's renewal, and one after the 401.
        self.assertEqual(self.install.token_paths.count(TOKEN_PATH), len(LOGINS) + 2)
        self.assertEqual(self.install.renewals[-2:], ["admin", "admin"])
        paths = [x["path"] for x in self.install.log]
        rejects = [path for path in paths if path.endswith("/reject")]
        self.assertEqual(len(rejects), len(self.install.requests) + 1)
        self.assertEqual(rejects[0], rejects[1])
        for request in self.install.requests.values():
            self.assertEqual(request["status"], "rejected")
        self.assertIn(f"rejected at the end: {len(self.install.requests)}; may still wait: 0", text)

    def test_a_renewal_that_fails_before_a_call_leaves_no_work_reference_open(self) -> None:
        real_rest = runner_module.Install.rest
        fake = self.install

        def rest(install: Install, method: str, path: str, token: Any, *args: Any) -> Any:
            if path == "/api/v1/operations/call":
                # The token is due for renewal now, and the token address refuses it.
                fake.fail_renewals_after = 0
                token._renew_at = 0.0
            return real_rest(install, method, path, token, *args)

        with unittest.mock.patch.object(runner_module.Install, "rest", rest):
            code, text, err, _ = self.renewing_run()
        self.assertEqual(code, 1, text)
        self.assertIn("could not be renewed (HTTP 400)", err)
        paths = [x["path"] for x in self.install.log]
        self.assertNotIn("/api/v1/operations/call", paths)
        # The call was never sent: the clean-up looks for no request of it.
        self.assertNotIn("work reference", text)


class KeyTest(unittest.TestCase):
    def test_a_renewed_token_and_refresh_token_are_hidden_at_once(self) -> None:
        with FakeInstall() as install:
            hider = Hider()
            renewal = Renewal(install.url + TOKEN_PATH, CLIENT_ID)
            key = Key("admin", TOKENS["admin"], hider, REFRESH["admin"], renewal)
            token = key.token()
            self.assertIn(token, install.issued)
            self.assertEqual(hider(f"{token} {install.given_refresh[0]}"), "*** ***")
            self.assertEqual(key.renewals, 1)

    def test_a_key_without_a_refresh_token_never_renews(self) -> None:
        key = Key("admin", TOKENS["admin"], Hider())
        self.assertEqual(key.token(), TOKENS["admin"])
        self.assertFalse(key.can_renew)
        with self.assertRaises(RenewalError):
            key.renew()

    def test_an_answer_with_no_token_is_a_failed_renewal(self) -> None:
        with FakeInstall() as install:
            renewal = Renewal(install.url + TOKEN_PATH, CLIENT_ID)
            for answer, code in (
                ((200, {"token_type": "Bearer"}), 200),
                ((200, {"access_token": ""}), 200),
                ((200, ["not", "an", "object"]), 200),
                ((503, {"error": "temporarily_unavailable"}), 503),
            ):
                install.token_answer = answer
                hider = Hider()
                key = Key("admin", TOKENS["admin"], hider, REFRESH["admin"], renewal)
                with self.assertRaisesRegex(RenewalError, rf"could not be renewed \(HTTP {code}\)"):
                    key.token()
                self.assertEqual(key.renewals, 0)
        with FakeInstall() as install:
            install.broken_renewals_after = 0
            broken = Renewal(install.url + TOKEN_PATH, CLIENT_ID)
            key = Key("admin", TOKENS["admin"], Hider(), REFRESH["admin"], broken)
            # An HTTP 503 whose body breaks off keeps its HTTP code.
            with self.assertRaisesRegex(RenewalError, r"could not be renewed \(HTTP 503\)"):
                key.token()
        # No answer at all: nothing listens on that address any more.
        key = Key("admin", TOKENS["admin"], Hider(), REFRESH["admin"], renewal)
        with self.assertRaisesRegex(RenewalError, r"could not be renewed \(HTTP 0\)"):
            key.token()
