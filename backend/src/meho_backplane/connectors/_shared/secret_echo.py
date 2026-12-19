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

__all__ = ["mentions_secret", "response_text", "type_only"]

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


def _decoded(text: str) -> set[str]:
    """*text* as is and with URL, form, HTML and JSON encoding undone, also one inside the other.

    Undoing the encoding of the text, not encoding the secret, catches every
    way an encoder can differ: lower-case ``%2f``, a ``*`` left as is, a
    ``/`` kept, ``&#39;`` or ``&apos;`` for a quote, ``\\u00E9`` or
    ``\\u0026`` where a JSON encoder would write the letter as is.
    """
    url = unquote_plus(text)
    page = html.unescape(text)
    seen = {text, unquote(text), url, page, html.unescape(url), unquote_plus(page)}
    return seen | {_json_unescaped(one) for one in seen}


def mentions_secret(texts: Iterable[str], secret: str) -> bool:
    """True when any text holds *secret* as is, JSON-escaped, URL-encoded or HTML-escaped.

    The encoding is undone on the text (:func:`_decoded`), so the secret is
    looked for only as it is.
    """
    if not secret:
        return False
    return any(secret in seen for text in texts for seen in _decoded(text))
