# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tier-1 redaction engine -- Initiative #805, Task #1070.

The deterministic, sub-ms half of the C1 sanitization middleware:
walks a nested dict/list/str payload and applies a
:class:`~meho_backplane.redaction.policy.RedactionPolicy`'s rules,
returning ``(redacted_value, manifest)``. The middleware (#1071,
C1-b) calls :func:`redact` once per connector response between
"capture raw" and "JSONFlux reduce"; the audit row carries the
manifest verbatim.

**Pure and side-effect-free.** No I/O, no logging, no clocks --
deterministic for identical inputs. The engine is therefore safely
callable from CI fixtures (C1-d round-trip gate), unit tests, and the
production hot path without any setup. Callers that need timing or
logging wrap the call, not patch the engine. The one input besides the
payload and the policy is the server key the ``hash`` action reads
from the settings (:func:`hash_replacement`); the other actions do not
touch it.

**Walking strategy.** Strings are matched directly. Mappings are walked
key-by-key; the key itself is not redacted (operator-facing keys are
schema, not secrets), but its value is. Sequences are walked
positionally. A sequence whose items are all strings (the rows of
``linux.log.tail``, the lines of a ruleset) is matched as one text,
the rows joined with newlines, so a secret that spans rows -- a PEM
key is a ``BEGIN`` row, body rows and an ``END`` row -- is found as a
whole; every row keeps its place and loses only its part of the match
(see :func:`_apply_to_rows`). A sequence of mappings (the entries of
``linux.journal.tail``) is matched the same way per text column: the
values of one key in every entry, joined in order (see
:func:`_apply_to_objects`). Anything that is not a str / Mapping /
Sequence (numbers, booleans, None, bytes) is passed through verbatim
-- regex redaction on numerics is nonsensical and bytes are not
expected at the JSONFlux boundary.

**Manifest contract.** :class:`RedactionManifestEntry` per match:

* ``rule`` -- the firing rule's name (the operator-facing handle).
* ``pattern`` -- the named pattern that matched (``bearer_token``,
  ``uuid``, ...). Audit consumers can bin by pattern across rules.
* ``action`` -- which action ran (``redact`` / ``mask`` / ``hash``).
* ``count`` -- number of matches in this leaf. Multiple matches in one
  leaf collapse into one manifest entry (count tracks them); the audit
  row stays compact even on a paste-heavy payload.
* ``span`` -- ``(start, end)`` of the *first* match in the leaf as
  the firing rule saw it (i.e. the input to *this* rule, after any
  earlier rule already rewrote the leaf). For a single-rule policy
  this equals the offset in the true original; for a multi-rule
  policy where an earlier rule fired on the same leaf, replay
  consumers must re-apply earlier rules first to reconstruct the
  string ``span`` indexes against. For diagnostic display only; the
  count is the load-bearing quantity.
* ``reason`` -- the rule's ``reason`` string, propagated verbatim.
* ``path`` -- dotted path to the leaf within the payload tree
  (``"items.3.password"``). Consumers correlate this with the raw row.

Multiple rules firing on the same leaf emit one manifest entry per
firing rule, in policy order. A subsequent rule sees the
already-redacted leaf produced by the previous rule, so wide rules
(``fqdn``) should come **after** narrow ones (``api_key``) -- the
policy is responsible for ordering.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Final

from pydantic import BaseModel, ConfigDict, Field

from meho_backplane.redaction.patterns import get_pattern, secret_spans
from meho_backplane.redaction.policy import RedactionPolicy, RedactionRule

__all__ = [
    "RedactionManifestEntry",
    "RedactionResult",
    "hash_replacement",
    "redact",
]


#: Length of the hex suffix the ``hash`` action exposes. 12 hex
#: characters = 48 bits -- enough that two distinct values cannot
#: practically collide in one audit row, short enough that the
#: hashed-view string stays compact. The suffix is cut from a keyed
#: fingerprint (see :func:`hash_replacement`), so its length says
#: nothing about how hard the value is to guess.
_HASH_SUFFIX_LEN: Final[int] = 12

#: Start of the string the ``hash`` action writes.
_HASH_PREFIX: Final[str] = "hmac-sha256:"

#: Length of the value suffix the ``mask`` action preserves to aid
#: correlation. 4 chars matches the credit-card convention; for hex
#: tokens it carries enough to disambiguate without leaking more than
#: log2(16^4) = 16 bits.
_MASK_SUFFIX_LEN: Final[int] = 4


class RedactionManifestEntry(BaseModel):
    """One firing of one rule on one leaf. See module docstring."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    rule: str
    pattern: str
    action: str
    count: int = Field(ge=1)
    span: tuple[int, int]
    reason: str
    path: str


class RedactionResult(BaseModel):
    """Engine return value: ``(redacted, manifest)``.

    The redacted payload has the same *nesting* as the input but is
    always normalised to JSON-shaped containers: ``Mapping`` subtypes
    flatten to ``dict``, ``Sequence`` subtypes (excluding ``str`` /
    ``bytes`` / ``bytearray``) flatten to ``list``, and only string
    leaves change. This matches the JSONFlux reduce boundary the
    payload is being prepared for; callers can hand the result to the
    reducer without further shape-fixing. The manifest is ordered by
    traversal: stable for a given input, which lets the C1-d
    round-trip CI gate diff manifest-to-manifest.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    redacted: object
    manifest: tuple[RedactionManifestEntry, ...]


def redact(
    payload: object,
    policy: RedactionPolicy,
    *,
    connector_id: str | None = None,
    tenant: str | None = None,
    op: str | None = None,
) -> RedactionResult:
    """Apply *policy* to *payload*; return ``(redacted, manifest)``.

    *connector_id*, *tenant*, *op* are the call-site labels the
    middleware passes through; rules with a non-empty
    :class:`~meho_backplane.redaction.policy.RedactionScope` use them
    to short-circuit non-matching calls. All three default to ``None``
    for test convenience -- a scope-less rule fires regardless.

    Rule ordering: rules apply in policy order. The payload is walked
    one time; at each string leaf every rule runs in turn, and a later
    rule sees the already-redacted output of earlier ones (see module
    docstring). The manifest holds the entries of the first rule, then
    those of the next, each in traversal order.

    **Shadow / detection-only mode (G11.4-T4 #1073).** When
    ``policy.mode == "shadow"`` the engine still walks the payload
    and emits the full manifest of what *would* have been redacted,
    but returns the unmodified payload as ``redacted``. This is the
    safe-rollout primitive: an operator can deploy a new rule, watch
    the manifest counts in audit, then flip the policy to ``enforce``
    once confident the rule does not over-redact production traffic.
    Shadow mode does not skip detection -- it skips only the
    in-payload substitution.
    """
    # Pre-filter rules by scope so the inner walk does not re-evaluate
    # the predicate per leaf. The remaining rules ``apply`` unconditionally
    # at every string leaf.
    applicable_rules = tuple(
        rule
        for rule in policy.rules
        if rule.scope.matches(connector_id=connector_id, tenant=tenant, op=op)
    )

    if not applicable_rules:
        return RedactionResult(redacted=payload, manifest=())

    # One manifest list per rule, joined in policy order at the end: the
    # manifest is the same as when each rule walks the payload on its own.
    manifests: list[list[RedactionManifestEntry]] = [[] for _ in applicable_rules]
    # Shadow / detection-only: the walk still runs (so the manifest
    # is identical to the enforce-mode manifest, which is the whole
    # point of the mode) but the in-leaf substitution is suppressed.
    # The structure-normalisation half of the walk's contract still
    # fires -- ``OrderedDict`` flattens to ``dict``, ``tuple``
    # flattens to ``list`` -- so the JSON-shape guarantee the
    # JSONFlux reducer relies on is preserved in both modes.
    mutate = policy.mode != "shadow"
    current = _walk_and_apply(payload, applicable_rules, manifests, path="", mutate=mutate)

    return RedactionResult(
        redacted=current,
        manifest=tuple(entry for rule_manifest in manifests for entry in rule_manifest),
    )


# ---------------------------------------------------------------------------
# Internals
# ---------------------------------------------------------------------------


def _walk_and_apply(
    node: object,
    rules: tuple[RedactionRule, ...],
    manifests: list[list[RedactionManifestEntry]],
    *,
    path: str,
    mutate: bool,
) -> object:
    """Recurse through *node* once, applying every rule of *rules* at each string leaf.

    At a leaf the rules run in policy order, each on the output of the
    previous rule; rule ``i`` appends to ``manifests[i]``. A rule acts
    on one leaf (or one list of rows) alone, so this gives the same
    result and the same manifest as one full walk per rule, while each
    node is visited one time.

    The walk is *nesting*-preserving but **not subtype-preserving**:
    every ``Mapping`` (including ``OrderedDict``, ``defaultdict``, and
    user subclasses) is materialised as a plain ``dict``, and every
    ``Sequence`` other than ``str`` / ``bytes`` / ``bytearray`` is
    materialised as a plain ``list``. The output is therefore always
    JSON-serialisable, which is the contract the JSONFlux reduce
    boundary downstream relies on. The Pydantic schema validates
    payloads only at the connector boundary, not here -- the engine
    is duck-typed against ``Mapping`` and ``Sequence``.

    *mutate* gates the in-string substitution step (``False`` for
    shadow / detection-only mode). The manifest is appended either
    way -- the gate only changes what the returned string is.
    """
    if isinstance(node, str):
        leaf = node
        for rule, manifest in zip(rules, manifests, strict=True):
            leaf = _apply_to_str(leaf, rule, manifest, path=path, mutate=mutate)
        return leaf
    if isinstance(node, Mapping):
        return {
            key: _walk_and_apply(
                value,
                rules,
                manifests,
                path=_join_path(path, str(key)),
                mutate=mutate,
            )
            for key, value in node.items()
        }
    if isinstance(node, Sequence) and not isinstance(node, (str, bytes, bytearray)):
        if len(node) > 1 and all(isinstance(item, str) for item in node):
            rows = list(node)
            for rule, manifest in zip(rules, manifests, strict=True):
                rows = _apply_to_rows(rows, rule, manifest, path=path, mutate=mutate)
            return rows
        if len(node) > 1 and all(isinstance(item, Mapping) for item in node):
            return _apply_to_objects(node, rules, manifests, path=path, mutate=mutate)
        return [
            _walk_and_apply(
                item,
                rules,
                manifests,
                path=_join_path(path, str(index)),
                mutate=mutate,
            )
            for index, item in enumerate(node)
        ]
    # Numbers, booleans, None, bytes, custom scalars: pass through.
    # Regex redaction on these is nonsensical; the C1-b middleware is
    # the boundary that asserts what shapes the engine ever sees.
    return node


def _apply_to_str(
    leaf: str,
    rule: RedactionRule,
    manifest: list[RedactionManifestEntry],
    *,
    path: str,
    mutate: bool,
) -> str:
    """Match *rule* against *leaf*; emit manifest + return new string.

    The named-pattern lookup raises :class:`KeyError` on an unknown
    name, but the policy schema rejects unknown names at parse time
    so that branch is unreachable in production. Defensively, an
    unknown name here would crash policy load before any traffic, not
    a request mid-flight.

    When *mutate* is ``False`` (shadow / detection-only mode), the
    manifest is still appended on a match but the returned string
    is the original *leaf*. The detection signal is identical to
    enforce mode; only the in-payload substitution is suppressed.
    """
    pattern = get_pattern(rule.pattern)
    spans = secret_spans(pattern, leaf)
    if not spans:
        return leaf

    manifest.append(
        RedactionManifestEntry(
            rule=rule.name,
            pattern=rule.pattern,
            action=rule.action,
            count=len(spans),
            span=spans[0],
            reason=rule.reason,
            path=path,
        ),
    )
    if not mutate:
        return leaf
    return _replace_spans(rule, leaf, spans)


def _apply_to_rows(
    rows: list[str],
    rule: RedactionRule,
    manifest: list[RedactionManifestEntry],
    *,
    path: str,
    mutate: bool,
) -> list[str]:
    """Match *rule* against *rows* as one text; rewrite each row's part of a match.

    A list of strings is usually the lines of one text. Matched row by
    row, a secret that spans rows shows the pattern only its first row
    (the ``BEGIN`` line of a PEM key), and the rest stays readable. So
    the rows are joined with newlines and matched once
    (:func:`_row_hits`). The list keeps its length and every row keeps
    its place: a row inside a match is rewritten for exactly the part of
    the match that falls into it, a row outside every match is returned
    as is. A match inside one row gives the same result as matching that
    row alone.

    The manifest gets one entry per rewritten row, with the row's own
    path and offsets, so the audit row reads the same as for a string
    leaf. *mutate* works as in :func:`_apply_to_str`.
    """
    out = list(rows)
    for index, row_spans in _row_hits(rows, rule):
        manifest.append(_row_entry(rule, row_spans, _join_path(path, str(index))))
        if mutate:
            out[index] = _replace_spans(rule, rows[index], row_spans)
    return out


def _apply_to_objects(
    items: Sequence[Mapping[object, object]],
    rules: tuple[RedactionRule, ...],
    manifests: list[list[RedactionManifestEntry]],
    *,
    path: str,
    mutate: bool,
) -> list[object]:
    """Walk a list of objects; match each text column as one text.

    A log read often returns one object per entry, with the text of the
    entry in one field (``message`` of ``linux.journal.tail``, ``line``
    of ``pfsense.openvpn.log``). A service that prints a PEM key gives
    one entry per line, so the key is spread over the objects. A *text
    column* is a key that every object has, with a string (or ``None``)
    in each and a string in at least one. Each text column is matched
    like a list of strings (:func:`_row_hits`): the values joined with
    newlines, in list order. ``None`` stays ``None``. Every other field
    is walked as usual, so the time and the unit of an entry stay as
    they are.

    The manifest of each rule keeps the walk order: the entries of a
    text column are put in at the place of their object and field.
    """
    column_entries: list[dict[tuple[int, object], RedactionManifestEntry]] = [{} for _ in rules]
    values = {
        key: _apply_to_column(items, key, rules, column_entries, path=path, mutate=mutate)
        for key in _text_columns(items)
    }

    out: list[object] = []
    for index, item in enumerate(items):
        item_path = _join_path(path, str(index))
        walked: dict[object, object] = {}
        for key, value in item.items():
            if key in values:
                for entries, manifest in zip(column_entries, manifests, strict=True):
                    entry = entries.get((index, key))
                    if entry is not None:
                        manifest.append(entry)
                walked[key] = values[key][index]
            else:
                walked[key] = _walk_and_apply(
                    value,
                    rules,
                    manifests,
                    path=_join_path(item_path, str(key)),
                    mutate=mutate,
                )
        out.append(walked)
    return out


def _apply_to_column(
    items: Sequence[Mapping[object, object]],
    key: object,
    rules: tuple[RedactionRule, ...],
    column_entries: list[dict[tuple[int, object], RedactionManifestEntry]],
    *,
    path: str,
    mutate: bool,
) -> list[str | None]:
    """Match every rule against the values of *key* as one text; return the new values.

    Rule ``i`` puts its manifest entries into ``column_entries[i]``, by
    ``(object index, key)``.
    """
    raw = [value if isinstance(value, str) else None for value in (item[key] for item in items)]
    texts = [value or "" for value in raw]
    for rule, entries in zip(rules, column_entries, strict=True):
        for index, row_spans in _row_hits(texts, rule):
            if raw[index] is None:
                continue
            entry_path = _join_path(_join_path(path, str(index)), str(key))
            entries[(index, key)] = _row_entry(rule, row_spans, entry_path)
            if mutate:
                texts[index] = _replace_spans(rule, texts[index], row_spans)
    return [None if value is None else text for value, text in zip(raw, texts, strict=True)]


def _text_columns(items: Sequence[Mapping[object, object]]) -> list[object]:
    """Return the keys every object has with a string or ``None``, a string at least once."""
    columns: list[object] = []
    for key in items[0]:
        has_text = False
        for item in items:
            if key not in item:
                break
            value = item[key]
            if isinstance(value, str):
                has_text = True
            elif value is not None:
                break
        else:
            if has_text:
                columns.append(key)
    return columns


def _row_hits(rows: list[str], rule: RedactionRule) -> list[tuple[int, list[tuple[int, int]]]]:
    """Return ``(row index, spans in that row)`` for each row a match of *rule* touches.

    The rows are joined with newlines and matched once. The spans come
    sorted and never overlap, so rows and spans are walked together,
    each once, by index: a span that ends before the current row is left
    behind, and a span that starts after the row's end waits for a later
    row. The span list is never sliced or copied per row. The cost grows
    with the number of rows plus the number of matches, not their
    product, so a long log tail with many secrets in every row is
    handled in about the time its rows take one by one.
    """
    pattern = get_pattern(rule.pattern)
    spans = secret_spans(pattern, "\n".join(rows))
    if not spans:
        return []

    hits: list[tuple[int, list[tuple[int, int]]]] = []
    offset = 0
    first = 0
    total = len(spans)
    for index, row in enumerate(rows):
        end = offset + len(row)
        while first < total and spans[first][1] <= offset:
            first += 1
        row_spans: list[tuple[int, int]] = []
        probe = first
        while probe < total and spans[probe][0] < end:
            start, stop = spans[probe]
            if start < stop:
                row_spans.append((max(start, offset) - offset, min(stop, end) - offset))
            probe += 1
        if row_spans:
            hits.append((index, row_spans))
        offset = end + 1
    return hits


def _row_entry(
    rule: RedactionRule, row_spans: list[tuple[int, int]], path: str
) -> RedactionManifestEntry:
    """Build the manifest entry for one row that a match of *rule* touches."""
    return RedactionManifestEntry(
        rule=rule.name,
        pattern=rule.pattern,
        action=rule.action,
        count=len(row_spans),
        span=row_spans[0],
        reason=rule.reason,
        path=path,
    )


def _replace_spans(rule: RedactionRule, leaf: str, spans: list[tuple[int, int]]) -> str:
    """Rewrite *leaf*: replace every span, keep the rest."""
    parts: list[str] = []
    cursor = 0
    for start, end in spans:
        parts.append(leaf[cursor:start])
        parts.append(_replacement_for(rule, leaf[start:end]))
        cursor = end
    parts.append(leaf[cursor:])
    return "".join(parts)


def _replacement_for(rule: RedactionRule, matched: str) -> str:
    """Return the replacement string for *matched* under *rule*'s action.

    Centralised so the three actions stay alignable; adding a new
    action (e.g. ``tokenize`` for the secret-broker integration #581)
    is one literal here plus one entry in the
    :data:`~meho_backplane.redaction.policy.RedactionAction` union.
    """
    if rule.action == "redact":
        return f"[REDACTED:{rule.pattern}]"
    if rule.action == "mask":
        # Length-preserving asterisk run + last-N suffix. When the
        # match is shorter than the suffix we want to preserve, fall
        # back to a pure asterisk run -- exposing the whole value as
        # "suffix" defeats the masking.
        if len(matched) <= _MASK_SUFFIX_LEN:
            return "*" * len(matched)
        return "*" * (len(matched) - _MASK_SUFFIX_LEN) + matched[-_MASK_SUFFIX_LEN:]
    if rule.action == "hash":
        return hash_replacement(matched)
    # The Literal union on RedactionAction excludes any other value
    # at the schema layer; the catch-all is defensive against future
    # action additions that forget to extend this match.
    raise RuntimeError(f"unsupported redaction action {rule.action!r}")


def hash_replacement(matched: str) -> str:
    """Return the string the ``hash`` action writes in place of *matched*.

    ``hmac-sha256:`` and the first 12 hex characters of the keyed
    fingerprint of the UTF-8 bytes of *matched*
    (:func:`~meho_backplane.operations._validate.compute_value_fingerprint`,
    HMAC-SHA256 under the server key). Equal values give equal strings
    inside one install, so an audit replay can still tell that two
    answers carried the same value. Without the server key the string
    cannot be computed again from a value, so a stored string tells
    nothing about a short or common value, whatever the rule's pattern
    matched. The second-stage (Presidio) ``hash`` action writes the
    same shape.
    """
    # Imported here, not at the top: the operations package reaches
    # this module through the broadcast events, so a top-level import
    # would be a cycle.
    from meho_backplane.operations._validate import compute_value_fingerprint

    fingerprint = compute_value_fingerprint(matched.encode("utf-8"))
    return f"{_HASH_PREFIX}{fingerprint[:_HASH_SUFFIX_LEN]}"


def _join_path(parent: str, child: str) -> str:
    """Build dotted JSON-ish paths for manifest entries.

    Root leaves get the empty path ``""`` so a top-level string
    payload (uncommon but legal) emits ``path=""`` rather than a
    leading dot.
    """
    if not parent:
        return child
    return f"{parent}.{child}"
