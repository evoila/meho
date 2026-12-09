# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Every place that decides an approval uses the people-behind check.

The check that a request of an agent, service or runner login counts as a
request of the people behind it lives in a few shared functions. This guard
lists every door that decides or answers "may I approve?":

* :func:`~meho_backplane.operations.approval_queue.approve_request` (REST
  approve and decide, the CLI, the web console, approve in order);
* :func:`~meho_backplane.operations.approval_queue.reject_request`, which
  asks the same function as the approve;
* :func:`~meho_backplane.operations.approval_rights.approve_right` and
  :func:`~meho_backplane.operations.approval_rights.approve_right_any_status`
  (the button, the lists, the waiting count, web push);
* :meth:`~meho_backplane.operations.run_approvals.RunApprovalService.approve`
  and the turn-down of a pending list
  (:meth:`~meho_backplane.operations.run_approvals.RunApprovalService.revoke`);
* :func:`~meho_backplane.policy.approve.may_approve` (the policy evaluator).

It fails when a new function writes an approval without being on the list,
or when a listed door stops calling the shared check.
"""

from __future__ import annotations

import ast
import inspect
from pathlib import Path

import meho_backplane
from meho_backplane.operations import approval_queue, approval_rights, run_approvals
from meho_backplane.policy import approve as policy_approve

_SRC = Path(meho_backplane.__file__).parent

#: The functions that write an approval decision, by module and name.
_KNOWN_WRITERS = {
    ("operations/approval_queue.py", "approve_request"),
    ("operations/run_approvals.py", "approve"),
}


def _writes_an_approval(node: ast.AST) -> bool:
    """True when *node* sets ``status`` to APPROVED or sets ``approved_by_sub``."""
    for child in ast.walk(node):
        if not isinstance(child, ast.Assign):
            continue
        for target in child.targets:
            if not isinstance(target, ast.Attribute):
                continue
            if target.attr == "approved_by_sub":
                return True
            if target.attr == "status" and "APPROVED" in ast.unparse(child.value):
                return True
    return False


def test_no_new_function_writes_an_approval_without_the_check() -> None:
    found: set[tuple[str, str]] = set()
    for path in _SRC.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and _writes_an_approval(
                node
            ):
                found.add((path.relative_to(_SRC).as_posix(), node.name))

    assert found == _KNOWN_WRITERS, (
        "A function that writes an approval decision must use the people-behind check "
        "(check_may_decide, with _relation for run approvals). Add it to "
        f"_KNOWN_WRITERS and to the call checks below. Found: {sorted(found)}"
    )


def _calls(function: object) -> set[str]:
    tree = ast.parse(inspect.getsource(function).lstrip())  # type: ignore[arg-type]
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            names.add(func.attr if isinstance(func, ast.Attribute) else ast.unparse(func))
    return names


def test_the_single_request_doors_reach_the_shared_check() -> None:
    assert "_load_pending_for_approval" in _calls(approval_queue.approve_request)
    assert "check_may_decide" in _calls(approval_queue._load_pending_for_approval)
    assert "_right" in _calls(approval_rights.approve_right)
    assert "_right" in _calls(approval_rights.approve_right_any_status)
    assert "check_may_decide" in _calls(approval_rights._right)
    shared = _calls(approval_queue.check_may_decide)
    assert {
        "_check_reviewer_role",
        "check_rights_change_approval",
        "check_grant_approval",
        "_check_approve_rule",
        "_check_approver_role_floor",
    } <= shared
    assert {"approval_relation", "may_approve"} <= _calls(approval_queue._check_approve_rule)
    relation = _calls(approval_queue.approval_relation)
    assert {"is_person_behind", "people_behind_unknown"} <= relation


def test_the_reject_asks_the_function_of_the_approve_and_no_check_of_its_own() -> None:
    """The reject path calls the one function, and none of its parts itself."""
    reject = _calls(approval_queue.reject_request)
    assert "check_may_decide" in reject
    assert "_load_pending" in reject
    assert "_load_pending" in _calls(approval_queue._load_pending_for_approval)
    own_checks = {
        "_check_reviewer_role",
        "check_rights_change_approval",
        "check_grant_approval",
        "_check_approve_rule",
        "_check_approver_role_floor",
        "may_approve",
        "role_floor_denial",
    }
    assert not own_checks & reject


def test_the_run_approval_door_reaches_the_check() -> None:
    assert "_check_may_decide" in _calls(run_approvals.RunApprovalService.approve)
    assert "_check_may_decide" in _calls(run_approvals.RunApprovalService.revoke)
    shared = _calls(run_approvals._check_may_decide)
    assert {"_check_role_floors", "_check_rights_changes", "_check_approve_rule"} <= shared
    own_checks = {"_check_role_floors", "_check_rights_changes", "_check_approve_rule"}
    assert not own_checks & _calls(run_approvals.RunApprovalService.approve)
    assert not own_checks & _calls(run_approvals.RunApprovalService.revoke)
    assert {"_relation", "may_approve"} <= _calls(run_approvals._check_approve_rule)
    assert {"is_person_behind", "people_behind_unknown"} <= _calls(run_approvals._relation)


def test_the_policy_evaluator_knows_the_people_behind() -> None:
    source = inspect.getsource(policy_approve._relation)
    assert "people_behind" in source
    assert "requester_unknown" in source
    assert "_relation" in _calls(policy_approve._group_rule)
