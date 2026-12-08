# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The target that an operation with no target of its own changed.

Some operations of MEHO's own registries name the target they change by its
id in the params (for example ``targets.mark_high_risk``). The dispatcher
runs them with no target, so the audit row of the run would have an empty
``target_id``, and an audit query for the target would not find the run.

The handler calls :func:`name_changed_target` once it has the row. The
audit writer (:func:`~meho_backplane.operations._audit.write_audit_row`)
then stores the id in ``target_id`` when the call has no target of its own.

The id is kept under an ``audit_`` key of the bound log context. So it
lasts for one dispatch, like every other value a handler binds for its
audit row, and the payload of the row holds it as ``changed_target_id``.
"""

from __future__ import annotations

import uuid
from typing import Final

import structlog

__all__ = ["changed_target_id", "name_changed_target"]

_KEY: Final[str] = "audit_changed_target_id"


def name_changed_target(target_id: uuid.UUID) -> None:
    """Record *target_id* as the target that the running call changes."""
    structlog.contextvars.bind_contextvars(**{_KEY: str(target_id)})


def changed_target_id() -> uuid.UUID | None:
    """The target the running call named with :func:`name_changed_target`, or ``None``."""
    raw = structlog.contextvars.get_contextvars().get(_KEY)
    if raw is None:
        return None
    try:
        return uuid.UUID(str(raw))
    except ValueError:
        return None
