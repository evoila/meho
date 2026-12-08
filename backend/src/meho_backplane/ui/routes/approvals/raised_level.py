# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The line of the approval card that says why a risk level was raised.

The card stores two levels (``stamp_card_levels`` in
``operations/dispatcher.py``): ``safety_level`` is the level in force of the
call, and ``registered_level`` is the level of the operation's own row. The
level was raised when the first is above the second. The card stores no
list of reasons, so the reason is read from the connector: an operation of
one of MEHO's own connectors
(:data:`~meho_backplane.policy.meho_itself.MEHO_OWN_CONNECTORS`) was raised
because it works inside MEHO, every other one because its target is high
risk. A card with only one of the two levels (made before the two keys)
shows no line.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final, Literal

from meho_backplane.operations.attribute_rules import LEVELS
from meho_backplane.policy.meho_itself import MEHO_OWN_CONNECTORS

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = ["RAISED_LINES", "RaiseReason", "raise_reason", "raised_line"]

RaiseReason = Literal["inside_meho", "high_risk_target"]

#: The line of the card for each reason. The ids are the reasons of the level
#: in force (``policy/level.py``), which the audit row of the request names.
RAISED_LINES: Final[dict[RaiseReason, str]] = {
    "high_risk_target": "Raised: the target is high risk",
    "inside_meho": "Raised: inside MEHO",
}


def raise_reason(
    proposed_effect: Mapping[str, Any] | None, connector_id: str | None
) -> RaiseReason | None:
    """Why the level of the call was raised above its operation's own level, or ``None``."""
    effect = proposed_effect or {}
    in_force, registered = effect.get("safety_level"), effect.get("registered_level")
    if in_force not in LEVELS or registered not in LEVELS:
        return None
    if LEVELS.index(in_force) <= LEVELS.index(registered):
        return None
    return "inside_meho" if connector_id in MEHO_OWN_CONNECTORS else "high_risk_target"


def raised_line(proposed_effect: Mapping[str, Any] | None, connector_id: str | None) -> str | None:
    """The card line for :func:`raise_reason`, or ``None`` when the level was not raised."""
    reason = raise_reason(proposed_effect, connector_id)
    return None if reason is None else RAISED_LINES[reason]
