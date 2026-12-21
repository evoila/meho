# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""What MEHO shows and what it logs when the secret store fails.

An answer holds a sentence MEHO wrote (:func:`text_without_store_detail`).
The server log holds the error class, the store's status and its request id
(:func:`log_store_error`). No text of the store's error reaches a log line:
a failed login logs a reason only when it is one of MEHO's listed reasons
(:func:`store_reason_for_log`), written from MEHO's own list.
"""

from __future__ import annotations

import re
import traceback
from typing import Final

import hvac.exceptions
import requests.exceptions
import structlog

from meho_backplane.settings import get_settings

__all__ = [
    "HEADER_ERROR_TEXT",
    "HEADER_ERROR_UNSURE_TEXT",
    "STORE_ADDRESS_MARK",
    "STORE_FAILED_TEXT",
    "STORE_REDIRECT_TEXT",
    "STORE_REFUSED_TEXT",
    "has_store_detail",
    "hide_store_address",
    "log_store_error",
    "store_reason_for_log",
    "store_request_id",
    "store_status",
    "text_without_store_detail",
]

_log = structlog.get_logger(__name__)

#: What replaces the secret store's address in any text MEHO shows or logs.
STORE_ADDRESS_MARK: Final = "<secret store>"

#: What an answer says when the store refuses a request.
STORE_REFUSED_TEXT: Final = "The secret store refused the request."

#: What an answer says when the store answers with a redirect.
STORE_REDIRECT_TEXT: Final = (
    "The secret store answered with a redirect. MEHO does not follow a redirect."
)

#: What an answer says for any other failure of the store.
STORE_FAILED_TEXT: Final = "The secret store returned an error."

#: What an answer says for an HTTP header error: its text can hold a token.
HEADER_ERROR_TEXT: Final = "The request was not sent: an HTTP header value is not valid."

#: What an answer says for a header error that may come after the request was sent.
HEADER_ERROR_UNSURE_TEXT: Final = (
    "An HTTP header is not valid. The request may have reached the server."
)

#: Where a one-word host stands as an address: after ``//`` or ``@``, in the
#: ``host='...'`` and ``resolve '...'`` forms of the HTTP client, and in the
#: ``hostname '...'`` and ``not valid for '...'`` forms of a certificate error.
_ADDRESS_LEAD: Final = (
    r"(?:(?<=//)|(?<=@)|(?<=host=')|(?<=host=\")|(?<=resolve ')|(?<=resolve \")"
    r"|(?<=hostname ')|(?<=hostname \")|(?<=not valid for ')|(?<=not valid for \"))"
)
#: The end of a host name: no letter, digit, ``_`` or ``-`` follows, and no
#: dot that starts a longer name.
_HOST_END: Final = r"(?![\w-]|\.[\w-])"

#: A text that quotes an HTTP header: its value can be a store token.
_HEADER_TEXT: Final = re.compile(r"\bheader (?:name|value)\b|\bheader part\b", re.IGNORECASE)

#: The calls that check a header before anything is sent: Requests checks the
#: headers when it prepares the request, ``http.client`` when it adds each one.
_BEFORE_SEND_CALLS: Final = frozenset(
    {"prepare_headers", "check_header_validity", "_validate_header_part", "putheader"}
)

#: A longer store text is not read for a listed reason, so the check stays cheap.
_LOG_INPUT_LIMIT: Final = 8192

#: Set on a store error when its detail is in the log, so it is logged once.
_LOGGED_ATTR: Final = "_meho_store_error_logged"

#: How many links of an error chain are read.
_CHAIN_DEPTH: Final = 8

#: The status the store answered, by the class hvac raises for it.
_STATUS_BY_CLASS: Final = {
    type(hvac.exceptions.VaultError.from_status(code)).__name__: code
    for code in (400, 401, 403, 404, 429, 500, 501, 502, 503)
}

#: A label and a colon, then the rest of the text: where the store writes
#: the reason of a failed login (``token: token is expired``).
_PLAIN_VALUE: Final = re.compile(
    r"(?P<label>(?:password|passwd|passphrase|pwd|client_secret|secret_id"
    r"|token|secret|jwt|api_?key)\w{0,32}(?=\s*[=:]))"
    r"\s*(?P<sep>[=:])\s*(?P<rest>\S.*)",
    re.IGNORECASE | re.DOTALL,
)

#: The words after which the store writes the reason of a failed login.
_REASON_LABELS: Final = frozenset({"token", "secret", "jwt"})

#: Plain words of the store's own login error texts (Vault, OpenBao and the
#: JWT libraries they use). None holds a value or a colon. After a reason
#: label and a colon, the log names the reason only when each part of the
#: rest, split at ": ", is one of these. The log takes the words from here,
#: never from the store's text.
_KNOWN_REASONS: Final = {
    phrase.casefold(): phrase
    for phrase in (
        "invalid role name",
        "token is expired",
        "permission denied",
        "signature is invalid",
        "error verifying token signature",
        "oidc",
        "malformed jwt",
        "go-jose/go-jose",
        "compact JWS format must have three parts",
        "invalid audience (aud) claim",
        "audience claim does not match any expected audience",
        "invalid issuer (iss) claim",
        "invalid subject (sub) claim",
        "invalid ID (jti) claim",
        "invalid not before (nbf) claim",
        "token not yet valid",
        "invalid expiration time (exp) claim",
        "invalid issued at (iat) claim",
        "token issued in the future",
        "no issued at (iat), not before (nbf), or expiration time (exp) claims in token",
        "token must be signed",
        "token signed with unexpected algorithm",
        "no known key successfully validated the token signature",
        "token missing kid header parameter",
        "error validating claims",
        "missing role",
        "missing token",
        "invalid token",
        "audience claim found in JWT but no audiences bound to the role",
        "role with oidc role_type is not allowed",
        "token is malformed",
        "token signature is invalid",
        "token is missing required claim",
        "token has invalid audience",
        "token used before issued",
        "go-jose/go-jose/jwt",
        "validation failed, token is expired (exp)",
        "validation failed, token not valid yet (nbf)",
        "validation failed, invalid issuer claim (iss)",
        "validation failed, invalid audience claim (aud)",
        "failed to verify id token signature",
        "id token not signed",
    )
}


def hide_store_address(text: str) -> str:
    """Replace the configured secret store address in *text* with a fixed mark.

    The full address, the host with its port and the bare host are replaced,
    each only as a whole name.
    A one-word host (``vault``) is replaced only where it is used as an
    address (after ``//`` or ``@``, in ``host='...'``, ``resolve '...'``,
    ``hostname '...'`` and ``not valid for '...'``), so the same word in a
    sentence, a path, a quoted name or a field name stays. A longer host name
    that starts with the store's host stays too. ``text`` is returned
    unchanged when no address is configured.
    """
    try:
        addr = get_settings().vault_addr
    except Exception:  # never raise on an error path
        return text
    if addr is None:
        return text
    patterns = [re.escape(str(addr).rstrip("/")) + _HOST_END]
    if addr.host:
        host = re.escape(addr.host)
        if addr.port:
            patterns.append(rf"(?<![\w.-]){host}:{addr.port}(?!\d)")
        if "." in addr.host or ":" in addr.host:
            patterns.append(rf"(?<![\w.-]){host}{_HOST_END}")
        else:
            patterns.append(rf"{_ADDRESS_LEAD}{host}{_HOST_END}")
    for pattern in patterns:
        text = re.sub(pattern, STORE_ADDRESS_MARK, text, flags=re.IGNORECASE)
    return text


def store_reason_for_log(exc: BaseException) -> str | None:
    """Return the listed reason of a failed login in *exc*, or ``None``.

    The reason is taken from MEHO's own list, never from the store's text:
    each part after ``token:``, ``secret:`` or ``jwt:`` must be a listed
    reason. Any other text, a header error and a very long text give ``None``.
    """
    try:
        if isinstance(exc, hvac.exceptions.VaultError):
            text = str(exc.args[0] or "") if exc.args else ""
        else:
            text = str(exc)
        if len(text) > _LOG_INPUT_LIMIT or _quotes_header(exc):
            return None
        match = _PLAIN_VALUE.search(text)
        if match is None or not _is_reason_label(match):
            return None
        parts = [part.strip().casefold() for part in match.group("rest").split(": ")]
        if not all(part in _KNOWN_REASONS for part in parts):
            return None
        return ": ".join(_KNOWN_REASONS[part] for part in parts)
    except Exception:  # never raise on an error path
        return None


def _is_reason_label(match: re.Match[str]) -> bool:
    """Say whether *match* is the plain word ``token``, ``secret`` or ``jwt`` and a colon."""
    start = match.start("label")
    before = match.string[start - 1] if start else ""
    return (
        match.group("label").casefold() in _REASON_LABELS
        and match.group("sep") == ":"
        and not (before.isalnum() or before == "_")
    )


def store_status(exc: BaseException) -> int | None:
    """Return the HTTP status the store answered, or ``None``."""
    return _STATUS_BY_CLASS.get(type(exc).__name__)


def store_request_id(exc: BaseException) -> str | None:
    """Return the store's request id from the error body, or ``None``."""
    body = getattr(exc, "json", None)
    value = body.get("request_id") if isinstance(body, dict) else None
    if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9-]{1,64}", value):
        return value
    return None


def _is_store_answer(exc: BaseException) -> bool:
    """Say whether *exc* is hvac's own error, whose text the store wrote.

    A MEHO subclass of an hvac error (``TargetSecretForbiddenError``) has a
    sentence MEHO wrote and is not a store answer.
    """
    return (
        isinstance(exc, hvac.exceptions.VaultError)
        and type(exc).__module__ == hvac.exceptions.__name__
    )


def _chain(exc: BaseException) -> list[BaseException]:
    """Return *exc* and the errors behind it, up to a login error MEHO logged."""
    links: list[BaseException] = []
    link: BaseException | None = exc
    while link is not None and link not in links and len(links) < _CHAIN_DEPTH:
        links.append(link)
        if getattr(link, "store_logged", False):
            break  # ``vault_login_failed`` has the detail of this one
        link = link.__cause__ or link.__context__
    return links


def _quotes_header(exc: BaseException) -> bool:
    """Say whether *exc* is an HTTP header error, whose text holds the header."""
    return isinstance(exc, requests.exceptions.InvalidHeader) or bool(_HEADER_TEXT.search(str(exc)))


def _header_error_before_send(exc: BaseException) -> bool:
    """Say whether *exc* is a header error raised before the request was sent."""
    return any(
        frame.f_code.co_name in _BEFORE_SEND_CALLS
        for frame, _ in traceback.walk_tb(exc.__traceback__)
    )


def has_store_detail(exc: BaseException) -> bool:
    """Say whether a traceback of *exc* would show the store's text, address or token."""
    for link in _chain(exc):
        if _is_store_answer(link) or _quotes_header(link):
            return True
        text = str(link)
        if hide_store_address(text) != text:
            return True
    return False


def log_store_error(exc: BaseException, *, op_id: str) -> None:
    """Log the store error behind *exc* once, as ``vault_request_failed``."""
    for link in _chain(exc):
        if _is_store_answer(link):
            if getattr(link, _LOGGED_ATTR, False):
                return
            setattr(link, _LOGGED_ATTR, True)
            _log.warning(
                "vault_request_failed",
                op_id=op_id,
                error_class=type(link).__name__,
                store_status=store_status(link),
                store_request_id=store_request_id(link),
            )
            return


def text_without_store_detail(exc: BaseException) -> str:
    """Return the text of *exc* with MEHO's sentence in place of any store text.

    A store error becomes the sentence. So does the part of a wrapper's text
    that repeats the store error behind it. An HTTP header error, or an error
    caused by one, becomes a fixed sentence too, since its text can hold the
    header's value. The sentence says the request was not sent only when the
    header check that failed runs before sending. The store address is
    replaced in what is left. The caller still runs its own redaction.
    """
    if _is_store_answer(exc):
        return _store_sentence(exc)
    links = _chain(exc)
    header_errors = [link for link in links if _quotes_header(link)]
    if header_errors:
        before_send = any(_header_error_before_send(link) for link in header_errors)
        return HEADER_ERROR_TEXT if before_send else HEADER_ERROR_UNSURE_TEXT
    text = str(exc)
    for link in links[1:]:
        if _is_store_answer(link):
            for shown in (str(link), repr(link)):
                text = text.replace(shown, _store_sentence(link))
    return hide_store_address(text)


def _store_sentence(exc: BaseException) -> str:
    refused = isinstance(exc, hvac.exceptions.Forbidden)
    return STORE_REFUSED_TEXT if refused else STORE_FAILED_TEXT
