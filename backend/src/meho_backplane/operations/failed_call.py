# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""What went wrong in the call of a failed dispatch: the HTTP status, or the phase.

The sensor runner sets :data:`failed_call_capture_var` around its own
dispatch. The error builders in :mod:`meho_backplane.operations._errors`
then note the call that failed (:func:`~meho_backplane.operations._errors.note_failed_call`),
so the runner can store it in the check's result. The capture adds a view
for the runner only: the caller's result and the audit row stay the same.
"""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass

import aiohttp
import httpx

__all__ = [
    "FailedCall",
    "FailedCallCapture",
    "failed_call_capture_var",
    "transport_phase",
]


@dataclass(frozen=True)
class FailedCall:
    """One failed call: the HTTP answer's status, or the phase with no answer."""

    http_status: int | None = None
    phase: str | None = None


@dataclass
class FailedCallCapture:
    """Receives the last failed call of one dispatch. ``None`` when no call failed."""

    call: FailedCall | None = None


#: ``None`` (the default) for every caller but the sensor runner: nothing is noted.
failed_call_capture_var: ContextVar[FailedCallCapture | None] = ContextVar(
    "failed_call_capture", default=None
)

#: The phase of a transport failure that got no HTTP answer, in plain words.
#: ``aiohttp`` is the HTTP client of the Kubernetes connector.
_PHASE_BY_TYPE: tuple[tuple[type[Exception], str], ...] = (
    (httpx.ConnectTimeout, "connect timeout"),
    (httpx.ReadTimeout, "read timeout"),
    (httpx.WriteTimeout, "write timeout"),
    (httpx.PoolTimeout, "pool timeout"),
    (httpx.ConnectError, "connect"),
    (aiohttp.ClientConnectorError, "connect"),
    (httpx.TransportError, "transport"),
)


def transport_phase(exc: BaseException) -> str | None:
    """The phase of an ``httpx`` or ``aiohttp`` transport failure, or ``None`` for any other."""
    for exc_type, phase in _PHASE_BY_TYPE:
        if isinstance(exc, exc_type):
            return phase
    return None
