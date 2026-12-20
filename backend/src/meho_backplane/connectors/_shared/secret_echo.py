# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Find a secret that a vendor error answer repeats.

Some vendors quote the value they refused in an error answer, for example
a new password that does not meet the password policy. A connector that
sends a secret calls :func:`mentions_secret` on the answer's texts before
any of them leave the connector. When a secret is in them, the connector
drops all vendor text.
"""

from __future__ import annotations

import html
import re
from collections.abc import Iterable
from urllib.parse import unquote, unquote_plus

import httpx

__all__ = ["mentions_secret", "response_text", "sent_nothing", "type_only"]

#: How many times :func:`_decoded` undoes the encodings, for one encoding inside another.
_DECODE_ROUNDS = 4

#: Longest text :func:`mentions_secret` decodes. A longer one counts as holding the secret.
_MAX_CHECKED_CHARS = 4096

#: One JSON string escape: ``\\uXXXX`` in any case, or ``\\"``, ``\\/``, ``\\n`` and the rest.
_JSON_ESCAPE = re.compile(r'\\(?:u([0-9a-fA-F]{4})|(["\\/bfnrt]))')
_JSON_SIMPLE = {
    '"': '"',
    "\\": "\\",
    "/": "/",
    "b": "\b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
}


def response_text(response: httpx.Response) -> str:
    """The body of *response* as text, or ``""`` when it cannot be read."""
    try:
        return response.text
    except (UnicodeDecodeError, httpx.StreamError):
        return ""


def sent_nothing(exc: httpx.RequestError) -> bool:
    """True when *exc* came before the request was sent, so it cannot quote a secret.

    That is a failed connection: the address rule's refusal, a name that does
    not resolve, a refused connection, a certificate MEHO does not trust, or a
    connect timeout. A login keeps such an error as it is, with its chain, so
    the probe reason and the "certificate not trusted" answer still work.
    """
    return isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout))


def type_only(exc: httpx.RequestError) -> httpx.RequestError:
    """A new error of the same type as *exc* whose text is only the type name.

    A transport error can quote bytes the server sent back, in an encoding no
    check can know (a bytes repr, for example). A login raises this copy
    ``from None``, so no server text reaches logs or audit rows. The type is
    kept, so retries and "unreachable" checks see the same error.
    """
    try:
        request: httpx.Request | None = exc.request
    except RuntimeError:
        request = None
    return type(exc)(type(exc).__name__, request=request)


def _json_unescaped(text: str) -> str:
    """*text* with JSON string escapes undone, ``\\u00E9`` and ``\\u0026`` included."""

    def one(match: re.Match[str]) -> str:
        if match[1] is not None:
            return chr(int(match[1], 16))
        return _JSON_SIMPLE[match[2]]

    joined = _JSON_ESCAPE.sub(one, text)
    # A character outside the BMP comes as two \\u escapes (a surrogate pair).
    return joined.encode("utf-16", "surrogatepass").decode("utf-16", "replace")


def _decoded(text: str) -> set[str] | None:
    """*text* as is and with URL, form, HTML and JSON encoding undone, also one inside another.

    Undoing the encoding of the text, not encoding the secret, catches every
    way an encoder can differ: lower-case ``%2f``, a ``*`` left as is, a
    ``/`` kept, ``&#39;`` or ``&apos;`` for a quote, ``\\u00E9`` or
    ``\\u0026`` where a JSON encoder would write the letter as is.

    ``None`` when the text still changes after the last round, so it may
    hold the secret under more encodings than the check undoes.
    """
    seen = {text}
    new = {text}
    # Repeat until nothing new comes out, so a double URL encoding, HTML inside
    # JSON or HTML inside a form value are undone too. The extra round only
    # tells whether the text is fully undone.
    for _ in range(_DECODE_ROUNDS + 1):
        new = {
            undone(one)
            for one in new
            for undone in (unquote, unquote_plus, html.unescape, _json_unescaped)
        } - seen
        if not new:
            return seen
        seen |= new
    return None


def mentions_secret(texts: Iterable[str], secret: str) -> bool:
    """True when any text holds *secret* as is, JSON-escaped, URL-encoded or HTML-escaped.

    The encoding is undone on the text (:func:`_decoded`), so the secret is
    looked for only as it is. A text longer than 4096 characters, or one
    still encoded after 4 rounds, counts as holding the secret, so the
    caller drops it.
    """
    if not secret:
        return False
    for text in texts:
        if len(text) > _MAX_CHECKED_CHARS:
            return True
        decoded = _decoded(text)
        if decoded is None or any(secret in seen for seen in decoded):
            return True
    return False
