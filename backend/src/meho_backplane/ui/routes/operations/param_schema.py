# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Reads the parameter schema of an operation for the run form and its preview.

A schema can speak about one input in many places: ``$ref``, ``allOf``, a
choice (``anyOf`` / ``oneOf``), a pattern for names, or the free keys of an
object. The form (``param_form.py``) hides a secret while a person types it,
and the preview (``preview_secrets.py``) hides it in the answer. Both find
those places with the functions here, so they agree on what a secret is.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping, Sequence
from itertools import zip_longest
from typing import Any, Final

from meho_backplane.operations._param_errors import _local_ref

__all__ = [
    "entry_schemas",
    "item_schemas",
    "joined_schema",
    "mapping",
    "marked_secret",
    "schema_shapes",
]

#: Joined ``$ref`` / single-branch steps followed for one field; more is a loop.
_MAX_JOINS: Final[int] = 8

#: Choices inside choices looked at for one value.
_MAX_CHOICES: Final[int] = 4

#: The words of a schema that let a caller choose a shape.
_CHOICES: Final[tuple[str, ...]] = ("anyOf", "oneOf")


def joined_schema(node: object, root: object, joins: int = _MAX_JOINS) -> Mapping[str, Any]:
    """*node* with its ``$ref``, its ``allOf`` and a lone ``anyOf`` / ``oneOf`` branch put in.

    ``{"anyOf": [X, {"type": "null"}]}`` reads as X. A real choice between two
    shapes stays, and so becomes a JSON field.
    """
    if not isinstance(node, Mapping) or not joins:
        return {}
    rest = dict(node)
    parts: list[object] = []
    if "$ref" in rest:
        parts.append(_local_ref(root, rest.pop("$ref")))
    if isinstance(rest.get("allOf"), list):
        parts += rest.pop("allOf")
    for word in _CHOICES:
        branches = rest.get(word)
        if isinstance(branches, list):
            real = [b for b in branches if not (isinstance(b, Mapping) and b.get("type") == "null")]
            if len(real) == 1:
                rest.pop(word)
                parts += real
    if not parts:
        return rest
    return _merged([*(joined_schema(part, root, joins - 1) for part in parts), rest])


def _merged(parts: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """One schema for a value that every one of the *parts* describes.

    What one part says about an input stays when another part speaks of the
    same input: above all that it is a secret. For a word that has no rule
    here (``description``, ``default``) the last part wins.
    """
    out: dict[str, Any] = {}
    for part in parts:
        out.update(part)
    out.update(_merged_entries(parts))
    # Joined to one list, no shape gets lost. The dispatcher checks how they go together.
    for word in ("required", *_CHOICES):
        listed = [part[word] for part in parts if isinstance(part.get(word), list)]
        if listed:
            out[word] = [entry for entries in listed for entry in entries]
    for word, tightest in (("minimum", max), ("maximum", min)):
        limits = [part[word] for part in parts if _is_number(part.get(word))]
        if limits:
            out[word] = tightest(limits)
    if any(marked_secret(part) for part in parts):
        out["writeOnly"] = True
    return out


def _merged_entries(parts: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """The words of the *parts* that describe the entries of an object or a list."""
    out: dict[str, Any] = {}
    for word, said in (("properties", _said_of_name), ("patternProperties", _said_of_pattern)):
        keys = dict.fromkeys(key for part in parts for key in mapping(part.get(word)))
        if keys:
            out[word] = {key: _all_of(said(parts, key)) for key in keys}
    firsts = [part["prefixItems"] for part in parts if isinstance(part.get("prefixItems"), list)]
    if firsts:
        out["prefixItems"] = [_all_of(subs) for subs in zip_longest(*firsts, fillvalue=True)]
    for word in ("items", "additionalProperties"):
        listed = [part[word] for part in parts if word in part]
        if listed:
            out[word] = _all_of(listed)
    return out


def _said_of_name(parts: Sequence[Mapping[str, Any]], name: str) -> list[object]:
    """What the *parts* say about the entry *name*; those that name it come last and win."""
    ordered = sorted(parts, key=lambda part: name in mapping(part.get("properties")))
    return [sub for part in ordered for sub in entry_schemas(part, name)]


def _said_of_pattern(parts: Sequence[Mapping[str, Any]], pattern: str) -> list[object]:
    """What the *parts* say about names with *pattern*. For a part without it they are free keys."""
    subs = []
    for part in parts:
        own = mapping(part.get("patternProperties"))
        free = part.get("additionalProperties")
        if pattern in own:
            subs.append(own[pattern])
        elif isinstance(free, Mapping):
            subs.append(free)
    return subs


def _all_of(schemas: Sequence[object]) -> object:
    """The one schema that stands for all *schemas* of the same input."""
    different: list[object] = []
    left = list(reversed(schemas))
    while left:
        schema = left.pop()
        if schema is False:
            return False
        if isinstance(schema, Mapping) and schema.keys() == {"allOf"}:
            # Kept flat: each level of ``allOf`` costs one of the joins.
            inner = schema["allOf"]
            left += reversed(inner) if isinstance(inner, list) else []
        elif isinstance(schema, Mapping) and schema not in different:
            different.append(schema)
    if len(different) > 1:
        return {"allOf": different}
    return different[0] if different else schemas[-1]


def _is_number(value: object) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def mapping(value: object) -> Mapping[str, Any]:
    """*value* when it is an object, else an empty one."""
    return value if isinstance(value, Mapping) else {}


def schema_shapes(
    schema: object, root: object, left: int = _MAX_CHOICES
) -> Iterator[Mapping[str, Any]]:
    """The joined *schema*, then each shape that it lets a caller choose from."""
    node = joined_schema(schema, root)
    yield node
    for word in _CHOICES:
        branches = node.get(word)
        if left and isinstance(branches, list):
            for branch in branches:
                yield from schema_shapes(branch, root, left - 1)


def entry_schemas(node: Mapping[str, Any], name: str) -> list[object]:
    """The schemas that *node* has for its entry *name*; none when it says nothing of it."""
    properties = mapping(node.get("properties"))
    found = [properties[name]] if name in properties else []
    for pattern, sub in mapping(node.get("patternProperties")).items():
        if _matches(pattern, name):
            found.append(sub)
    free = node.get("additionalProperties")
    return found or ([free] if isinstance(free, Mapping) else [])


def item_schemas(node: Mapping[str, Any], index: int) -> list[object]:
    """The schemas that *node* has for the item of a list at *index*."""
    firsts = node.get("prefixItems")
    found = firsts[index : index + 1] if isinstance(firsts, list) else []
    return [*found, node["items"]] if "items" in node else found


def _matches(pattern: str, name: str) -> bool:
    """*name* fits *pattern*. The dispatcher checks each call with the same search."""
    try:
        return re.search(pattern, name) is not None
    except (re.error, RecursionError, OverflowError):
        return True  # Not readable: it may stand for this name, so what it marks is hidden.


def marked_secret(node: Mapping[str, Any]) -> bool:
    """The schema itself says that the value is a secret."""
    return node.get("writeOnly") is True or node.get("format") == "password"
