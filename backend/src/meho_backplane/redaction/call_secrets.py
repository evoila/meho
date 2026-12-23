# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Per-call registry of secret values sent by a call or read from the secret store.

Each dispatched operation call opens a :func:`call_secrets_scope` that holds a
closed list of secret values the call sent (from its parameters) and any secret
fields connectors read from the secret store for that call. A nested step of a
multi-step operation adds its values to its parent's list so parent-level error
handling knows them too. Outside a call the active list is ``None``.

Which values count is a closed table:

* A string directly under a secret-named parameter, at any depth.
* A finite number (not ``bool``) directly under a secret-named parameter, only
  when :func:`~meho_backplane.broadcast.events.number_name_is_secret` holds.
* Each string or qualifying number in a list directly under a secret-named
  parameter.
* A mapping directly under a secret-named parameter (or inside such a list):
  only its ``value`` key, plus its own secret-named keys, name/value pairs, and
  SNMP community keys recursively. Any other plain key (``name``, ``key``,
  ``target``, ``namespace``, ``type``, ...) is never collected.
* From the secret store: a field under a secret name, both as stored and with
  outer whitespace stripped (:func:`strip_credential_value` semantics). Never
  ``username``, ``bool``, or ``None``.
* From the secret store: the Basic login text of each pair in
  :data:`_LOGIN_PAIRS`, plain (``user:password``) and in base64.
* Never ``True``, ``False``, ``None``, or values shorter than
  :data:`MIN_SECRET_LENGTH` (4 characters).

Values are never written to logs, audit rows, exception text, ``repr``/``str``,
or Python's process-wide ``re._cache`` (the scanner compiles with Python's
uncached regex compiler).
"""

from __future__ import annotations

import base64
import html
import json
import math
import re
import urllib.parse
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Final, cast

from meho_backplane.broadcast.events import (
    has_snmp_word,
    is_secret_name_value_pair,
    is_secret_param_name,
    is_snmp_community_key,
    number_name_is_secret,
)

__all__ = [
    "MIN_SECRET_LENGTH",
    "CallSecrets",
    "CallSecretsIncompleteError",
    "call_secrets_scope",
    "collect_param_secrets",
    "current_call_secrets",
    "forms_of",
    "note_store_secret_data",
]


class CallSecretsIncompleteError(ValueError):
    """Raised when call-secret collection could not complete and must fail closed."""


#: Values shorter than 4 characters are never collected (known limit).
MIN_SECRET_LENGTH: Final[int] = 4

#: Store fields that go out together as ``Authorization: Basic base64(name:secret)``.
_LOGIN_PAIRS: Final[tuple[tuple[str, str], ...]] = (
    ("username", "password"),
    ("client_id", "client_secret"),
)

#: Defensive recursion cap for untrusted nested parameter trees.
_MAX_WALK_DEPTH: Final[int] = 32

#: Matches upper-case percent-encoding hex pairs so only the hex digits are lowercased.
_PERCENT_HEX_RE: Final[re.Pattern[str]] = re.compile(r"%[0-9A-F]{2}")

#: Active per-call secret registry; ``None`` outside a dispatch call.
_CURRENT_CALL_SECRETS: ContextVar[CallSecrets | None] = ContextVar(
    "meho_call_secrets", default=None
)


def _compile_uncached(pattern: str) -> re.Pattern[str]:
    """Compile *pattern* without inserting secret values into Python's global regex caches."""
    re_compiler = getattr(re, "_compiler", None)
    compile_fn = getattr(re_compiler, "compile", None)
    if not callable(compile_fn):
        raise RuntimeError(
            "Uncached regex compiler is unavailable; refusing to compile secret patterns "
            "into global regex caches"
        )
    return cast("re.Pattern[str]", compile_fn(pattern, 0))


def _lower_percent_hex(encoded: str) -> str:
    """Lowercase only ``%XX`` hex escapes in *encoded*, keeping non-escape letters intact."""
    return _PERCENT_HEX_RE.sub(lambda match: match.group(0).lower(), encoded)


def forms_of(value: str) -> tuple[str, ...]:
    """Return the closed list of searchable forms of one secret *value*.

    Includes:
    * plain value;
    * JSON-escaped (ASCII and non-ASCII);
    * percent-encoded (``quote`` and ``quote_plus``), upper-case and lower-case hex;
    * HTML-escaped, with ``&#x27;`` or ``&#39;`` for a single quote;
    * standard and URL-safe base64, with and without ``=`` padding.

    Mixed-case percent hex, double encoding, and substrings are intentionally
    excluded.
    """
    if len(value) < MIN_SECRET_LENGTH:
        return ()
    candidates: list[str] = [value]

    json_ascii = json.dumps(value, ensure_ascii=True)[1:-1]
    json_utf8 = json.dumps(value, ensure_ascii=False)[1:-1]
    candidates.extend((json_ascii, json_utf8))

    escaped = html.escape(value)
    candidates.extend((escaped, escaped.replace("&#x27;", "&#39;")))

    for encoded in (
        urllib.parse.quote(value, safe="", errors="surrogatepass"),
        urllib.parse.quote(value, errors="surrogatepass"),
        urllib.parse.quote_plus(value, errors="surrogatepass"),
    ):
        candidates.append(encoded)
        candidates.append(_lower_percent_hex(encoded))

    raw_bytes = value.encode("utf-8", errors="surrogatepass")
    b64 = base64.b64encode(raw_bytes).decode("ascii")
    b64u = base64.urlsafe_b64encode(raw_bytes).decode("ascii")
    candidates.extend((b64, b64.rstrip("="), b64u, b64u.rstrip("=")))

    seen: set[str] = set()
    unique: list[str] = []
    for item in candidates:
        if len(item) >= MIN_SECRET_LENGTH and item not in seen:
            seen.add(item)
            unique.append(item)
    return tuple(unique)


def _number_to_secret_text(value: int | float) -> str | None:
    """Convert a qualifying integer or finite float to text without float overflow."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        try:
            text = str(value)
        except ValueError as exc:
            raise CallSecretsIncompleteError(
                "integer secret exceeds string conversion limit"
            ) from exc
        return text if len(text) >= MIN_SECRET_LENGTH else None
    if isinstance(value, float) and math.isfinite(value):
        text = str(value)
        return text if len(text) >= MIN_SECRET_LENGTH else None
    return None


def _login_pair_text(value: object) -> str | None:
    """Convert a login-pair store field (str or finite number, never bool) to text."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, int):
        try:
            return str(value)
        except ValueError as exc:
            raise CallSecretsIncompleteError(
                "integer secret exceeds string conversion limit"
            ) from exc
    if isinstance(value, float) and math.isfinite(value):
        return str(value)
    return None


def _scalar_secret(value: Any, *, allow_number: bool) -> str | None:
    """Extract a qualifying secret string from a scalar value, or ``None``."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        return value if len(value) >= MIN_SECRET_LENGTH else None
    if allow_number and isinstance(value, (int, float)):
        return _number_to_secret_text(value)
    return None


def _collect_node(
    node: Any,
    out: list[str],
    seen: set[str],
    *,
    plain_names: frozenset[str],
    in_snmp: bool,
    depth: int,
) -> None:
    if depth > _MAX_WALK_DEPTH:
        raise CallSecretsIncompleteError("parameter nesting depth exceeded")

    def _record(candidate: str | None) -> None:
        if candidate is not None and candidate not in seen:
            seen.add(candidate)
            out.append(candidate)

    if isinstance(node, Mapping):
        is_pair = is_secret_name_value_pair(node, plain_names=plain_names)
        for key, value in node.items():
            name = str(key)
            if name in plain_names:
                continue
            child_in_snmp = in_snmp or has_snmp_word(name)
            secret_named = (
                is_secret_param_name(name)
                or is_snmp_community_key(node, name, in_snmp=in_snmp)
                or (is_pair and name == "value")
            )
            if not secret_named:
                _collect_node(
                    value,
                    out,
                    seen,
                    plain_names=plain_names,
                    in_snmp=child_in_snmp,
                    depth=depth + 1,
                )
                continue

            word_name = str(node["name"]) if is_pair and name == "value" else name
            allow_number = number_name_is_secret(word_name)

            scalar = _scalar_secret(value, allow_number=allow_number)
            if scalar is not None:
                _record(scalar)
                continue

            if isinstance(value, Mapping):
                if "value" in value:
                    _record(_scalar_secret(value.get("value"), allow_number=allow_number))
                _collect_node(
                    value,
                    out,
                    seen,
                    plain_names=plain_names,
                    in_snmp=child_in_snmp,
                    depth=depth + 1,
                )
                continue

            if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
                for item in value:
                    item_scalar = _scalar_secret(item, allow_number=allow_number)
                    if item_scalar is not None:
                        _record(item_scalar)
                    elif isinstance(item, Mapping):
                        if "value" in item:
                            _record(_scalar_secret(item.get("value"), allow_number=allow_number))
                        _collect_node(
                            item,
                            out,
                            seen,
                            plain_names=plain_names,
                            in_snmp=child_in_snmp,
                            depth=depth + 1,
                        )
                    elif isinstance(item, Sequence) and not isinstance(
                        item, (str, bytes, bytearray)
                    ):
                        _collect_node(
                            item,
                            out,
                            seen,
                            plain_names=plain_names,
                            in_snmp=child_in_snmp,
                            depth=depth + 1,
                        )
        return

    if isinstance(node, Sequence) and not isinstance(node, (str, bytes, bytearray)):
        for item in node:
            _collect_node(
                item,
                out,
                seen,
                plain_names=plain_names,
                in_snmp=in_snmp,
                depth=depth + 1,
            )


def collect_param_secrets(
    params: Mapping[str, Any] | None,
    *,
    plain_names: frozenset[str] = frozenset(),
) -> tuple[str, ...]:
    """Collect qualifying secret values from *params* using the closed table."""
    if not params:
        return ()
    out: list[str] = []
    seen: set[str] = set()
    _collect_node(params, out, seen, plain_names=plain_names, in_snmp=False, depth=0)
    return tuple(out)


class CallSecrets:
    """Mutable per-call collection of secret values with lazy one-scan span search.

    When empty, builds no forms and compiles no regex. Compiled patterns live on
    this instance only and are never placed in Python's global regex cache.
    """

    __slots__ = (
        "_compiled",
        "_forms",
        "_incomplete",
        "_on_exit",
        "_seen",
        "_store_reads",
        "_target_keys",
        "_values",
    )

    def __init__(self, values: Sequence[str] = ()) -> None:
        self._values: list[str] = []
        self._seen: set[str] = set()
        self._forms: tuple[str, ...] | None = None
        self._compiled: re.Pattern[str] | None = None
        self._incomplete: bool = False
        self._store_reads: list[CallSecrets] = []
        self._target_keys: list[tuple[str, str, str]] = []
        self._on_exit: list[Callable[[], None]] = []
        for value in values:
            self.add(value)

    def __repr__(self) -> str:
        return f"<CallSecrets count={len(self._values)} complete={not self._incomplete}>"

    __str__ = __repr__

    def __bool__(self) -> bool:
        return bool(self._values) or self._incomplete

    def _require_complete(self) -> None:
        if self._incomplete:
            raise CallSecretsIncompleteError(
                "Secret collection for this call was incomplete; refusing to return "
                "partial secret state"
            )

    def __len__(self) -> int:
        self._require_complete()
        return len(self._values)

    @property
    def complete(self) -> bool:
        """False when collection hit a safety bound and callers must fail closed."""
        return not self._incomplete

    @property
    def incomplete(self) -> bool:
        """True when collection hit a safety bound and callers must fail closed."""
        return self._incomplete

    @property
    def has_values(self) -> bool:
        """True when at least one qualifying secret value is known for this call.

        Raises :class:`CallSecretsIncompleteError` when collection failed closed.
        """
        self._require_complete()
        return bool(self._values)

    @property
    def values(self) -> tuple[str, ...]:
        """Snapshot of the raw secret values known for this call (internal use only).

        Raises :class:`CallSecretsIncompleteError` when collection failed closed.
        """
        self._require_complete()
        return tuple(self._values)

    @property
    def store_reads(self) -> tuple[CallSecrets, ...]:
        """The secret-store reads of this call, each with its own values."""
        return tuple(self._store_reads)

    @property
    def target_keys(self) -> tuple[tuple[str, str, str], ...]:
        """The target secret cache keys attached to this call."""
        return tuple(self._target_keys)

    def add_target_key(self, key: tuple[str, str, str]) -> bool:
        """Attach *key* to this call; return True when *key* was not already attached."""
        if key in self._target_keys:
            return False
        self._target_keys.append(key)
        return True

    def add_on_exit(self, callback: Callable[[], None]) -> None:
        """Register *callback* to run when the owning :func:`call_secrets_scope` exits."""
        self._on_exit.append(callback)

    def close(self) -> None:
        """Run and clear exit callbacks registered on this scope."""
        callbacks, self._on_exit = self._on_exit, []
        for callback in callbacks:
            callback()

    def add_store_read(self, read: CallSecrets) -> None:
        """Add one secret-store read to this call, unless the same values are there."""
        if not any(known.same_as(read) for known in self._store_reads):
            self._store_reads.append(read)

    def same_as(self, other: CallSecrets) -> bool:
        """True when both hold the same values and both are complete."""
        return self.complete and other.complete and self._seen == other._seen

    def add(self, value: str) -> None:
        """Record one qualifying secret string; ignores values shorter than 4 chars."""
        if not isinstance(value, str) or len(value) < MIN_SECRET_LENGTH:
            return
        if value in self._seen:
            return
        self._seen.add(value)
        self._values.append(value)
        self._forms = None
        self._compiled = None

    def add_params(
        self,
        params: Mapping[str, Any] | None,
        *,
        plain_names: frozenset[str] = frozenset(),
    ) -> None:
        """Collect qualifying secret values from call *params* into this scope.

        Marks this registry incomplete (failing closed on scan) if parameter
        collection exceeds the nesting depth or integer conversion bound.
        """
        if not params:
            return
        try:
            collected = collect_param_secrets(params, plain_names=plain_names)
        except CallSecretsIncompleteError:
            self._incomplete = True
            self._forms = None
            self._compiled = None
            return
        for value in collected:
            self.add(value)

    def add_store_data(self, data: Mapping[str, object] | None) -> None:
        """Collect secret-named fields read from the secret store (raw and stripped).

        Also collects the Basic login text of each pair in :data:`_LOGIN_PAIRS`.
        Never records ``username``, non-secret fields, ``bool``, or ``None``.
        """
        if not data:
            return
        for key, raw in data.items():
            name = str(key)
            if not is_secret_param_name(name):
                continue
            if raw is None or isinstance(raw, bool):
                continue
            if isinstance(raw, str):
                self.add(raw)
                stripped = raw.strip()
                if stripped != raw:
                    self.add(stripped)
            elif isinstance(raw, (int, float)) and number_name_is_secret(name):
                try:
                    text = _number_to_secret_text(raw)
                except CallSecretsIncompleteError:
                    self._incomplete = True
                    self._forms = None
                    self._compiled = None
                    continue
                if text is not None:
                    self.add(text)

        for name_field, secret_field in _LOGIN_PAIRS:
            try:
                login = _login_pair_text(data.get(name_field))
                secret = _login_pair_text(data.get(secret_field))
            except CallSecretsIncompleteError:
                self._incomplete = True
                self._forms = None
                self._compiled = None
                continue
            if login is None or secret is None or not secret.strip():
                continue
            for pair in {f"{login}:{secret}", f"{login.strip()}:{secret.strip()}"}:
                self.add(pair)
                raw_pair = pair.encode("utf-8", errors="surrogatepass")
                self.add(base64.b64encode(raw_pair).decode("ascii"))

    def _ensure_compiled(self) -> re.Pattern[str] | None:
        if self._incomplete:
            raise CallSecretsIncompleteError("call secret registry is incomplete")
        if not self._values:
            return None
        if self._compiled is not None:
            return self._compiled
        all_forms: set[str] = set()
        for value in self._values:
            all_forms.update(forms_of(value))
        if not all_forms:
            return None
        # Longer forms first so a value containing another leaves no part behind.
        ordered = tuple(sorted(all_forms, key=len, reverse=True))
        self._forms = ordered
        pattern = "(?=(" + "|".join(re.escape(form) for form in ordered) + "))"
        self._compiled = _compile_uncached(pattern)
        return self._compiled

    def find_spans(self, text: str) -> tuple[tuple[int, int], ...]:
        """Return sorted, merged ``(start, end)`` spans of any known secret form in *text*.

        Raises :class:`CallSecretsIncompleteError` when collection hit a safety
        bound so callers fail closed rather than trusting a partial list.
        Returns an empty tuple with zero regex work when complete with no
        recorded values or when *text* is empty.
        """
        if self._incomplete:
            raise CallSecretsIncompleteError("call secret registry is incomplete")
        if not self._values or not text:
            return ()
        compiled = self._ensure_compiled()
        if compiled is None:
            return ()
        raw_spans = [(m.start(), m.start() + len(m.group(1))) for m in compiled.finditer(text)]
        if not raw_spans:
            return ()
        merged: list[tuple[int, int]] = []
        cur_start, cur_end = raw_spans[0]
        for start, end in raw_spans[1:]:
            if start <= cur_end:
                if end > cur_end:
                    cur_end = end
            else:
                merged.append((cur_start, cur_end))
                cur_start, cur_end = start, end
        merged.append((cur_start, cur_end))
        return tuple(merged)


def current_call_secrets() -> CallSecrets | None:
    """Return the active call's :class:`CallSecrets`, or ``None`` outside a call."""
    return _CURRENT_CALL_SECRETS.get()


def note_store_secret_data(data: Mapping[str, object] | None) -> None:
    """Record secret-named fields from a secret-store read into the active call scope.

    No-op outside a :func:`call_secrets_scope`.
    """
    secrets = _CURRENT_CALL_SECRETS.get()
    if secrets is None or not data:
        return
    secrets.add_store_data(data)


@contextmanager
def call_secrets_scope(
    params: Mapping[str, Any] | None = None,
    *,
    plain_names: frozenset[str] = frozenset(),
) -> Iterator[CallSecrets]:
    """Open or join the per-call secret registry for one operation dispatch.

    A top-level call creates a fresh :class:`CallSecrets` and resets the context
    variable on exit. A nested step of a multi-step operation joins its parent's
    :class:`CallSecrets` and adds its parameter values to the parent's list so
    parent error handling still knows them after the step returns.
    """
    parent = _CURRENT_CALL_SECRETS.get()
    if parent is not None:
        parent.add_params(params, plain_names=plain_names)
        yield parent
        return
    secrets = CallSecrets()
    secrets.add_params(params, plain_names=plain_names)
    token = _CURRENT_CALL_SECRETS.set(secrets)
    try:
        yield secrets
    finally:
        _CURRENT_CALL_SECRETS.reset(token)
        secrets.close()
