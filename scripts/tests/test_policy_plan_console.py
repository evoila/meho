# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests for the web-console path (``--console-plan`` / ``--console-done``, #7715)."""

from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "acceptance"))

import policy_plan_cases as cases_module
import policy_plan_console as console_module
import policy_plan_e2e as runner_module
from policy_plan_e2e_fixture import (
    FakeInstall,
    LEVEL_OPS,
    LOGINS,
    MISSING_OPS,
    SECRET,
    stand_in_env,
    stand_in_text,
    write_cli,
)
from policy_plan_install import Hider
from policy_plan_standin import load_stand_in


def _make_cases_file(folder: Path) -> tuple[Path, dict[str, Any]]:
    cases = cases_module.generate(cases_module.load_plan(cases_module.PLAN))
    path = folder / "cases.json"
    path.write_text(json.dumps(cases), encoding="utf-8")
    return path, cases


def _make_stand_in_file(
    folder: Path,
    url: str,
    cli: str | None = None,
    edit: Any = None,
) -> Path:
    data = json.loads(stand_in_text(url, cli))
    data["requesters"]["other_person"] = "admin"
    if edit is not None:
        edit(data)
    path = folder / "stand-in.yaml"
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return path


def _execute_console_plan(fake: FakeInstall, plan: dict[str, Any]) -> dict[str, Any]:
    """Simulate the external test kit executing every call in *plan* through the web console."""
    done: list[dict[str, Any]] = []
    for call in plan["calls"]:
        body: dict[str, Any] = {
            "connector_id": call["connector"],
            "op_id": call["op_id"],
            "params": call.get("params", {}),
        }
        if call.get("target"):
            body["target_name"] = call["target"]
        fake.call(body, call["login"], call["work_ref"], "person", "console")
        done.append(
            {
                "work_ref": call["work_ref"],
                "login": call["login"],
                "connector": call["connector"],
                "op_id": call["op_id"],
                "target": call.get("target"),
                "params": call.get("params", {}),
            }
        )
    return {"run_ref": plan["run_ref"], "done": done}


def _run_cli(
    argv: list[str], env: dict[str, str]
) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        code = runner_module.main(argv, env=env)
    return code, stdout.getvalue(), stderr.getvalue()


class TestConsolePlanAndDoneParsing(unittest.TestCase):
    """Offline tests for ``--console-plan`` generation and ``load_console_done`` validation."""

    def test_console_plan_filters_may_run_and_skips_runs_at_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            cases_path, cases = _make_cases_file(folder)

            def disable_safe(data: dict[str, Any]) -> None:
                data["levels"]["safe"]["may_run"] = False

            stand_in_path = _make_stand_in_file(folder, "http://127.0.0.1:1", edit=disable_safe)
            plan_path = folder / "console-plan.json"
            code, out, err = _run_cli(
                [
                    "--cases",
                    str(cases_path),
                    "--stand-in",
                    str(stand_in_path),
                    "--console-plan",
                    str(plan_path),
                ],
                stand_in_env(),
            )
            self.assertEqual(code, 0, err)
            self.assertEqual(out, "")
            plan = json.loads(plan_path.read_text(encoding="utf-8"))
            self.assertRegex(plan["run_ref"], r"^policy-plan-e2e-[0-9a-f]{8}$")
            calls = plan["calls"]
            self.assertTrue(calls)
            # Safe op had may_run: false -> never emitted.
            op_ids = {c["op_id"] for c in calls}
            self.assertNotIn(LEVEL_OPS["safe"], op_ids)
            # Caution, dangerous, destructive and missing_attribute ops ARE emitted.
            self.assertIn(LEVEL_OPS["caution"], op_ids)
            self.assertIn(LEVEL_OPS["dangerous"], op_ids)
            self.assertIn(LEVEL_OPS["destructive"], op_ids)
            for op_id in MISSING_OPS.values():
                self.assertIn(op_id, op_ids)
            # No approve cell whose request runs_at_once (e.g. caution/safe own/other_person) appears.
            all_cells = {cell for c in calls for cell in c["cells"]}
            for case in cases["cases"]:
                if case["table"] == "approve" and case["expect"].get("request", "waits") != "waits":
                    self.assertNotIn(case["id"], all_cells)
            # Every work_ref matches strict run_ref:console:<n> format and is unique.
            refs = [c["work_ref"] for c in calls]
            self.assertEqual(len(refs), len(set(refs)))
            for idx, ref in enumerate(refs, start=1):
                self.assertEqual(ref, f"{plan['run_ref']}:console:{idx}")
            # Secret never appears in the plan file.
            self.assertNotIn(SECRET, plan_path.read_text(encoding="utf-8"))

    def test_console_plan_and_done_together_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            cases_path, _ = _make_cases_file(folder)
            stand_in_path = _make_stand_in_file(folder, "http://127.0.0.1:1")
            code, _, err = _run_cli(
                [
                    "--cases",
                    str(cases_path),
                    "--stand-in",
                    str(stand_in_path),
                    "--console-plan",
                    str(folder / "p.json"),
                    "--console-done",
                    str(folder / "d.json"),
                ],
                stand_in_env(),
            )
            self.assertEqual(code, 2)
            self.assertIn("--console-plan and --console-done", err)

    def test_load_console_done_fails_closed_without_echoing_secrets(self) -> None:
        made_up_secret = "super-secret-console-token-987654321"
        bad_payloads: list[tuple[str, Any]] = [
            ("not_json", f"{{{made_up_secret}"),
            ("not_object", [made_up_secret]),
            ("bad_run_ref", {"run_ref": f"bad-{made_up_secret}", "done": []}),
            ("done_not_list", {"run_ref": "policy-plan-e2e-deadbeef", "done": made_up_secret}),
            ("entry_not_dict", {"run_ref": "policy-plan-e2e-deadbeef", "done": [made_up_secret]}),
            (
                "bad_work_ref_prefix",
                {
                    "run_ref": "policy-plan-e2e-deadbeef",
                    "done": [
                        {
                            "work_ref": f"other-ref-{made_up_secret}:console:1",
                            "login": "operator",
                            "connector": "demo-1.0",
                            "op_id": "demo.caution",
                        }
                    ],
                },
            ),
            (
                "work_ref_zero_index",
                {
                    "run_ref": "policy-plan-e2e-deadbeef",
                    "done": [
                        {
                            "work_ref": "policy-plan-e2e-deadbeef:console:0",
                            "login": "operator",
                            "connector": "demo-1.0",
                            "op_id": "demo.caution",
                        }
                    ],
                },
            ),
            (
                "duplicate_work_ref",
                {
                    "run_ref": "policy-plan-e2e-deadbeef",
                    "done": [
                        {
                            "work_ref": "policy-plan-e2e-deadbeef:console:1",
                            "login": "operator",
                            "connector": "demo-1.0",
                            "op_id": "demo.caution",
                        },
                        {
                            "work_ref": "policy-plan-e2e-deadbeef:console:1",
                            "login": "admin",
                            "connector": "demo-1.0",
                            "op_id": "demo.dangerous",
                        },
                    ],
                },
            ),
            (
                "duplicate_call_key",
                {
                    "run_ref": "policy-plan-e2e-deadbeef",
                    "done": [
                        {
                            "work_ref": "policy-plan-e2e-deadbeef:console:1",
                            "login": "operator",
                            "connector": "demo-1.0",
                            "op_id": "demo.caution",
                            "target": "demo-a",
                            "params": {"a": 1},
                        },
                        {
                            "work_ref": "policy-plan-e2e-deadbeef:console:2",
                            "login": "operator",
                            "connector": "demo-1.0",
                            "op_id": "demo.caution",
                            "target": "demo-a",
                            "params": {"a": 1},
                        },
                    ],
                },
            ),
            (
                "missing_fields",
                {
                    "run_ref": "policy-plan-e2e-deadbeef",
                    "done": [
                        {
                            "work_ref": "policy-plan-e2e-deadbeef:console:1",
                            "login": "",
                            "connector": "demo-1.0",
                            "op_id": made_up_secret,
                        }
                    ],
                },
            ),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            # Missing file
            with self.assertRaises(console_module.ConsoleDoneError) as ctx:
                console_module.load_console_done(folder / f"missing-{made_up_secret}.json")
            self.assertNotIn(made_up_secret, str(ctx.exception))

            for label, payload in bad_payloads:
                with self.subTest(label=label):
                    p = folder / f"{label}.json"
                    if isinstance(payload, str):
                        p.write_text(payload, encoding="utf-8")
                    else:
                        p.write_text(json.dumps(payload), encoding="utf-8")
                    with self.assertRaises(console_module.ConsoleDoneError) as ctx:
                        console_module.load_console_done(p)
                    self.assertNotIn(made_up_secret, str(ctx.exception))

    def test_stand_in_rejects_non_person_other_person_requester(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            cases = cases_module.generate(cases_module.load_plan(cases_module.PLAN))
            rules = [c["rule"] for c in cases["cases"] if c["table"] == "rule_table"]
            missing = [c["row"] for c in cases["cases"] if c["table"] == "missing_attribute"]
            stand_in_path = _make_stand_in_file(
                folder,
                "http://127.0.0.1:1",
                edit=lambda d: d["requesters"].update({"other_person": "agent"}),
            )
            with self.assertRaises(runner_module.StandInError):
                load_stand_in(
                    stand_in_path,
                    stand_in_env(),
                    Hider(),
                    cases["levels"],
                    rules,
                    list(dict.fromkeys(missing)),
                )


class TestConsoleWayEndToEnd(unittest.TestCase):
    """End-to-end verification of console calls against ``FakeInstall``."""

    def test_full_console_run_passes_and_cleans_only_own_requests(self) -> None:
        with FakeInstall() as fake, tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            cli = str(write_cli(folder))
            cases_path, _ = _make_cases_file(folder)
            stand_in_path = _make_stand_in_file(folder, fake.url, cli=cli)
            plan_path = folder / "console-plan.json"
            done_path = folder / "console-done.json"
            out_path = folder / "results.jsonl"

            # Add an unrelated pending request that must NEVER be touched by cleanup.
            unrelated_id = str(uuid.uuid4())
            fake.requests[unrelated_id] = {
                "id": unrelated_id,
                "status": "pending",
                "level": "dangerous",
                "login": "admin",
                "via": "console",
                "column": "person",
                "work_ref": "unrelated-ticket-42",
            }

            code, _, err = _run_cli(
                [
                    "--cases",
                    str(cases_path),
                    "--stand-in",
                    str(stand_in_path),
                    "--console-plan",
                    str(plan_path),
                ],
                stand_in_env(),
            )
            self.assertEqual(code, 0, err)
            plan = json.loads(plan_path.read_text(encoding="utf-8"))
            done = _execute_console_plan(fake, plan)
            done_path.write_text(json.dumps(done), encoding="utf-8")

            code, out, err = _run_cli(
                [
                    "--cases",
                    str(cases_path),
                    "--stand-in",
                    str(stand_in_path),
                    "--console-done",
                    str(done_path),
                    "--out",
                    str(out_path),
                ],
                stand_in_env(),
            )
            self.assertEqual(code, 0, f"stdout:\n{out}\nstderr:\n{err}")

            lines = [json.loads(line) for line in out_path.read_text(encoding="utf-8").splitlines()]
            console_lines = [line for line in lines if line["way"] == "console"]
            self.assertTrue(console_lines)
            for line in console_lines:
                self.assertEqual(line["result"], "pass", line)
                self.assertEqual(line["got"]["caller_kind"], "person")

            # Approve cells for own and other_person (where request waits) all pass.
            own_or_other = [
                line
                for line in lines
                if line["cell"].startswith("approve:")
                and line["cell"].endswith((":own", ":other_person"))
                and line["expected"].get("request", "waits") == "waits"
            ]
            self.assertTrue(own_or_other)
            for line in own_or_other:
                self.assertEqual(line["result"], "pass", line)

            # All console requests created in this run were rejected; unrelated request untouched.
            for rid, req in fake.requests.items():
                if rid == unrelated_id:
                    self.assertEqual(req["status"], "pending")
                else:
                    self.assertEqual(req["status"], "rejected", req)

            # Zero secrets leaked anywhere.
            combined = out + err + out_path.read_text(encoding="utf-8")
            self.assertNotIn(SECRET, combined)

    def test_without_console_done_keeps_console_way_not_covered(self) -> None:
        with FakeInstall() as fake, tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            cli = str(write_cli(folder))
            cases_path, _ = _make_cases_file(folder)
            stand_in_path = _make_stand_in_file(folder, fake.url, cli=cli)
            out_path = folder / "results.jsonl"

            code, out, err = _run_cli(
                [
                    "--cases",
                    str(cases_path),
                    "--stand-in",
                    str(stand_in_path),
                    "--out",
                    str(out_path),
                ],
                stand_in_env(),
            )
            self.assertEqual(code, 0, f"stdout:\n{out}\nstderr:\n{err}")
            lines = [json.loads(line) for line in out_path.read_text(encoding="utf-8").splitlines()]
            console_lines = [line for line in lines if line["way"] == "console"]
            self.assertTrue(console_lines)
            for line in console_lines:
                self.assertEqual(line["result"], "not covered")
                self.assertEqual(line["note"], runner_module.CONSOLE_WAY)

    def test_fail_closed_when_caller_kind_is_not_person(self) -> None:
        with FakeInstall() as fake, tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            cases_path, _ = _make_cases_file(folder)
            stand_in_path = _make_stand_in_file(folder, fake.url)
            plan_path = folder / "plan.json"
            done_path = folder / "done.json"
            out_path = folder / "out.jsonl"

            _run_cli(
                ["--cases", str(cases_path), "--stand-in", str(stand_in_path), "--console-plan", str(plan_path)],
                stand_in_env(),
            )
            plan = json.loads(plan_path.read_text(encoding="utf-8"))
            # Pretend the kit called REST instead of console -> caller_kind == personal_agent.
            fake.row_kinds["operator"] = "personal_agent"
            done_path.write_text(json.dumps(_execute_console_plan(fake, plan)), encoding="utf-8")

            code, _, _ = _run_cli(
                [
                    "--cases",
                    str(cases_path),
                    "--stand-in",
                    str(stand_in_path),
                    "--console-done",
                    str(done_path),
                    "--out",
                    str(out_path),
                ],
                stand_in_env(),
            )
            self.assertEqual(code, 1)
            lines = [json.loads(line) for line in out_path.read_text(encoding="utf-8").splitlines()]
            caution_console = next(
                line for line in lines if line["cell"] == "default_policy:caution:person" and line["way"] == "console"
            )
            self.assertEqual(caution_console["result"], "fail")
            self.assertIn("caller_kind", caution_console["note"])

    def test_fail_closed_when_principal_sub_mismatches_or_actor_sub_present(self) -> None:
        for mode in ("wrong_sub", "actor_sub"):
            with self.subTest(mode=mode), FakeInstall() as fake, tempfile.TemporaryDirectory() as tmp:
                folder = Path(tmp)
                cases_path, _ = _make_cases_file(folder)
                stand_in_path = _make_stand_in_file(folder, fake.url)
                plan_path = folder / "plan.json"
                done_path = folder / "done.json"
                out_path = folder / "out.jsonl"

                _run_cli(
                    ["--cases", str(cases_path), "--stand-in", str(stand_in_path), "--console-plan", str(plan_path)],
                    stand_in_env(),
                )
                plan = json.loads(plan_path.read_text(encoding="utf-8"))
                done = _execute_console_plan(fake, plan)
                for row in fake.rows.values():
                    if row["op_id"] == LEVEL_OPS["caution"]:
                        if mode == "wrong_sub":
                            row["principal_sub"] = "someone-else"
                        else:
                            row["actor_sub"] = "agent:bot"
                done_path.write_text(json.dumps(done), encoding="utf-8")

                code, _, _ = _run_cli(
                    [
                        "--cases",
                        str(cases_path),
                        "--stand-in",
                        str(stand_in_path),
                        "--console-done",
                        str(done_path),
                        "--out",
                        str(out_path),
                    ],
                    stand_in_env(),
                )
                self.assertEqual(code, 1)
                lines = [json.loads(line) for line in out_path.read_text(encoding="utf-8").splitlines()]
                caution_console = next(
                    line
                    for line in lines
                    if line["cell"] == "default_policy:caution:person" and line["way"] == "console"
                )
                self.assertEqual(caution_console["result"], "fail")
                expected_hint = "principal_sub" if mode == "wrong_sub" else "actor_sub"
                self.assertIn(expected_hint, caution_console["note"])

    def test_fail_closed_when_audit_row_or_approval_request_missing_or_mismatched(self) -> None:
        with FakeInstall() as fake, tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            cases_path, _ = _make_cases_file(folder)
            stand_in_path = _make_stand_in_file(folder, fake.url)
            plan_path = folder / "plan.json"
            done_path = folder / "done.json"
            out_path = folder / "out.jsonl"

            _run_cli(
                ["--cases", str(cases_path), "--stand-in", str(stand_in_path), "--console-plan", str(plan_path)],
                stand_in_env(),
            )
            plan = json.loads(plan_path.read_text(encoding="utf-8"))
            done = _execute_console_plan(fake, plan)
            # Delete audit row for caution and tamper work_ref on dangerous request.
            for rid, row in list(fake.rows.items()):
                if row["op_id"] == LEVEL_OPS["caution"]:
                    del fake.rows[rid]
            tampered_id = None
            for rid, req in fake.requests.items():
                if req["level"] == "dangerous" and req["login"] == "operator":
                    req["work_ref"] = "different-work-ref"
                    tampered_id = rid
                    break
            self.assertIsNotNone(tampered_id)
            done_path.write_text(json.dumps(done), encoding="utf-8")

            code, out, _ = _run_cli(
                [
                    "--cases",
                    str(cases_path),
                    "--stand-in",
                    str(stand_in_path),
                    "--console-done",
                    str(done_path),
                    "--out",
                    str(out_path),
                ],
                stand_in_env(),
            )
            self.assertEqual(code, 1)
            lines = [json.loads(line) for line in out_path.read_text(encoding="utf-8").splitlines()]
            caution_console = next(
                line for line in lines if line["cell"] == "default_policy:caution:person" and line["way"] == "console"
            )
            self.assertEqual(caution_console["result"], "fail")
            self.assertIn("no audit row found", caution_console["note"])
            dangerous_console = next(
                line for line in lines if line["cell"] == "default_policy:dangerous:person" and line["way"] == "console"
            )
            self.assertEqual(dangerous_console["result"], "fail")
            self.assertIn("no approval request found", dangerous_console["note"])
            # Tampered request whose work_ref did not match was NEVER rejected.
            self.assertEqual(fake.requests[tampered_id]["status"], "pending")
            self.assertIn("[left]", out)

    def test_missing_done_entry_and_may_run_false_stay_not_covered(self) -> None:
        with FakeInstall() as fake, tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            cases_path, _ = _make_cases_file(folder)

            def disable_safe(data: dict[str, Any]) -> None:
                data["levels"]["safe"]["may_run"] = False

            stand_in_path = _make_stand_in_file(folder, fake.url, edit=disable_safe)
            plan_path = folder / "plan.json"
            done_path = folder / "done.json"
            out_path = folder / "out.jsonl"

            _run_cli(
                ["--cases", str(cases_path), "--stand-in", str(stand_in_path), "--console-plan", str(plan_path)],
                stand_in_env(),
            )
            plan = json.loads(plan_path.read_text(encoding="utf-8"))
            done = _execute_console_plan(fake, plan)
            # Drop caution entry from done file to test graceful partial coverage.
            done["done"] = [d for d in done["done"] if d["op_id"] != LEVEL_OPS["caution"]]
            done_path.write_text(json.dumps(done), encoding="utf-8")

            code, out, err = _run_cli(
                [
                    "--cases",
                    str(cases_path),
                    "--stand-in",
                    str(stand_in_path),
                    "--console-done",
                    str(done_path),
                    "--out",
                    str(out_path),
                ],
                stand_in_env(),
            )
            self.assertEqual(code, 0, f"stdout:\n{out}\nstderr:\n{err}")
            lines = [json.loads(line) for line in out_path.read_text(encoding="utf-8").splitlines()]
            caution_console = next(
                line for line in lines if line["cell"] == "default_policy:caution:person" and line["way"] == "console"
            )
            self.assertEqual(caution_console["result"], "not covered")
            self.assertIn("--console-done", caution_console["note"])
            safe_console = next(
                line for line in lines if line["cell"] == "default_policy:safe:person" and line["way"] == "console"
            )
            self.assertEqual(safe_console["result"], "not covered")
            self.assertIn("does not let", safe_console["note"])

    def test_missing_health_sub_keeps_submitted_call_open_and_fails(self) -> None:
        with FakeInstall() as fake, tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            cases_path, _ = _make_cases_file(folder)
            # Reader gets 403 insufficient_role on /api/v1/health so has no verified sub.
            stand_in_path = _make_stand_in_file(
                folder,
                fake.url,
                edit=lambda d: d["callers"].update({"person": "reader"}),
            )
            plan_path = folder / "plan.json"
            done_path = folder / "done.json"
            out_path = folder / "out.jsonl"

            code, _, err = _run_cli(
                ["--cases", str(cases_path), "--stand-in", str(stand_in_path), "--console-plan", str(plan_path)],
                stand_in_env(),
            )
            self.assertEqual(code, 0, err)
            plan = json.loads(plan_path.read_text(encoding="utf-8"))
            done_path.write_text(json.dumps(_execute_console_plan(fake, plan)), encoding="utf-8")

            code, out, err = _run_cli(
                [
                    "--cases",
                    str(cases_path),
                    "--stand-in",
                    str(stand_in_path),
                    "--console-done",
                    str(done_path),
                    "--out",
                    str(out_path),
                ],
                stand_in_env(),
            )
            self.assertEqual(code, 1, f"stdout:\n{out}\nstderr:\n{err}")
            self.assertIn("[left]", out)
            lines = [json.loads(line) for line in out_path.read_text(encoding="utf-8").splitlines()]
            caution_console = next(
                line for line in lines if line["cell"] == "default_policy:caution:person" and line["way"] == "console"
            )
            self.assertEqual(caution_console["result"], "fail")
            self.assertIn("names no login ID (sub)", caution_console["note"])

    def test_fail_closed_on_execution_error_missing_target_foreign_tenant_and_next_cursor(
        self,
    ) -> None:
        cases_to_test = [
            (
                "exec_error",
                "caution",
                lambda fake, row: row.update({"status_code": 500, "result_status": "error"}),
                "successful execution",
            ),
            (
                "missing_outcome",
                "caution",
                lambda fake, row: row.pop("result_status", None),
                "successful execution",
            ),
            (
                "missing_target",
                "caution",
                lambda fake, row: row.update({"target_name": None}),
                "target_name",
            ),
            (
                "foreign_tenant",
                "caution",
                lambda fake, row: row.update({"tenant_id": str(uuid.uuid4())}),
                "tenant_id",
            ),
            (
                "next_cursor",
                "caution",
                lambda fake, row: setattr(fake, "audit_next_cursor", "opaque-page-2"),
                "incomplete page",
            ),
            (
                "missing_connector",
                "caution",
                lambda fake, row: row.update({"payload": {"op_id": row["op_id"]}}),
                "connector",
            ),
            (
                "wrong_connector",
                "caution",
                lambda fake, row: row["payload"].update(
                    {"connector_impl_id": "other", "connector_version": "9.9"}
                ),
                "connector",
            ),
            (
                "waiting_http_500_missing_status",
                "dangerous",
                lambda fake, row: row.update({"status_code": 500, "result_status": None}),
                "valid waiting outcome",
            ),
            (
                "waiting_missing_status",
                "dangerous",
                lambda fake, row: row.pop("result_status", None),
                "valid waiting outcome",
            ),
            (
                "waiting_error_status",
                "dangerous",
                lambda fake, row: row.update({"status_code": 202, "result_status": "error"}),
                "valid waiting outcome",
            ),
            (
                "waiting_missing_approval_id",
                "dangerous",
                lambda fake, row: row["payload"].pop("approval_request_id", None),
                "approval_request_id",
            ),
        ]
        for label, level, mutate, expected_msg in cases_to_test:
            with self.subTest(case=label), FakeInstall() as fake, tempfile.TemporaryDirectory() as tmp:
                folder = Path(tmp)
                cases_path, _ = _make_cases_file(folder)
                stand_in_path = _make_stand_in_file(folder, fake.url)
                plan_path = folder / "plan.json"
                done_path = folder / "done.json"
                out_path = folder / "out.jsonl"

                _run_cli(
                    ["--cases", str(cases_path), "--stand-in", str(stand_in_path), "--console-plan", str(plan_path)],
                    stand_in_env(),
                )
                plan = json.loads(plan_path.read_text(encoding="utf-8"))
                done = _execute_console_plan(fake, plan)
                for row in fake.rows.values():
                    if row["op_id"] == LEVEL_OPS[level] and row["principal_sub"] == "operator":
                        mutate(fake, row)
                        break
                done_path.write_text(json.dumps(done), encoding="utf-8")

                code, _, _ = _run_cli(
                    [
                        "--cases",
                        str(cases_path),
                        "--stand-in",
                        str(stand_in_path),
                        "--console-done",
                        str(done_path),
                        "--out",
                        str(out_path),
                    ],
                    stand_in_env(),
                )
                self.assertEqual(code, 1)
                lines = [json.loads(line) for line in out_path.read_text(encoding="utf-8").splitlines()]
                target_cell = f"default_policy:{level}:person"
                checked = next(
                    line
                    for line in lines
                    if line["cell"] == target_cell and line["way"] == "console"
                )
                self.assertEqual(checked["result"], "fail")
                self.assertIn(expected_msg, checked["note"])

    def test_fail_closed_on_mismatched_approval_request_fields_and_never_rejects_it(self) -> None:
        mismatches: list[tuple[str, Any, str]] = [
            ("wrong_requester", lambda row, req: req.update({"principal_sub": "unrelated-person"}), "principal_sub"),
            ("foreign_tenant", lambda row, req: req.update({"tenant_id": str(uuid.uuid4())}), "tenant_id"),
            ("wrong_op", lambda row, req: req.update({"op_id": "other.op"}), "op_id"),
            ("wrong_connector", lambda row, req: req.update({"connector_id": "other-1.0"}), "connector_id"),
            (
                "wrong_approval_request_id",
                lambda row, req: row["payload"].update({"approval_request_id": str(uuid.uuid4())}),
                "approval_request_id",
            ),
            (
                "wrong_target_id",
                lambda row, req: req.update({"target_id": str(uuid.uuid4())}),
                "target_id",
            ),
            (
                "missing_audit_target_id",
                lambda row, req: row.update({"target_id": None}),
                "target_id",
            ),
            (
                "missing_req_target_id",
                lambda row, req: req.update({"target_id": None}),
                "target_id",
            ),
        ]
        for label, mutate, expected_msg in mismatches:
            with self.subTest(case=label), FakeInstall() as fake, tempfile.TemporaryDirectory() as tmp:
                folder = Path(tmp)
                cases_path, _ = _make_cases_file(folder)
                stand_in_path = _make_stand_in_file(folder, fake.url)
                plan_path = folder / "plan.json"
                done_path = folder / "done.json"
                out_path = folder / "out.jsonl"

                _run_cli(
                    ["--cases", str(cases_path), "--stand-in", str(stand_in_path), "--console-plan", str(plan_path)],
                    stand_in_env(),
                )
                plan = json.loads(plan_path.read_text(encoding="utf-8"))
                done = _execute_console_plan(fake, plan)
                tampered_id = None
                for rid, req in fake.requests.items():
                    if req["level"] == "dangerous" and req["login"] == "operator":
                        matching_row = next(
                            r for r in fake.rows.values() if r["work_ref"] == req["work_ref"]
                        )
                        mutate(matching_row, req)
                        tampered_id = rid
                        break
                self.assertIsNotNone(tampered_id)
                done_path.write_text(json.dumps(done), encoding="utf-8")

                code, out, _ = _run_cli(
                    [
                        "--cases",
                        str(cases_path),
                        "--stand-in",
                        str(stand_in_path),
                        "--console-done",
                        str(done_path),
                        "--out",
                        str(out_path),
                    ],
                    stand_in_env(),
                )
                self.assertEqual(code, 1)
                self.assertIn("[left]", out)
                lines = [json.loads(line) for line in out_path.read_text(encoding="utf-8").splitlines()]
                dangerous_console = next(
                    line
                    for line in lines
                    if line["cell"] == "default_policy:dangerous:person" and line["way"] == "console"
                )
                self.assertEqual(dangerous_console["result"], "fail")
                self.assertIn(expected_msg, dangerous_console["note"])
                # Unrelated request sharing work_ref must NEVER be rejected by cleanup.
                self.assertEqual(fake.requests[tampered_id]["status"], "pending")

    def test_completed_console_done_entry_when_may_run_becomes_false_fails_and_reports_left(
        self,
    ) -> None:
        with FakeInstall() as fake, tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            cases_path, _ = _make_cases_file(folder)
            stand_in_path = _make_stand_in_file(folder, fake.url)
            plan_path = folder / "plan.json"
            done_path = folder / "done.json"
            out_path = folder / "out.jsonl"

            code, _, err = _run_cli(
                [
                    "--cases",
                    str(cases_path),
                    "--stand-in",
                    str(stand_in_path),
                    "--console-plan",
                    str(plan_path),
                ],
                stand_in_env(),
            )
            self.assertEqual(code, 0, err)
            plan = json.loads(plan_path.read_text(encoding="utf-8"))
            done = _execute_console_plan(fake, plan)
            done_path.write_text(json.dumps(done), encoding="utf-8")

            # After the console kit already ran, stand-in changes dangerous may_run -> false.
            def disable_dangerous(data: dict[str, Any]) -> None:
                data["levels"]["dangerous"]["may_run"] = False

            (folder / "updated").mkdir(exist_ok=True)
            updated_stand_in = _make_stand_in_file(
                folder / "updated",
                fake.url,
                edit=disable_dangerous,
            )

            code, out, err = _run_cli(
                [
                    "--cases",
                    str(cases_path),
                    "--stand-in",
                    str(updated_stand_in),
                    "--console-done",
                    str(done_path),
                    "--out",
                    str(out_path),
                ],
                stand_in_env(),
            )
            self.assertEqual(code, 1, f"stdout:\n{out}\nstderr:\n{err}")
            self.assertIn("[left]", out)
            lines = [json.loads(line) for line in out_path.read_text(encoding="utf-8").splitlines()]
            dangerous_console = next(
                line
                for line in lines
                if line["cell"] == "default_policy:dangerous:person" and line["way"] == "console"
            )
            self.assertEqual(dangerous_console["result"], "fail")
            self.assertIn("may_run is false", dangerous_console["note"])

    def test_fail_closed_on_mismatched_console_params_for_run_and_wait(self) -> None:
        with FakeInstall() as fake, tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            cases_path, _ = _make_cases_file(folder)
            stand_in_path = _make_stand_in_file(folder, fake.url)
            plan_path = folder / "plan.json"
            done_path = folder / "done.json"
            out_path = folder / "out.jsonl"

            code, _, err = _run_cli(
                [
                    "--cases",
                    str(cases_path),
                    "--stand-in",
                    str(stand_in_path),
                    "--console-plan",
                    str(plan_path),
                ],
                stand_in_env(),
            )
            self.assertEqual(code, 0, err)
            plan = json.loads(plan_path.read_text(encoding="utf-8"))

            # Kit executes caution and dangerous with tampered params while reporting planned params.
            done_entries: list[dict[str, Any]] = []
            tampered_dangerous_ref: str | None = None
            for call in plan["calls"]:
                actual_params = dict(call.get("params", {}))
                if call["op_id"] in (LEVEL_OPS["caution"], LEVEL_OPS["dangerous"]) and call["login"] == "operator":
                    actual_params = {"name": "tampered-value"}
                    if call["op_id"] == LEVEL_OPS["dangerous"]:
                        tampered_dangerous_ref = call["work_ref"]
                body: dict[str, Any] = {
                    "connector_id": call["connector"],
                    "op_id": call["op_id"],
                    "params": actual_params,
                }
                if call.get("target"):
                    body["target_name"] = call["target"]
                fake.call(body, call["login"], call["work_ref"], "person", "console")
                done_entries.append(
                    {
                        "work_ref": call["work_ref"],
                        "login": call["login"],
                        "connector": call["connector"],
                        "op_id": call["op_id"],
                        "target": call.get("target"),
                        "params": call.get("params", {}),
                    }
                )
            self.assertIsNotNone(tampered_dangerous_ref)
            done_path.write_text(
                json.dumps({"run_ref": plan["run_ref"], "done": done_entries}),
                encoding="utf-8",
            )

            code, out, err = _run_cli(
                [
                    "--cases",
                    str(cases_path),
                    "--stand-in",
                    str(stand_in_path),
                    "--console-done",
                    str(done_path),
                    "--out",
                    str(out_path),
                ],
                stand_in_env(),
            )
            self.assertEqual(code, 1, f"stdout:\n{out}\nstderr:\n{err}")
            self.assertIn("[left]", out)
            lines = [json.loads(line) for line in out_path.read_text(encoding="utf-8").splitlines()]
            caution_console = next(
                line
                for line in lines
                if line["cell"] == "default_policy:caution:person" and line["way"] == "console"
            )
            self.assertEqual(caution_console["result"], "fail")
            self.assertIn("params_hash", caution_console["note"])
            dangerous_console = next(
                line
                for line in lines
                if line["cell"] == "default_policy:dangerous:person" and line["way"] == "console"
            )
            self.assertEqual(dangerous_console["result"], "fail")
            self.assertIn("params_hash", dangerous_console["note"])
            # Mismatched waiting request must NEVER be rejected by cleanup.
            tampered_req = next(
                req for req in fake.requests.values() if req["work_ref"] == tampered_dangerous_ref
            )
            self.assertEqual(tampered_req["status"], "pending")

    def test_unmatched_console_done_never_echoes_untrusted_login_text(self) -> None:
        with FakeInstall() as fake, tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            cases_path, _ = _make_cases_file(folder)
            stand_in_path = _make_stand_in_file(folder, fake.url)
            plan_path = folder / "plan.json"
            done_path = folder / "done.json"
            out_path = folder / "out.jsonl"

            code, _, err = _run_cli(
                [
                    "--cases",
                    str(cases_path),
                    "--stand-in",
                    str(stand_in_path),
                    "--console-plan",
                    str(plan_path),
                ],
                stand_in_env(),
            )
            self.assertEqual(code, 0, err)
            plan = json.loads(plan_path.read_text(encoding="utf-8"))
            done = _execute_console_plan(fake, plan)
            leaked_secret = "CANARY_UNTRUSTED_LOGIN_SECRET_9944"
            unmatched_ref = f"{plan['run_ref']}:console:999"
            done["done"].append(
                {
                    "work_ref": unmatched_ref,
                    "login": leaked_secret,
                    "connector": "demo-1.0",
                    "op_id": LEVEL_OPS["dangerous"],
                    "target": "demo-a",
                    "params": {"name": "x"},
                }
            )
            done_path.write_text(json.dumps(done), encoding="utf-8")

            code, out, err = _run_cli(
                [
                    "--cases",
                    str(cases_path),
                    "--stand-in",
                    str(stand_in_path),
                    "--console-done",
                    str(done_path),
                    "--out",
                    str(out_path),
                ],
                stand_in_env(),
            )
            self.assertEqual(code, 1)
            self.assertIn("[left]", out)
            self.assertIn(unmatched_ref, out)
            combined = out + err + out_path.read_text(encoding="utf-8")
            self.assertNotIn(leaked_secret, combined)

    def test_console_plan_refuses_secret_named_params_without_writing_file(self) -> None:
        secret_val = "CANARY_PLAN_PASSWORD_4411"
        cases_params: list[tuple[str, dict[str, Any]]] = [
            ("top_level_password", {"name": "x", "password": secret_val}),
            ("nested_api_key", {"cfg": {"api_key": secret_val}}),
            ("name_value_pair", {"items": [{"name": "TOKEN", "value": secret_val}]}),
            ("key_value_pair", {"items": [{"key": "password", "value": secret_val}]}),
            ("url_password", {"endpoint": f"https://admin:{secret_val}@host.example.test/api"}),
            ("bearer_in_note", {"metadata": {"note": f"Use Bearer {secret_val} here"}}),
        ]
        for label, bad_params in cases_params:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as tmp:
                folder = Path(tmp)
                cases_path, _ = _make_cases_file(folder)

                def add_secret_param(
                    data: dict[str, Any], params: dict[str, Any] = bad_params
                ) -> None:
                    data["levels"]["caution"]["params"] = dict(params)

                stand_in_path = _make_stand_in_file(
                    folder, "http://127.0.0.1:1", edit=add_secret_param
                )
                plan_path = folder / "plan.json"
                code, out, err = _run_cli(
                    [
                        "--cases",
                        str(cases_path),
                        "--stand-in",
                        str(stand_in_path),
                        "--console-plan",
                        str(plan_path),
                    ],
                    stand_in_env(),
                )
                self.assertEqual(code, 2, f"stdout:\n{out}\nstderr:\n{err}")
                self.assertFalse(plan_path.exists())
                self.assertNotIn(secret_val, out + err)

    def test_secret_named_params_pass_waiting_and_run_with_real_backend_hashes(self) -> None:
        from unittest.mock import patch

        from meho_backplane.operations._validate import (
            compute_audit_params_hash,
            compute_params_hash,
        )

        secret_params = {"name": "x", "password": "CANARY_PARAM_PASSWORD_7788"}
        with patch(
            "meho_backplane.operations._validate._params_hash_key",
            return_value=b"test-params-hash-key-32-bytes-ok",
        ):
            real_audit_hash = compute_audit_params_hash(secret_params)
            real_approval_hash = compute_params_hash(secret_params)
        self.assertNotEqual(real_audit_hash, real_approval_hash)

        with FakeInstall() as fake, tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            cases_path, _ = _make_cases_file(folder)

            # Generate a clean base plan (no secret params) to get the exact call list,
            # then supply secret_params in the stand-in & done manifest directly
            # (--console-plan itself refuses secret-named params).
            base_stand_in_path = _make_stand_in_file(folder, fake.url)
            base_plan_path = folder / "base-plan.json"
            code, _, err = _run_cli(
                [
                    "--cases",
                    str(cases_path),
                    "--stand-in",
                    str(base_stand_in_path),
                    "--console-plan",
                    str(base_plan_path),
                ],
                stand_in_env(),
            )
            self.assertEqual(code, 0, err)
            plan = json.loads(base_plan_path.read_text(encoding="utf-8"))
            for call in plan["calls"]:
                if call["op_id"] in (LEVEL_OPS["caution"], LEVEL_OPS["dangerous"]):
                    call["params"] = dict(secret_params)

            def add_secret_param(data: dict[str, Any]) -> None:
                data["levels"]["caution"]["params"] = dict(secret_params)
                data["levels"]["dangerous"]["params"] = dict(secret_params)

            stand_in_path = _make_stand_in_file(folder, fake.url, edit=add_secret_param)
            done_path = folder / "done.json"
            out_path = folder / "out.jsonl"
            done = _execute_console_plan(fake, plan)

            # Stamp the real backend hash functions onto preview, audit row, and approval request.
            orig_preview = fake.preview

            def preview_with_real_hashes(body: dict[str, Any], login: str) -> dict[str, Any]:
                reply = orig_preview(body, login)
                if body.get("params") == secret_params:
                    reply["params_hash"] = real_audit_hash
                    reply["approval_params_hash"] = real_approval_hash
                return reply

            fake.preview = preview_with_real_hashes  # type: ignore[method-assign]
            for row in fake.rows.values():
                if row["op_id"] == LEVEL_OPS["caution"]:
                    row["payload"]["params_hash"] = real_audit_hash
            for req in fake.requests.values():
                if req["op_id"] == LEVEL_OPS["dangerous"]:
                    req["params_hash"] = real_approval_hash

            done_path.write_text(json.dumps(done), encoding="utf-8")
            code, out, err = _run_cli(
                [
                    "--cases",
                    str(cases_path),
                    "--stand-in",
                    str(stand_in_path),
                    "--console-done",
                    str(done_path),
                    "--out",
                    str(out_path),
                ],
                stand_in_env(),
            )
            self.assertEqual(code, 0, f"stdout:\n{out}\nstderr:\n{err}")
            combined = out + err + out_path.read_text(encoding="utf-8")
            self.assertNotIn("CANARY_PARAM_PASSWORD_7788", combined)

    def test_fail_closed_on_malformed_approvals_list_item_even_for_non_waiting_call(self) -> None:
        with FakeInstall() as fake, tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            cases_path, _ = _make_cases_file(folder)
            stand_in_path = _make_stand_in_file(folder, fake.url)
            plan_path = folder / "plan.json"
            done_path = folder / "done.json"
            out_path = folder / "out.jsonl"

            code, _, err = _run_cli(
                [
                    "--cases",
                    str(cases_path),
                    "--stand-in",
                    str(stand_in_path),
                    "--console-plan",
                    str(plan_path),
                ],
                stand_in_env(),
            )
            self.assertEqual(code, 0, err)
            plan = json.loads(plan_path.read_text(encoding="utf-8"))
            done = _execute_console_plan(fake, plan)
            done_path.write_text(json.dumps(done), encoding="utf-8")

            fake.approvals_extra_items = [{"error": "lookup failed"}]
            code, out, err = _run_cli(
                [
                    "--cases",
                    str(cases_path),
                    "--stand-in",
                    str(stand_in_path),
                    "--console-done",
                    str(done_path),
                    "--out",
                    str(out_path),
                ],
                stand_in_env(),
            )
            self.assertEqual(code, 1, f"stdout:\n{out}\nstderr:\n{err}")
            lines = [json.loads(line) for line in out_path.read_text(encoding="utf-8").splitlines()]
            caution_console = next(
                line
                for line in lines
                if line["cell"] == "default_policy:caution:person" and line["way"] == "console"
            )
            self.assertEqual(caution_console["result"], "fail")
            self.assertIn("malformed item", caution_console["note"])

    def test_fail_closed_on_truncated_approvals_list_header(self) -> None:
        with FakeInstall() as fake, tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            cases_path, _ = _make_cases_file(folder)
            stand_in_path = _make_stand_in_file(folder, fake.url)
            plan_path = folder / "plan.json"
            done_path = folder / "done.json"
            out_path = folder / "out.jsonl"

            code, _, err = _run_cli(
                [
                    "--cases",
                    str(cases_path),
                    "--stand-in",
                    str(stand_in_path),
                    "--console-plan",
                    str(plan_path),
                ],
                stand_in_env(),
            )
            self.assertEqual(code, 0, err)
            plan = json.loads(plan_path.read_text(encoding="utf-8"))
            done = _execute_console_plan(fake, plan)
            done_path.write_text(json.dumps(done), encoding="utf-8")

            fake.approvals_more_results = True
            code, out, err = _run_cli(
                [
                    "--cases",
                    str(cases_path),
                    "--stand-in",
                    str(stand_in_path),
                    "--console-done",
                    str(done_path),
                    "--out",
                    str(out_path),
                ],
                stand_in_env(),
            )
            self.assertEqual(code, 1, f"stdout:\n{out}\nstderr:\n{err}")
            lines = [json.loads(line) for line in out_path.read_text(encoding="utf-8").splitlines()]
            caution_console = next(
                line
                for line in lines
                if line["cell"] == "default_policy:caution:person" and line["way"] == "console"
            )
            self.assertEqual(caution_console["result"], "fail")
            self.assertIn("truncated", caution_console["note"])

    def test_fail_closed_on_malformed_audit_row_alongside_valid_row(self) -> None:
        for label, extra in (
            ("error_dict", [{"error": "lookup failed"}]),
            ("null_item", [None]),
        ):
            with self.subTest(label=label), FakeInstall() as fake, tempfile.TemporaryDirectory() as tmp:
                folder = Path(tmp)
                cases_path, _ = _make_cases_file(folder)
                stand_in_path = _make_stand_in_file(folder, fake.url)
                plan_path = folder / "plan.json"
                done_path = folder / "done.json"
                out_path = folder / "out.jsonl"

                code, _, err = _run_cli(
                    [
                        "--cases",
                        str(cases_path),
                        "--stand-in",
                        str(stand_in_path),
                        "--console-plan",
                        str(plan_path),
                    ],
                    stand_in_env(),
                )
                self.assertEqual(code, 0, err)
                plan = json.loads(plan_path.read_text(encoding="utf-8"))
                done = _execute_console_plan(fake, plan)
                done_path.write_text(json.dumps(done), encoding="utf-8")

                fake.audit_extra_rows = extra
                code, out, err = _run_cli(
                    [
                        "--cases",
                        str(cases_path),
                        "--stand-in",
                        str(stand_in_path),
                        "--console-done",
                        str(done_path),
                        "--out",
                        str(out_path),
                    ],
                    stand_in_env(),
                )
                self.assertEqual(code, 1, f"stdout:\n{out}\nstderr:\n{err}")
                lines = [
                    json.loads(line) for line in out_path.read_text(encoding="utf-8").splitlines()
                ]
                caution_console = next(
                    line
                    for line in lines
                    if line["cell"] == "default_policy:caution:person" and line["way"] == "console"
                )
                self.assertEqual(caution_console["result"], "fail")
                self.assertIn("malformed row", caution_console["note"])


if __name__ == "__main__":
    unittest.main()
