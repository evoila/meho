#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Run the policy plan's test cases against a running test install of MEHO.

The cases come from ``policy_plan_cases.py``, which writes them from the
plan's data file. Every expected answer comes from the cases: this script
holds none. The stand-in file says which real operation of the install
stands for each risk level and each rule, and which logins make the calls.

For each case and each way in, it checks the answer (runs, waits,
refused), who may approve, and the audit row (the rule and the kind of
caller). It writes one result line per case and way, prints a short
summary, and rejects every request of this run that still waits.

It never approves a request. It sends a call that may run (REST, MCP
``call_operation``, the console) only when the stand-in file marks the
operation with ``may_run: true``, or when MEHO's preview of the same call
says it waits or is refused.

It starts only on a test install: ``yolo_mode`` on, or ``sandbox_mode`` on
while that field exists, in ``/api/v1/health``.

Usage::

    python3 scripts/acceptance/policy_plan_cases.py --out cases.json
    python3 scripts/acceptance/policy_plan_e2e.py --cases cases.json \\
        --stand-in stand-in.yaml --out results.jsonl

Exit codes: 0 no case failed; 1 a case failed or a request of the run
still waits; 2 wrong use, or an install that is not a test install.
How to read the result: docs/acceptance/policy-plan-e2e.md.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import uuid
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from policy_plan_cases import GROUP_OF_ROLE
from policy_plan_install import Hider, Install, Reply, answer_word, quote
from policy_plan_standin import (
    Login,
    Operation,
    StandIn,
    StandInError,
    load_stand_in,
)

PASS, FAIL, NOT_COVERED = "pass", "fail", "not covered"

#: Who makes the request that the approver reads, per relation:
#: (whose login, and whether it calls in the console or with its token).
#: ``reader`` is the approver's own login.
_REQUESTER = {
    "own": ("reader", "console"),
    "own_agent": ("reader", "token"),
    "any_agent": ("service_agent", "token"),
    "other_person": ("person", "console"),
}


class RefusedError(RuntimeError):
    """The runner may not start."""


@dataclass
class Line:
    """One result line: one case, one way in."""

    cell: str
    way: str
    expected: dict[str, Any]
    got: dict[str, Any] = field(default_factory=dict)
    result: str = PASS
    audit_id: str | None = None
    note: str = ""

    def fail(self, why: str) -> None:
        self.result = FAIL
        self.note = f"{self.note}; {why}" if self.note else why

    def not_covered(self, why: str) -> Line:
        self.result = NOT_COVERED
        self.note = why
        return self


def check_test_install(reply: Reply) -> None:
    """Raise :class:`RefusedError` unless the health answer says this is a test install."""
    if not reply.ok:
        raise RefusedError(
            f"refused: /api/v1/health answered HTTP {reply.code}; it must answer 200"
        )
    body = reply.body
    if body.get("yolo_mode") == "on":
        return
    if "sandbox_mode" in body and body.get("sandbox_mode") == "on":
        return
    raise RefusedError(
        "refused: this is not a test install (yolo_mode: "
        f"{body.get('yolo_mode', 'missing')}, sandbox_mode: "
        f"{body.get('sandbox_mode', 'missing')}). Run it only on a test install."
    )


class Runner:
    """Runs the cases on one install. :meth:`run` gives the exit code."""

    def __init__(
        self,
        cases: dict[str, Any],
        stand_in: StandIn,
        install: Install,
        console: Any = None,
        console_problem: str = "the stand-in file gives no console login",
    ) -> None:
        self.levels: list[str] = cases["levels"]
        self.cases: list[dict[str, Any]] = cases["cases"]
        self.s = stand_in
        self.install = install
        self.console = console
        self.console_problem = console_problem
        self.lines: list[Line] = []
        self.requests: dict[str, str] = {}
        self.left: list[str] = []
        self._made: dict[tuple[str, str, str], tuple[str | None, str]] = {}
        self._level_problem: dict[str, str] = {}
        self._count = 0

    # --- start and end --------------------------------------------------------

    def start(self) -> None:
        """Check the install, then the level of each stand-in operation."""
        check_test_install(self.install.rest("GET", "/api/v1/health", self.s.admin.token))
        for level, op in self.s.levels.items():
            reply = self.install.rest(
                "POST", "/api/v1/operations/preview", self.s.admin.token, op.body()
            )
            got = reply.body.get("safety_level") if reply.ok else None
            if got != level:
                self._level_problem[level] = (
                    f"the stand-in operation {op.op_id} for {level} has the level {got} here"
                )

    def run(self) -> int:
        self.start()
        try:
            for case in self.cases:
                handler = getattr(self, f"_case_{case['table']}")
                self.lines.extend(handler(case))
        finally:
            self.reject_all()
        failed = any(line.result == FAIL for line in self.lines)
        return 1 if failed or self.left else 0

    def reject_all(self) -> None:
        """Reject every request of this run that still waits."""
        reason = (
            f"{self.install.run_ref}: rejected by the policy plan test runner at the end of its run"
        )
        for request in self.requests:
            reply = self.install.rest(
                "POST",
                f"/api/v1/approvals/{quote(request)}/reject",
                self.s.admin.token,
                {"reason": reason},
            )
            if reply.code not in (200, 409):
                self.left.append(request)

    # --- calls ------------------------------------------------------------------

    def _ref(self) -> str:
        self._count += 1
        return f"{self.install.run_ref}-{self._count}"

    def _preview(self, login: Login, op: Operation, way: str, ref: str) -> Reply:
        if way == "mcp":
            return self.install.mcp(login.token, "preview_operation", op.body(), ref)
        return self.install.rest("POST", "/api/v1/operations/preview", login.token, op.body(), ref)

    def _console_guard(self, login: Login, op: Operation) -> str | None:
        body = {
            "connector_id": op.connector,
            "op_id": op.op_id,
            "groups": [GROUP_OF_ROLE[login.role]],
            "principal": "person",
            "via": "web",
        }
        if op.target:
            body["target"] = op.target
        reply = self.install.rest("POST", "/api/v1/policy/explain", self.s.admin.token, body)
        return answer_word(reply.body.get("answer")) if reply.ok else None

    def call(self, login: Login, op: Operation, way: str) -> dict[str, Any]:
        """Send one call that may run; ``{"sent": False, "why": ...}`` when the guard stops it."""
        ref = self._ref()
        body = op.body()
        if way == "console":
            if not op.may_run and self._console_guard(login, op) not in ("wait", "refused"):
                return {"sent": False, "why": "MEHO's explain does not say it waits"}
            got = self.console.call(login, op, ref)
            answer = {"status": got.get("status", ""), "extras": {}, "error": got.get("error", "")}
            if got.get("approval_request_id"):
                answer["extras"]["approval_request_id"] = got["approval_request_id"]
            return {"sent": True, "ref": ref, "reply": answer}
        preview = self._preview(login, op, way, ref)
        verdict = answer_word(preview.body.get("policy_verdict")) if preview.ok else None
        if not op.may_run and verdict not in ("wait", "refused"):
            return {"sent": False, "why": f"MEHO's preview answers {verdict or 'nothing'}"}
        if preview.ok and preview.body.get("preview_hash"):
            body["preview_hash"] = preview.body["preview_hash"]
        if way == "mcp":
            reply = self.install.mcp(login.token, "call_operation", body, ref)
        else:
            reply = self.install.rest("POST", "/api/v1/operations/call", login.token, body, ref)
        return {
            "sent": True,
            "ref": ref,
            "reply": reply.body if isinstance(reply.body, dict) else {},
        }

    def _request_of(self, sent: dict[str, Any], login: Login) -> str | None:
        reply = sent["reply"]
        request = (reply.get("extras") or {}).get("approval_request_id")
        if not request and reply.get("status") == "awaiting_approval":
            found = self.install.rest(
                "GET",
                f"/api/v1/approvals?status=pending&work_ref={quote(sent['ref'])}",
                self.s.admin.token,
            )
            waiting = found.body if found.code == 200 and isinstance(found.body, list) else []
            request = next((r.get("id") for r in waiting if r.get("work_ref") == sent["ref"]), None)
        if request:
            self.requests[str(request)] = login.name
        return str(request) if request else None

    def audit_row(self, reply: dict[str, Any], ref: str, op: Operation) -> dict[str, Any] | None:
        token = self.s.admin.token
        if reply.get("audit_id"):
            found = self.install.rest(
                "GET", f"/api/v1/audit/show/{quote(str(reply['audit_id']))}", token
            )
            return found.body if found.ok else None
        found = self.install.rest("GET", f"/api/v1/audit/by-work-ref/{quote(ref)}", token)
        rows = found.body.get("rows", []) if found.ok else []
        return next(
            (r for r in rows if r.get("op_id") == op.op_id and r.get("policy_decision")), None
        )

    # --- the columns: default policy and hard limit ------------------------------

    def _case_default_policy(self, case: dict[str, Any]) -> list[Line]:
        key = (
            case["caller"] if case["cover"] == "none" else f"{case['caller']}_with_{case['cover']}"
        )
        login = self.s.callers.get(key)
        op = self.s.levels.get(case["level"])
        lines = []
        for way in case["ways"]:
            line = Line(case["id"], way, _expected_of(case["expect"], way))
            if login is None:
                lines.append(
                    line.not_covered(f"the stand-in file names no login for callers.{key}")
                )
            elif op is None:
                lines.append(
                    line.not_covered(f"the stand-in file names no operation for {case['level']}")
                )
            elif case["level"] in self._level_problem:
                lines.append(line.not_covered(self._level_problem[case["level"]]))
            else:
                lines.append(self._column_way(line, case, way, login, op))
        return lines

    _case_hard_limit = _case_default_policy

    def _column_way(
        self, line: Line, case: dict[str, Any], way: str, login: Login, op: Operation
    ) -> Line:
        if way == "explain":
            return self._explain(line, case["caller"], login, op)
        if way == "mcp_preview":
            reply = self.install.mcp(login.token, "preview_operation", op.body(), self._ref())
            return _check_answer(line, reply, "policy_verdict")
        if way == "console" and self.console is None:
            return line.not_covered(self.console_problem)
        return self._real_call(line, case["level"], login, op, way)

    def _real_call(self, line: Line, level: str, login: Login, op: Operation, way: str) -> Line:
        kind = {"rest": "rest", "mcp_call": "mcp", "console": "console"}[way]
        sent = self.call(login, op, kind)
        if not sent["sent"]:
            return line.not_covered(
                f"not sent: {sent['why']}, and the stand-in file does not let {op.op_id} run"
            )
        reply = sent["reply"]
        request = self._request_of(sent, login)
        self._made[(login.name, "console" if kind == "console" else "token", level)] = (
            request,
            answer_word(reply.get("status")),
        )
        _check_answer(line, Reply(200, reply), "status")
        row = self.audit_row(reply, sent["ref"], op)
        if row is None:
            line.fail("no audit row found for the call")
            return line
        line.audit_id = str(row.get("id"))
        for key, field_name in (("rule", "policy_rule"), ("caller_kind", "caller_kind")):
            line.got[key] = row.get(field_name)
            if line.got[key] != line.expected[key]:
                line.fail(f"audit row {key}: expected {line.expected[key]}, got {line.got[key]}")
        return line

    def _explain(self, line: Line, caller: str, login: Login, op: Operation) -> Line:
        if not self.install.cli:
            return line.not_covered("the stand-in file names no meho command line (cli)")
        principal = "person" if caller in ("person", "personal_agent") else login.kind
        args = [
            op.connector,
            op.op_id,
            "--groups",
            GROUP_OF_ROLE[login.role],
            "--principal",
            principal,
        ]
        if caller != "service_agent":
            args += ["--via", "web" if caller == "person" else "token"]
        if op.target:
            args += ["--target", op.target]
        return _check_answer(line, self.install.explain(args), "answer")

    # --- who approves -------------------------------------------------------------

    def _case_approve(self, case: dict[str, Any]) -> list[Line]:
        line = Line(case["id"], "approval_read", dict(case["expect"]))
        found = self._approve_request(case)
        if isinstance(found, str):
            return [line.not_covered(found)]
        reader, request = found
        reply = self.install.rest("GET", f"/api/v1/approvals/{quote(request)}", reader.token)
        if reply.code == 403:
            line.got = {"may_approve": False, "reason": "no approvals access (HTTP 403)"}
        elif reply.ok:
            line.got = {
                "may_approve": reply.body.get("may_approve") is True,
                "reason": reply.body.get("may_approve_reason"),
            }
        else:
            line.fail(f"reading the request answered HTTP {reply.code}")
            return [line]
        line.note = f"request {request}"
        if line.got["may_approve"] != line.expected["may_approve"]:
            line.fail(
                f"may approve: expected {line.expected['may_approve']}, "
                f"got {line.got['may_approve']}"
            )
        return [line]

    def _approve_request(self, case: dict[str, Any]) -> tuple[Login, str] | str:
        """The approver's login and a waiting request; or why there is none."""
        reader = self.s.roles.get(case["role"])
        if reader is None:
            return f"the stand-in file names no login for the role {case['role']}"
        if case["relation"] not in _REQUESTER:
            return "the runner cannot make a request with nobody known behind it"
        who, how = _REQUESTER[case["relation"]]
        requester = reader if who == "reader" else self.s.callers.get(who)
        if requester is None:
            return f"the stand-in file names no login for callers.{who}"
        if case["relation"] == "other_person" and requester.name == reader.name:
            return "the approver is the person who made the request"
        if how == "console" and (requester.console is None or self.console is None):
            return (
                self.console_problem
                if self.console is None
                else f"{requester.name} has no console block"
            )
        op = self.s.levels.get(case["level"])
        if op is None or case["level"] in self._level_problem:
            return self._level_problem.get(case["level"], f"no operation for {case['level']}")
        request, why = self._made_request(requester, how, case["level"], op)
        return (reader, request) if request else why

    def _made_request(
        self, login: Login, how: str, level: str, op: Operation
    ) -> tuple[str | None, str]:
        key = (login.name, how, level)
        if key not in self._made:
            sent = self.call(login, op, "console" if how == "console" else "rest")
            if not sent["sent"]:
                self._made[key] = (None, f"not sent: {sent['why']}")
            else:
                self._made[key] = (
                    self._request_of(sent, login),
                    answer_word(sent["reply"].get("status")),
                )
        request, answer = self._made[key]
        if request is None:
            return None, answer if answer.startswith("not sent") else (
                f"the call of {login.name} at {level} was answered {answer}, so no request waits"
            )
        return request, ""

    # --- the rule table ------------------------------------------------------------

    def _case_rule_table(self, case: dict[str, Any]) -> list[Line]:
        line = Line(case["id"], "rest_preview", dict(case["expect"]))
        op = self.s.rules.get(case["rule"])
        if op is None:
            return [
                line.not_covered(
                    f"the stand-in file names no operation for the rule {case['rule']}"
                )
            ]
        reply = self.install.rest(
            "POST", "/api/v1/operations/preview", self.s.admin.token, op.body()
        )
        level = reply.body.get("safety_level") if reply.ok else None
        line.got = {"level": level}
        least = line.expected["min_level"]
        if level not in self.levels:
            line.fail(f"the preview gave no risk level (HTTP {reply.code})")
        elif self.levels.index(level) < self.levels.index(least):
            line.fail(f"level {level} is below {least}")
        return [line]


def _expected_of(expect: dict[str, Any], way: str) -> dict[str, Any]:
    """What one way in can show: a call its audit row, a preview and explain who approves."""
    keep = ["answer"]
    keep += ["rule", "caller_kind"] if way in ("rest", "mcp_call", "console") else ["approvers"]
    return {k: expect[k] for k in keep if k in expect}


def _check_answer(line: Line, reply: Reply, key: str) -> Line:
    """Compare the answer, and who approves when the reply shows it."""
    if not reply.ok:
        line.got = {"answer": "no answer"}
        line.fail(f"no answer (HTTP {reply.code}) {reply.error}".strip())
        return line
    body = reply.body
    line.got["answer"] = answer_word(body.get(key))
    if line.got["answer"] != line.expected["answer"]:
        code = (body.get("extras") or {}).get("error_code") or body.get("error") or ""
        line.fail(f"expected {line.expected['answer']}, got {line.got['answer']} {code}".strip())
    shown = body.get("approvers")
    if isinstance(shown, dict):
        shown = shown.get("groups")
    if "approvers" in line.expected and line.got["answer"] == "wait" and isinstance(shown, list):
        line.got["approvers"] = sorted({str(g).removeprefix("MEHO-") for g in shown})
        if line.got["approvers"] != line.expected["approvers"]:
            line.fail(
                f"who may approve: expected {line.expected['approvers']}, "
                f"got {line.got['approvers']}"
            )
    return line


def summary(runner: Runner, url: str) -> str:
    """The short text summary of a run."""
    cells = list(dict.fromkeys(case["id"] for case in runner.cases))
    by_cell: dict[str, list[Line]] = {}
    for line in runner.lines:
        by_cell.setdefault(line.cell, []).append(line)
    covered = [c for c in cells if any(x.result != NOT_COVERED for x in by_cell.get(c, []))]
    failed = [c for c in covered if any(x.result == FAIL for x in by_cell[c])]
    count = {r: sum(1 for x in runner.lines if x.result == r) for r in (PASS, FAIL, NOT_COVERED)}
    text = [
        f"policy plan test, run {runner.install.run_ref}, install {url}",
        f"cells: {len(cells)}; covered: {len(covered)} (passed: {len(covered) - len(failed)}, "
        f"failed: {len(failed)}); not covered: {len(cells) - len(covered)}",
        f"lines: pass {count[PASS]}, fail {count[FAIL]}, not covered {count[NOT_COVERED]}",
        f"requests of this run rejected at the end: {len(runner.requests) - len(runner.left)}; "
        f"still waiting: {len(runner.left)}",
    ]
    for line in runner.lines:
        if line.result == FAIL:
            text.append(
                f"[FAIL] {line.cell} ({line.way}): {line.note}; audit row {line.audit_id or 'none'}"
            )
    for request in runner.left:
        text.append(f"[left] request {request} of the login {runner.requests[request]} still waits")
    return "\n".join(text) + "\n"


def _console_for(stand_in: StandIn, hider: Hider) -> tuple[Any, str]:
    if not any(login.console for login in stand_in.logins.values()):
        return None, "the stand-in file gives no console login"
    from policy_plan_console import ConsoleUnavailableError, PlaywrightConsole

    try:
        return PlaywrightConsole(stand_in.install, hider), ""
    except ConsoleUnavailableError as exc:
        return None, f"the console cannot be used: {exc}"


def main(
    argv: list[str] | None = None,
    env: Mapping[str, str] | None = None,
    console_for: Callable[[StandIn, Hider], tuple[Any, str]] = _console_for,
) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--cases", type=Path, required=True, help="the cases (policy_plan_cases.py)"
    )
    parser.add_argument("--stand-in", type=Path, required=True, help="the stand-in file (YAML)")
    parser.add_argument("--out", type=Path, default=Path("policy-plan-e2e-results.jsonl"))
    args = parser.parse_args(argv)
    hider = Hider()
    cases = json.loads(args.cases.read_text(encoding="utf-8"))
    rules = [case["rule"] for case in cases["cases"] if case["table"] == "rule_table"]
    try:
        stand_in = load_stand_in(
            args.stand_in, os.environ if env is None else env, hider, cases["levels"], rules
        )
    except StandInError as exc:
        print(hider(f"policy_plan_e2e: {exc}"), file=sys.stderr)
        return 2
    run_ref = f"policy-plan-e2e-{uuid.uuid4().hex[:8]}"
    install = Install(stand_in.install, hider, run_ref, stand_in.cli)
    console, problem = console_for(stand_in, hider)
    runner = Runner(cases, stand_in, install, console, problem)
    try:
        code = runner.run()
    except RefusedError as exc:
        print(hider(f"policy_plan_e2e: {exc}"), file=sys.stderr)
        return 2
    finally:
        if console is not None:
            console.close()
    with args.out.open("w", encoding="utf-8") as out:
        for line in runner.lines:
            out.write(hider(json.dumps(asdict(line))) + "\n")
    sys.stdout.write(hider(summary(runner, stand_in.install)))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
