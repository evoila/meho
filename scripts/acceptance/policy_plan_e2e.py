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
caller). A line passes only when every check it expects was made. It
writes one result line per case and way, prints a short summary, and at
the end looks up and rejects every request of this run that may still wait.

It uses REST and MCP. The console way is Task #7715, and the agent-rule
and standing-grant cases are Task #7732: their lines are "not covered".

A result line holds only fixed fields from an answer of MEHO, each checked
to have its shape (a word from a known set, a rule name, an ID). Anything
else is written as its kind and length, never as its text.

It never approves a request. It sends a call that may run (REST or MCP
``call_operation``) only when the stand-in file marks the operation with
``may_run: true``: :meth:`Runner.call` decides that for every way in.

It starts only on a test install: ``yolo_mode`` on, or ``sandbox_mode`` on
while that field exists, in ``/api/v1/health``. The run has one tenant ID,
fixed at the start from the named ``tenant`` or from the admin's health
answer; every login must be able to use it, or the run stops before any call.

Usage::

    python3 scripts/acceptance/policy_plan_cases.py --out cases.json
    python3 scripts/acceptance/policy_plan_e2e.py --cases cases.json \\
        --stand-in stand-in.yaml --out results.jsonl

Exit codes: 0 no case failed; 1 a case failed, a request of the run may
still wait, no cell was covered, or the run stopped early; 2 wrong use, or
an install the runner may not use.
How to read the result: docs/acceptance/policy-plan-e2e.md.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import uuid
from collections.abc import Collection, Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from policy_plan_cases import GROUP_OF_ROLE
from policy_plan_install import Hider, Install, Reply, SecretLeftError, answer_word, quote
from policy_plan_standin import (
    Login,
    Operation,
    StandIn,
    StandInError,
    load_stand_in,
)

PASS, FAIL, NOT_COVERED = "pass", "fail", "not covered"

#: Why every console line, and every request made in the console, is not covered.
CONSOLE_WAY = "not covered: the console way is Task #7715"
#: Why every agent-rule and standing-grant case is not covered.
COVER_TASK = "not covered: the agent-rule cases and the standing-grant cases are Task #7732"

#: The shapes of the fields a result line takes from an answer of MEHO.
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_RULE = re.compile(r"[a-z]+:[a-z_]{1,60}")
_CODE = re.compile(r"[a-z_]{1,80}")
_STATUSES = ("ok", "awaiting_approval", "denied", "error", "unavailable", "rate_limited")
_ANSWERS = ("run", "wait", "refused")
_KINDS = ("person", "personal_agent", "service_agent", "system", "runner")
_GROUPS = ("Readers", "Operators", "Admins")
_MODES = ("on", "off", "missing")


def shape(value: Any, known: Collection[str] = (), pattern: re.Pattern[str] | None = None) -> str:
    """*value* when it has the shape of its field; else only its kind and length."""
    if isinstance(value, str) and (value in known or (pattern and pattern.fullmatch(value))):
        return value
    size = len(value) if isinstance(value, str | list | dict) else 0
    return f"({type(value).__name__} of length {size})"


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


class _Failed(str):
    """Why a case cannot run, when that is a fault and not a missing stand-in."""


#: The statuses of a good answer: a preview answers ``ok``; a call answers
#: its verdict (runs, waits, refused).
_GOOD_PREVIEW = ("ok",)
_GOOD_CALL = ("ok", "awaiting_approval", "denied")

#: Known role limits, as (HTTP code, detail). A case that meets one is "not covered".
_KNOWN_LIMITS = ((403, "insufficient_role"),)


def _limit(reply: Reply) -> bool:
    detail = reply.body.get("detail") if isinstance(reply.body, dict) else None
    return (reply.code, detail) in _KNOWN_LIMITS


def _good(reply: Reply, statuses: tuple[str, ...] = _GOOD_PREVIEW) -> bool:
    """The one test of an answer: HTTP 200, a JSON object, and a good status."""
    return reply.ok and reply.body.get("status") in statuses


def _preview_problem(reply: Reply) -> str | None:
    """None for a good preview; else why: a known role limit, or a :class:`_Failed`."""
    if _good(reply):
        return None
    if _limit(reply):
        return f"a known role limit: the login may not make this call (HTTP {reply.code})"
    status = reply.body.get("status") if isinstance(reply.body, dict) else None
    return _Failed(f"the preview answered HTTP {reply.code} with status {shape(status, _STATUSES)}")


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


def _tenant_of(reply: Reply) -> str | None:
    """The tenant ID of a health answer, when it has the shape of an ID; else None."""
    operator = reply.body.get("operator") if reply.ok else None
    tenant = operator.get("tenant_id") if isinstance(operator, dict) else None
    return tenant if isinstance(tenant, str) and _UUID.fullmatch(tenant) else None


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
        f"{shape(body.get('yolo_mode', 'missing'), _MODES)}, sandbox_mode: "
        f"{shape(body.get('sandbox_mode', 'missing'), _MODES)}). Run it only on a test install."
    )


class Runner:
    """Runs the cases on one install. :meth:`run` gives the exit code."""

    def __init__(
        self,
        cases: dict[str, Any],
        stand_in: StandIn,
        install: Install,
    ) -> None:
        self.levels: list[str] = cases["levels"]
        self.cases: list[dict[str, Any]] = cases["cases"]
        self.s = stand_in
        self.install = install
        self.lines: list[Line] = []
        #: request id -> login name; work reference -> login name, until its answer is clear.
        self.requests: dict[str, str] = {}
        self.open_refs: dict[str, str] = {}
        self.left: list[str] = []
        self.rejected = 0
        self._made: dict[tuple[str, str, str], tuple[str | None, str]] = {}
        self._level_problem: dict[str, str] = {}
        self._count = 0

    # --- start and end --------------------------------------------------------

    def start(self) -> None:
        """Fix the tenant ID and check every login with it; then the level of each operation."""
        admin = self.install.rest("GET", "/api/v1/health", self.s.admin.token)
        check_test_install(admin)
        tenant = _tenant_of(admin)
        if not tenant:
            raise RefusedError(
                "refused: the admin's health answer names no tenant; "
                "name the test tenant in the stand-in file (tenant)"
            )
        self.install.tenant = tenant
        for login in self.s.logins.values():
            reply = self.install.rest("GET", "/api/v1/health", login.token)
            # A role limit comes after the tenant check: that login may use the tenant.
            if not _limit(reply) and _tenant_of(reply) != tenant:
                raise RefusedError(
                    f"refused: the login {login.name} cannot work in the tenant {tenant} "
                    f"(HTTP {reply.code})"
                )
        for level, op in self.s.levels.items():
            reply = self.install.rest(
                "POST", "/api/v1/operations/preview", self.s.admin.token, op.body()
            )
            problem = _preview_problem(reply)
            got = reply.body.get("safety_level") if problem is None else None
            if problem is not None:
                self._level_problem[level] = _Failed(f"{op.op_id} for {level}: {problem}")
            elif got != level:
                self._level_problem[level] = (
                    f"the stand-in operation {op.op_id} for {level} has the level "
                    f"{shape(got, self.levels)} here"
                )

    def run(self) -> int:
        self.start()
        try:
            for case in self.cases:
                handler = getattr(self, f"_case_{case['table']}")
                # Each way in saves its own line when it finishes.
                self.lines.extend(handler(case))
        finally:
            self.reject_all()
        failed = any(line.result == FAIL for line in self.lines)
        covered = any(line.result != NOT_COVERED for line in self.lines)
        return 1 if failed or self.left or not covered else 0

    def reject_all(self) -> None:
        """Look up each call of this run with no clear answer, then reject every request found.

        Each lookup and each reject stands alone: any fault gives a ``[left]`` line.
        """
        for ref, name in self.open_refs.items():
            try:
                self._look_up(ref, name)
            except Exception as exc:
                self.left.append(f"work reference {ref} of the login {name}: {type(exc).__name__}")
        for request, name in self.requests.items():
            try:
                self._reject(request, name)
            except Exception as exc:
                self.left.append(f"request {request} of the login {name}: {type(exc).__name__}")

    def _look_up(self, ref: str, name: str) -> None:
        found = self.install.rest(
            "GET", f"/api/v1/approvals?status=all&work_ref={quote(ref)}", self.s.admin.token
        )
        if found.code != 200 or not isinstance(found.body, list):
            self.left.append(
                f"work reference {ref} of the login {name}: the lookup answered HTTP {found.code}"
            )
            return
        for request in found.body:
            if not isinstance(request, dict) or request.get("work_ref") != ref:
                continue
            rid = request.get("id")
            if isinstance(rid, str) and _UUID.fullmatch(rid):
                self.requests[rid] = name
            else:
                self.left.append(
                    f"work reference {ref} of the login {name}: a request was found "
                    "that cannot be rejected (it shows no id)"
                )

    def _reject(self, request: str, name: str) -> None:
        reason = (
            f"{self.install.run_ref}: rejected by the policy plan test runner at the end of its run"
        )
        reply = self.install.rest(
            "POST",
            f"/api/v1/approvals/{quote(request)}/reject",
            self.s.admin.token,
            {"reason": reason},
        )
        if reply.ok:
            self.rejected += 1
            return
        # A 409 can mean that someone approved it: that is not clean.
        detail = reply.body.get("detail") if isinstance(reply.body, dict) else None
        self.left.append(
            f"request {request} of the login {name}: the reject answered "
            f"HTTP {reply.code} {shape(detail, pattern=_CODE)}"
        )

    # --- calls ------------------------------------------------------------------

    def _ref(self) -> str:
        self._count += 1
        return f"{self.install.run_ref}-{self._count}"

    def _preview(self, login: Login, op: Operation, way: str, ref: str) -> Reply:
        if way == "mcp":
            return self.install.mcp(login.token, "preview_operation", op.body(), ref)
        return self.install.rest("POST", "/api/v1/operations/preview", login.token, op.body(), ref)

    def call(self, login: Login, op: Operation, way: str) -> dict[str, Any]:
        """Send one call that may run; ``{"sent": False, "why": ...}`` when it may not be sent.

        The one place that decides: only an operation with ``may_run: true`` is
        sent, on every way in. Its work reference is kept until its answer is clear.
        """
        if not op.may_run:
            return {"sent": False, "why": f"the stand-in file does not let {op.op_id} run"}
        ref = self._ref()
        body = op.body()
        preview = self._preview(login, op, way, ref)
        problem = _preview_problem(preview)
        if isinstance(problem, _Failed):
            return {"sent": False, "failed": problem}
        if problem is not None:
            return {"sent": False, "why": problem}
        if preview.body.get("preview_hash"):
            body["preview_hash"] = preview.body["preview_hash"]
        self.open_refs[ref] = login.name
        if way == "mcp":
            answer = self.install.mcp(login.token, "call_operation", body, ref)
        else:
            answer = self.install.rest("POST", "/api/v1/operations/call", login.token, body, ref)
        reply = answer.body if isinstance(answer.body, dict) else {}
        if _good(answer, _GOOD_CALL) and answer_word(reply.get("status")) in ("run", "refused"):
            del self.open_refs[ref]
        return {"sent": True, "ref": ref, "reply": reply, "code": answer.code}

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
        if not isinstance(request, str) or not _UUID.fullmatch(request):
            return None
        self.requests[request] = login.name
        self.open_refs.pop(sent["ref"], None)
        return request

    def audit_row(self, reply: dict[str, Any], ref: str, op: Operation) -> dict[str, Any] | None:
        token = self.s.admin.token
        audit_id = reply.get("audit_id")
        if isinstance(audit_id, str) and _UUID.fullmatch(audit_id):
            found = self.install.rest("GET", f"/api/v1/audit/show/{audit_id}", token)
            return found.body if found.ok else None
        found = self.install.rest("GET", f"/api/v1/audit/by-work-ref/{quote(ref)}", token)
        rows = found.body.get("rows", []) if found.ok else []
        return next(
            (r for r in rows if r.get("op_id") == op.op_id and r.get("policy_decision")), None
        )

    # --- the columns: default policy and hard limit ------------------------------

    def _case_default_policy(self, case: dict[str, Any]) -> list[Line]:
        key = case["caller"]
        login = self.s.callers.get(key)
        op = self.s.levels.get(case["level"])
        lines = self.lines
        for way in case["ways"]:
            line = Line(case["id"], way, _expected_of(case["expect"], way))
            if way == "console":
                # Decided first: no login, operation or setup result counts here.
                lines.append(line.not_covered(CONSOLE_WAY))
            elif case["cover"] != "none":
                lines.append(line.not_covered(COVER_TASK))
            elif login is None:
                lines.append(
                    line.not_covered(f"the stand-in file names no login for callers.{key}")
                )
            elif op is None:
                lines.append(
                    line.not_covered(f"the stand-in file names no operation for {case['level']}")
                )
            elif case["level"] in self._level_problem:
                lines.append(_mark(line, self._level_problem[case["level"]]))
            else:
                lines.append(self._column_way(line, case, way, login, op))
        return []

    _case_hard_limit = _case_default_policy

    def _column_way(
        self, line: Line, case: dict[str, Any], way: str, login: Login, op: Operation
    ) -> Line:
        if way == "explain":
            return self._explain(line, case["caller"], login, op)
        if way == "mcp_preview":
            reply = self.install.mcp(login.token, "preview_operation", op.body(), self._ref())
            if not _good(reply):
                line.fail(str(_preview_problem(reply)))
                return line
            return _check_answer(line, reply, "policy_verdict")
        return self._real_call(line, case["level"], login, op, way)

    def _real_call(self, line: Line, level: str, login: Login, op: Operation, way: str) -> Line:
        kind = {"rest": "rest", "mcp_call": "mcp"}[way]
        sent = self.call(login, op, kind)
        if sent.get("failed"):
            line.fail(f"not sent: {sent['failed']}")
            return line
        if not sent["sent"]:
            return line.not_covered(f"not sent: {sent['why']}")
        reply = sent["reply"]
        # What MEHO already wrote stays on the line, also when the call failed.
        row = self.audit_row(reply, sent["ref"], op)
        if row is not None:
            line.audit_id = shape(row.get("id"), pattern=_UUID)
        if not _good(Reply(sent["code"], reply), _GOOD_CALL):
            status = shape(reply.get("status"), _STATUSES)
            line.fail(f"the call answered HTTP {sent['code']} with status {status}")
            return line
        request = self._request_of(sent, login)
        self._made[(login.name, "token", level)] = (request, answer_word(reply.get("status")))
        _check_answer(line, Reply(200, reply), "status")
        if row is None:
            line.fail("no audit row found for the call")
            return line
        line.got["rule"] = shape(row.get("policy_rule"), pattern=_RULE)
        line.got["caller_kind"] = shape(row.get("caller_kind"), _KINDS)
        for key in ("rule", "caller_kind"):
            if line.expected[key] is None:
                line.note = "the rule name is not covered: the model names no rule for this answer"
            elif line.got[key] != line.expected[key]:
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
            return [_mark(line, found)]
        reader, request = found
        reply = self.install.rest("GET", f"/api/v1/approvals/{quote(request)}", reader.token)
        if reply.code == 403:
            line.got = {"may_approve": False, "reason": "no approvals access (HTTP 403)"}
        elif reply.ok and isinstance(reply.body.get("may_approve"), bool):
            line.got = {
                "may_approve": reply.body["may_approve"],
                "reason": shape(reply.body.get("may_approve_reason"), pattern=_CODE),
            }
        elif reply.ok:
            line.fail("the request shows no may_approve (true or false)")
            return [line]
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
        if how == "console":
            return CONSOLE_WAY
        requester = reader if who == "reader" else self.s.callers.get(who)
        if requester is None:
            return f"the stand-in file names no login for callers.{who}"
        if case["relation"] == "other_person" and requester.name == reader.name:
            return "the approver is the person who made the request"
        op = self.s.levels.get(case["level"])
        if op is None or case["level"] in self._level_problem:
            return self._level_problem.get(
                case["level"], f"the stand-in file names no operation for {case['level']}"
            )
        request, why = self._made_request(requester, how, case["level"], op)
        return (reader, request) if request else why

    def _made_request(
        self, login: Login, how: str, level: str, op: Operation
    ) -> tuple[str | None, str]:
        key = (login.name, how, level)
        if key not in self._made:
            sent = self.call(login, op, "rest")
            if sent.get("failed"):
                self._made[key] = (None, _Failed(f"not sent: {sent['failed']}"))
            elif not sent["sent"]:
                self._made[key] = (None, f"not sent: {sent['why']}")
            elif not _good(Reply(sent["code"], sent["reply"]), _GOOD_CALL):
                self._made[key] = (None, _Failed(f"the call answered HTTP {sent['code']}"))
            else:
                self._made[key] = (
                    self._request_of(sent, login),
                    answer_word(sent["reply"].get("status")),
                )
        request, answer = self._made[key]
        if request is None:
            if isinstance(answer, _Failed) or answer.startswith("not sent"):
                return None, answer
            why = f"the call of {login.name} at {level} was answered {answer}, so no request waits"
            return None, why if answer == "run" else _Failed(why)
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
        if not _good(reply):
            line.fail(str(_preview_problem(reply)))
            return [line]
        level = shape(reply.body.get("safety_level"), self.levels)
        line.got = {"level": level}
        least = line.expected["min_level"]
        if level not in self.levels:
            line.fail(f"the preview gave no risk level (HTTP {reply.code})")
        elif self.levels.index(level) < self.levels.index(least):
            line.fail(f"level {level} is below {least}")
        return [line]


def _mark(line: Line, why: str) -> Line:
    """*line* failed when *why* is a fault, else not covered."""
    if isinstance(why, _Failed):
        line.fail(why)
        return line
    return line.not_covered(why)


def _expected_of(expect: dict[str, Any], way: str) -> dict[str, Any]:
    """What one way in can show: a call its audit row, a preview and explain who approves."""
    keep = ["answer"]
    keep += ["rule", "caller_kind"] if way in ("rest", "mcp_call", "console") else ["approvers"]
    return {k: expect[k] for k in keep if k in expect}


def _check_answer(line: Line, reply: Reply, key: str) -> Line:
    """Compare the answer, and who approves when the reply shows it.

    Only shaped fields of the reply go into the line (:func:`shape`).
    """
    if not reply.ok:
        line.got = {"answer": "no answer"}
        line.fail(f"no answer (HTTP {reply.code}) {reply.error}".strip())
        return line
    body = reply.body
    line.got["answer"] = shape(answer_word(body.get(key)), _ANSWERS)
    if line.got["answer"] != line.expected["answer"]:
        extras = body.get("extras") if isinstance(body.get("extras"), dict) else {}
        code = extras.get("error_code") or body.get("error")
        code = shape(code, pattern=_CODE) if code else ""
        line.fail(f"expected {line.expected['answer']}, got {line.got['answer']} {code}".strip())
    shown = body.get("approvers")
    if isinstance(shown, dict):
        shown = shown.get("groups")
    if "approvers" in line.expected and line.got["answer"] == "wait":
        if not isinstance(shown, list):
            line.fail("the answer shows no list of who may approve")
            return line
        groups = {g.removeprefix("MEHO-") if isinstance(g, str) else g for g in shown}
        line.got["approvers"] = sorted({shape(g, _GROUPS) for g in groups})
        if line.got["approvers"] != line.expected["approvers"]:
            line.fail(
                f"who may approve: expected {', '.join(line.expected['approvers'])}, "
                f"got {', '.join(line.got['approvers'])}"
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
        f"requests of this run rejected at the end: {runner.rejected}; "
        f"may still wait: {len(runner.left)}",
    ]
    if not covered:
        text.append("[FAIL] no cell was covered")
    for line in runner.lines:
        if line.result == FAIL:
            text.append(
                f"[FAIL] {line.cell} ({line.way}): {line.note}; audit row {line.audit_id or 'none'}"
            )
    for left in runner.left:
        text.append(f"[left] {left}")
    return "\n".join(text) + "\n"


def _out(hider: Hider, text: str, to: Any) -> bool:
    """The one writer of the tool: hide, check for every secret, then write to a path or stream.

    Nothing is written, and it gives False, when a secret value is still in the text.
    """
    try:
        text = hider.safe(text)
    except SecretLeftError:
        return False
    if isinstance(to, Path):
        to.write_text(text, encoding="utf-8")
    else:
        to.write(text)
    return True


def _say(hider: Hider, text: str) -> None:
    if not _out(hider, f"policy_plan_e2e: {text}\n", sys.stderr):
        sys.stderr.write("policy_plan_e2e: a message was held back: it held a secret value\n")


def main(
    argv: list[str] | None = None,
    env: Mapping[str, str] | None = None,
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
        _say(hider, str(exc))
        return 2
    run_ref = f"policy-plan-e2e-{uuid.uuid4().hex[:8]}"
    install = Install(stand_in.install, hider, run_ref, stand_in.cli, stand_in.tenant)
    runner = Runner(cases, stand_in, install)
    try:
        code = runner.run()
    except RefusedError as exc:
        _say(hider, str(exc))
        return 2
    except Exception as exc:
        # Only the kind of fault: its text may hold a value. What ran is still written.
        _say(hider, f"the run stopped: {type(exc).__name__}")
        code = 1
    text = "".join(json.dumps(hider.hide(asdict(x))) + "\n" for x in runner.lines)
    if not _out(hider, text, args.out):
        _say(hider, "nothing written: a secret value is still in the result")
        return 1
    if not _out(hider, summary(runner, stand_in.install), sys.stdout):
        _say(hider, "the summary was held back: a secret value is still in it")
        return 1
    return code


if __name__ == "__main__":
    raise SystemExit(main())
