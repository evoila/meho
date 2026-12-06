# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Who made a switch change, on its audit row, and the check inside its write.

Every audit row that switches an operation, a group or a connector on or
off carries two payload keys, with no setting:

* ``caller_kind`` -- the kind of caller
  (:func:`~meho_backplane.auth.caller_kind.caller_kind`): ``person`` for a
  person in the web console, ``personal_agent``, ``service_agent``,
  ``runner`` or ``system``. For a change that runs after an approval it
  is the kind of the caller who asked for it, as the approval card
  stores it.
* ``approval_request_id`` -- the approval request the change ran for, or
  ``None`` when it ran at once.

A switch-on that waited, or that runs at once because it turns nothing
on, binds a check with :func:`switch_guard`. Each switch write runs it
with :func:`run_switch_guard` inside its own transaction, after it locked
the rows it changes and before it changes them. A check that raises
writes nothing.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

import structlog

from meho_backplane.auth.caller_kind import caller_kind
from meho_backplane.auth.caller_record import CALLER_KIND_KEY
from meho_backplane.auth.delegation import resolve_actor_sub
from meho_backplane.auth.operator import Operator
from meho_backplane.operations._preview import approved_preview_var

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

__all__ = ["SwitchGuard", "run_switch_guard", "switch_audit_fields", "switch_guard"]

#: The card key that names the kind of caller who asked for a switch-on.
REQUESTED_BY_KEY = "requested_by"

#: A check that runs in the write's transaction, with the rows locked.
SwitchGuard = Callable[["AsyncSession"], Awaitable[None]]

_guard: ContextVar[SwitchGuard | None] = ContextVar("switch_on_guard", default=None)


@contextmanager
def switch_guard(check: SwitchGuard) -> Iterator[None]:
    """Bind *check* for the switch writes of this block."""
    token = _guard.set(check)
    try:
        yield
    finally:
        _guard.reset(token)


async def run_switch_guard(session: AsyncSession) -> None:
    """Run the bound check in *session*; do nothing when no check is bound."""
    check = _guard.get()
    if check is not None:
        await check(session)


def _asker_kind() -> str | None:
    """The kind of caller who asked, from the card of the approved run."""
    bound = approved_preview_var.get()
    card = bound[1] if bound is not None else {}
    kind = card.get(REQUESTED_BY_KEY) or card.get(CALLER_KIND_KEY)
    return kind if isinstance(kind, str) else None


def switch_audit_fields(operator: Operator) -> dict[str, Any]:
    """``{"caller_kind", "approval_request_id"}`` for a switch row written by *operator*."""
    request_id = structlog.contextvars.get_contextvars().get("audit_approval_request_id")
    if request_id is not None:
        return {"caller_kind": _asker_kind(), "approval_request_id": str(request_id)}
    return {
        "caller_kind": caller_kind(operator, resolve_actor_sub()),
        "approval_request_id": None,
    }
