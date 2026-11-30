# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Hide the secret values of one call where the vendor repeats them in an error.

A vendor can repeat a value of the request in its error text: "the password
<value> does not meet the rules". The name rules and the secret shapes of the
default policy find a secret by its name or its form. They do not know the
value MEHO just sent. This module knows it, and replaces it by value.

The known values of a call (a closed list):

* each string or number in the call's params anywhere under a secret name
  (:func:`~meho_backplane.broadcast.events.is_secret_param_name`), also in
  a list, the ``value`` of a secret-named name/value pair and an SNMP
  ``community`` (:func:`collect_param_secret_values`). True and false are
  never values;
* a string read from the secret store for this call under a secret name
  (:func:`note_call_secrets`, called by the store loaders).

The forms of each value that are found (a closed list): the plain value, the
value JSON-escaped, percent-encoded (with upper-case and with lower-case
escapes), and the base64 of the whole value. A value of fewer than
:data:`MIN_VALUE_LENGTH` characters is not searched. Each match becomes
:data:`CALL_SECRET_MARKER`; all other text stays.

The search and the other redaction rules must agree on what is hidden
(:func:`in_both_orders`): the rules run on the searched text, and the search
runs on the text after the rules. When the two results differ in more than
the names inside the marks, the text is withheld.

The dispatcher binds the values once per call (:func:`call_secrets_scope`).
A step of a multi-step operation adds its values to the scope of its parent.
A call with no known value does no search and makes no copy: every function
returns its input as it is.
"""

from __future__ import annotations

import base64
import functools
import importlib
import json
import re
import urllib.parse
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Final

__all__ = [
    "CALL_SECRET_MARKER",
    "MIN_VALUE_LENGTH",
    "CallSecrets",
    "call_secrets_scope",
    "collect_param_secret_values",
    "has_call_secrets",
    "in_both_orders",
    "note_call_secrets",
    "scrub_call_secrets",
    "scrub_call_secrets_tree",
]

#: What each match of a known value is replaced with.
CALL_SECRET_MARKER: Final[str] = "[REDACTED:call_secret]"

#: A value shorter than this is not searched: it would hide parts of words.
MIN_VALUE_LENGTH: Final[int] = 4

#: Any ``[REDACTED:<name>]`` mark. Two results that differ only in these
#: names hide the same text (:func:`in_both_orders`).
_ANY_MARK: Final[re.Pattern[str]] = re.compile(r"\[REDACTED:[^\[\]\s'\"]+\]")

#: A percent escape with upper-case hex digits, as :mod:`urllib.parse` writes it.
_UPPER_ESCAPE: Final[re.Pattern[str]] = re.compile(r"%[0-9A-F]{2}")

# ``re.compile`` keeps each pattern in a cache for the life of the process.
# The compiler under it builds the same pattern without that cache, so the
# pattern, which holds the values, is freed with the call.
_compile_uncached: Callable[[str, int], re.Pattern[str]] = importlib.import_module(
    "re._compiler"
).compile


def _forms_of(value: str) -> set[str]:
    """The plain value, JSON-escaped, percent-encoded (both cases) and base64 of the whole value."""
    data = value.encode("utf-8")
    padded = {base64.b64encode(data).decode("ascii"), base64.urlsafe_b64encode(data).decode()}
    escaped = {json.dumps(value, ensure_ascii=only)[1:-1] for only in (True, False)}
    encoded = {encode(value, safe="") for encode in (urllib.parse.quote, urllib.parse.quote_plus)}
    encoded |= {_UPPER_ESCAPE.sub(lambda hit: hit.group().lower(), form) for form in encoded}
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
        marks = [hit.span() for hit in _meho_marks().finditer(text)]
        parts: list[str] = []
        done = 0
        for start, stop in spans:
            if any(a <= start and stop <= b for a, b in marks):
                continue  # the value is a part of a mark MEHO wrote
            parts += [text[done:start], CALL_SECRET_MARKER]
            done = stop
        if not parts:
            return text
        parts.append(text[done:])
        return "".join(parts)


@functools.cache
def _meho_marks() -> re.Pattern[str]:
    """The marks MEHO writes (a closed list): the call-secret mark, the secret-field
    mark and the marks of the default policy. Text only shaped like a mark is searched.
    """
    from meho_backplane.redaction.resolver import get_default_policy
    from meho_backplane.redaction.secret_fields import SECRET_FIELD_MARKER

    marks = {CALL_SECRET_MARKER, SECRET_FIELD_MARKER}
    marks |= {f"[REDACTED:{rule.pattern}]" for rule in get_default_policy().rules}
    return re.compile("|".join(re.escape(mark) for mark in sorted(marks, key=len, reverse=True)))


_call_secrets: ContextVar[CallSecrets | None] = ContextVar("call_secrets", default=None)


def collect_param_secret_values(params: Any) -> set[str]:
    """Every string or number in *params* anywhere under a secret name.

    Under a secret name means: under a key the name rule calls secret, the
    ``value`` of a name/value pair with a secret name, or an SNMP
    ``community``, the same places the broadcast walk hides. Everything
    below such a place counts, also in a list. True and false never count.
    """
    from meho_backplane.broadcast.events import (
        has_snmp_word,
        is_secret_name_value_pair,
        is_secret_param_name,
        is_snmp_community_key,
    )

    found: set[str] = set()
    stack: list[tuple[Any, bool, bool]] = [(params, False, False)]
    while stack:
        node, secret, in_snmp = stack.pop()
        if isinstance(node, bool):
            continue
        if isinstance(node, str | int | float):
            if secret:
                found.add(str(node))
        elif isinstance(node, Mapping):
            pair = is_secret_name_value_pair(node)
            for key, value in node.items():
                inner = (
                    secret
                    or (pair and key == "value")
                    or (isinstance(key, str) and is_secret_param_name(key))
                    or is_snmp_community_key(node, key, in_snmp=in_snmp)
                )
                stack.append((value, inner, in_snmp or has_snmp_word(key)))
        elif isinstance(node, list | tuple):
            stack.extend((item, secret, in_snmp) for item in node)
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


def has_call_secrets() -> bool:
    """Whether the running call has a known secret value."""
    return bool(_call_secrets.get())


def scrub_call_secrets(text: str) -> str:
    """Return *text* with each known value of the running call replaced by the marker."""
    current = _call_secrets.get()
    if not current:
        return text
    return current.scrub(text)


def scrub_call_secrets_tree(node: Any, *, keep: Mapping[str, Any] | None = None) -> Any:
    """Return *node* with each known value replaced in every string value.

    Keys never change. *keep* names the top-level keys whose value stays as
    it is (``None``), or whose list entries keep the keys of a nested
    *keep* (``{"issues": {"severity": None}}``). Below the top level every
    string is searched. A call with no known value gets *node* back, not a
    copy.
    """
    current = _call_secrets.get()
    if not current:
        return node
    return _walk(node, current, keep or {})


def _walk(node: Any, secrets: CallSecrets, keep: Mapping[str, Any]) -> Any:
    if isinstance(node, str):
        return secrets.scrub(node)
    if isinstance(node, Mapping):
        out: dict[Any, Any] = {}
        for key, value in node.items():
            if key in keep and keep[key] is None:
                out[key] = value
            else:
                out[key] = _walk(value, secrets, keep.get(key) or {})
        return out
    if isinstance(node, list | tuple):
        return type(node)(_walk(item, secrets, keep) for item in node)
    return node


def in_both_orders(
    node: Any,
    rules: Callable[[Any], Any],
    search: Callable[[Any], Any],
    *,
    withheld: str,
) -> Any:
    """Return ``rules(search(node))`` when it hides what ``search(rules(node))`` hides.

    *search* replaces the call's known values; *rules* is every other
    redaction rule. A rule can replace a part of a value; then the search
    does not find the whole value. The search can replace a name; then a
    rule does not find the secret after it. So both orders run, and each string of the two results is
    compared with the name inside every ``[REDACTED:...]`` mark made equal.
    A string that differs becomes *withheld*. *node* is a string or a tree
    of dicts and lists; keys never change. A call with no known value runs
    only ``rules(node)``.
    """
    if not has_call_secrets():
        return rules(node)
    return _agree(rules(search(node)), search(rules(node)), withheld)


def _agree(first: Any, second: Any, withheld: str) -> Any:
    if isinstance(first, str) and isinstance(second, str):
        return (
            first
            if _ANY_MARK.sub("[REDACTED]", first) == _ANY_MARK.sub("[REDACTED]", second)
            else withheld
        )
    if isinstance(first, Mapping) and isinstance(second, Mapping) and first.keys() == second.keys():
        return {key: _agree(value, second[key], withheld) for key, value in first.items()}
    if (
        isinstance(first, list | tuple)
        and isinstance(second, list | tuple)
        and len(first) == len(second)
    ):
        return type(first)(_agree(a, b, withheld) for a, b in zip(first, second, strict=True))
    return first if first == second else withheld
