# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The risk level and approval that a list of operations shows for an imported operation.

The stored level of an operation imported from an API file is not the level
a call of it gets. The policy gate also reads the facts of the operation
(:func:`~meho_backplane.policy.level.level_in_force`): until a person has
confirmed them, a ``GET`` that is stored as ``safe`` counts as ``dangerous``
and every call of it waits for a person. A list that shows the stored level
tells an agent that the call runs at once.

:func:`shown_policy` gives the level and the approval of a call with no
target and no params. It only raises: the overrides and floors that
:func:`~meho_backplane.operations.op_policy.effective_policy_map` already
counted stay. A typed or multi-step operation comes back as it is. On a
high-risk target one call can still get a stricter answer.

It reads no database. It changes no stored value and no decision: the
policy gate does not call it.
"""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

from meho_backplane.operations._preview import has_blast_radius_preview
from meho_backplane.operations.call_level import as_registered
from meho_backplane.operations.op_policy import SAFETY_RANK, EffectivePolicy
from meho_backplane.policy.level import level_in_force

if TYPE_CHECKING:
    from meho_backplane.db.models import EndpointDescriptor

__all__ = ["shown_policy"]


def shown_policy(row: EndpointDescriptor, policy: EffectivePolicy) -> EffectivePolicy:
    """*policy* of *row*, raised to the level a call of an imported operation gets.

    *policy* is the answer of ``effective_policy_map`` for *row*.
    """
    if row.source_kind != "ingested":
        return policy
    in_force = level_in_force(
        as_registered(row),
        high_risk=False,
        has_preview=has_blast_radius_preview(row.op_id),
    )
    # A level MEHO does not know counts as destructive, as in the policy gate.
    known = policy.safety_level if policy.safety_level in SAFETY_RANK else "destructive"
    level = max(in_force.level, known, key=SAFETY_RANK.__getitem__)
    return replace(
        policy,
        safety_level=level,
        requires_approval=(
            policy.requires_approval or in_force.always_waits or level == "destructive"
        ),
    )
