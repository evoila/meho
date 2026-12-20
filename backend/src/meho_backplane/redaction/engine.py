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
``linux.journal.tail``) is walked object by object, with the rules in
policy order: each of the two private key rules runs as one scan over
the text values of each field in every entry, joined in order, so a key
printed one entry per line is found whole, and every other rule checks
each field by itself (see :func:`_apply_to_objects`). A sequence of
lists of one length (the ``[time, line]`` pairs of ``loki.query``) is
walked the same way, with the positions as fields. When the operation
says where the time of an entry is (:mod:`.entry_time`), the key rules
join the entries oldest first, so a log read that returns the newest
entry first is scanned in time order; every entry stays at its place in
the answer. Anything that is not a str / Mapping /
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

import re
from collections.abc import Mapping, Sequence
from typing import Final

from pydantic import BaseModel, ConfigDict, Field

from meho_backplane.redaction.entry_time import entry_time_key, tie_order, time_order
from meho_backplane.redaction.key_rows import (
    cell_spans,
    column_key_cells,
    merge_spans,
    row_key_spans,
    without_spans,
)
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

#: Patterns of the key block rules: the only rules that also run over
#: the joined values of one field in a list of objects
#: (:func:`_apply_to_objects`).
_KEY_BLOCK_PATTERNS: Final[frozenset[str]] = frozenset({"pem_private_key_tail", "pem_private_key"})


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

    Rule ordering: rules apply in policy order. The plain read walks
    the payload first; at each string leaf every rule runs in turn, and
    a later rule sees the already-redacted output of earlier ones (see
    module docstring). The manifest holds the entries of the plain read:
    those of the first rule, then those of the next, each in traversal
    order. When the payload has a list read by column or in time order,
    or a key rule has the ``mask`` action, a second read walks the
    payload on its own. Entries that only the second read finds come
    after all of them (:func:`_add_other_read`).

    **Shadow / detection-only mode (G11.4-T4 #1073).** When
    ``policy.mode == "shadow"`` the engine still walks the payload
    and emits the full manifest of what *would* have been redacted,
    but returns the unmodified payload as ``redacted``. The rules run
    on a working copy as in enforce mode, so the manifest names the same
    leaves as in enforce mode. This is the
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
    # Shadow / detection-only: the rules run on a working copy exactly as
    # in enforce mode, so each rule sees the output of the earlier ones
    # and the manifest names the same leaves. Then the payload is returned
    # without the substitutions, but with the same JSON shape
    # (``OrderedDict`` flattens to ``dict``, ``tuple`` flattens to
    # ``list``) that the JSONFlux reducer relies on.
    time_key = entry_time_key(op)
    current = _walk_and_apply(payload, applicable_rules, manifests, path="", plain=True)
    added: list[RedactionManifestEntry] = []
    if _has_new_read(payload, time_key) or any(
        rule.action == "mask" and rule.pattern in _KEY_BLOCK_PATTERNS for rule in applicable_rules
    ):
        current, added = _add_other_read(payload, current, applicable_rules, manifests, time_key)
    if policy.mode == "shadow":
        current = _walk_and_apply(payload, (), [], path="")

    return RedactionResult(
        redacted=current,
        manifest=tuple(
            _public_path(entry) for rule_manifest in [*manifests, added] for entry in rule_manifest
        ),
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
    time_key: object = None,
    plain: bool = False,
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
    With no rules the walk only makes this JSON-shaped copy (shadow
    mode, see :func:`redact`). *time_key* is where the operation keeps
    the time of a log entry (:mod:`.entry_time`), or ``None``. With
    *plain* the walk is the plain read: every list in list order, with
    no time and no column read, and the ``mask`` of a key block keeps
    its last characters inside the read, so a later rule sees them
    (:func:`_replacement_for`). The answer never shows them
    (:func:`_merge_texts`).
    """
    if isinstance(node, str):
        leaf = node
        for rule, manifest in zip(rules, manifests, strict=True):
            leaf = _apply_to_str(leaf, rule, manifest, path=path, plain=plain)
        return leaf
    if isinstance(node, Mapping):
        return {
            key: _walk_and_apply(
                value,
                rules,
                manifests,
                path=_join_path(path, str(key)),
                time_key=time_key,
                plain=plain,
            )
            for key, value in node.items()
        }
    if isinstance(node, Sequence) and not isinstance(node, (str, bytes, bytearray)):
        if len(node) > 1 and all(isinstance(item, str) for item in node):
            rows = list(node)
            for rule, manifest in zip(rules, manifests, strict=True):
                rows = _apply_to_rows(rows, rule, manifest, path=path, plain=plain)
            return rows
        if rules and _holds_objects(node):
            return _apply_to_objects(
                node, rules, manifests, path=path, time_key=time_key, plain=plain
            )
        if rules and len(node) > 1 and not plain and _same_length_lists(node):
            columns: list[dict[object, object]] = [dict(enumerate(item)) for item in node]
            objects = _apply_to_objects(
                columns, rules, manifests, path=path, time_key=time_key, rows=True
            )
            return [list(item.values()) for item in objects]
        return [
            _walk_and_apply(
                item,
                rules,
                manifests,
                path=_join_path(path, str(index)),
                time_key=time_key,
                plain=plain,
            )
            for index, item in enumerate(node)
        ]
    # Numbers, booleans, None, bytes, custom scalars: pass through.
    # Regex redaction on these is nonsensical; the C1-b middleware is
    # the boundary that asserts what shapes the engine ever sees.
    return node


def _has_new_read(node: object, time_key: object) -> bool:
    """Return whether the walk reads a list of *node* by column or in time order."""
    if isinstance(node, Mapping):
        return any(_has_new_read(value, time_key) for value in node.values())
    if not isinstance(node, Sequence) or isinstance(node, (str, bytes, bytearray)):
        return False
    if len(node) > 1 and (
        _same_length_lists(node) or (time_key is not None and _holds_objects(node))
    ):
        return True
    return any(_has_new_read(item, time_key) for item in node)


def _holds_objects(node: Sequence[object]) -> bool:
    """Return whether the list *node* holds two objects or more.

    The key rules read the objects of such a list together. Its other
    entries (``None``, a number, a text, a list) are walked on their own
    and keep their places.
    """
    count = 0
    for item in node:
        if isinstance(item, Mapping):
            count += 1
            if count > 1:
                return True
    return False


def _add_other_read(
    payload: object,
    plain: object,
    rules: tuple[RedactionRule, ...],
    manifests: list[list[RedactionManifestEntry]],
    time_key: object,
) -> tuple[object, list[RedactionManifestEntry]]:
    """Run the column and time read on *payload*; hide each text that either read hides.

    *plain* and *manifests* are the plain read (:func:`redact`). The
    other read walks the same *payload* on its own. A text that only one
    read changes is taken from it. A text that the two reads change in
    two ways is hidden whole, with the key block rule. When a key rule
    has the ``mask`` action, so is a text that only the plain read
    changes, and every text for which the plain read records a key
    match. *manifests* stays as it is. An entry of the other read is
    returned, to be added after all of them, only for a rule and text
    that the plain read has no entry for. The paths name each text by
    its keys (:func:`_join_path`).
    """
    found: list[list[RedactionManifestEntry]] = [[] for _ in manifests]
    current = _walk_and_apply(payload, rules, found, path="", time_key=time_key)
    keys = sorted(
        (rule for rule in rules if rule.pattern in _KEY_BLOCK_PATTERNS),
        key=lambda rule: rule.pattern != "pem_private_key",
    )
    masked = any(rule.action == "mask" for rule in keys)
    keyed = frozenset(
        entry.path
        for own in manifests
        for entry in own
        if masked and entry.pattern in _KEY_BLOCK_PATTERNS
    )
    taken: set[str] = set()
    merged = _merge_texts(
        payload,
        current,
        plain,
        path="",
        taken=taken,
        block=keys[0] if keys else None,
        masked=masked,
        keyed=keyed,
    )
    added: list[RedactionManifestEntry] = []
    for own, other in zip(manifests, found, strict=True):
        texts = {entry.path for entry in own}
        added.extend(entry for entry in other if entry.path not in texts)
    return merged, added


def _merge_texts(
    original: object,
    new: object,
    plain: object,
    *,
    path: str,
    taken: set[str],
    block: RedactionRule | None,
    masked: bool = False,
    keyed: frozenset[str] = frozenset(),
) -> object:
    """Return *new*, with each text that *plain* changed in another way taken or hidden whole.

    With *masked* (a key rule has the ``mask`` action) a text that only
    *plain* changed is hidden whole too: the mask of *plain* keeps the
    last characters of a key line. A text at a path in *keyed* (the
    plain read records a key match for it) is hidden whole, also when
    it is the same in the two reads.
    """
    if isinstance(new, str) and isinstance(original, str):
        if plain in (original, new) and path not in keyed:
            return new
        taken.add(path)
        if block is None or (new == original and not masked):
            return plain
        return _replacement_for(block, original)
    if isinstance(new, dict) and isinstance(original, Mapping) and isinstance(plain, dict):
        return {
            key: _merge_texts(
                original[key],
                value,
                plain[key],
                path=_join_path(path, str(key)),
                taken=taken,
                block=block,
                masked=masked,
                keyed=keyed,
            )
            for key, value in new.items()
        }
    if isinstance(new, list) and isinstance(original, Sequence) and isinstance(plain, list):
        return [
            _merge_texts(
                original[index],
                value,
                plain[index],
                path=_join_path(path, str(index)),
                taken=taken,
                block=block,
                masked=masked,
                keyed=keyed,
            )
            for index, value in enumerate(new)
        ]
    return new


def _same_length_lists(node: Sequence[object]) -> bool:
    """Return whether every item of *node* is a list, all of one non-zero length."""
    text = (str, bytes, bytearray)
    widths = {
        len(item) if isinstance(item, Sequence) and not isinstance(item, text) else 0
        for item in node
    }
    return len(widths) == 1 and 0 not in widths


def _apply_to_str(
    leaf: str,
    rule: RedactionRule,
    manifest: list[RedactionManifestEntry],
    *,
    path: str,
    plain: bool = False,
) -> str:
    """Match *rule* against *leaf*; emit manifest + return new string.

    The named-pattern lookup raises :class:`KeyError` on an unknown
    name, but the policy schema rejects unknown names at parse time
    so that branch is unreachable in production. Defensively, an
    unknown name here would crash policy load before any traffic, not
    a request mid-flight.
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
    return _replace_spans(rule, leaf, spans, plain=plain)


def _apply_to_rows(
    rows: list[str],
    rule: RedactionRule,
    manifest: list[RedactionManifestEntry],
    *,
    path: str,
    plain: bool = False,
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
    leaf.
    """
    out = list(rows)
    for index, row_spans in _row_hits(rows, rule):
        manifest.append(_row_entry(rule, row_spans, _join_path(path, str(index))))
        out[index] = _replace_spans(rule, rows[index], row_spans, plain=plain)
    return out


def _apply_to_objects(
    items: Sequence[object],
    rules: tuple[RedactionRule, ...],
    manifests: list[list[RedactionManifestEntry]],
    *,
    path: str,
    time_key: object = None,
    rows: bool = False,
    plain: bool = False,
) -> list[dict[object, object]]:
    """Walk a list of objects; run each key block rule over each field of all entries.

    A log read often returns one object per entry, with the text of the
    entry in one field (``message`` of ``linux.journal.tail``, ``line``
    of ``pfsense.openvpn.log``). A service that prints a PEM key gives
    one entry per line, so the key is spread over the objects.

    The rules run in policy order, each at its own place. A rule that is
    not a key block rule checks every field of every object by itself,
    as in a lone object. Each of the two key block rules
    (:data:`_KEY_BLOCK_PATTERNS`) runs as one scan per field over the
    text values of that field in every object, joined with newlines in
    time order when *time_key* names the time of each entry, else in list
    order (:func:`_scan_key_block`). A value that is not a text
    (missing, ``None``, a number) adds nothing to the join and stays as
    it is; a nested value is walked with the rule. Only these two rules
    see the joined values: a key block is marked by its own ``BEGIN`` and
    ``END`` lines, while a label and its value belong to one entry. A
    later rule sees the output of the earlier ones, as at a string leaf.

    The manifest of each rule keeps the walk order of the objects and
    their fields. With *rows* (a list of lists, positions as keys) the
    two key rules also run over each inner list (:mod:`.key_rows`), and
    every other rule reads each inner list as one text, as for a list of
    texts, so a label in one position and its value in the next are found.
    An entry that is not an object is walked on its own with the rules of
    each run and keeps its place; the key block scan of the objects goes
    on over it. Entries with the same time are read in both orders
    (:func:`.entry_time.tie_order`).
    """
    out: list[object] = [dict(item) if isinstance(item, Mapping) else item for item in items]
    order = None if time_key is None or plain else time_order(out, time_key)
    ties = None if time_key is None or plain else tie_order(out, time_key, order)
    objects = [item if isinstance(item, dict) else {} for item in out]
    for start, stop in _rule_runs(rules):
        key_block = rules[start].pattern in _KEY_BLOCK_PATTERNS
        joined = (
            _scan_key_block(
                objects,
                rules[start],
                path=path,
                order=order,
                ties=ties,
                rows=rows,
                time_key=time_key,
                plain=plain,
            )
            if key_block
            else {}
        )
        for index, item in enumerate(out):
            item_path = _join_path(path, str(index))
            if not isinstance(item, dict):
                out[index] = _walk_and_apply(
                    item,
                    rules[start:stop],
                    manifests[start:stop],
                    path=item_path,
                    time_key=time_key,
                    plain=plain,
                )
                continue
            if rows and not key_block:
                values = _walk_and_apply(
                    list(item.values()),
                    rules[start:stop],
                    manifests[start:stop],
                    path=item_path,
                    time_key=time_key,
                )
                out[index] = objects[index] = dict(enumerate(values))  # type: ignore[arg-type]
                continue
            for key, value in list(item.items()):
                hit = joined.get((index, key))
                if hit is not None:
                    item[key], entry = hit
                    manifests[start].append(entry)
                elif not (key_block and isinstance(value, str)):
                    item[key] = _walk_and_apply(
                        value,
                        rules[start:stop],
                        manifests[start:stop],
                        path=_join_path(item_path, str(key)),
                        time_key=time_key,
                        plain=plain,
                    )
    return out  # type: ignore[return-value]


def _rule_runs(rules: tuple[RedactionRule, ...]) -> list[tuple[int, int]]:
    """Split *rules* into ``(start, stop)`` runs, in policy order.

    Each key block rule is a run of its own. The rules between them form
    one run, so a field is walked once per run, not once per rule.
    """
    runs: list[tuple[int, int]] = []
    start = 0
    for index, rule in enumerate(rules):
        if rule.pattern in _KEY_BLOCK_PATTERNS:
            if start < index:
                runs.append((start, index))
            runs.append((index, index + 1))
            start = index + 1
    if start < len(rules):
        runs.append((start, len(rules)))
    return runs


def _scan_key_block(
    items: list[dict[object, object]],
    rule: RedactionRule,
    *,
    path: str,
    order: list[int] | None,
    ties: tuple[list[int], frozenset[int]] | None = None,
    rows: bool = False,
    time_key: object = None,
    plain: bool = False,
) -> dict[tuple[int, object], tuple[str, RedactionManifestEntry]]:
    """Run one key block rule over the joined text values of each field.

    The values are joined in *order* (object indexes, oldest entry first),
    or in list order when *order* is ``None``. With *ties* (the order with
    each run of entries of one time turned round, and those entries) the
    values are joined that way too, and a span found in one of those
    entries is hidden as well, unless the entry is in a whole key block
    read in *order*: that block is hidden as it is. With *rows* the rule also
    runs over the texts of each object, and a span found either way is
    hidden (:func:`.key_rows.row_key_spans`); a whole key block inside one
    object is left out of the joined values, the rest of its text is not.
    Returns, for each
    ``(object index, key)`` that a key block touches, the new text and the
    manifest entry.
    """
    found: dict[tuple[int, object], list[tuple[int, int]]] = {}
    whole: dict[tuple[int, object], list[tuple[int, int]]] = {}
    if rows:
        scan_order = range(len(items)) if order is None else order
        found, whole = row_key_spans(items, rule.pattern, time_key=time_key, order=scan_order)
    reads: list[tuple[Sequence[int], frozenset[int] | None]] = [
        (range(len(items)) if order is None else order, None)
    ]
    closed: set[tuple[int, object]] = set()
    if ties is not None:
        reads.append(ties)
        closed = column_key_cells(items, reads[0][0], whole)
    for read_order, only in reads:
        for cell, spans in _column_hits(items, rule, read_order, whole).items():
            if only is None or (cell[0] in only and cell not in closed):
                found[cell] = merge_spans(found[cell], spans) if cell in found else spans
    touched: dict[tuple[int, object], tuple[str, RedactionManifestEntry]] = {}
    for (index, key), spans in found.items():
        entry_path = _join_path(_join_path(path, str(index)), str(key))
        touched[(index, key)] = (
            _replace_spans(rule, str(items[index][key]), spans, plain=plain),
            _row_entry(rule, spans, entry_path),
        )
    return touched


def _column_hits(
    items: list[dict[object, object]],
    rule: RedactionRule,
    order: Sequence[int],
    whole: Mapping[tuple[int, object], list[tuple[int, int]]],
) -> dict[tuple[int, object], list[tuple[int, int]]]:
    """The spans of *rule* in the text values of each field, joined in *order*."""
    fields: dict[object, list[tuple[int, str]]] = {}
    for index in order:
        for key, value in items[index].items():
            if isinstance(value, str):
                text = without_spans(value, whole.get((index, key), ()))
                fields.setdefault(key, []).append((index, text))
    found: dict[tuple[int, object], list[tuple[int, int]]] = {}
    for key, cells in fields.items():
        for row, row_spans in _row_hits([text for _, text in cells], rule):
            found[(cells[row][0], key)] = row_spans
    return found


def _row_hits(rows: list[str], rule: RedactionRule) -> list[tuple[int, list[tuple[int, int]]]]:
    """Return ``(row index, spans in that row)`` for each row a match of *rule* touches.

    The rows are joined with newlines and matched once, and the spans are
    mapped back to the rows in one walk (:func:`.key_rows.cell_spans`), so
    a long log tail with many secrets in every row is handled in about the
    time its rows take one by one.
    """
    pattern = get_pattern(rule.pattern)
    return cell_spans(rows, secret_spans(pattern, "\n".join(rows)))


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


def _replace_spans(
    rule: RedactionRule, leaf: str, spans: list[tuple[int, int]], *, plain: bool = False
) -> str:
    """Rewrite *leaf*: replace every span, keep the rest."""
    parts: list[str] = []
    cursor = 0
    for start, end in spans:
        parts.append(leaf[cursor:start])
        parts.append(_replacement_for(rule, leaf[start:end], plain=plain))
        cursor = end
    parts.append(leaf[cursor:])
    return "".join(parts)


def _replacement_for(rule: RedactionRule, matched: str, *, plain: bool = False) -> str:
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
        # "suffix" defeats the masking. A key block keeps no suffix: a
        # key printed one entry per line would show 4 characters of
        # every body line. The plain read keeps the suffix inside, so a
        # later rule sees it; the answer never shows it (_merge_texts).
        key_block = rule.pattern in _KEY_BLOCK_PATTERNS and not plain
        if len(matched) <= _MASK_SUFFIX_LEN or key_block:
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
    leading dot. Inside the walk a dot or a backslash in a key gets a
    backslash before it, and an empty key is ``\\_``, so two texts never
    share a path; :func:`_public_path` takes these out for the manifest.
    """
    if not child or "." in child or "\\" in child:
        child = child.replace("\\", "\\\\").replace(".", "\\.") or "\\_"
    if not parent:
        return child
    return f"{parent}.{child}"


def _public_path(entry: RedactionManifestEntry) -> RedactionManifestEntry:
    """Return *entry* with the path of the manifest: the keys as they are, joined with dots."""
    if "\\" not in entry.path:
        return entry
    path = ""
    for key in re.findall(r"(?:\\.|[^\\.])+", entry.path):
        key = "" if key == "\\_" else re.sub(r"\\(.)", r"\1", key)
        path = f"{path}.{key}" if path else key
    return entry.model_copy(update={"path": path})
