# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""With ``CUSTOM_POLICY`` on, a call that a fixed rule covers waits for a person.

The call gate (:func:`~meho_backplane.operations._validate.policy_gate`)
runs its checks first: the refusals, then the role and level rules, the
grants and the run approvals. Then it asks :func:`floored_verdict`. When a
fixed rule (:mod:`meho_backplane.policy.fixed_rules`) covers the call and
the call would run at once, the call waits for a person instead. This holds
for every kind of caller: a person in the web console, a person's token, an
agent login and a service login. So each sentence of
:data:`~meho_backplane.policy.fixed_rules.FIXED_RULES` is true for every call.

A fixed rule makes a call stricter, never looser:

* a refusal stays a refusal;
* a call that already waits keeps its wait and its reason;
* a step or child call of a run that a person already approved keeps the
  step rule of :mod:`~meho_backplane.operations.run_step_rules`: it names
  the fixed rule in the reason it stores for the wait;
* two cases still run at once, as the sentences say: an Admin's own change
  of rights in the web console after a fresh sign-in (the console check of
  :mod:`~meho_backplane.operations.rights_change_console`), and in sandbox
  mode a service login's call that a grant covers, for a rule the grant
  lookup decides in sandbox mode (the sandbox delete grant,
  ``docs/decisions/sandbox-mode.md``).

A step of a multi-step operation is checked with an in-memory row that
holds only what the step declares. For such a row, :func:`call_fixed_rule`
also reads the stored rows of the step's operation
(:func:`~meho_backplane.operations.run_step_rules.step_rule_rows`), with
their ``hard_to_undo`` value and HTTP verb. So a step gets the same rule as
a direct call of its operation.

With the switch off, :func:`call_fixed_rule` gives today's answer of
:func:`~meho_backplane.policy.fixed_rules.fixed_rule_for` for the grant
check, and :func:`floored_verdict` changes nothing.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

import structlog

from meho_backplane.auth.operator import PrincipalKind
from meho_backplane.db.models import PermissionVerdict
from meho_backplane.operations.rights_change_console import CONSOLE_RUN_REASON
from meho_backplane.operations.run_step_rules import step_rule_rows
from meho_backplane.policy.fixed_rules import (
    DELETE_WAITS,
    FIXED_RULES,
    HELD_IN_SANDBOX,
    FixedRuleId,
    fixed_rule_for,
)
from meho_backplane.policy.switches import custom_policy_on
from meho_backplane.sandbox_mode import sandbox_mode_active
from meho_backplane.settings import get_settings

if TYPE_CHECKING:
    from meho_backplane.auth.operator import Operator
    from meho_backplane.db.models import EndpointDescriptor

__all__ = [
    "call_fixed_rule",
    "floored_verdict",
    "gate_fixed_rule",
]

_log = structlog.get_logger(__name__)

#: The start of the reason of a grant that let a call run (``_grant_or_run_approval``).
_GRANT_REASON_START: Final = "auto-granted by "


def _is_step_row(descriptor: EndpointDescriptor) -> bool:
    """True for the in-memory row a step gate builds; it was never stored."""
    return descriptor.source_kind == "composite" and descriptor.id is None


async def call_fixed_rule(descriptor: EndpointDescriptor, operator: Operator) -> FixedRuleId | None:
    """The fixed rule that holds when *operator* calls *descriptor*, or ``None``.

    With ``CUSTOM_POLICY`` on, a step row gets the first rule of its stored
    rows (:func:`_is_step_row`), the same as a direct call of its
    operation. Otherwise it is :func:`fixed_rule_for` of *descriptor*.
    """
    if not (custom_policy_on(get_settings()) and _is_step_row(descriptor)):
        return fixed_rule_for(descriptor, operator)
    for row in await step_rule_rows(descriptor, operator.tenant_id):
        rule = fixed_rule_for(row, operator)
        if rule is not None:
            return rule
    return None


async def gate_fixed_rule(descriptor: EndpointDescriptor, operator: Operator) -> FixedRuleId | None:
    """With ``CUSTOM_POLICY`` on, the rule :func:`floored_verdict` holds; else ``None``.

    ``None`` also in a run that a person already approved: its steps and
    child calls keep the step rule of
    :mod:`~meho_backplane.operations.run_step_rules`.
    """
    # Imported here: the composite module imports the call gate, which imports this module.
    from meho_backplane.operations.composite import runs_after_approval

    if not custom_policy_on(get_settings()) or runs_after_approval():
        return None
    return await call_fixed_rule(descriptor, operator)


def _still_runs(operator: Operator, rule: FixedRuleId, reason: str | None) -> bool:
    """True for the two cases the sentences name: they run at once with the rule."""
    if reason == CONSOLE_RUN_REASON:
        # The console check ran: an Admin's own change of rights, not
        # destructive, with no credential. Only the delete rule names it.
        return rule == DELETE_WAITS
    return (
        operator.principal_kind is PrincipalKind.SERVICE
        and sandbox_mode_active()
        and rule not in HELD_IN_SANDBOX
        and (reason or "").startswith(_GRANT_REASON_START)
    )


def floored_verdict(
    *,
    operator: Operator,
    descriptor: EndpointDescriptor,
    rule: FixedRuleId | None,
    verdict: PermissionVerdict,
    reason: str | None,
) -> tuple[PermissionVerdict, str | None]:
    """The gate's answer after the fixed rule *rule* (from :func:`gate_fixed_rule`).

    A call that would run at once waits, unless :func:`_still_runs`. Every
    other answer stays as it is.
    """
    if (
        rule is None
        or verdict is not PermissionVerdict.AUTO_EXECUTE
        or _still_runs(operator, rule, reason)
    ):
        return verdict, reason
    _log.info(
        "policy_gate_fixed_rule_waits",
        operator_sub=operator.sub,
        principal_kind=operator.principal_kind.value,
        tenant_id=str(operator.tenant_id),
        op_id=descriptor.op_id,
        fixed_rule=f"floor:{rule}",
    )
    note = f"fixed rule floor:{rule}: {FIXED_RULES[rule]}"
    return PermissionVerdict.NEEDS_APPROVAL, f"{reason}; {note}" if reason else note
