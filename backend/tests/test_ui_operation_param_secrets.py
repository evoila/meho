# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A secret is hidden wherever the parameter schema of an operation can mark one.

Each case goes through both places that must agree: the field a person types
into (``param_form``) and the preview of the call (``hide_secret_params``).
The routes and the plain cases are in ``test_ui_operation_param_form.py``.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

import pytest

from meho_backplane.db.models import EndpointDescriptor
from meho_backplane.ui.routes.operations.param_form import ParamField, param_form
from meho_backplane.ui.routes.operations.preview_secrets import hide_secret_params

_SECRET = "made-up-secret-5e21"
_HIDDEN = "[REDACTED:param_name]"
_MARKS = [{"writeOnly": True}, {"format": "password"}]
_TEXT = {"type": "string"}


def _object(**properties: Any) -> dict[str, Any]:
    return {"type": "object", "properties": properties}


def _fields(schema: dict[str, Any], op_class: str | None = None) -> dict[str, ParamField]:
    return {field.dotted: field for field in param_form(schema, op_class).flat}


def _preview(schema: Any, params: dict[str, Any], op_id: str = "t.op") -> dict[str, Any]:
    descriptor = EndpointDescriptor(op_id=op_id, source_kind="typed", parameter_schema=schema)
    envelope = {"status": "ok", "redacted_body": params, "plan_note": f"sends {params}"}
    return hide_secret_params(envelope, descriptor, params)


#: Where below one parameter the schema can put the mark, and a value that fits.
_BELOW: dict[str, tuple[Callable[[dict[str, Any]], dict[str, Any]], Any]] = {
    "names with a pattern": (
        lambda code: {"type": "object", "patternProperties": {"^unlock_": code}},
        {"unlock_1": _SECRET},
    ),
    "a pattern nobody can read": (
        lambda code: {"type": "object", "patternProperties": {"(": code}},
        {"a": _SECRET},
    ),
    "free keys": (
        lambda code: {"type": "object", "additionalProperties": code},
        {"a": _SECRET},
    ),
    "a list": (lambda code: {"type": "array", "items": code}, ["a", _SECRET]),
    "the second item of a list": (
        lambda code: {"type": "array", "prefixItems": [_TEXT, code]},
        ["a", _SECRET],
    ),
    "the first item, with a rule for the others": (
        lambda code: {"type": "array", "prefixItems": [code], "items": _TEXT},
        [_SECRET, "a"],
    ),
    "a list of objects": (
        lambda code: {"type": "array", "items": _object(name=_TEXT, code=code)},
        [{"name": "a", "code": _SECRET}],
    ),
    "one shape of anyOf": (lambda code: {"anyOf": [code, {"type": "integer"}]}, _SECRET),
    "one shape of oneOf": (
        lambda code: {"oneOf": [_object(a=_TEXT), _object(b=code)]},
        {"b": _SECRET},
    ),
    "a choice in a choice": (
        lambda code: {"anyOf": [{"type": "integer"}, {"oneOf": [code, {"type": "boolean"}]}]},
        _SECRET,
    ),
    "objects too deep for their own fields": (
        lambda code: _object(a=_object(b=_object(c=_object(d=_object(e=code))))),
        {"a": {"b": {"c": {"d": {"e": _SECRET}}}}},
    ),
    "a schema that refers to itself": (
        lambda code: {"$ref": "#/$defs/node"},
        {"next": {"next": {"next": {"next": {"code": _SECRET}}}}},
    ),
    "two parts with the same pattern": (
        lambda code: {
            "allOf": [{"patternProperties": {"^u": code}}, {"patternProperties": {"^u": _TEXT}}]
        },
        {"u": _SECRET},
    ),
    "a pattern in one part, free keys in the other": (
        lambda code: {
            "allOf": [{"additionalProperties": code}, {"patternProperties": {"^u": _TEXT}}]
        },
        {"u": _SECRET},
    ),
    "two parts with first items": (
        lambda code: {"allOf": [{"prefixItems": [_TEXT, code]}, {"prefixItems": [_TEXT]}]},
        ["a", _SECRET],
    ),
    "a name in one part, free keys in the other": (
        lambda code: {"allOf": [{"additionalProperties": code}, {"properties": {"u": _TEXT}}]},
        {"u": _SECRET},
    ),
}


@pytest.mark.parametrize("mark", _MARKS)
@pytest.mark.parametrize("where", _BELOW)
def test_a_marked_part_of_a_parameter_is_hidden(where: str, mark: dict[str, Any]) -> None:
    make, value = _BELOW[where]
    code = {"type": "string", "default": _SECRET, "examples": [_SECRET], **mark}
    schema = {
        **_object(x={"default": value, "examples": [value], **make(code)}, title=_TEXT),
        "$defs": {"node": _object(code=code, next={"$ref": "#/$defs/node"})},
    }
    form = param_form(schema)
    typed = [f for f in form.flat if f.kind != "group" and f.name != "title"]
    assert typed
    assert any(field.secret for field in typed)
    assert _SECRET not in repr(form)
    assert not _fields(schema)["title"].secret

    shown = _preview(schema, {"x": value, "title": "Hello"})
    assert _SECRET not in repr(shown)
    assert _HIDDEN in repr(shown["redacted_body"]["x"])
    assert shown["redacted_body"]["title"] == "Hello"


@pytest.mark.parametrize("where", [name for name in _BELOW if "refers to itself" not in name])
def test_the_same_shapes_without_a_mark_stay_readable(where: str) -> None:
    make, value = _BELOW[where]
    schema = _object(x=make(_TEXT))
    assert not any(field.secret for field in param_form(schema).flat)
    assert _preview(schema, {"x": value})["redacted_body"] == {"x": value}


def test_a_schema_that_refers_to_itself_without_a_mark_stays_readable() -> None:
    schema = {
        "$defs": {"node": _object(name=_TEXT, next={"$ref": "#/$defs/node"})},
        **_object(x={"$ref": "#/$defs/node"}),
    }
    assert not any(field.secret for field in param_form(schema).flat)


@pytest.mark.parametrize("mark", _MARKS)
@pytest.mark.parametrize("words", [{"items": True}, {"prefixItems": True}])
def test_a_list_of_marked_numbers_is_hidden(mark: dict[str, Any], words: dict[str, Any]) -> None:
    code = {"type": "integer", **mark}
    schema = _object(x={"type": "array", "default": [48213]})
    schema["properties"]["x"].update({w: [code] if w == "prefixItems" else code for w in words})
    field = _fields(schema)["x"]
    assert field.secret
    assert "48213" not in repr(field)
    shown = _preview(schema, {"x": [48213]})
    assert shown["redacted_body"] == {"x": [_HIDDEN]}
    assert "48213" not in repr(shown)


@pytest.mark.parametrize(
    ("inner", "secret"),
    [
        (_object(password=_TEXT), True),
        ({"type": "object", "patternProperties": {"^password$": _TEXT}}, True),
        # These answers are picked, not typed: there is no secret in them.
        (_object(generate_password={"type": "boolean"}), False),
        (_object(password_type={"enum": ["a", "b"]}), False),
    ],
)
def test_a_name_inside_free_json_can_say_it_too(inner: dict[str, Any], secret: bool) -> None:
    assert _fields(_object(x={"type": "array", "items": inner}))["x"].secret is secret


@pytest.mark.parametrize("mark", _MARKS)
def test_the_plain_fields_next_to_a_secret_in_a_group_stay_readable(mark: dict[str, Any]) -> None:
    group = {
        **_object(title={**_TEXT, "default": "Hello"}, code={**_TEXT, **mark}),
        "default": {"title": "Hello", "code": _SECRET},
    }
    schema = _object(body=group)
    fields = _fields(schema)
    assert {name: f.secret for name, f in fields.items()} == {
        "body": False,
        "body.title": False,
        "body.code": True,
    }
    assert fields["body.title"].hint == "default: Hello"
    assert _SECRET not in repr(fields["body"])
    shown = _preview(schema, {"body": {"title": "Hello", "code": _SECRET}})
    assert shown["redacted_body"] == {"body": {"title": "Hello", "code": _HIDDEN}}


#: The root says it in another place than the declared property.
_ROOTS: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
    "anyOf": lambda more: {"anyOf": [more, {"required": ["path"]}]},
    "oneOf": lambda more: {"oneOf": [{"required": ["path"]}, more]},
    "allOf with oneOf": lambda more: {"allOf": [{"oneOf": [more, {"required": ["path"]}]}]},
    "$ref with anyOf": lambda more: {
        "$ref": "#/$defs/choice",
        "$defs": {"choice": {"anyOf": [{"required": ["path"]}, more]}},
    },
}


@pytest.mark.parametrize("mark", _MARKS)
@pytest.mark.parametrize("how", _ROOTS)
@pytest.mark.parametrize("op_id", ["t.op", "vault.kv.put"])
def test_a_choice_at_the_top_can_mark_a_parameter(
    how: str, mark: dict[str, Any], op_id: str
) -> None:
    more = {"properties": {"code": mark, "body": {"properties": {"pin": mark}}}}
    schema = {
        **_object(
            path=_TEXT, code={**_TEXT, "default": _SECRET}, body=_object(pin=_TEXT, name=_TEXT)
        ),
        **_ROOTS[how](more),
    }
    secret = {name for name, field in _fields(schema, "credential_write").items() if field.secret}
    assert secret == {"code", "body.pin"}
    assert _SECRET not in repr(param_form(schema))
    params = {"path": "app/x", "code": _SECRET, "body": {"pin": _SECRET, "name": "n"}}
    shown = _preview(schema, params, op_id)
    assert _SECRET not in repr(shown)
    assert shown["redacted_body"]["path"] == "app/x"
    assert shown["redacted_body"]["code"] == _HIDDEN


@pytest.mark.parametrize("mark", _MARKS)
@pytest.mark.parametrize("word", ["anyOf", "oneOf"])
def test_a_parameter_that_only_a_choice_at_the_top_knows_is_hidden(
    word: str, mark: dict[str, Any]
) -> None:
    schema = {word: [_object(a=_TEXT), _object(code={**_TEXT, **mark}, path=_TEXT)]}
    shown = _preview(schema, {"code": _SECRET, "path": "app/x"})
    assert shown["redacted_body"] == {"code": _HIDDEN, "path": "app/x"}
    assert _SECRET not in repr(shown)


def test_a_secret_write_with_rules_between_its_parameters_hides_only_the_secret() -> None:
    schema = {
        **_object(path=_TEXT, password=_TEXT, count={"type": "integer"}, data={"type": "object"}),
        "anyOf": [{"required": ["password"]}, {"required": ["data"]}],
    }
    params = {"path": "app/x", "password": _SECRET, "count": 3, "data": {"note": _SECRET}}
    shown = _preview(schema, {**params, "unknown": _SECRET}, "vault.kv.put")
    assert shown["redacted_body"] == {
        "path": "app/x",
        "password": _HIDDEN,
        "count": 3,
        "data": _HIDDEN,
        "unknown": _HIDDEN,
    }
    assert {n for n, f in _fields(schema, "credential_write").items() if f.secret} == {
        "password",
        "data",
    }


@pytest.mark.parametrize("mark", _MARKS)
@pytest.mark.parametrize("how", ["root", "allOf", "anyOf"])
def test_a_mark_on_all_the_parameters_hides_each_of_them(how: str, mark: dict[str, Any]) -> None:
    schema = _object(a={**_TEXT, "default": _SECRET}, on={"type": "boolean"}, none=_TEXT)
    schema |= mark if how == "root" else {how: [mark, {"required": ["a"]}]}
    fields = _fields(schema)
    assert fields["a"].secret
    assert _SECRET not in repr(fields)
    shown = _preview(schema, {"a": _SECRET, "on": True, "none": None})
    assert shown["redacted_body"] == {"a": _HIDDEN, "on": _HIDDEN, "none": None}
    assert _SECRET not in repr(shown)


@pytest.mark.parametrize("mark", _MARKS)
def test_a_pattern_marks_a_declared_parameter_and_no_other(mark: dict[str, Any]) -> None:
    schema = {**_object(code=_TEXT, title=_TEXT), "patternProperties": {"^co": mark}}
    assert [field.secret for field in param_form(schema).fields] == [True, False]
    shown = _preview(schema, {"code": _SECRET, "title": "Hello"})
    assert shown["redacted_body"] == {"code": _HIDDEN, "title": "Hello"}


def test_an_empty_value_in_a_secret_does_not_hide_the_word_none() -> None:
    schema = _object(x={"type": "object", "writeOnly": True}, y=_TEXT)
    params = {"x": {"a": None, "b": [None, _SECRET]}, "y": "None of them"}
    descriptor = EndpointDescriptor(op_id="t.op", source_kind="typed", parameter_schema=schema)
    envelope = {"status": "ok", "redacted_body": params, "plan_note": "None is changed"}
    shown = hide_secret_params(envelope, descriptor, params)
    assert shown["redacted_body"] == {"x": _HIDDEN, "y": "None of them"}
    assert shown["plan_note"] == "None is changed"


@pytest.mark.parametrize("mark", _MARKS)
def test_many_parts_in_parts_do_not_lose_the_mark(mark: dict[str, Any]) -> None:
    """Each round of joining made the schema of ``code`` one level deeper."""
    schema: dict[str, Any] = {"properties": {"code": {**_TEXT, "default": _SECRET, **mark}}}
    for length in range(6):
        schema = {"allOf": [schema, {"properties": {"code": {"minLength": length}}}]}
    # The same again, one object further down.
    schema = _object(body=schema)
    for length in range(6):
        more = {"properties": {"body": {"properties": {"code": {"maxLength": 99 - length}}}}}
        schema = {"allOf": [schema, more]}
    field = _fields(schema)["body.code"]
    assert (field.kind, field.secret) == ("text", True)
    assert _SECRET not in repr(field)
    shown = _preview(schema, {"body": {"code": _SECRET}})
    assert shown["redacted_body"] == {"body": {"code": _HIDDEN}}


def test_a_field_too_big_to_look_through_counts_as_a_secret() -> None:
    shapes = [_object(**{f"n{index}": _TEXT}) for index in range(600)]
    assert _fields(_object(x={"anyOf": shapes}))["x"].secret
    assert not _fields(_object(x={"anyOf": shapes[:100]}))["x"].secret


@pytest.mark.parametrize(
    "broken",
    [
        {"patternProperties": ["a"]},
        {"prefixItems": {"a": 1}},
        {"prefixItems": [None, 7]},
        {"anyOf": 7, "items": [1]},
        {"patternProperties": {"a": None}, "additionalProperties": 7},
    ],
)
def test_a_broken_schema_gives_no_error(broken: dict[str, Any]) -> None:
    for schema in (broken, _object(x=broken), {"allOf": [broken, _object(x=broken)]}):
        param_form(schema)
        params = {"x": ["a", None, {"a": 1}], "a": {"b": 1}}
        assert not re.search("REDACTED", repr(_preview(schema, params)))
