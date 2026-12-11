# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A note on the approval card: the steps of the run that ask for their own approval.

``card_steps_ask_again`` holds ``[connector id, operation id, "will" | "may",
reason]`` for each such step: ``will`` when the row and the caller decide,
``may`` when the values of the call decide. With one entry or more, the
card also carries :data:`ASK_AGAIN_NOTE`. The note decides nothing; see
``docs/codebase/approvals.md``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from meho_backplane.auth.operator import Operator

__all__ = ["ASK_AGAIN_KEY", "ASK_AGAIN_NOTE", "ASK_AGAIN_NOTE_KEY", "with_ask_again"]

#: The key of the list of steps that ask for their own approval.
ASK_AGAIN_KEY: Final[str] = "card_steps_ask_again"
#: The key of the one sentence about the later write steps.
ASK_AGAIN_NOTE_KEY: Final[str] = "card_ask_again_note"
ASK_AGAIN_NOTE: Final[str] = (
    "After a step asked for its own approval, each later write step of this run asks for a "
    "new approval as well."
)

#: The reason a person reads for each rule; it follows "it" on the card.
_WILL_REASONS: Final[dict[str, str]] = {
    "every_call_waits": "can show or change a secret",
    "floor:credential_waits": "can show or change a secret",
    "floor:rights_change_waits": "changes rights",
    "floor:policy_change_waits": "changes the policy",
    "floor:caller_address_waits": "calls an address that the caller gives",
    "floor:destructive_waits": "has the risk level destructive",
    "floor:delete_waits": "deletes an object",
    "requires_approval": "is marked so that a person approves each call",
}
#: The reason for any other rule of the row (for example a command run as root).
_EACH_CALL: Final[str] = "needs a person for each call"
#: The reason when some values of the call decide.
_BY_VALUES: Final[str] = "can wait for a person, by the values of the call"


async def with_ask_again(
    proposed_effect: dict[str, Any],
    op_id: str,
    connector_id: str,
    operator: Operator,
    session: AsyncSession,
    *,
    note: bool,
) -> dict[str, Any]:
    """*proposed_effect* with the steps of its card that ask for their own approval.

    *note* is false for a card made in a run that goes on after an approval: it then
    gets no note. A note that *proposed_effect* brings is never kept.
    """
    from meho_backplane.auth.delegation import resolve_actor_sub
    from meho_backplane.operations.approved_run_rights import card_steps_of
    from meho_backplane.operations.decide_call import machine_call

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
        if answer is not None:
            found.append([step_connector, step_op, *answer])
    if not found:
        return effect
    return {**effect, ASK_AGAIN_KEY: found, ASK_AGAIN_NOTE_KEY: ASK_AGAIN_NOTE}


async def _ask_again(
    connector_id: str, op_id: str, operator: Operator, session: AsyncSession, *, machine: bool
) -> tuple[str, str] | None:
    """``("will" | "may", reason)`` for one step of the card, or ``None``."""
    from meho_backplane.op_classes import has_param_rule
    from meho_backplane.operations.grant_cover_check import has_grant_cover_check
    from meho_backplane.operations.run_step_rules import own_approval_by_row
    from meho_backplane.operations.step_level import step_check

    check = await step_check(
        operator.tenant_id, connector_id, op_id, None, machine=machine, session=session
    )
    rule = await own_approval_by_row(check.row, operator)
    if rule is not None:
        return "will", _WILL_REASONS.get(rule, _EACH_CALL)
    if has_param_rule(op_id) or has_grant_cover_check(op_id):
        return "may", _BY_VALUES
    return None
