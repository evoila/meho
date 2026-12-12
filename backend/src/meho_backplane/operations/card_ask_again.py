# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A note on the approval card: the steps of the run that ask for their own approval.

``card_steps_ask_again`` holds ``[connector id, operation id, "will" | "may",
reason]`` for each such step. ``will`` only when the rule holds however the
run sends the step: at the lowest level its handler can give it, as a step
or as a child call. ``may`` when the rule holds only by the stored row (its
level, its marks or its class), or when the values of the call decide.
When in doubt, ``may``. With one entry or more, the card also carries
:data:`ASK_AGAIN_NOTE`. The note decides nothing; see
``docs/codebase/approvals.md``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from meho_backplane.auth.operator import Operator
    from meho_backplane.db.models import EndpointDescriptor

__all__ = ["ASK_AGAIN_KEY", "ASK_AGAIN_NOTE", "ASK_AGAIN_NOTE_KEY", "with_ask_again"]

#: The key of the list of steps that ask for their own approval.
ASK_AGAIN_KEY: Final[str] = "card_steps_ask_again"
#: The key of the one sentence about the later write steps.
ASK_AGAIN_NOTE_KEY: Final[str] = "card_ask_again_note"
ASK_AGAIN_NOTE: Final[str] = (
    "After a step asked for its own approval, each later write step of this run that needs a "
    "person asks for a new approval as well. A step that a standing grant covers runs with no "
    "question."
)

#: What MEHO's rule sees, for each rule that keeps a step's own approval.
_REASONS: Final[dict[str, str]] = {
    "floor:rights_change_waits": "it changes rights",
    "floor:policy_change_waits": "it changes the policy",
    "floor:caller_address_waits": "it calls an address that the caller gives",
    "floor:destructive_waits": "MEHO rates it destructive",
    "requires_approval": "it is marked so that a person approves each call",
}
#: The reason for any other rule (for example a command run as root).
_EACH_CALL: Final[str] = "a person approves each call of it"
#: The reason for a write step of a run on a target marked high risk.
_HIGH_RISK: Final[str] = "the target is marked high risk"
#: The reason when some values of the call decide.
_BY_VALUES: Final[str] = "some values of the call can make it wait for a person"


async def with_ask_again(
    proposed_effect: dict[str, Any],
    op_id: str,
    connector_id: str,
    operator: Operator,
    session: AsyncSession,
    *,
    note: bool,
    high_risk: bool,
) -> dict[str, Any]:
    """*proposed_effect* with the steps of its card that ask for their own approval.

    *note* is false for a card made in a run that goes on after an approval: it then
    gets no note. A note that *proposed_effect* brings is never kept. With
    *high_risk* (the target of the request is marked high risk), every other
    write step of the card is listed with "may".
    """
    from meho_backplane.auth.delegation import resolve_actor_sub
    from meho_backplane.operations.approved_run_rights import card_steps_of
    from meho_backplane.operations.decide_call import machine_call
    from meho_backplane.operations.write_steps import is_write_step

    effect = {
        key: value
        for key, value in proposed_effect.items()
        if key not in (ASK_AGAIN_KEY, ASK_AGAIN_NOTE_KEY)
    }
    if not note:
        return effect
    machine = machine_call(operator, resolve_actor_sub())
    found: list[list[str]] = []
    for step_connector, step_op in card_steps_of(op_id, connector_id):
        answer = await _ask_again(step_connector, step_op, operator, session, machine=machine)
        if answer is None and high_risk and is_write_step(step_connector, step_op):
            answer = ("may", _HIGH_RISK)
        if answer is not None:
            found.append([step_connector, step_op, *answer])
    if not found:
        return effect
    return {**effect, ASK_AGAIN_KEY: found, ASK_AGAIN_NOTE_KEY: ASK_AGAIN_NOTE}


async def _ask_again(
    connector_id: str, op_id: str, operator: Operator, session: AsyncSession, *, machine: bool
) -> tuple[str, str] | None:
    """``("will" | "may", reason)`` for one step of the card, or ``None``.

    ``will``: the rule holds for the step at ``safe`` with no approval flag,
    the lowest the handler can give it. ``may``: the rule holds for the row
    with the stored values (level, flag, class), the row a child call is
    checked with; or a value of the call decides.
    """
    from meho_backplane.op_classes import has_param_rule
    from meho_backplane.operations.call_level import with_stored_facts
    from meho_backplane.operations.grant_cover_check import has_grant_cover_check
    from meho_backplane.operations.run_step_rules import own_approval_by_row
    from meho_backplane.operations.step_level import step_check

    tenant_id = operator.tenant_id
    lowest = await step_check(
        tenant_id,
        connector_id,
        op_id,
        None,
        machine=machine,
        declared=("safe", False),
        session=session,
    )
    rule = await own_approval_by_row(lowest.row, operator)
    if rule is not None:
        return "will", _reason(rule, lowest.row)
    stored = await step_check(
        tenant_id, connector_id, op_id, None, machine=machine, session=session
    )
    stored_row = await with_stored_facts(tenant_id, stored.row, session=session)
    rule = await own_approval_by_row(stored_row, operator)
    if rule is not None:
        return "may", _reason(rule, stored_row)
    if has_param_rule(op_id) or has_grant_cover_check(op_id):
        return "may", _BY_VALUES
    return None


def _reason(rule: str, row: EndpointDescriptor) -> str:
    """What MEHO's *rule* sees in *row*, in words a person reads."""
    from meho_backplane.delete_names import STANDING_GRANT_DELETE_PATTERNS
    from meho_backplane.operations.service_grants import (
        delete_shaped_refusal_reason,
        only_uses_credential,
    )

    if rule in ("every_call_waits", "floor:credential_waits"):
        if only_uses_credential(row.op_id, getattr(row, "op_class", None)):
            return "it uses a stored secret to sign in"
        return "it can show or change a secret"
    if rule == "floor:delete_waits":
        if delete_shaped_refusal_reason(row.op_id, STANDING_GRANT_DELETE_PATTERNS) is not None:
            return "MEHO counts it as a delete, by its name"
        return "MEHO counts it as a delete, by its stored marks"
    return _REASONS.get(rule, _EACH_CALL)
