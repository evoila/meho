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
the end rejects every request of this run that may still wait.

It rejects only a request whose ID came back from its own call in this run
and that carries that call's work reference; a read afterwards must show
it rejected. Anything else (a call with no clear answer, a reject that is
not confirmed) is a ``[left]`` line and exit code 1.

It uses REST and MCP. The console way is Task #7715, and the agent-rule
and standing-grant cases are Task #7732: their lines are "not covered".

A "who approves" case whose request can never wait (the cases say so) is
"proven by test": no run can cover it, and its note names the tests in the
repo that prove it (:data:`PROVEN_BY`). That holds only when a named test
checks the cell and the case's answer equals the answer that test expects,
read from a data file made from the tests' own tables
(``policy_plan_pinned.json``, read by ``policy_plan_pinned.py``). A cell no named
test checks is "not covered", and so is a "Reader never waits" case of
another role or another relation. When the answers differ, the line is
"differs from the test": the cell counts as not covered, the summary names
it, and the run ends with exit code 1. A data file that cannot be read
(missing, not JSON, a table missing) gives the same "differs from the
test" line for each cell it touches, and the run goes on to the next case.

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

A login with a refresh token renews its token during the run. When a
renewal fails, the run starts no new case, still tries the clean-up, and
ends with exit code 1.

Before the first case it sends one HEAD request, with no token, to the
install and one to the token address. When one gets no HTTP answer, the run
stops there with one line that says why (for example "the server's
certificate is not trusted: ..."), and ends with exit code 1.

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

from policy_plan_cases import GROUP_OF_ROLE, REQUESTER_KINDS
from policy_plan_install import (
    Hider,
    Install,
    RenewalError,
    Reply,
    SecretLeftError,
    answer_word,
    quote,
    reach,
)
from policy_plan_pinned import (
    PinnedTableError,
    approve_answer,
    approve_covers,
    grid_answer,
    grid_covers,
)
from policy_plan_standin import (
    Login,
    Operation,
    StandIn,
    StandInError,
    load_stand_in,
)

PASS, FAIL, NOT_COVERED, PROVEN = "pass", "fail", "not covered", "proven by test"
DIFFERS = "differs from the test"

APPROVE_TABLE_TEST = (
    "backend/tests/test_policy_approve_rule.py::test_every_cell_of_the_approve_table"
)
DEFAULT_GRID_TEST = "backend/tests/test_policy_model.py::test_every_cell_of_the_default_grid"

#: For each ``request`` of a "who approves" case that can never wait: why,
#: and the tests in the repo that prove the cell instead of a run.
PROVEN_BY: dict[str, tuple[str, tuple[str, ...]]] = {
    "runs_at_once": (
        "the call that would make the request runs at once, so no request waits",
        (DEFAULT_GRID_TEST, APPROVE_TABLE_TEST),
    ),
    "reader_never_waits": (
        "a Reader's own call never waits: a change is refused, a plain read runs at once",
        (
            "backend/tests/test_reader_change_refused.py::test_a_reader_call_of_each_kind_is_refused",
            "backend/tests/test_reader_change_refused.py::test_a_reader_plain_read_runs_at_once",
            APPROVE_TABLE_TEST,
        ),
    ),
}

#: The only cells where a Reader's own call makes the request.
_READER_OWN = ("own", "own_agent")
#: Why a "Reader never waits" case of another role or relation is not covered.
NOT_READER_OWN = "not covered: those tests prove only a Reader's own call; this cell is not one"
#: Why a cell that no named test checks is not covered.
NOT_PINNED = "not covered: the named test does not cover this cell"

#: Why every console line, and every request made in the console, is not covered.
CONSOLE_WAY = "not covered: the console way is Task #7715"
#: Why every agent-rule and standing-grant case is not covered.
COVER_TASK = "not covered: the agent-rule cases and the standing-grant cases are Task #7732"
#: Why an explain line of an operation with parameters is not covered: explain
#: asks about a call with no parameters, so it cannot ask the same call.
EXPLAIN_PARAMS = "not covered: meho policy explain cannot send the call's parameters"

#: The shapes of the fields a result line takes from an answer of MEHO.
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_RULE = re.compile(r"[a-z]+:[a-z_]{1,60}")
_STATUSES = ("ok", "awaiting_approval", "denied", "error", "unavailable", "rate_limited")
_ANSWERS = ("run", "wait", "refused")
_KINDS = ("person", "personal_agent", "service_agent", "system", "runner")
_GROUPS = ("Readers", "Operators", "Admins")
_MODES = ("on", "off", "missing")
_REQUEST_STATUSES = ("pending", "approved", "rejected", "expired", "withdrawn")

#: The codes that MEHO itself defines and a result line may show. Any other
#: value is written as its kind and length: a pattern cannot tell a code
#: from a secret word.
_ERROR_CODES = (
    "unknown_op",
    "unknown_connector",
    "invalid_params",
    "rate_limited",
    "policy_denied",
    "preview_required",
    "preview_binding_required",
    "preview_hash_mismatch",
    "preview_unavailable",
    "write_capability_denied",
    "target_required",
    "no_target",
    "no_connector",
    "not_found",
    "connector_error",
    "connector_timeout",
    "connector_auth_failed",
    "dispatch_error",
)
#: The ``detail`` codes of an approvals answer that is not HTTP 200.
_DETAILS = (
    "insufficient_role",
    "approval_request_not_found",
    "approval_request_already_approved",
    "approval_request_already_rejected",
    "approval_request_already_expired",
    "approval_request_already_withdrawn",
    "tenant_not_member",
    "tenant_not_found",
)
#: ``may_approve_reason`` (``ApproveRightReason`` of the backend).
_REASONS = (
    "ok",
    "own_change",
    "wrong_group",
    "role_too_low",
    "rights_change",
    "no_approval_access",
    "not_a_person",
    "not_pending",
    "not_routed",
)


def shape(value: Any, known: Collection[str] = (), pattern: re.Pattern[str] | None = None) -> str:
    """*value* when it has the shape of its field; else only its kind and length."""
    if isinstance(value, str) and (value in known or (pattern and pattern.fullmatch(value))):
        return value
    size = len(value) if isinstance(value, str | list | dict) else 0
    return f"({type(value).__name__} of length {size})"


#: Who makes the request that the approver reads, per relation:
#: (whose login, and whether it calls in the console or with its token).
#: ``reader`` is the approver's own login; ``requesters.*`` is the login
#: that the stand-in file names for that relation.
_REQUESTER = {
    "own": ("reader", "console"),
    "own_agent": ("reader", "token"),
    "any_agent": ("requesters.any_agent", "token"),
    "unknown_requester": ("requesters.unknown_requester", "token"),
    "other_person": ("person", "console"),
}

#: What ``people_behind_known`` on the request must say, per relation that
#: the stand-in file states.
_PEOPLE_KNOWN = {"any_agent": True, "unknown_requester": False}


class RefusedError(RuntimeError):
    """The runner may not start."""


class UnreachableError(RuntimeError):
    """The install or the token address gave no HTTP answer. Its text is the runner's own."""


class _Failed(str):
    """Why a case cannot run, when that is a fault and not a missing stand-in."""


#: The statuses of a good answer: a preview answers ``ok``; a call answers
#: its verdict (runs, waits, refused).
_GOOD_PREVIEW = ("ok",)
_GOOD_CALL = ("ok", "awaiting_approval", "denied")

#: Known role limits, as (HTTP code, detail). A case that meets one is "not covered".
_KNOWN_LIMITS = ((403, "insufficient_role"),)


def _http(reply: Reply) -> str:
    """``HTTP <code>``, and the runner's own words of why a call failed, when it has them."""
    if reply.code:
        return f"HTTP {reply.code}: {reply.error}" if reply.error else f"HTTP {reply.code}"
    return f"no HTTP answer: {reply.error}" if reply.error else "no HTTP answer"


def _answered(reply: Reply) -> str:
    """``answered HTTP <code>``, or ``gave no HTTP answer: <why>``."""
    return f"answered {_http(reply)}" if reply.code else f"gave {_http(reply)}"


def _detail(reply: Reply, detail: Any) -> str:
    """The shaped ``detail`` of an HTTP answer, after a space; nothing without an answer."""
    return f" {shape(detail, _DETAILS)}" if reply.code else ""


def _call_problem(answer: Reply) -> str:
    """Why a call is not good: its HTTP code and status, or why it got no HTTP answer."""
    if not answer.code:
        return f"the call {_answered(answer)}"
    status = answer.body.get("status") if isinstance(answer.body, dict) else None
    return f"the call answered {_http(answer)} with status {shape(status, _STATUSES)}"


def _limit(reply: Reply) -> bool:
    detail = reply.body.get("detail") if isinstance(reply.body, dict) else None
    return (reply.code, detail) in _KNOWN_LIMITS


def _good(reply: Reply, statuses: tuple[str, ...] = _GOOD_PREVIEW) -> bool:
    """The one test of an answer: HTTP 200, a JSON object, and a good status."""
    return reply.ok and reply.body.get("status") in statuses


def _good_preview(reply: Reply, unavailable_ok: Mapping[str, bool]) -> bool:
    """A good preview: ``ok``; or ``unavailable`` where the plan allows it.

    An ``unavailable`` preview still shows the level and the answer. It is
    good only for a level whose row of the plan allows it (*unavailable_ok*,
    from the cases file); for any other level, or no level, it is not.
    """
    if _good(reply):
        return True
    if not _good(reply, ("unavailable",)):
        return False
    level = reply.body.get("safety_level")
    return isinstance(level, str) and unavailable_ok.get(level, False) is True


def _preview_problem(reply: Reply, unavailable_ok: Mapping[str, bool]) -> str | None:
    """None for a good preview; else why: a known role limit, or a :class:`_Failed`."""
    if _good_preview(reply, unavailable_ok):
        return None
    if _limit(reply):
        return f"a known role limit: the login may not make this call ({_http(reply)})"
    if not reply.code:
        return _Failed(f"the preview {_answered(reply)}")
    status = reply.body.get("status") if isinstance(reply.body, dict) else None
    return _Failed(f"the preview answered {_http(reply)} with status {shape(status, _STATUSES)}")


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

    def proven(self, request: str) -> Line:
        why, tests = PROVEN_BY[request]
        self.result = PROVEN
        self.note = f"proven by test: {why}; {', '.join(tests)}"
        return self

    def differs(self, why: str) -> Line:
        self.result = DIFFERS
        self.note = f"differs from the test: {why}"
        return self


def _tenant_of(reply: Reply) -> str | None:
    """The tenant ID of a health answer, when it has the shape of an ID; else None."""
    operator = reply.body.get("operator") if reply.ok else None
    tenant = operator.get("tenant_id") if isinstance(operator, dict) else None
    return tenant if isinstance(tenant, str) and _UUID.fullmatch(tenant) else None


def check_test_install(reply: Reply) -> None:
    """Raise :class:`RefusedError` unless the health answer says this is a test install."""
    if not reply.ok:
        raise RefusedError(f"refused: /api/v1/health {_answered(reply)}; it must answer 200")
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
        #: level -> may its preview answer ``unavailable`` (the plan says).
        self.unavailable_ok: dict[str, bool] = cases.get("preview_may_be_unavailable", {})
        self.s = stand_in
        self.install = install
        self.lines: list[Line] = []
        #: request id -> login name: only requests that this run may reject.
        self.requests: dict[str, str] = {}
        #: work reference -> login name, until the call's answer is clear.
        self.open_refs: dict[str, str] = {}
        #: request id -> ``people_behind_known`` as the admin read it.
        self.people_known: dict[str, Any] = {}
        self.left: list[str] = []
        self.rejected = 0
        #: Why the clean-up could not renew the admin's token (None: it could, or had no need).
        self.cleanup_renewal: RenewalError | None = None
        self._made: dict[tuple[str, str, str], tuple[str | None, str]] = {}
        self._level_problem: dict[str, str] = {}
        self._count = 0

    # --- start and end --------------------------------------------------------

    def check_reach(self) -> None:
        """Raise :class:`UnreachableError` when the install or the token address gives no answer."""
        places = [("the install", self.install.url.rstrip("/") + "/api/v1/health")]
        if self.s.renew is not None:
            places.append(("the token address (renew.token_url)", self.s.renew.token_url))
        for what, url in places:
            why = reach(url, self.s.ca_file)
            if why:
                raise UnreachableError(f"{what} cannot be reached: {why}")

    def start(self) -> None:
        """Fix the tenant ID and check every login with it; then the level of each operation."""
        admin = self.install.rest("GET", "/api/v1/health", self.s.admin.key)
        check_test_install(admin)
        tenant = _tenant_of(admin)
        if not tenant:
            raise RefusedError(
                "refused: the admin's health answer names no tenant; "
                "name the test tenant in the stand-in file (tenant)"
            )
        self.install.tenant = tenant
        for login in self.s.logins.values():
            reply = self.install.rest("GET", "/api/v1/health", login.key)
            # A role limit comes after the tenant check: that login may use the tenant.
            if not _limit(reply) and _tenant_of(reply) != tenant:
                raise RefusedError(
                    f"refused: the login {login.name} cannot work in the tenant {tenant} "
                    f"({_http(reply)})"
                )
        for level, op in self.s.levels.items():
            reply = self.install.rest(
                "POST", "/api/v1/operations/preview", self.s.admin.key, op.body()
            )
            problem = _preview_problem(reply, self.unavailable_ok)
            got = reply.body.get("safety_level") if problem is None else None
            if problem is not None:
                self._level_problem[level] = _Failed(f"{op.op_id} for {level}: {problem}")
            elif got != level:
                self._level_problem[level] = (
                    f"the stand-in operation {op.op_id} for {level} has the level "
                    f"{shape(got, self.levels)} here"
                )

    def run(self) -> int:
        self.check_reach()
        self.start()
        try:
            for case in self.cases:
                handler = getattr(self, f"_case_{case['table']}")
                # Each way in saves its own line when it finishes.
                self.lines.extend(handler(case))
        finally:
            self.reject_all()
        failed = any(line.result in (FAIL, DIFFERS) for line in self.lines)
        covered = any(line.result in (PASS, FAIL) for line in self.lines)
        bad = failed or self.left or not covered or self.cleanup_renewal is not None
        return 1 if bad else 0

    def reject_all(self) -> None:
        """Reject every request of this run; each call with no clear answer is a ``[left]`` line.

        A call with no clear answer is never cleaned: its request may still be
        made after any lookup. The lookup only names what it finds, so a person
        can reject it. Each lookup and each reject stands alone: any fault
        gives a ``[left]`` line.

        It renews the admin's token first, so it can reject also after a long
        run. When that renewal, or a later one that falls due, fails, it keeps
        the error in :attr:`cleanup_renewal` and still makes every call below
        with the token in hand, which may still work; a call that fails is a
        ``[left]`` line.
        """
        key = self.s.admin.key
        if key.can_renew:
            key.keep_token_on_failure()
            try:
                key.renew()
            except RenewalError as exc:
                self.cleanup_renewal = exc
                key.renew_only_on_401()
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
        if self.cleanup_renewal is None:
            self.cleanup_renewal = key.failed_renewal

    def _look_up(self, ref: str, name: str) -> None:
        """One ``[left]`` line for *ref*, with the requests the lookup finds now."""
        where = f"work reference {ref} of the login {name}: the call gave no clear answer"
        found = self.install.rest(
            "GET", f"/api/v1/approvals?status=all&work_ref={quote(ref)}", self.s.admin.key
        )
        if found.code != 200 or not isinstance(found.body, list):
            self.left.append(f"{where}; the lookup {_answered(found)}")
            return
        ids, without_id = [], 0
        for request in found.body:
            if not isinstance(request, dict) or request.get("work_ref") != ref:
                continue
            rid = request.get("id")
            if isinstance(rid, str) and _UUID.fullmatch(rid):
                ids.append(rid)
            else:
                without_id += 1
        if ids:
            self.left.append(f"{where}; not rejected, check by hand: request {', '.join(ids)}")
        if without_id:
            self.left.append(f"{where}; a request was found that shows no id")
        if not ids and not without_id:
            self.left.append(f"{where}; no request found yet, one may still be made")

    def _reject(self, request: str, name: str) -> None:
        reason = (
            f"{self.install.run_ref}: rejected by the policy plan test runner at the end of its run"
        )
        reply = self.install.rest(
            "POST",
            f"/api/v1/approvals/{quote(request)}/reject",
            self.s.admin.key,
            {"reason": reason},
        )
        where = f"request {request} of the login {name}"
        if not reply.ok:
            # A 409 can mean that someone approved it: that is not clean.
            detail = reply.body.get("detail") if isinstance(reply.body, dict) else None
            self.left.append(f"{where}: the reject {_answered(reply)}{_detail(reply, detail)}")
            return
        answer = reply.body
        if answer.get("decision") != "rejected" or answer.get("approval_request_id") != request:
            self.left.append(f"{where}: the reject answer does not confirm the reject")
            return
        read = self.install.rest("GET", f"/api/v1/approvals/{quote(request)}", self.s.admin.key)
        status = read.body.get("status") if read.ok else None
        if status != "rejected":
            self.left.append(
                f"{where}: a read after the reject does not show it rejected "
                f"({_http(read)}, status {shape(status, _REQUEST_STATUSES)})"
            )
            return
        self.rejected += 1

    # --- calls ------------------------------------------------------------------

    def _ref(self) -> str:
        self._count += 1
        return f"{self.install.run_ref}-{self._count}"

    def _preview(self, login: Login, op: Operation, way: str, ref: str) -> Reply:
        if way == "mcp":
            return self.install.mcp(login.key, "preview_operation", op.body(), ref)
        return self.install.rest("POST", "/api/v1/operations/preview", login.key, op.body(), ref)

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
        problem = _preview_problem(preview, self.unavailable_ok)
        if isinstance(problem, _Failed):
            return {"sent": False, "failed": problem}
        if problem is not None:
            return {"sent": False, "why": problem}
        if preview.body.get("preview_hash"):
            body["preview_hash"] = preview.body["preview_hash"]
        self.open_refs[ref] = login.name
        try:
            if way == "mcp":
                answer = self.install.mcp(login.key, "call_operation", body, ref)
            else:
                answer = self.install.rest("POST", "/api/v1/operations/call", login.key, body, ref)
        except RenewalError:
            # The renewal failed before the call was sent, or after MEHO answered
            # HTTP 401: the call was not taken, so no request can come from it.
            self.open_refs.pop(ref, None)
            raise
        reply = answer.body if isinstance(answer.body, dict) else {}
        # Every answer, good or failed, may name the request that the call saved.
        request = self._collect(reply, ref, login)
        if _good(answer, _GOOD_CALL) and answer_word(reply.get("status")) in ("run", "refused"):
            self.open_refs.pop(ref, None)
        return {
            "sent": True,
            "ref": ref,
            "reply": reply,
            "code": answer.code,
            "error": answer.error,
            "request": request,
        }

    def _collect(self, reply: dict[str, Any], ref: str, login: Login) -> str | None:
        """The one place that collects the request IDs of the run's own calls.

        It reads every answer of a call, good or failed. A request is this
        run's only when a read shows the call's own work reference; only then
        may the cleanup reject it. A call without such a request keeps its work
        reference open: a ``[left]`` line.
        """
        extras = reply.get("extras")
        request = extras.get("approval_request_id") if isinstance(extras, dict) else None
        if not isinstance(request, str) or not _UUID.fullmatch(request):
            return None
        read = self.install.rest("GET", f"/api/v1/approvals/{quote(request)}", self.s.admin.key)
        if not read.ok or read.body.get("work_ref") != ref:
            self.left.append(
                f"request {request} of the login {login.name}: the call gave its ID back, "
                f"but a read does not show the call's work reference {ref} "
                f"({_http(read)}); not rejected"
            )
            return None
        self.requests[request] = login.name
        self.people_known[request] = read.body.get("people_behind_known")
        self.open_refs.pop(ref, None)
        return request

    def audit_row(
        self, reply: dict[str, Any], ref: str, op: Operation
    ) -> tuple[dict[str, Any] | None, str | None]:
        """The audit row of a call, and why the lookup failed (None when it worked)."""
        key = self.s.admin.key
        audit_id = reply.get("audit_id")
        if isinstance(audit_id, str) and _UUID.fullmatch(audit_id):
            found = self.install.rest("GET", f"/api/v1/audit/show/{audit_id}", key)
            if not found.ok:
                return None, f"the audit row could not be read ({_http(found)})"
            return found.body, None
        found = self.install.rest("GET", f"/api/v1/audit/by-work-ref/{quote(ref)}", key)
        if not found.ok:
            return None, f"the audit rows could not be looked up ({_http(found)})"
        rows = found.body.get("rows")
        rows = rows if isinstance(rows, list) else []
        row = next(
            (
                r
                for r in rows
                if isinstance(r, dict) and r.get("op_id") == op.op_id and r.get("policy_decision")
            ),
            None,
        )
        return row, None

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
            elif (never := self._never_tested(way, op)) is not None:
                # Decided from the stand-in file alone, before any setup result.
                lines.append(line.not_covered(never))
            elif case["level"] in self._level_problem:
                lines.append(_mark(line, self._level_problem[case["level"]]))
            else:
                lines.append(self._column_way(line, case, way, login, op))
        return []

    def _never_tested(self, way: str, op: Operation) -> str | None:
        """Why the runner can never test this way in for *op*; None when it can.

        Only the stand-in file decides it, so it comes before any call or setup
        result: such a line is "not covered" whatever happens afterwards.
        """
        if way == "explain" and not self.install.cli:
            return "the stand-in file names no meho command line (cli)"
        if way == "explain" and op.params:
            return EXPLAIN_PARAMS
        if way in ("rest", "mcp_call") and not op.may_run:
            return f"not sent: the stand-in file does not let {op.op_id} run"
        return None

    _case_hard_limit = _case_default_policy

    def _column_way(
        self, line: Line, case: dict[str, Any], way: str, login: Login, op: Operation
    ) -> Line:
        if way == "explain":
            return self._explain(line, case["caller"], login, op)
        if way == "mcp_preview":
            reply = self.install.mcp(login.key, "preview_operation", op.body(), self._ref())
            if not _good_preview(reply, self.unavailable_ok):
                line.fail(str(_preview_problem(reply, self.unavailable_ok)))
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
        # What MEHO already wrote stays on the line, also when the call failed:
        # the call's own audit ID first, then the row's.
        given = reply.get("audit_id")
        if isinstance(given, str) and _UUID.fullmatch(given):
            line.audit_id = given
        row, lookup_failed = self.audit_row(reply, sent["ref"], op)
        if row is not None and line.audit_id is None:
            line.audit_id = shape(row.get("id"), pattern=_UUID)
        if lookup_failed:
            line.fail(lookup_failed)
        if not _good(Reply(sent["code"], reply), _GOOD_CALL):
            line.fail(_call_problem(Reply(sent["code"], reply, sent["error"])))
            return line
        request = sent["request"]
        self._made[(login.name, "token", level)] = (request, answer_word(reply.get("status")))
        _check_answer(line, Reply(200, reply), "status")
        if row is None:
            if not lookup_failed:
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
        # No command line, or params: decided before, in _never_tested.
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
        request = case["expect"].get("request", "waits")
        if request in PROVEN_BY:
            # Decided first, from the case alone: no run can make this request wait.
            return [_proven_or_differs(line, case, request)]
        found = self._approve_request(case)
        if isinstance(found, str):
            return [_mark(line, found)]
        reader, request = found
        reply = self.install.rest("GET", f"/api/v1/approvals/{quote(request)}", reader.key)
        detail = reply.body.get("detail") if isinstance(reply.body, dict) else None
        if reply.code == 403 and detail == "insufficient_role":
            # Only this refusal says the role may not approve; any other 403 is a fault.
            line.got = {"may_approve": False, "reason": "insufficient_role"}
        elif reply.ok and isinstance(reply.body.get("may_approve"), bool):
            line.got = {
                "may_approve": reply.body["may_approve"],
                "reason": shape(reply.body.get("may_approve_reason"), _REASONS),
            }
        elif reply.ok:
            line.fail("the request shows no may_approve (true or false)")
            return [line]
        else:
            line.fail(f"reading the request {_answered(reply)}{_detail(reply, detail)}")
            return [line]
        line.note = f"request {request}"
        if case["relation"] in _PEOPLE_KNOWN:
            known = self.people_known.get(request)
            if known is not _PEOPLE_KNOWN[case["relation"]]:
                line.fail(
                    f"the stand-in file names this login for requesters.{case['relation']}, "
                    f"but the request says people_behind_known: {shape_flag(known)}"
                )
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
            return f"the runner knows no requester for the relation {case['relation']}"
        who, how = _REQUESTER[case["relation"]]
        if how == "console":
            return CONSOLE_WAY
        if who == "reader":
            requester: Login | None = reader
        else:
            requester = self.s.requesters.get(who.removeprefix("requesters."))
        if requester is None:
            return f"the stand-in file names no login for {who}"
        if case["relation"] == "other_person" and requester.name == reader.name:
            return "the approver is the person who made the request"
        op = self.s.levels.get(case["level"])
        if op is None:
            return f"the stand-in file names no operation for {case['level']}"
        # Decided from the stand-in file alone, before any setup result.
        never = self._never_tested("rest", op)
        if never is not None:
            return never
        if case["level"] in self._level_problem:
            return self._level_problem[case["level"]]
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
                answer = Reply(sent["code"], error=sent["error"])
                self._made[key] = (None, _Failed(f"the call {_answered(answer)}"))
            else:
                self._made[key] = (sent["request"], answer_word(sent["reply"].get("status")))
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
        reply = self.install.rest("POST", "/api/v1/operations/preview", self.s.admin.key, op.body())
        if not _good_preview(reply, self.unavailable_ok):
            line.fail(str(_preview_problem(reply, self.unavailable_ok)))
            return [line]
        level = shape(reply.body.get("safety_level"), self.levels)
        line.got = {"level": level}
        least = line.expected["min_level"]
        if level not in self.levels:
            line.fail(f"the preview gave no risk level ({_http(reply)})")
        elif self.levels.index(level) < self.levels.index(least):
            line.fail(f"level {level} is below {least}")
        return [line]


def shape_flag(value: Any) -> str:
    """``true``, ``false`` or ``missing`` for a field that must be true or false."""
    if isinstance(value, bool):
        return "true" if value else "false"
    return "missing"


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


def _pinned_differences(case: dict[str, Any], request: str) -> list[str]:
    """Where the case's answer is not the one that the tests named for *request* expect."""
    level, relation = case["level"], case["relation"]
    found = []
    pinned = approve_answer(case["role"], level, relation)
    if pinned != case["expect"]["may_approve"]:
        found.append(
            f"the plan says may approve {case['expect']['may_approve']}, "
            f"{APPROVE_TABLE_TEST} expects {pinned}"
        )
    if request == "runs_at_once":
        for kind in REQUESTER_KINDS[relation]:
            answer = grid_answer(level, kind)
            if answer != "run":
                found.append(
                    f"the plan lets {kind} run at {level}, {DEFAULT_GRID_TEST} expects {answer}"
                )
    return found


def _pinned_cover(case: dict[str, Any], request: str) -> bool:
    """Do the tests named for *request* check this cell (role, level, relation, callers)?"""
    level, relation = case["level"], case["relation"]
    if not approve_covers(case["role"], level, relation):
        return False
    if request != "runs_at_once":
        return True
    kinds = REQUESTER_KINDS.get(relation, ())
    return bool(kinds) and all(grid_covers(level, kind) for kind in kinds)


def _proven_or_differs(line: Line, case: dict[str, Any], request: str) -> Line:
    """Proven by test only when a named test checks the cell and expects the case's answer."""
    if request == "reader_never_waits" and (
        case["role"] != "Reader" or case["relation"] not in _READER_OWN
    ):
        return line.not_covered(NOT_READER_OWN)
    try:
        if not _pinned_cover(case, request):
            return line.not_covered(NOT_PINNED)
        found = _pinned_differences(case, request)
    except PinnedTableError as exc:
        return line.differs(f"cannot read the test's table: {exc}")
    except Exception as exc:
        # Any other fault in the data file (a missing file, a file that is
        # not JSON): the cell is not proven and the run goes on.
        # Only the kind of error goes into the line, never its text.
        return line.differs(f"cannot read the test's table: {type(exc).__name__}")
    return line.differs("; ".join(found)) if found else line.proven(request)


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
        # Only MEHO's own error code, from its fixed list: never the error text.
        extras = body.get("extras") if isinstance(body.get("extras"), dict) else {}
        code = extras.get("error_code")
        code = shape(code, _ERROR_CODES) if code else ""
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


def cell_groups(cells: list[str], lines: list[Line]) -> dict[str, list[str]]:
    """Each cell in one of four groups: ran and equal, ran and different, proven, not covered.

    A cell ran when one of its lines ran; it is different when one of those
    failed. A cell that did not run is proven when one of its lines is and
    none differs from the test; else it is not covered. The extra key
    :data:`DIFFERS` lists the not covered cells that differ from the test.
    """
    by_cell: dict[str, set[str]] = {}
    for line in lines:
        by_cell.setdefault(line.cell, set()).add(line.result)
    groups: dict[str, list[str]] = {PASS: [], FAIL: [], DIFFERS: [], PROVEN: [], NOT_COVERED: []}
    for cell in cells:
        results = by_cell.get(cell, set())
        if FAIL in results:
            groups[FAIL].append(cell)
        elif PASS in results:
            groups[PASS].append(cell)
        elif DIFFERS in results:
            groups[NOT_COVERED].append(cell)
            groups[DIFFERS].append(cell)
        elif PROVEN in results:
            groups[PROVEN].append(cell)
        else:
            groups[NOT_COVERED].append(cell)
    return groups


def summary(runner: Runner, url: str) -> str:
    """The short text summary of a run."""
    cells = list(dict.fromkeys(case["id"] for case in runner.cases))
    groups = cell_groups(cells, runner.lines)
    covered = groups[PASS] + groups[FAIL]
    count = {r: sum(1 for x in runner.lines if x.result == r) for r in groups}
    text = [
        f"policy plan test, run {runner.install.run_ref}, install {url}",
        f"cells: {len(cells)}; ran and equal: {len(groups[PASS])}; "
        f"ran and different: {len(groups[FAIL])}; proven by test: {len(groups[PROVEN])}; "
        f"not covered: {len(groups[NOT_COVERED])} "
        f"(of these, differs from the test: {len(groups[DIFFERS])})",
        f"lines: pass {count[PASS]}, fail {count[FAIL]}, differs from the test {count[DIFFERS]}, "
        f"proven by test {count[PROVEN]}, not covered {count[NOT_COVERED]}",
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
        elif line.result == DIFFERS:
            text.append(f"[DIFFERS] {line.cell}: {line.note}")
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
    install = Install(
        stand_in.install, hider, run_ref, stand_in.cli, stand_in.tenant, stand_in.ca_file
    )
    runner = Runner(cases, stand_in, install)
    try:
        code = runner.run()
    except RefusedError as exc:
        _say(hider, str(exc))
        return 2
    except (RenewalError, UnreachableError) as exc:
        # Its text is the runner's own sentence: a login name, an HTTP code, why it got no answer.
        _say(hider, f"the run stopped: {exc}")
        code = 1
    except Exception as exc:
        # Only the kind of fault: its text may hold a value. What ran is still written.
        _say(hider, f"the run stopped: {type(exc).__name__}")
        code = 1
    if runner.cleanup_renewal is not None:
        _say(hider, f"the clean-up could not renew a token: {runner.cleanup_renewal}")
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
