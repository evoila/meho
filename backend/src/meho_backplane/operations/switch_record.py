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

A switch-on that waited, or a write by a caller who is not a person in
the web console that turns nothing on, binds a check with
:func:`switch_guard`. Each switch write runs it with
:func:`run_switch_guard` inside its own transaction, after it locked the
rows it changes and before it changes them. The check works out what the
write turns on from the locked rows and returns those operations; the
write turns on exactly that set (:func:`check_written`). A check that
raises writes nothing.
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

__all__ = [
    "SWITCH_ON_CHANGED",
    "SwitchGuard",
    "SwitchOnChangedError",
    "check_written",
    "run_switch_guard",
    "switch_audit_fields",
    "switch_guard",
]

#: The card key that names the kind of caller who asked for a switch-on.
REQUESTED_BY_KEY = "requested_by"

SWITCH_ON_CHANGED = (
    "What this switch-on turns on changed since the request was made. Nothing was "
    "switched on. Send the request again."
)


class SwitchOnChangedError(Exception):
    """What the write turns on is not what the check allows."""


#: A check that runs in the write's transaction, with the rows locked. It
#: gets the operations the write turns on, when the write knows them before
#: it changes anything, and returns the operations it allows to turn on.
SwitchGuard = Callable[["AsyncSession", "frozenset[str] | None"], Awaitable[frozenset[str]]]

_guard: ContextVar[SwitchGuard | None] = ContextVar("switch_on_guard", default=None)


@contextmanager
def switch_guard(check: SwitchGuard) -> Iterator[None]:
    """Bind *check* for the switch writes of this block."""
    token = _guard.set(check)
    try:
        yield
    finally:
        _guard.reset(token)


async def run_switch_guard(
    session: AsyncSession, turning_on: frozenset[str] | None = None
) -> frozenset[str] | None:
    """Run the bound check in *session*; return the operations it allows to turn on.

    *turning_on* is what the write turns on, worked out from its locked
    rows; the check refuses when it differs. ``None`` when no check is bound.
    """
    check = _guard.get()
    if check is None:
        return None
    return await check(session, turning_on)


def check_written(allowed: frozenset[str] | None, turned_on: int) -> None:
    """Refuse a write that turned on another number of operations than its check allowed.

    The write runs this before it commits, so a refusal writes nothing.
    """
    if allowed is not None and turned_on != len(allowed):
        raise SwitchOnChangedError(SWITCH_ON_CHANGED)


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
