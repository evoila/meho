# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""What a RabbitMQ HTTP 401 means, told apart by the answer's ``reason``.

The management API answers HTTP 401 both when the sign-in fails and when
the login works but lacks a user tag or a virtual host permission that the
read needs. The body is ``{"error": "not_authorized", "reason": "<text>"}``
in both cases. Only the ``reason`` tells them apart:

* a failed sign-in: ``Login failed`` (older brokers) or ``Not_Authorized``;
* a missing right: ``Not management user``, ``Not monitor user``,
  ``Not policymaker user``, ``Not administrator user`` or
  ``User not authorised to access virtual host``.

The error says "the password was refused" only for a failed sign-in. For a
missing right it shows RabbitMQ's reason and says the password works. When
the answer does not tell the two apart, it names both causes and blames
neither. The text never holds a password, a token or a header value.
"""

from __future__ import annotations

import re
from typing import Any, Final

import httpx

from meho_backplane.connectors._shared.vcf_auth import (
    AUTH_REASON_MISSING_RIGHT,
    ConnectorAuthError,
)

__all__ = ["rabbitmq_auth_error"]

#: The longest RabbitMQ reason the error shows.
_REASON_CAP: Final[int] = 100

#: A reason is shown only when it is plain text of this shape.
_SHOWABLE_REASON_RE: Final = re.compile(r"[A-Za-z0-9 _.,'/-]+")

_SIGN_IN_FAILED_RE: Final = re.compile(r"login failed|not_authorized", re.IGNORECASE)

_MISSING_RIGHT_RE: Final = re.compile(
    r"^not [a-z]+ user$|not authori[sz]ed to access", re.IGNORECASE
)


def _reason(response: httpx.Response) -> str | None:
    """RabbitMQ's ``reason`` text, or ``None`` when the body has none."""
    try:
        body: Any = response.json()
    except (ValueError, UnicodeDecodeError, httpx.StreamError):
        return None
    reason = body.get("reason") if isinstance(body, dict) else None
    if not isinstance(reason, str) or not reason.strip():
        return None
    return reason.strip()


def _shown(reason: str) -> str | None:
    """*reason* cut short, or ``None`` when it is not plain text."""
    cut = reason[:_REASON_CAP]
    return cut if _SHOWABLE_REASON_RE.fullmatch(cut) else None


def rabbitmq_auth_error(exc: httpx.HTTPStatusError, *, target: Any) -> ConnectorAuthError:
    """The structured error for a RabbitMQ HTTP 401 on a read."""
    target_name = getattr(target, "name", None)
    who = f"target {target_name!r}" if target_name else "this target"
    reason = _reason(exc.response)
    shown = _shown(reason) if reason is not None else None
    said = f"RabbitMQ said: {shown}. " if shown else ""
    if reason is not None and _SIGN_IN_FAILED_RE.search(reason):
        error = ConnectorAuthError(
            "RabbitMQ refused the sign-in",
            status_code=401,
            cause="rabbitmq_401_sign_in_failed",
            target_name=target_name,
        )
    elif reason is not None and _MISSING_RIGHT_RE.search(reason):
        error = ConnectorAuthError(
            "RabbitMQ took the sign-in, but the user lacks a right for this read",
            status_code=401,
            cause="rabbitmq_401_missing_right",
            target_name=target_name,
            reason=AUTH_REASON_MISSING_RIGHT,
            remediation=(
                f"{said}In RabbitMQ, give the user of {who} the user tag or the "
                f"virtual host permission this read needs. The password works, "
                f"so do not change it."
            ),
        )
    else:
        error = ConnectorAuthError(
            "RabbitMQ answered HTTP 401",
            status_code=401,
            cause="rabbitmq_401",
            target_name=target_name,
            stage="call",
            remediation=(
                f"{said}RabbitMQ answers HTTP 401 for two causes: the user name or "
                f"password of {who} is wrong, or the user lacks a user tag or a "
                f"virtual host permission this read needs. Check which one with "
                f"rabbitmq.overview: if it answers, the password works and the "
                f"user needs the right."
            ),
        )
    error.__cause__ = exc
    return error
