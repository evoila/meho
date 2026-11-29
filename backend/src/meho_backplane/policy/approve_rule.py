# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Who may approve one waiting request.

:func:`may_approve` is pure. No decision of MEHO calls it in this version.

* A Reader approves nothing (``approve:reader_never``), also with the
  ``approver`` flag.
* An Operator approves ``safe``, ``caution`` and ``dangerous``
  (``approve:operator_up_to_dangerous``).
* An Admin and a Platform Admin approve every level (``approve:admin_all``).

The relation of the person who approves to the request (their own request,
their own agent's, any agent's, another person's) does not change the
table. A request whose requester is not known counts as ``destructive``.
A stricter entry of the policy file (:mod:`meho_backplane.policy.approvals_part`)
raises the role that is needed (``approve:stricter_level``,
``approve:stricter_operation``). It never lowers it.

A machine login is not a role here: ``_check_reviewer_role`` in
:mod:`meho_backplane.operations.approval_queue` keeps refusing it.
"""

from __future__ import annotations

from typing import Final, Literal, NamedTuple

from meho_backplane.operations.attribute_rules import LEVELS
from meho_backplane.policy.approvals_part import (
    DEFAULT_APPROVER,
    ROLES,
    Role,
    Stricter,
)

__all__ = ["RELATIONS", "ApproveAnswer", "Relation", "may_approve"]

Relation = Literal["own", "own_agent", "any_agent", "other_person", "unknown_requester"]

#: Every relation, in the order the docs list them.
RELATIONS: Final[tuple[Relation, ...]] = (
    "own",
    "own_agent",
    "any_agent",
    "other_person",
    "unknown_requester",
)

#: The rule of the default table for each role.
_TABLE_RULE: Final[dict[Role, str]] = {
    "Reader": "approve:reader_never",
    "Operator": "approve:operator_up_to_dangerous",
    "Admin": "approve:admin_all",
    "Platform Admin": "approve:admin_all",
}


class ApproveAnswer(NamedTuple):
    """Yes or no, and the rule that decided."""

    yes: bool
    rule: str


def may_approve(
    role: Role, level: str, *, relation: Relation, stricter: Stricter | None = None
) -> ApproveAnswer:
    """True when *role* may approve a request at *level*.

    A *level* that is not one of the four counts as ``destructive``, and so
    does any level when *relation* is ``unknown_requester``.
    """
    if role == "Reader":
        return ApproveAnswer(False, "approve:reader_never")
    if level not in LEVELS or relation == "unknown_requester":
        level = "destructive"
    needed, rule = DEFAULT_APPROVER[level], _TABLE_RULE[role]
    if stricter is not None:
        by_level = stricter.levels.get(level)
        if by_level is not None and ROLES.index(by_level) > ROLES.index(needed):
            needed, rule = by_level, "approve:stricter_level"
        operation = stricter.operation
        if operation is not None and ROLES.index(operation.approver) > ROLES.index(needed):
            needed, rule = operation.approver, "approve:stricter_operation"
    return ApproveAnswer(ROLES.index(role) >= ROLES.index(needed), rule)
