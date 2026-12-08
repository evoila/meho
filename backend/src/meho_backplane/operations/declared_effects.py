# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The declared effect of each built-in operation, as it was registered.

:func:`~meho_backplane.operations.typed_register.register_typed_operation`
and :func:`~meho_backplane.operations.typed_register.register_composite_operation`
record the ``effect`` an operation declares (``read`` or ``change``). The
rules that read the steps of a multi-step operation ask here whether a step
is a declared read, with no database read:

* :func:`~meho_backplane.operations.role_floors.asks_for_change`: a
  multi-step operation whose steps are all declared reads asks for no change;
* :func:`~meho_backplane.operations._preview_steps.write_steps`: a declared
  read step is no write step.

A step that was never registered, or that declares no effect, is no
declared read: it counts as a write step and as a change, the strictest case.
"""

from __future__ import annotations

from typing import Final

__all__ = [
    "is_declared_read",
    "record_declared_effect",
]

#: (connector id, op id) -> the declared effect, ``None`` when none was declared.
_EFFECTS: Final[dict[tuple[str, str], str | None]] = {}


def record_declared_effect(connector_id: str, op_id: str, effect: str | None) -> None:
    """Record the effect *op_id* declares on *connector_id*. A later call overwrites it."""
    _EFFECTS[(connector_id, op_id)] = effect


def is_declared_read(connector_id: str, op_id: str) -> bool:
    """True when *op_id* on *connector_id* was registered with the effect ``read``."""
    return _EFFECTS.get((connector_id, op_id)) == "read"
