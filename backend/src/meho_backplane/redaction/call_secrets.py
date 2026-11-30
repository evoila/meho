# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Hide the secret values of one call where the vendor repeats them in an error.

A vendor can repeat a value of the request in its error text: "the password
<value> does not meet the rules". The name rules and the secret shapes of the
default policy find a secret by its name or its form. They do not know the
value MEHO just sent. This module knows it, and replaces it by value.

The known values of a call (a closed list):

* a string or number in the call's params under a secret name
  (:func:`~meho_backplane.broadcast.events.is_secret_param_name`), at any
  depth (:func:`collect_param_secret_values`);
* a string read from the secret store for this call under a secret name
  (:func:`note_call_secrets`, called by the store loaders).

The forms of each value that are found (a closed list): the plain value, the
value JSON-escaped, percent-encoded, and the base64 of the whole value. A
value of fewer than :data:`MIN_VALUE_LENGTH` characters is not searched.
Each match becomes :data:`CALL_SECRET_MARKER`; all other text stays.

The dispatcher binds the values once per call (:func:`call_secrets_scope`).
A step of a multi-step operation adds its values to the scope of its parent.
A call with no known value does no search and makes no copy: every function
returns its input as it is.
"""

from __future__ import annotations

import base64
import importlib
import json
import re
import urllib.parse
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Final

__all__ = [
    "CALL_SECRET_MARKER",
    "MIN_VALUE_LENGTH",
    "CallSecrets",
    "call_secrets_scope",
    "collect_param_secret_values",
    "note_call_secrets",
    "scrub_call_secrets",
    "scrub_call_secrets_tree",
]

#: What each match of a known value is replaced with.
CALL_SECRET_MARKER: Final[str] = "[REDACTED:call_secret]"

#: A value shorter than this is not searched: it would hide parts of words.
MIN_VALUE_LENGTH: Final[int] = 4

#: A mark an earlier step wrote. A value that is a part of such a mark
#: (``secret`` in ``[REDACTED:call_secret]``) leaves the mark as it is.
_PLACEHOLDER: Final[re.Pattern[str]] = re.compile(
    r"\[(?:MEHO-)?(?:REDACTED|OMITTED):[^\[\]\s'\"]+\]"
)

# ``re.compile`` keeps each pattern in a cache for the life of the process.
# The compiler under it builds the same pattern without that cache, so the
# pattern, which holds the values, is freed with the call.
_compile_uncached: Callable[[str, int], re.Pattern[str]] = importlib.import_module(
    "re._compiler"
).compile


def _forms_of(value: str) -> set[str]:
    """The plain value, JSON-escaped, percent-encoded and base64 of the whole value."""
    data = value.encode("utf-8")
    padded = {base64.b64encode(data).decode("ascii"), base64.urlsafe_b64encode(data).decode()}
    escaped = {json.dumps(value, ensure_ascii=only)[1:-1] for only in (True, False)}
    encoded = {encode(value, safe="") for encode in (urllib.parse.quote, urllib.parse.quote_plus)}
    unpadded = {form.rstrip("=") for form in padded}
    forms = {value} | escaped | encoded | padded | unpadded
    return {form for form in forms if len(form) >= MIN_VALUE_LENGTH}


class CallSecrets:
    """The known secret values of one call, and one search pattern for all their forms."""

    __slots__ = ("_pattern", "_values")

    def __init__(self, values: Iterable[str] = ()) -> None:
        self._values: set[str] = set()
        self._pattern: re.Pattern[str] | None = None
        self.add(values)

    def __bool__(self) -> bool:
        return bool(self._values)

    def add(self, values: Iterable[str]) -> None:
        """Make each value of *values* with at least :data:`MIN_VALUE_LENGTH` characters known."""
        fresh = {v for v in values if len(v) >= MIN_VALUE_LENGTH and v not in self._values}
        if fresh:
            self._values |= fresh
            self._pattern = None  # built again at the next search

    def _search_pattern(self) -> re.Pattern[str]:
        if self._pattern is None:
            forms: set[str] = set()
            for value in self._values:
                forms |= _forms_of(value)
            # Longest first, and a look-ahead, so a match is found at every
            # place a form starts, also inside a longer match.
            alternation = "|".join(re.escape(form) for form in sorted(forms, key=len, reverse=True))
            self._pattern = _compile_uncached(f"(?=({alternation}))", 0)
        return self._pattern

    def _spans(self, text: str) -> Iterator[tuple[int, int]]:
        """The merged spans of every form in *text*, in one scan."""
        begin = end = -1
        for hit in self._search_pattern().finditer(text):
            start, stop = hit.start(), hit.start() + len(hit.group(1))
            if start > end:
                if end > begin:
                    yield begin, end
                begin = start
            end = max(end, stop)
        if end > begin:
            yield begin, end

    def scrub(self, text: str) -> str:
        """Return *text* with each known value, in each form, replaced by the marker."""
        if not self._values or not text:
            return text
        spans = list(self._spans(text))
        if not spans:
            return text
        marks = [hit.span() for hit in _PLACEHOLDER.finditer(text)]
        parts: list[str] = []
        done = 0
        for start, stop in spans:
            if any(a <= start and stop <= b for a, b in marks):
                continue  # the value is a part of a mark an earlier step wrote
            parts += [text[done:start], CALL_SECRET_MARKER]
            done = stop
        if not parts:
            return text
        parts.append(text[done:])
        return "".join(parts)


_call_secrets: ContextVar[CallSecrets | None] = ContextVar("call_secrets", default=None)


def collect_param_secret_values(params: Any) -> set[str]:
    """Every string or number in *params* under a secret name, at any depth."""
    from meho_backplane.broadcast.events import is_secret_param_name

    found: set[str] = set()
    stack: list[Any] = [params]
    while stack:
        node = stack.pop()
        if isinstance(node, Mapping):
            for key, value in node.items():
                if isinstance(value, str | int | float) and not isinstance(value, bool):
                    if isinstance(key, str) and is_secret_param_name(key):
                        found.add(str(value))
                elif isinstance(value, Mapping | list | tuple):
                    stack.append(value)
        elif isinstance(node, list | tuple):
            stack.extend(item for item in node if isinstance(item, Mapping | list | tuple))
    return found


@contextmanager
def call_secrets_scope(params: Any) -> Iterator[None]:
    """Know the secret values of *params* for the length of the ``with`` block.

    A step of a multi-step operation runs inside the scope of its parent: it
    adds its values to that scope, so the parent's error hides them too.
    """
    values = collect_param_secret_values(params)
    current = _call_secrets.get()
    if current is not None:
        current.add(values)
        yield
        return
    token = _call_secrets.set(CallSecrets(values))
    try:
        yield
    finally:
        _call_secrets.reset(token)


def note_call_secrets(values: Iterable[str]) -> None:
    """Add *values* to the known values of the running call; outside a call, do nothing."""
    current = _call_secrets.get()
    if current is not None:
        current.add(values)


def scrub_call_secrets(text: str) -> str:
    """Return *text* with each known value of the running call replaced by the marker."""
    current = _call_secrets.get()
    if not current:
        return text
    return current.scrub(text)


def scrub_call_secrets_tree(node: Any, *, keep: Collection[str] = ()) -> Any:
    """Return *node* with each known value replaced in every string value.

    Keys never change. The value under a key in *keep* stays as it is, at any
    depth. A call with no known value gets *node* back, not a copy.
    """
    current = _call_secrets.get()
    if not current:
        return node
    return _walk(node, current, keep)


def _walk(node: Any, secrets: CallSecrets, keep: Collection[str]) -> Any:
    if isinstance(node, str):
        return secrets.scrub(node)
    if isinstance(node, Mapping):
        return {
            key: value if key in keep else _walk(value, secrets, keep)
            for key, value in node.items()
        }
    if isinstance(node, list | tuple):
        return type(node)(_walk(item, secrets, keep) for item in node)
    return node
