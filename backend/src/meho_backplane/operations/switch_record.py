# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Who made a switch change, on its audit row.

Every audit row that switches an operation, a group or a connector on or
off carries two payload keys, with no setting:

* ``caller_kind`` -- the kind of caller
  (:func:`~meho_backplane.auth.caller_kind.caller_kind`): ``person`` for a
  person in the web console, ``personal_agent``, ``service_agent``,
  ``runner`` or ``system``. For a switch-on that ran after an approval it
  is the kind of the caller who asked for it.
* ``approval_request_id`` -- the approval request the change ran for, or
  ``None`` when it ran at once.

The approved run of ``policy.switch_on`` binds both with
:func:`approved_switch`; any other write reads the caller of the call.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from meho_backplane.auth.caller_kind import caller_kind
from meho_backplane.auth.delegation import resolve_actor_sub
from meho_backplane.auth.operator import Operator

__all__ = ["approved_switch", "switch_audit_fields"]

#: ``(caller kind of the asker, approval request id)`` while an approved switch-on runs.
_approved: ContextVar[tuple[str | None, str | None] | None] = ContextVar(
    "approved_switch_on", default=None
)


@contextmanager
def approved_switch(asker_kind: str | None, request_id: str | None) -> Iterator[None]:
    """Bind the asker's kind and the approval request id for the switch rows of this run."""
    token = _approved.set((asker_kind, request_id))
    try:
        yield
    finally:
        _approved.reset(token)


def switch_audit_fields(operator: Operator) -> dict[str, Any]:
    """``{"caller_kind", "approval_request_id"}`` for a switch row written by *operator*."""
    bound = _approved.get()
    if bound is not None:
        return {"caller_kind": bound[0], "approval_request_id": bound[1]}
    return {
        "caller_kind": caller_kind(operator, resolve_actor_sub()),
        "approval_request_id": None,
    }
