# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The last step of an answer that may show a secret value.

A route puts its last step into the slot of the request
(:func:`set_last_step`). The audit middleware runs it in
:meth:`~meho_backplane.audit.AuditMiddleware._finalize`: the step decides
right before the commit, and its row commits with the request's own row.
The slot is a list shared by reference, so a step set in a copied context
still reaches the middleware. The middleware does not know why an answer
has a last step.
"""

from __future__ import annotations

from contextvars import ContextVar, Token
from dataclasses import dataclass
from typing import Protocol

from starlette.types import Message

from meho_backplane.db.models import AuditLog

__all__ = [
    "LastStep",
    "Settled",
    "close_last_step",
    "last_step",
    "open_last_step",
    "set_last_step",
]


@dataclass(frozen=True)
class Settled:
    """The step's row, the stand-in answer (``None``: the route's), and ``no-store``."""

    row: AuditLog
    instead: list[Message] | None
    no_store: bool


class LastStep(Protocol):
    """The last step of the answer of one request."""

    async def prepare(self) -> None:
        """Load what :meth:`settle` needs; may read the database."""

    def settle(self, status_code: int, *, failed: bool) -> Settled:
        """Decide, with no database: the route answered *status_code* or *failed*."""
        ...


_slot_var: ContextVar[list[LastStep] | None] = ContextVar("answer_last_step", default=None)


def open_last_step() -> Token[list[LastStep] | None]:
    """Give the current request its own empty slot; :func:`close_last_step` ends it."""
    return _slot_var.set([])


def close_last_step(token: Token[list[LastStep] | None]) -> None:
    """Drop the slot of the request that :func:`open_last_step` started."""
    _slot_var.reset(token)


def set_last_step(step: LastStep) -> None:
    """Put *step* into the slot of the current request. Outside a request it does nothing."""
    slot = _slot_var.get()
    if slot is not None:
        slot[:] = [step]


def last_step() -> LastStep | None:
    """The last step of the current request, or ``None``."""
    slot = _slot_var.get()
    return slot[0] if slot else None
