# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""What went wrong in the call of a failed dispatch: HTTP status, path, phase.

The sensor runner sets :data:`failed_call_capture_var` around its own
dispatch. The error builders in :mod:`meho_backplane.operations._errors`
then note the call that failed (:func:`~meho_backplane.operations._errors.note_failed_call`),
so the runner can store it in the check's result. The capture adds a view
for the runner only: the caller's result and the audit row stay the same.
"""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass

import httpx

__all__ = [
    "FailedCall",
    "FailedCallCapture",
    "failed_call_capture_var",
    "request_path",
    "transport_phase",
]


@dataclass(frozen=True)
class FailedCall:
    """One failed call: the HTTP answer's status and path, or the phase with no answer."""

    http_status: int | None = None
    path: str | None = None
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
_PHASE_BY_TYPE: tuple[tuple[type[httpx.TransportError], str], ...] = (
    (httpx.ConnectTimeout, "connect timeout"),
    (httpx.ReadTimeout, "read timeout"),
    (httpx.WriteTimeout, "write timeout"),
    (httpx.PoolTimeout, "pool timeout"),
    (httpx.ConnectError, "connect"),
    (httpx.TransportError, "transport"),
)


def transport_phase(exc: BaseException) -> str | None:
    """The phase of an ``httpx`` transport failure, or ``None`` for any other error."""
    for exc_type, phase in _PHASE_BY_TYPE:
        if isinstance(exc, exc_type):
            return phase
    return None


def request_path(exc: httpx.HTTPError) -> str | None:
    """The path of the request of *exc* as MEHO sent it: no scheme, no host and no query.

    Encoded segments stay encoded, so ``/api/queues/%2F`` stays as it is.
    """
    try:
        request = exc.request
    except RuntimeError:
        return None
    raw = request.url.raw_path.decode("ascii", errors="replace")
    return raw.split("?", 1)[0] or None
