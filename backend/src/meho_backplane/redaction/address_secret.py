# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Find and hide the secret parts of an address in the inputs of a call.

A stored approval request holds no secret that is part of an address.
This module reads every text of an input tree, the values and the keys
of a map, and finds these parts:

* the user part before the host of an address with a scheme, and the
  value of a query parameter with a secret name (the rule of
  :data:`~meho_backplane.redaction.url_secret.URL_SECRET`);
* a user name and a password before the host, also in an address that
  starts with two slashes and in an address with no scheme;
* the value of a query parameter with a secret name
  (:func:`~meho_backplane.redaction.url_secret.is_secret_query_name`),
  with ``&`` or ``;`` between the parameters, also in an address with
  no scheme.

The query names ``key`` and ``auth`` do not count. They often name a
value that is no secret, and the approver must see what they approve.
A secret in a path segment has no name, so it is not found here. An
operation that takes a secret under such a name or in a path hides that
input with :func:`~meho_backplane.op_classes.declare_hidden_stored_param`.

A text that only looks like an address with a password counts too (a
``mailto:`` link). The call then keeps its inputs in the encrypted
one-time store. An image name with a tag and a digest
(``name:tag@sha256:...``) is the one form that does not count, so the
approver still reads which image a call sets.

Every scan is linear in the length of the text.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any, Final
from urllib.parse import unquote_plus

from meho_backplane.redaction.url_secret import URL_SECRET, is_secret_query_name

__all__ = ["ADDRESS_SECRET_MARKER", "hide_address_secrets", "holds_address_secret"]

#: What replaces a secret part of an address. The same text as the
#: ``url_secret`` rule of the redaction engine writes.
ADDRESS_SECRET_MARKER: Final = "[REDACTED:url_secret]"

#: One word of a text. An address holds no white space, no double quote
#: and no angle bracket. An apostrophe stays in the word: a password may
#: hold one.
_WORD: Final = re.compile(r"[^\s\"<>]+")

#: The host part of an address ends at the first ``/``, ``?`` or ``#``.
_AUTHORITY_END: Final = re.compile(r"[/?#]")
_QUERY_SEPARATOR: Final = re.compile(r"[&;]")

#: One complete placeholder of the redaction engine.
_PLACEHOLDER: Final = re.compile(r"\[REDACTED:[^\]\s'\"]+\]")

#: The digest of an image name: ``sha256:`` and a long hex text.
_DIGEST: Final = re.compile(r"[A-Za-z][A-Za-z0-9+._\-]*:[0-9A-Fa-f]{32,}")


def _is_secret_value(value: str) -> bool:
    return bool(value) and _PLACEHOLDER.fullmatch(value) is None


def _login_spans(word: str, offset: int) -> list[tuple[int, int]]:
    """A user name with a password before a host in *word*.

    A host part starts at the start of the word and after each ``//``.
    Only a user name with a password counts: a user name alone before a
    host, with no scheme, is a mail address.
    """
    spans: list[tuple[int, int]] = []
    start = 0
    while True:
        end_mark = _AUTHORITY_END.search(word, start)
        end = len(word) if end_mark is None else end_mark.start()
        at = word.rfind("@", start, end)
        if (
            at > start
            and ":" in word[start:at]
            and _is_secret_value(word[start:at])
            and _DIGEST.fullmatch(word, at + 1, end) is None
        ):
            spans.append((offset + start, offset + at))
        slashes = word.find("//", start)
        if slashes == -1:
            return spans
        start = slashes + 2


def _query_spans(word: str, offset: int) -> list[tuple[int, int]]:
    """The value of each query parameter of *word* with a secret name."""
    question = word.find("?")
    if question == -1:
        return []
    fragment = word.find("#", question)
    query_end = len(word) if fragment == -1 else fragment
    spans: list[tuple[int, int]] = []
    pos = question + 1
    for piece in _QUERY_SEPARATOR.split(word[pos:query_end]):
        name, equals, value = piece.partition("=")
        if equals and _is_secret_value(value) and is_secret_query_name(unquote_plus(name)):
            start = offset + pos + len(name) + 1
            spans.append((start, start + len(value)))
        pos += len(piece) + 1
    return spans


def _spans(text: str) -> list[tuple[int, int]]:
    """Every secret part of an address in *text*, left to right, overlaps joined."""
    found = list(URL_SECRET.secret_spans(text))
    for match in _WORD.finditer(text):
        found.extend(_login_spans(match.group(), match.start()))
        found.extend(_query_spans(match.group(), match.start()))
    joined: list[tuple[int, int]] = []
    for start, end in sorted(found):
        if joined and start <= joined[-1][1]:
            joined[-1] = (joined[-1][0], max(joined[-1][1], end))
        else:
            joined.append((start, end))
    return joined


def _hide_text(text: str) -> tuple[str, bool]:
    spans = _spans(text)
    if not spans:
        return text, False
    parts: list[str] = []
    last = 0
    for start, end in spans:
        parts.append(text[last:start])
        parts.append(ADDRESS_SECRET_MARKER)
        last = end
    parts.append(text[last:])
    return "".join(parts), True


def hide_address_secrets(node: Any) -> tuple[Any, bool]:
    """*node* with each secret part of an address replaced, and whether one was found.

    Reads every text at any depth: the values, and the keys of a map. The
    input is never changed. When nothing was found, *node* itself comes
    back; else a map comes back as a ``dict`` and a tuple as a ``list``.
    """
    if isinstance(node, str):
        return _hide_text(node)
    if isinstance(node, Mapping):
        items: list[tuple[Any, Any]] = []
        found = False
        for key, value in node.items():
            shown_key, key_found = _hide_text(key) if isinstance(key, str) else (key, False)
            shown_value, value_found = hide_address_secrets(value)
            items.append((shown_key, shown_value))
            found = found or key_found or value_found
        return (dict(items), True) if found else (node, False)
    if isinstance(node, (list, tuple)):
        shown = [hide_address_secrets(item) for item in node]
        if any(item_found for _, item_found in shown):
            return [item for item, _ in shown], True
        return node, False
    return node, False


def holds_address_secret(node: Any) -> bool:
    """True when a text in *node* holds a secret part of an address.

    Reads the values and the keys of a map, at any depth.
    """
    if isinstance(node, str):
        return bool(_spans(node))
    if isinstance(node, Mapping):
        return any(
            (isinstance(key, str) and bool(_spans(key))) or holds_address_secret(value)
            for key, value in node.items()
        )
    if isinstance(node, (list, tuple)):
        return any(holds_address_secret(item) for item in node)
    return False
