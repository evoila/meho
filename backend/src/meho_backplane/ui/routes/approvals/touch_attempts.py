# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Passkey touches of a console approve that could not start.

When the console cannot send a person to Keycloak for the passkey touch,
the touch card offers "Approve without a passkey". The audit row of that
approve says that a touch was tried, and why it did not start. For that,
this module keeps the failed start on the server, for the console session
and the request it belongs to. The browser sends nothing about it.

* :func:`note_failed_start` keeps a failed start.
* :func:`forget_failed_start` drops it, when a later start works.
* :func:`failed_start_note` gives the step that adds it to the proof of
  an approve (``approval_auth.presence_observe`` on the audit row).

The store is in memory, per process, like the pending login flows
(:mod:`meho_backplane.ui.auth.verifier_store`). A failed start is kept for
:data:`FAILED_START_TTL_SECONDS`. With ``APPROVAL_PRESENCE_TOUCH=off``
nothing is kept and nothing is added to an approve.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import Final

from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.auth.approval_sign_in import ApprovalAuth
from meho_backplane.settings import get_settings

__all__ = [
    "FAILED_START_TTL_SECONDS",
    "MAX_FAILED_STARTS",
    "NOT_STARTED_NOT_CONFIGURED",
    "NOT_STARTED_UNAVAILABLE",
    "failed_start_note",
    "forget_failed_start",
    "note_failed_start",
]

#: How long a failed start is kept: one hour.
FAILED_START_TTL_SECONDS: Final[int] = 3600

#: The most failed starts kept at one time. The oldest one goes first.
MAX_FAILED_STARTS: Final[int] = 10_000

#: The touch did not start: Keycloak did not answer, or its answer could not be read.
NOT_STARTED_UNAVAILABLE: Final[str] = "not_started_keycloak_unavailable"

#: The touch did not start: the console has no login client set up.
NOT_STARTED_NOT_CONFIGURED: Final[str] = "not_started_not_configured"


@dataclass(frozen=True)
class _FailedStart:
    challenge_id: uuid.UUID
    reason: str
    created_at: float


#: Keyed by the console session and the approval request.
_failed_starts: dict[tuple[uuid.UUID, uuid.UUID], _FailedStart] = {}


def note_failed_start(
    session_id: uuid.UUID, request_id: uuid.UUID, *, challenge_id: uuid.UUID, reason: str
) -> None:
    """Keep that the touch of *challenge_id* could not start, and why (*reason*)."""
    now = time.monotonic()
    for key in [
        key
        for key, failed in _failed_starts.items()
        if now - failed.created_at > FAILED_START_TTL_SECONDS
    ]:
        del _failed_starts[key]
    _failed_starts.pop((session_id, request_id), None)
    while len(_failed_starts) >= MAX_FAILED_STARTS:
        del _failed_starts[next(iter(_failed_starts))]
    _failed_starts[(session_id, request_id)] = _FailedStart(
        challenge_id=challenge_id, reason=reason, created_at=now
    )


def forget_failed_start(session_id: uuid.UUID, request_id: uuid.UUID) -> None:
    """Drop the failed start of this session and request, when there is one."""
    _failed_starts.pop((session_id, request_id), None)


def failed_start_note(
    session_id: uuid.UUID, request_id: uuid.UUID
) -> Callable[[AsyncSession, ApprovalAuth], Awaitable[ApprovalAuth]] | None:
    """The step that adds a failed start to the proof of an approve, or ``None``.

    ``None`` when the switch is off, or when this console session has no
    failed start for *request_id*. Else the step sets
    ``presence_observe`` to ``{"result": the reason, "challenge_id": ...}``.
    It only records: the sign-in check decides.
    """
    if get_settings().approval_presence_touch == "off":
        return None
    failed = _failed_starts.get((session_id, request_id))
    if failed is None or time.monotonic() - failed.created_at > FAILED_START_TTL_SECONDS:
        return None
    presence_observe = {"result": failed.reason, "challenge_id": str(failed.challenge_id)}

    async def _add(_db_session: AsyncSession, auth: ApprovalAuth) -> ApprovalAuth:
        return replace(auth, presence_observe=presence_observe)

    return _add
