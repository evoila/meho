# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Build one safe, actionable entry per JSON Schema param violation (#3669).

:func:`describe_violation` turns a ``jsonschema`` ``ValidationError`` into
the dict that rides ``extras["validation_errors"]`` on an
``invalid_params`` result. Every field comes from the *schema* side of
the error (``validator``, ``validator_value``, ``schema``) -- never from
the caller's value (``err.instance``) and never from jsonschema's default
``err.message``, which quotes that value. A rejected value can be a
secret pasted into the wrong field, so echoing it back would put it in
cleartext into the response and the audit envelope.

One rule holds for every key name in the refusal of an operation's params,
in the answer to a new call and in a stored text alike: a key keeps its
name only where the schema declares that name at that spot
(:func:`schema_path`). Every other key is the caller's own text, and can be
a secret pasted into the wrong place, so it is written as one fixed mark
(:data:`~meho_backplane.input_refusal.KEY_MARK`). The mark has no number:
the database can store the keys of a map in another order than the caller
sent them, so a number could point at the wrong key.

A declared name runs through the credential redactor *raw*, before it is
quoted or escaped: JSON or JSON-path escaping turns a quote inside the name
into ``\\"`` or ``\\'`` and a newline into ``\\n``, and the redactor's
patterns do not match the escaped text. Each name is then cut to
:data:`~meho_backplane.input_refusal.PATH_PART_CAP` characters
(:func:`~meho_backplane.input_refusal.cut_key`). As defense in depth,
every built string then runs through the same redactor and length cap
the other error builders use.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable, Mapping
from typing import Any, Final
from urllib.parse import unquote

from jsonschema.exceptions import ValidationError

from meho_backplane.input_refusal import KEY_MARK, cut_key
from meho_backplane.operations._errors import _sanitize_free_text

__all__ = ["describe_violation", "schema_path"]

#: Most enum values / property names listed in one ``expected`` string.
_MAX_LISTED: Final[int] = 10

#: Fallback hint: the full schema is one ``search_operations`` call away.
_SEE_SCHEMA: Final[str] = "call search_operations with this op_id to read the full parameter schema"


def _render(value: Any) -> str:
    """Render one schema-side value as compact JSON (strings keep quotes)."""
    try:
        return json.dumps(value, sort_keys=True, default=str)
    except (TypeError, ValueError):
        return str(value)


def _name(name: str) -> str:
    """Render one property name: redact the raw name first, then quote it."""
    return _render(cut_key(_sanitize_free_text(name)))


def _listing(rendered: list[str]) -> str:
    """Join up to :data:`_MAX_LISTED` already rendered items; count the rest."""
    shown = ", ".join(rendered[:_MAX_LISTED])
    rest = len(rendered) - _MAX_LISTED
    return f"{shown} (+{rest} more)" if rest > 0 else shown


def _names(names: list[str]) -> str:
    return _listing([_name(name) for name in names])


def _instance_keys(err: ValidationError) -> list[str]:
    instance = err.instance
    return [str(key) for key in instance] if isinstance(instance, Mapping) else []


#: A key that JSON path writes as ``.key``; any other key goes in ``['...']``.
_PLAIN_KEY: Final[re.Pattern[str]] = re.compile(r"^[a-zA-Z][a-zA-Z0-9_]*$")


def _key_step(key: str) -> str:
    """One key step of a JSON path: the redacted, cut key name, escaped if needed."""
    key = cut_key(_sanitize_free_text(key))
    if _PLAIN_KEY.match(key):
        return f".{key}"
    return "['" + key.replace("\\", "\\\\").replace("'", "\\'") + "']"


def _local_ref(root: object, ref: object) -> object:
    """The part of *root* a local ``$ref`` (``#/$defs/x``) names; ``None`` for any other."""
    if not isinstance(ref, str) or not (ref == "#" or ref.startswith("#/")):
        return None
    node = root
    for part in unquote(ref[1:]).split("/")[1:]:
        key = part.replace("~1", "/").replace("~0", "~")
        if isinstance(node, Mapping):
            node = node.get(key)
        elif isinstance(node, list) and key.isdecimal() and int(key) < len(node):
            node = node[int(key)]
        else:
            return None
    return node


def _same_spot(schemas: Iterable[object], root: object) -> list[Mapping[str, Any]]:
    """*schemas* and every schema they join for the same value (``$ref``, ``allOf``, ...)."""
    found: list[Mapping[str, Any]] = []
    seen: set[int] = set()
    todo = list(schemas)
    while todo:
        node = todo.pop()
        if not isinstance(node, Mapping) or id(node) in seen:
            continue
        seen.add(id(node))
        found.append(node)
        todo.append(_local_ref(root, node.get("$ref")))
        todo.extend(node.get(word) for word in ("if", "then", "else"))
        for word in ("allOf", "anyOf", "oneOf"):
            branches = node.get(word)
            todo.extend(branches if isinstance(branches, list) else [])
        todo.extend(_values(node, "dependentSchemas"))
    return found


def _values(schema: Mapping[str, Any], word: str) -> list[object]:
    named = schema.get(word)
    return list(named.values()) if isinstance(named, Mapping) else []


def _below_index(schema: Mapping[str, Any]) -> list[object]:
    prefix = schema.get("prefixItems")
    return [schema.get("items"), *(prefix if isinstance(prefix, list) else [])]


def _below_other_key(schema: Mapping[str, Any]) -> list[object]:
    other = [schema.get("additionalProperties"), schema.get("unevaluatedProperties")]
    return other + _values(schema, "patternProperties")


def schema_path(steps: Iterable[object], schema: object) -> str:
    """The JSON path of *steps* (``$.a[0]['b c']``), with only names that *schema* declares.

    A key keeps its name where a ``properties`` map of the schema holds it at
    that spot, also through a local ``$ref`` or a joined schema (``allOf``,
    ``anyOf``, ...). Every other key is written as
    :data:`~meho_backplane.input_refusal.KEY_MARK`. A schema this walk cannot
    follow declares nothing, so its keys are marked too.
    """
    path = "$"
    spot = _same_spot([schema], schema)
    for step in steps:
        below: list[object]
        if isinstance(step, int):
            path += f"[{step}]"
            below = [sub for node in spot for sub in _below_index(node)]
        else:
            maps = [node.get("properties") for node in spot]
            below = [named[step] for named in maps if isinstance(named, Mapping) and step in named]
            if below:
                path += _key_step(str(step))
            else:
                path += f".{KEY_MARK}"
                below = [sub for node in spot for sub in _below_other_key(node)]
        spot = _same_spot(below, schema)
    return path


def _type(err: ValidationError) -> tuple[str, str]:
    value = err.validator_value
    types = value if isinstance(value, list) else [value]
    joined = " or ".join(str(t) for t in types)
    return f"type: {joined}", f"send a value of type {joined} at this path"


def _enum(err: ValidationError) -> tuple[str, str]:
    values = err.validator_value if isinstance(err.validator_value, list) else []
    return f"one of: {_listing([_render(v) for v in values])}", "use one of the listed values"


def _const(err: ValidationError) -> tuple[str, str]:
    return f"exactly: {_render(err.validator_value)}", "send exactly this value"


def _required(err: ValidationError) -> tuple[str, str]:
    required = err.validator_value if isinstance(err.validator_value, list) else []
    present = set(_instance_keys(err))
    missing = [str(name) for name in required if name not in present]
    return (
        f"required property missing: {_names(missing)}",
        "add the missing property to params",
    )


def _is_blank(value: object) -> bool:
    """Whether *value* is ``None`` or text with nothing but spaces in it."""
    return value is None or (isinstance(value, str) and not value.strip())


def _any_of(err: ValidationError) -> tuple[str, str]:
    """Name the missing properties when one more property would satisfy the rule.

    ``anyOf`` is mostly used for "send at least one of these properties":
    each branch is a ``required`` list. The caller then reads which names to
    add. A property sent as ``null``, empty or blank counts as missing. The
    text stays general when names could mislead: a branch has no ``required``
    list, or the caller sent all of its names and another rule of it failed.
    """
    branches = err.validator_value if isinstance(err.validator_value, list) else []
    sent = err.instance if isinstance(err.instance, Mapping) else None
    choices: list[str] = []
    for branch in branches:
        required = branch.get("required") if isinstance(branch, Mapping) else None
        if sent is None or not isinstance(required, list) or not required:
            choices = []
            break
        names = [str(name) for name in required]
        missing = [name for name in names if name not in sent] or [
            name for name in names if _is_blank(sent[name])
        ]
        if not missing:
            choices = []
            break
        choices.append(" and ".join(_name(name) for name in missing))
    if not choices:
        return "value matching at least one of the allowed shapes", _SEE_SCHEMA
    listed = _listing(choices)
    return (
        f"required property missing, add at least one of: {listed}",
        f"add at least one of the missing properties: {listed}",
    )


def _additional(err: ValidationError, *, name_sent_keys: bool = False) -> tuple[str, str]:
    schema = err.schema if isinstance(err.schema, Mapping) else {}
    properties = schema.get("properties", {})
    # A property with the schema ``false`` takes no value, so it is not listed.
    declared = [str(name) for name, prop in properties.items() if prop is not False]
    patterns = [str(p) for p in schema.get("patternProperties", {})]
    extra = [
        key
        for key in _instance_keys(err)
        if key not in properties and not any(re.search(p, key) for p in patterns)
    ]
    hint = "remove the undeclared property"
    if declared:
        hint += f"; declared params are: {_names(declared)}"
    named = _names(extra) if name_sent_keys else _listing([KEY_MARK] * len(extra))
    return (
        f"undeclared property: {named} (not in the op's declared params)",
        hint,
    )


def _dependent(err: ValidationError) -> tuple[str, str]:
    deps = err.validator_value if isinstance(err.validator_value, Mapping) else {}
    present = set(_instance_keys(err))
    pairs = [
        f"{name} needs {_names([str(d) for d in needs if d not in present])}"
        for name, needs in deps.items()
        if name in present and isinstance(needs, list) and any(d not in present for d in needs)
    ]
    return (
        f"properties required together: {'; '.join(pairs)}",
        "add the properties that must come together, or drop the one that needs them",
    )


def _bound(label: str, hint: str) -> Callable[[ValidationError], tuple[str, str]]:
    """Make a describer for a keyword whose value is one number or string."""

    def describe(err: ValidationError) -> tuple[str, str]:
        return f"{label} {_render(err.validator_value)}", hint

    return describe


def _pattern(err: ValidationError) -> tuple[str, str]:
    """Describe a pattern miss; add the field's own schema description to the hint.

    The description often says where the right value comes from (for an id
    field: the op that reads the id). It is schema text, not the caller's value.
    """
    hint = "change the value so it matches the pattern"
    schema = err.schema if isinstance(err.schema, Mapping) else {}
    description = schema.get("description")
    if isinstance(description, str) and description.strip():
        hint += f". Field: {description.strip()}"
    return f"string matching pattern {_render(err.validator_value)}", hint


def _fixed(expected: str, hint: str) -> Callable[[ValidationError], tuple[str, str]]:
    def describe(err: ValidationError) -> tuple[str, str]:
        return expected, hint

    return describe


_DESCRIBERS: Final[dict[str, Callable[[ValidationError], tuple[str, str]]]] = {
    "type": _type,
    "enum": _enum,
    "const": _const,
    "required": _required,
    "unevaluatedProperties": _fixed(
        "no undeclared properties", "remove properties the op does not declare"
    ),
    "dependentRequired": _dependent,
    "pattern": _pattern,
    "format": _bound("string in format", "change the value to this format"),
    "minLength": _bound("string with at least this many characters:", "use a longer value"),
    "maxLength": _bound("string with at most this many characters:", "use a shorter value"),
    "minimum": _bound("number >=", "use a larger number"),
    "maximum": _bound("number <=", "use a smaller number"),
    "exclusiveMinimum": _bound("number >", "use a larger number"),
    "exclusiveMaximum": _bound("number <", "use a smaller number"),
    "multipleOf": _bound("number that is a multiple of", "use a multiple of this number"),
    "minItems": _bound("list with at least this many items:", "add items to the list"),
    "maxItems": _bound("list with at most this many items:", "remove items from the list"),
    "uniqueItems": _fixed("list without duplicate items", "remove the duplicate items"),
    "minProperties": _bound("object with at least this many properties:", "add properties"),
    "maxProperties": _bound("object with at most this many properties:", "remove properties"),
    "oneOf": _fixed("value matching exactly one of the allowed shapes", _SEE_SCHEMA),
    "anyOf": _any_of,
    "not": _fixed("value that does not match the excluded shape", _SEE_SCHEMA),
}


#: The entry for a value at a spot whose schema is ``false``: a property the
#: op does not take. It reads like an undeclared property and names no name.
_NOT_TAKEN: Final[tuple[str, str, str]] = (
    "additionalProperties",
    "undeclared property (not in the op's declared params)",
    "remove the undeclared property",
)


def describe_violation(
    err: ValidationError, schema: object = None, *, name_sent_keys: bool = False
) -> dict[str, Any]:
    """Return the safe ``validation_errors`` entry for one violation.

    Keys: ``path`` (JSON path of the bad spot), ``validator`` (the schema
    keyword that failed), ``expected`` (what the schema wants there) and
    ``remediation`` (a short, fixed hint). No field carries the rejected
    value or a key name that the schema does not declare.

    *schema* is the whole schema that was checked. It tells which key names
    of the path are declared (:func:`schema_path`); without it every key is
    marked.

    *name_sent_keys* is for :func:`~meho_backplane.input_refusal.refusal_text`,
    which words the arguments check of an MCP tool: ``expected`` then names an
    undeclared argument (redacted and cut), so the caller reads which one.
    """
    validator = str(err.validator)
    describer = _DESCRIBERS.get(validator)
    if err.validator is None and err.schema is False:
        validator, expected, remediation = _NOT_TAKEN
    elif validator == "additionalProperties":
        expected, remediation = _additional(err, name_sent_keys=name_sent_keys)
    elif describer is None:
        expected = f"value that satisfies the schema keyword {validator!r}"
        remediation = _SEE_SCHEMA
    else:
        expected, remediation = describer(err)
    return {
        "path": _sanitize_free_text(schema_path(err.absolute_path, schema)),
        "validator": validator,
        "expected": _sanitize_free_text(expected),
        "remediation": _sanitize_free_text(remediation),
    }
