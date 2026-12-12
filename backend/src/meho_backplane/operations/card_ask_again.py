# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A note on the approval card: the steps of the run that may ask for their own approval.

The card makes no promise about a step: it lists, it does not foretell.
``card_steps_ask_again`` holds ``[connector id, operation id, reason]`` for
every write step of the run (:func:`~meho_backplane.operations.write_steps.is_write_step`)
and for every declared read whose own declaration can make it wait. Each
entry means "may ask". The reason is a help from a known rule, or ``""``.
With one entry or more, the card also carries :data:`ASK_AGAIN_NOTE`. The
note decides nothing; see ``docs/codebase/approvals.md``.
"""

from __future__ import annotations

from typing import Any, Final

__all__ = ["ASK_AGAIN_KEY", "ASK_AGAIN_NOTE", "ASK_AGAIN_NOTE_KEY", "with_ask_again"]

#: The key of the list of steps that may ask for their own approval.
ASK_AGAIN_KEY: Final[str] = "card_steps_ask_again"
#: The key of the sentence about the later write steps.
ASK_AGAIN_NOTE_KEY: Final[str] = "card_ask_again_note"
ASK_AGAIN_NOTE: Final[str] = (
    "After a step asked for its own approval, each later write step of this run that needs a "
    "person asks for a new approval as well. A step that a standing grant covers runs with no "
    "question. A read step can also wait for a person when the stored policy says so."
)


def with_ask_again(
    proposed_effect: dict[str, Any],
    op_id: str,
    connector_id: str,
    *,
    note: bool,
    high_risk: bool,
) -> dict[str, Any]:
    """*proposed_effect* with the steps of its card that may ask for their own approval.

    *note* is false for a card made in a run that goes on after an approval:
    it then gets no note. *high_risk* is true when the target of the request
    is marked high risk. A note that *proposed_effect* brings is never kept.
    """
    from meho_backplane.operations.approved_run_rights import card_steps_of
    from meho_backplane.operations.write_steps import is_write_step

    effect = {
        key: value
        for key, value in proposed_effect.items()
        if key not in (ASK_AGAIN_KEY, ASK_AGAIN_NOTE_KEY)
    }
    if not note:
        return effect
    found = [
        [step_connector, step_op, _reason(step_op, high_risk=high_risk)]
        for step_connector, step_op in card_steps_of(op_id, connector_id)
        if is_write_step(step_connector, step_op) or _read_can_wait(step_connector, step_op)
    ]
    if not found:
        return effect
    return {**effect, ASK_AGAIN_KEY: found, ASK_AGAIN_NOTE_KEY: ASK_AGAIN_NOTE}


def _read_can_wait(connector_id: str, op_id: str) -> bool:
    """True when the declarations of *op_id* can make a call of it wait for a person."""
    from meho_backplane.op_classes import has_param_rule, needs_per_call_approval
    from meho_backplane.operations._lookup import parse_connector_id
    from meho_backplane.operations.grant_cover_check import has_grant_cover_check
    from meho_backplane.operations.service_grants import credential_call_waits

    product, _version, impl_id = parse_connector_id(connector_id)
    return (
        credential_call_waits(op_id)
        or needs_per_call_approval(op_id, product, impl_id)
        or has_param_rule(op_id)
        or has_grant_cover_check(op_id)
    )


def _reason(op_id: str, *, high_risk: bool) -> str:
    """The help a known rule gives for the step *op_id*, read from its declarations; or ``""``."""
    from meho_backplane.delete_names import STANDING_GRANT_DELETE_PATTERNS
    from meho_backplane.op_classes import has_param_rule
    from meho_backplane.operations.grant_approval import is_rights_change_op
    from meho_backplane.operations.grant_cover_check import has_grant_cover_check
    from meho_backplane.operations.service_grants import (
        credential_grant_reason,
        delete_shaped_refusal_reason,
        only_uses_credential,
    )
    from meho_backplane.policy.fixed_rules import POLICY_CHANGE_OPS

    if delete_shaped_refusal_reason(op_id, STANDING_GRANT_DELETE_PATTERNS) is not None:
        return "MEHO counts it as a delete, by its name"
    if credential_grant_reason(op_id) is not None:
        if only_uses_credential(op_id):
            return "it uses a stored secret to sign in"
        return "it can show or change a secret"
    if op_id in POLICY_CHANGE_OPS:
        return "it changes the policy"
    if is_rights_change_op(op_id):
        return "it changes rights"
    if has_param_rule(op_id) or has_grant_cover_check(op_id):
        return "some values of the call can make it wait for a person"
    return "the target is marked high risk" if high_risk else ""
