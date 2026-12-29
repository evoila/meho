# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The form for the parameters of an operation, built from its parameter schema.

:func:`param_fields` turns the schema into the fields that
``operations/_params.html`` draws. :func:`params_from_form` turns the answers
of the person back into the ``params`` of the call, with the types of the
schema. Both read the schema on the server, so the browser converts nothing.

Rules that keep a call what the person sees on the page:

* A blank field is left out of the call. MEHO never sends the default of the
  schema on its own; the page only shows it.
* A value that does not fit its field stops the call. So does a field that the
  schema does not have (it changed while the page was open). Nothing is dropped
  without a word.
* No error holds the value that was typed: it can be a secret.

The dispatcher still checks the finished ``params`` against the whole schema.
:func:`param_problems` puts what it found next to the fields.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

from meho_backplane.broadcast.events import scrub_secret_named_values
from meho_backplane.op_classes import SECRET_REQUEST_OP_CLASSES
from meho_backplane.operations._param_errors import _local_ref

__all__ = [
    "FIELD_PREFIX",
    "ParamField",
    "ParamForm",
    "ParamFormError",
    "field_kind",
    "joined_schema",
    "marked_secret",
    "param_form",
    "param_problems",
    "params_from_form",
]

#: Start of the form field name of a parameter; the rest is its JSON pointer.
FIELD_PREFIX: Final[str] = "p:"

#: Objects inside objects get their own fields down to this depth, then one JSON field.
_MAX_DEPTH: Final[int] = 3

#: Joined ``$ref`` / single-branch steps followed for one field; more is a loop.
_MAX_JOINS: Final[int] = 8

#: The words of a schema that let a caller choose a shape.
_CHOICES: Final[tuple[str, ...]] = ("anyOf", "oneOf")

#: More characters than this in a number is no number a system takes.
_MAX_NUMBER_LENGTH: Final[int] = 40

_MAX_HINT_LENGTH: Final[int] = 80

_WHOLE: Final[re.Pattern[str]] = re.compile(r"-?(?:0|[1-9][0-9]*)")
_NUMBER: Final[re.Pattern[str]] = re.compile(
    r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?"
)

_TYPE_LABELS: Final[dict[str, str]] = {
    "text": "text",
    "integer": "whole number",
    "number": "number",
    "scalar": "text or number",
    "boolean": "true or false",
    "choice": "choice",
    "choices": "choices",
    "lines": "list",
    "integers": "list of whole numbers",
    "json": "JSON",
    "group": "group",
}

#: Fields a person types a value into. The others only offer listed answers,
#: or hold other fields, so they have no typed secret to hide.
_TYPED: Final[frozenset[str]] = frozenset(
    {"text", "integer", "number", "scalar", "lines", "integers", "json"}
)


@dataclass(frozen=True)
class ParamField:
    """One field of the form; a ``group`` holds the fields of an object."""

    #: The name of the form field: :data:`FIELD_PREFIX` and the JSON pointer.
    wire: str
    #: The id of the control in the page, safe for any parameter name.
    uid: str
    name: str
    kind: str
    required: bool
    description: str = ""
    #: Default and limits, in one line.
    hint: str = ""
    placeholder: str = ""
    #: The name or the schema says that the value is a secret: the page hides
    #: what is typed.
    secret: bool = False
    #: ``(form value, label)`` of each answer of a choice.
    options: tuple[tuple[str, str], ...] = ()
    children: tuple[ParamField, ...] = ()

    @property
    def type_label(self) -> str:
        """The type in words."""
        label = _TYPE_LABELS[self.kind]
        return f"secret {label}" if self.secret else label

    @property
    def dotted(self) -> str:
        """The path in words, ``body.name``."""
        return _dotted(self.wire)


@dataclass(frozen=True)
class ParamForm:
    """What the page needs to ask for the parameters of one operation."""

    fields: tuple[ParamField, ...]
    #: A sample of the whole ``params`` object, for the JSON view.
    sample: str
    #: The schema declares its inputs, so the fields can stand for the call.
    #: ``False``: any object may be right, and only the JSON view can say it.
    drawable: bool

    @property
    def first(self) -> tuple[ParamField, ...]:
        """The fields that are always open: the required ones, or a short form whole."""
        return tuple(f for f in self.fields if f.required or not self._folds)

    @property
    def folded(self) -> tuple[ParamField, ...]:
        """The optional fields of a long form."""
        return tuple(f for f in self.fields if not f.required) if self._folds else ()

    @property
    def flat(self) -> tuple[ParamField, ...]:
        """Every field, a group before the fields in it."""
        return tuple(_walk(self.fields))

    @property
    def _folds(self) -> bool:
        return sum(not f.required for f in self.fields) > 4


class ParamFormError(ValueError):
    """Some answers do not fit. ``problems`` has the shape of :func:`param_problems`."""

    def __init__(self, problems: Sequence[Mapping[str, str]]) -> None:
        super().__init__("MEHO did not send the call. Correct these parameters.")
        self.problems = [dict(problem) for problem in problems]


# --- from the schema to the fields -----------------------------------------


def param_form(schema: object, op_class: str | None = None) -> ParamForm:
    """The form for the parameters of an operation, from its parameter *schema*.

    With an *op_class* whose call carries a secret, its free JSON is hidden too.
    """
    root = joined_schema(schema, schema)
    masks_json = op_class in SECRET_REQUEST_OP_CLASSES
    fields = _fields_of(root, schema, pointer="", uid="param", depth=0, masks_json=masks_json)
    closed = root.get("additionalProperties") is False
    return ParamForm(
        fields=fields,
        sample=json.dumps(_sample(root, schema, 0), indent=2, ensure_ascii=False),
        drawable=bool(fields) or closed,
    )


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
    named: dict[str, list[object]] = {}
    for part in parts:
        for name, sub in _mapping(part.get("properties")).items():
            named.setdefault(name, []).append(sub)
    if named:
        out["properties"] = {name: _all_of(subs) for name, subs in named.items()}
    for word in ("items", "additionalProperties"):
        if word in out:
            out[word] = _all_of([part[word] for part in parts if word in part])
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


def _all_of(schemas: Sequence[object]) -> object:
    """The one schema that stands for all *schemas* of the same input."""
    if any(schema is False for schema in schemas):
        return False
    different: list[object] = []
    for schema in schemas:
        if isinstance(schema, Mapping) and schema not in different:
            different.append(schema)
    if len(different) > 1:
        return {"allOf": different}
    return different[0] if different else schemas[-1]


def _is_number(value: object) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _mapping(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _names(value: object) -> list[str]:
    return [name for name in value if isinstance(name, str)] if isinstance(value, list) else []


def _fields_of(
    node: Mapping[str, Any],
    root: object,
    *,
    pointer: str,
    uid: str,
    depth: int,
    masks_json: bool,
    marked: bool = False,
) -> tuple[ParamField, ...]:
    properties = _mapping(node.get("properties"))
    required = set(_names(node.get("required")))
    examples = node.get("examples")
    example = _mapping(examples[0]) if isinstance(examples, list) and examples else {}
    return tuple(
        _field(
            str(name),
            joined_schema(sub, root),
            root,
            pointer=f"{pointer}/{_escaped(str(name))}",
            uid=f"{uid}-{index}",
            depth=depth,
            required=name in required,
            example=example.get(name),
            masks_json=masks_json,
            marked=marked,
        )
        for index, (name, sub) in enumerate(properties.items())
        if sub is not False
    )


def _field(
    name: str,
    node: Mapping[str, Any],
    root: object,
    *,
    pointer: str,
    uid: str,
    depth: int,
    required: bool,
    example: object,
    masks_json: bool,
    marked: bool,
) -> ParamField:
    kind, options = _kind(node, root, depth)
    # The mark of an object counts for everything in it.
    marked = marked or marked_secret(node)
    secret = kind in _TYPED and (
        marked or scrub_secret_named_values({name: "x"})[1] or (masks_json and kind == "json")
    )
    description = node.get("description")
    children: tuple[ParamField, ...] = ()
    if kind == "group":
        children = _fields_of(
            node,
            root,
            pointer=pointer,
            uid=uid,
            depth=depth + 1,
            masks_json=masks_json,
            marked=marked,
        )
    placeholder = ""
    if kind == "json":
        placeholder = json.dumps(_sample(node, root, 0), ensure_ascii=False)
    elif not (secret or marked):
        placeholder = _example(node, example)
    return ParamField(
        wire=f"{FIELD_PREFIX}{pointer}",
        uid=uid,
        name=name,
        kind=kind,
        required=required,
        description=description.strip() if isinstance(description, str) else "",
        hint="" if secret or marked else _hint(node),
        placeholder=placeholder,
        secret=secret,
        options=options,
        children=children,
    )


def _kind(
    node: Mapping[str, Any], root: object, depth: int
) -> tuple[str, tuple[tuple[str, str], ...]]:
    """The control for *node*, and the answers when it is a choice."""
    listed = _listed(node)
    if listed:
        return "choice", listed
    if "enum" in node or "const" in node or "anyOf" in node or "oneOf" in node:
        return "json", ()
    types = _types(node)
    if types == {"object"} or (not types and "properties" in node):
        has_fields = bool(_mapping(node.get("properties")))
        return ("group" if has_fields and depth < _MAX_DEPTH - 1 else "json"), ()
    if types == {"array"}:
        items = joined_schema(node.get("items"), root)
        listed = _listed(items)
        if listed:
            return "choices", listed
        item_types = _types(items)
        if item_types == {"string"}:
            return "lines", ()
        return ("integers" if item_types == {"integer"} else "json"), ()
    if types == {"boolean"}:
        return "boolean", (("true", "true"), ("false", "false"))
    if types == {"string"}:
        return "text", ()
    if types == {"integer"}:
        return "integer", ()
    if types and types <= {"integer", "number"}:
        return "number", ()
    if types and types <= {"string", "integer", "number"}:
        return "scalar", ()
    return "json", ()


def field_kind(node: Mapping[str, Any], root: object, depth: int) -> str:
    """The kind of the field that the form shows for *node* at *depth*."""
    return _kind(node, root, depth)[0]


def _types(node: Mapping[str, Any]) -> set[str]:
    raw = node.get("type")
    named = [raw] if isinstance(raw, str) else raw if isinstance(raw, list) else []
    return {name for name in named if isinstance(name, str)} - {"null"}


def _listed(node: Mapping[str, Any]) -> tuple[tuple[str, str], ...]:
    """The answers of an ``enum`` or ``const`` of plain values, else none."""
    values = [node["const"]] if "const" in node else node.get("enum")
    if not isinstance(values, list):
        return ()
    values = [value for value in values if value is not None]
    if not all(isinstance(value, str | int | float) for value in values):
        return ()
    return tuple((json.dumps(v), v if isinstance(v, str) else json.dumps(v)) for v in values)


def marked_secret(node: Mapping[str, Any]) -> bool:
    """The schema itself says that the value is a secret."""
    return node.get("writeOnly") is True or node.get("format") == "password"


def _hint(node: Mapping[str, Any]) -> str:
    parts = []
    low, high = node.get("minimum"), node.get("maximum")
    if low is not None and high is not None:
        parts.append(f"{low} to {high}")
    elif low is not None:
        parts.append(f"at least {low}")
    elif high is not None:
        parts.append(f"at most {high}")
    if node.get("default") is not None:
        parts.append(f"default: {_short(node['default'])}")
    return " · ".join(parts)


def _example(node: Mapping[str, Any], example: object) -> str:
    listed = node.get("examples")
    if isinstance(listed, list) and listed:
        example = listed[0]
    elif node.get("example") is not None:
        example = node["example"]
    return f"e.g. {_short(example)}" if isinstance(example, str | int | float) else ""


def _short(value: object) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    text = " ".join(text.split())
    return text if len(text) <= _MAX_HINT_LENGTH else f"{text[: _MAX_HINT_LENGTH - 1]}…"


def _sample(node: Mapping[str, Any], root: object, depth: int) -> object:
    """A small value with the shape of *node*: the required inputs, or the first three."""
    if depth > _MAX_DEPTH:
        return {}
    listed = _listed(node)
    if listed:
        return json.loads(listed[0][0])
    types = _types(node)
    if "properties" in node or types == {"object"}:
        properties = _mapping(node.get("properties"))
        names = [n for n in _names(node.get("required")) if n in properties]
        return {
            name: _sample(joined_schema(properties[name], root), root, depth + 1)
            for name in (names or list(properties)[:3])
        }
    if types == {"array"}:
        items = node.get("items")
        return [] if items is None else [_sample(joined_schema(items, root), root, depth + 1)]
    if types == {"boolean"}:
        return False
    return 0 if types and types <= {"integer", "number"} else "…"


# --- from the answers to the params ----------------------------------------


def params_from_form(
    fields: Sequence[ParamField], answers: Iterable[tuple[str, str]]
) -> dict[str, Any]:
    """The ``params`` that the *answers* of the form stand for.

    Raises :class:`ParamFormError` with every answer that does not fit, a
    missing required one and one that no field asked for.
    """
    given: dict[str, list[str]] = {}
    for name, value in answers:
        if name.startswith(FIELD_PREFIX):
            given.setdefault(name, []).append(value)
    reader = _Reader(given)
    params = reader.read(fields)
    known = {field.wire for field in _walk(fields) if field.kind != "group"}
    if given.keys() - known:
        reader.problems.append(
            _problem(
                "",
                "This form is out of date: the operation has other parameters now. "
                "Close the window and open the operation again.",
            )
        )
    if reader.problems:
        raise ParamFormError(reader.problems)
    return params


def _walk(fields: Iterable[ParamField]) -> Iterable[ParamField]:
    for field in fields:
        yield field
        yield from _walk(field.children)


class _NotFitError(ValueError):
    """The answer does not fit its field; the text never holds the answer."""


class _Reader:
    """Reads the answers field by field and keeps every problem it meets."""

    def __init__(self, given: Mapping[str, list[str]]) -> None:
        self._given = given
        self.problems: list[dict[str, str]] = []

    def read(self, fields: Sequence[ParamField]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for field in fields:
            if field.kind == "group":
                # The required fields of an optional group count only when the
                # person filled in something of it.
                if field.required or self._touched(field):
                    out[field.name] = self.read(field.children)
                continue
            texts = [text for text in self._given.get(field.wire, []) if text.strip()]
            if not texts:
                if field.required:
                    text = "This parameter is required."
                    if field.kind in ("lines", "integers", "choices"):
                        text += " To send an empty list, use the JSON view."
                    self.problems.append(_problem(field.wire, text))
                continue
            try:
                out[field.name] = _value(field, texts)
            except _NotFitError as exc:
                self.problems.append(_problem(field.wire, str(exc)))
        return out

    def _touched(self, group: ParamField) -> bool:
        return any(text.strip() for f in _walk([group]) for text in self._given.get(f.wire, []))


def _value(field: ParamField, texts: list[str]) -> Any:
    if field.kind == "choices":
        return [_picked(field, text) for text in texts]
    if len(texts) > 1:
        raise _NotFitError("The page sent this parameter twice. Open the operation again.")
    # A browser may send a line break as two characters.
    text = texts[0].replace("\r\n", "\n")
    if field.kind in ("choice", "boolean"):
        return _picked(field, text)
    if field.kind in ("lines", "integers"):
        lines = [line for line in text.split("\n") if line.strip()]
        return lines if field.kind == "lines" else [_whole(line.strip()) for line in lines]
    if field.kind == "integer":
        return _whole(text.strip())
    if field.kind == "number":
        return _number(text.strip())
    if field.kind == "json":
        return _json(text)
    # A line break after the only line comes from pasting. In a longer text
    # (a key, a manifest) every line break counts.
    text = text if "\n" in text.strip("\n") else text.strip("\n")
    if field.kind == "scalar" and len(text) <= _MAX_NUMBER_LENGTH and _WHOLE.fullmatch(text):
        return int(text)
    return text


def _picked(field: ParamField, text: str) -> Any:
    if text not in {wire for wire, _ in field.options}:
        raise _NotFitError("Pick one of the listed values.")
    return json.loads(text)


def _whole(text: str) -> int:
    if len(text) > _MAX_NUMBER_LENGTH or not _WHOLE.fullmatch(text):
        raise _NotFitError("Enter a whole number, such as 10.")
    return int(text)


def _number(text: str) -> int | float:
    if len(text) <= _MAX_NUMBER_LENGTH and _NUMBER.fullmatch(text):
        if _WHOLE.fullmatch(text):
            return int(text)
        if math.isfinite(float(text)):
            return float(text)
    raise _NotFitError("Enter a number, such as 10 or 1.5.")


def _json(text: str) -> Any:
    try:
        return json.loads(text, parse_constant=_no_constant)
    except (ValueError, RecursionError):
        raise _NotFitError("This is not valid JSON.") from None


def _no_constant(name: str) -> Any:
    raise ValueError(name)


# --- problems next to the fields -------------------------------------------


def _problem(wire: str, text: str) -> dict[str, str]:
    return {"field": wire, "name": _dotted(wire), "text": text}


def _dotted(wire: str) -> str:
    parts = wire.removeprefix(FIELD_PREFIX).split("/")[1:]
    return ".".join(part.replace("~1", "/").replace("~0", "~") for part in parts)


def _escaped(name: str) -> str:
    return name.replace("~", "~0").replace("/", "~1")


#: Checks on how the inputs go together; the text of the dispatcher is for agents.
_TOGETHER: Final[frozenset[str]] = frozenset({"anyOf", "oneOf", "allOf", "not"})

#: One name of a path: ``.name``, or ``['a name']`` when it has other characters.
_PATH_STEP: Final[re.Pattern[str]] = re.compile(
    r"""\.([A-Za-z0-9_]+)|\[(?:'((?:[^'\\]|\\.)*)'|"((?:[^"\\]|\\.)*)")\]"""
)


def param_problems(envelope: Mapping[str, Any]) -> list[dict[str, str]]:
    """What the dispatcher found wrong with the params, one entry for each problem.

    ``field`` is the form field, ``name`` its path in words (both empty for the
    whole call) and ``text`` says what to do. The entries of the dispatcher
    hold no value (:func:`~meho_backplane.operations._validate.validate_params`).
    """
    found = _mapping(envelope.get("extras")).get("validation_errors")
    out = []
    for entry in found if isinstance(found, list) else []:
        entry = _mapping(entry)
        path = str(entry.get("path") or "$")
        pointer, at = "", 1
        while step := _PATH_STEP.match(path, at):
            name = step.group(1) or re.sub(r"\\(.)", r"\1", step.group(2) or step.group(3) or "")
            pointer, at = f"{pointer}/{_escaped(name)}", step.end()
        rest = path.removeprefix("$").removeprefix(".")
        if entry.get("validator") in _TOGETHER:
            text = (
                "These parameters do not go together, or one is missing. "
                "The descriptions say which ones the operation needs."
            )
        else:
            expected, remedy = (str(entry.get(k) or "") for k in ("expected", "remediation"))
            text = " — ".join(filter(None, (expected and f"Expected {expected}", remedy)))
        out.append(
            {
                "field": f"{FIELD_PREFIX}{pointer}" if pointer else "",
                "name": _dotted(pointer) if at == len(path) else rest,
                "text": text or "This value is not right.",
            }
        )
    return out
