"""The text of a Kubernetes API error answer, without the response headers.

``str()`` of a :class:`kubernetes_asyncio.client.exceptions.ApiException`
puts the whole ``HTTP response headers`` dump before the body. The length
cap of an error text then cuts off the API server's own message, and the
headers can hold a cookie or a token. :func:`kubernetes_api_error_text`
builds the text from the status, the reason phrase and the ``message`` of
the ``Status`` body instead. The headers are never part of it.

The callers still redact and cap the text.
"""

from __future__ import annotations

import json
from typing import Any

from kubernetes_asyncio.client.exceptions import ApiException

__all__ = [
    "kubernetes_api_error_text",
    "kubernetes_status_message",
    "kubernetes_status_reason",
]

#: Closed allowlist of canonical Kubernetes ``metav1.StatusReason`` tokens
#: (plus normalized HTTP reason phrases) that :func:`kubernetes_status_reason`
#: will ever return. Any unknown vendor-supplied string is discarded so
#: ``upstream_reason`` can never carry arbitrary text or credentials (#5804).
_KNOWN_K8S_STATUS_REASONS: dict[str, str] = {
    "unauthorized": "Unauthorized",
    "forbidden": "Forbidden",
    "notfound": "NotFound",
    "not found": "NotFound",
    "alreadyexists": "AlreadyExists",
    "conflict": "Conflict",
    "gone": "Gone",
    "invalid": "Invalid",
    "unprocessableentity": "Invalid",
    "unprocessable entity": "Invalid",
    "unprocessable content": "Invalid",
    "badrequest": "BadRequest",
    "bad request": "BadRequest",
    "methodnotallowed": "MethodNotAllowed",
    "method not allowed": "MethodNotAllowed",
    "notacceptable": "NotAcceptable",
    "not acceptable": "NotAcceptable",
    "requestentitytoolarge": "RequestEntityTooLarge",
    "payload too large": "RequestEntityTooLarge",
    "unsupportedmediatype": "UnsupportedMediaType",
    "unsupported media type": "UnsupportedMediaType",
    "toomanyrequests": "TooManyRequests",
    "too many requests": "TooManyRequests",
    "timeout": "Timeout",
    "servertimeout": "ServerTimeout",
    "gateway timeout": "ServerTimeout",
    "expired": "Expired",
    "internalerror": "InternalError",
    "internal server error": "InternalError",
    "serviceunavailable": "ServiceUnavailable",
    "service unavailable": "ServiceUnavailable",
}


def _safe_reason_token(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = " ".join(raw.strip().lower().split())
    return _KNOWN_K8S_STATUS_REASONS.get(cleaned)


def kubernetes_status_reason(body: Any, fallback_reason: str | None = None) -> str | None:
    """Return a known canonical Kubernetes ``Status.reason`` from *body*, else *fallback_reason*.

    Uses a closed allowlist of standard Kubernetes ``metav1.StatusReason``
    values (such as ``Forbidden``, ``NotFound``, ``AlreadyExists``,
    ``Conflict``, ``Invalid``). Any unrecognized vendor string is discarded
    (returns ``None``) so this field can never leak arbitrary vendor text or
    secrets on secret-sending operations (#5804).
    """
    raw_body = body
    if isinstance(raw_body, bytes | bytearray):
        raw_body = bytes(raw_body).decode("utf-8", errors="replace")
    if isinstance(raw_body, str) and raw_body.strip():
        try:
            parsed = json.loads(raw_body)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            token = _safe_reason_token(parsed.get("reason"))
            if token is not None:
                return token
    return _safe_reason_token(fallback_reason)


def kubernetes_status_message(body: Any) -> str | None:
    """Return the message of a Kubernetes ``Status`` body.

    The ``message`` of the JSON body, else its ``reason``. A body that is not
    JSON, or JSON without either, gives its own text. An empty or missing
    body gives ``None``.
    """
    if isinstance(body, bytes | bytearray):
        body = bytes(body).decode("utf-8", errors="replace")
    if not isinstance(body, str):
        return None
    text = body.strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
    except ValueError:
        return text
    if isinstance(parsed, dict):
        for key in ("message", "reason"):
            value = parsed.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return text


def kubernetes_api_error_text(exc: ApiException) -> str:
    """Return ``HTTP <status> <reason>: <message>`` for *exc*, without headers."""
    parts = ["HTTP", str(exc.status) if exc.status is not None else "error"]
    if isinstance(exc.reason, str) and exc.reason.strip():
        parts.append(exc.reason.strip())
    text = " ".join(parts)
    message = kubernetes_status_message(exc.body)
    return f"{text}: {message}" if message else text
