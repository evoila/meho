# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Unit tests for the safe ``validation_errors`` entries (#3669)."""

from __future__ import annotations

import json
from typing import Any

import pytest

from meho_backplane.input_refusal import KEY_MARK
from meho_backplane.operations._param_errors import schema_path
from meho_backplane.operations._validate import validate_params

_SECRET = "eyJtoken" + "$value!123" + "abcdef"
_BAD = "Bearer " + _SECRET


@pytest.mark.parametrize(
    ("prop_schema", "value", "validator", "expected"),
    [
        ({"type": "integer"}, _BAD, "type", "type: integer"),
        ({"type": ["integer", "null"]}, _BAD, "type", "type: integer or null"),
        ({"enum": ["a", "b"]}, _BAD, "enum", 'one of: "a", "b"'),
        ({"const": "on"}, _BAD, "const", 'exactly: "on"'),
        ({"pattern": "^x$"}, _BAD, "pattern", 'string matching pattern "^x$"'),
        ({"maxLength": 3}, _BAD, "maxLength", "string with at most this many characters: 3"),
        ({"minLength": 99}, _BAD, "minLength", "string with at least this many characters: 99"),
        ({"minimum": 1}, 0, "minimum", "number >= 1"),
        ({"exclusiveMaximum": 5}, 5, "exclusiveMaximum", "number < 5"),
        ({"maxItems": 1}, [_BAD, _BAD], "maxItems", "list with at most this many items: 1"),
        ({"uniqueItems": True}, [_BAD, _BAD], "uniqueItems", "list without duplicate items"),
        (
            {"oneOf": [{"type": "integer"}, {"type": "boolean"}]},
            _BAD,
            "oneOf",
            "value matching exactly one of the allowed shapes",
        ),
    ],
)
def test_entry_names_expected_shape_without_the_value(
    prop_schema: dict[str, Any], value: Any, validator: str, expected: str
) -> None:
    schema = {"type": "object", "properties": {"field": prop_schema}}
    errors = validate_params(schema, {"field": value})
    assert len(errors) == 1
    entry = errors[0]
    assert entry["path"] == "$.field"
    assert entry["validator"] == validator
    assert entry["expected"] == expected
    assert entry["remediation"]
    assert _SECRET not in json.dumps(errors)


def test_enum_listing_is_bounded() -> None:
    schema = {"type": "object", "properties": {"f": {"enum": list(range(25))}}}
    (entry,) = validate_params(schema, {"f": "nope"})
    assert entry["expected"] == "one of: 0, 1, 2, 3, 4, 5, 6, 7, 8, 9 (+15 more)"


def test_required_names_only_the_missing_property() -> None:
    schema = {"type": "object", "required": ["path", "mount"]}
    (entry,) = validate_params(schema, {"path": _BAD})
    assert entry == {
        "path": "$",
        "validator": "required",
        "expected": 'required property missing: "mount"',
        "remediation": "add the missing property to params",
    }


@pytest.mark.parametrize(
    ("branches", "sent", "names"),
    [
        ([["data"], ["string_data"]], {}, '"data", "string_data"'),
        ([["id"], ["name", "zone"]], {}, '"id", "name" and "zone"'),
        ([["id"], ["name", "zone"]], {"name": _BAD}, '"id", "zone"'),
    ],
)
def test_any_of_names_the_missing_properties(
    branches: list[list[str]], sent: dict[str, Any], names: str
) -> None:
    schema = {"type": "object", "anyOf": [{"required": names} for names in branches]}
    (entry,) = validate_params(schema, sent)
    assert entry == {
        "path": "$",
        "validator": "anyOf",
        "expected": f"required property missing, add at least one of: {names}",
        "remediation": f"add at least one of the missing properties: {names}",
    }


def test_any_of_never_names_a_key_the_caller_sent() -> None:
    schema = {"type": "object", "anyOf": [{"required": ["id"]}, {"required": ["name"]}]}
    (entry,) = validate_params(schema, {_BAD: _BAD})
    assert _SECRET not in json.dumps(entry)


def test_any_of_counts_an_empty_property_as_missing() -> None:
    blank = {"type": ["string", "null"], "pattern": r"^\s*$"}
    filled = {"required": ["group"], "not": {"properties": {"group": blank}}}
    schema = {"type": "object", "anyOf": [{"required": ["query"]}, filled]}
    for empty in (None, "", "  ", "\t\n"):
        (entry,) = validate_params(schema, {"group": empty})
        assert entry["expected"].endswith('add at least one of: "query", "group"')


def test_any_of_with_a_filled_branch_never_blames_the_other_branch() -> None:
    """``group`` was sent and has a bad value: "add query" would be the wrong advice."""
    group = {"required": ["group"], "properties": {"group": {"pattern": "^[a-z]+$"}}}
    schema = {"type": "object", "anyOf": [{"required": ["query"]}, group]}
    for branches in (schema["anyOf"], schema["anyOf"][::-1]):
        (entry,) = validate_params({**schema, "anyOf": branches}, {"group": _BAD})
        assert entry["validator"] == "anyOf"
        assert entry["expected"] == "value matching at least one of the allowed shapes"
        assert "query" not in json.dumps(entry)
        assert _SECRET not in json.dumps(entry)


@pytest.mark.parametrize(
    ("any_of", "value"),
    [
        ([{"required": ["id"]}, {"minProperties": 3}], {}),
        ([{"required": ["id"]}, False], {}),
        ([{"type": "integer"}, {"type": "boolean"}], _BAD),
        ([{"type": "object", "required": ["id"]}], _BAD),
    ],
    ids=["other-keyword", "false-branch", "types", "not-an-object"],
)
def test_any_of_stays_general_when_names_would_mislead(any_of: list[Any], value: Any) -> None:
    schema = {"type": "object", "properties": {"f": {"anyOf": any_of}}}
    (entry,) = validate_params(schema, {"f": value})
    assert entry["expected"] == "value matching at least one of the allowed shapes"
    assert "search_operations" in entry["remediation"]
    assert _SECRET not in json.dumps(entry)


def test_any_of_listing_is_bounded() -> None:
    schema = {"type": "object", "anyOf": [{"required": [f"p{i}"]} for i in range(25)]}
    (entry,) = validate_params(schema, {})
    assert entry["expected"].endswith("(+15 more)")


def test_additional_properties_marks_the_key_and_names_declared_params() -> None:
    schema = {
        "type": "object",
        "properties": {"path": {"type": "string"}},
        "additionalProperties": False,
    }
    (entry,) = validate_params(schema, {"path": "a", "pth": _BAD})
    assert entry["expected"] == "undeclared property: <key> (not in the op's declared params)"
    assert entry["remediation"] == 'remove the undeclared property; declared params are: "path"'
    assert _SECRET not in json.dumps(entry)


def test_undeclared_key_that_looks_like_a_secret_is_the_mark() -> None:
    schema = {"type": "object", "properties": {}, "additionalProperties": False}
    (entry,) = validate_params(schema, {_BAD: 1})
    assert _SECRET not in json.dumps(entry)
    assert entry["expected"].startswith("undeclared property: <key> (")


def test_path_under_a_dynamic_key_holds_the_mark() -> None:
    schema = {"type": "object", "additionalProperties": {"type": "integer"}}
    (entry,) = validate_params(schema, {_BAD: "not an int"})
    assert _SECRET not in json.dumps(entry)
    assert entry["path"] == "$.<key>"


def test_path_under_a_nested_dynamic_key_holds_the_mark() -> None:
    tags = {"type": "object", "patternProperties": {".*": {"type": "integer"}}}
    schema = {"type": "object", "properties": {"tags": tags}}
    (entry,) = validate_params(schema, {"tags": {_BAD: "not an int"}})
    assert _SECRET not in json.dumps(entry)
    assert entry["path"] == "$.tags.<key>"


_CREDENTIAL = "examplecredential123456"


@pytest.mark.parametrize(
    "key",
    [
        f'password="{_CREDENTIAL}"',
        f"password='{_CREDENTIAL}'",
        f"password=\n{_CREDENTIAL}",
        f"password=\t{_CREDENTIAL}",
        f"password=\\{_CREDENTIAL}",
    ],
    ids=["double-quoted", "single-quoted", "newline", "tab", "backslash"],
)
def test_quoted_or_escaped_credential_key_is_not_in_expected(key: str) -> None:
    schema = {"type": "object", "properties": {}, "additionalProperties": False}
    (entry,) = validate_params(schema, {key: 1})
    assert _CREDENTIAL not in json.dumps(entry)
    assert entry["expected"].startswith("undeclared property: <key> (")


@pytest.mark.parametrize(
    "key",
    [
        f'password="{_CREDENTIAL}"',
        f"password='{_CREDENTIAL}'",
        f"password=\n{_CREDENTIAL}",
        f"password=\t{_CREDENTIAL}",
        f"password=\\{_CREDENTIAL}",
    ],
    ids=["double-quoted", "single-quoted", "newline", "tab", "backslash"],
)
def test_quoted_or_escaped_credential_key_is_not_in_the_path(key: str) -> None:
    schema = {"type": "object", "additionalProperties": {"type": "integer"}}
    (entry,) = validate_params(schema, {key: "not an int"})
    assert _CREDENTIAL not in json.dumps(entry)
    assert entry["path"] == "$.<key>"


def test_path_keeps_the_json_path_shape() -> None:
    inner = {"type": "object", "properties": {"it's": {"type": "integer"}}}
    schema = {"type": "object", "properties": {"tags": {"type": "array", "items": inner}}}
    (entry,) = validate_params(schema, {"tags": [{"a": 1}, {"it's": "x"}]})
    assert entry["path"] == "$.tags[1]['it\\'s']"


def test_path_under_an_oversized_key_is_capped() -> None:
    schema = {"type": "object", "properties": {"k" * 10_000: {"type": "integer"}}}
    (entry,) = validate_params(schema, {"k" * 10_000: "not an int"})
    assert entry["path"] == "$['" + "k" * 39 + "…']"


def test_dependent_required_names_the_missing_partner() -> None:
    schema = {"type": "object", "dependentRequired": {"user": ["password"]}}
    (entry,) = validate_params(schema, {"user": "u"})
    assert entry["expected"] == 'properties required together: user needs "password"'


def test_unknown_keyword_falls_back_to_schema_hint() -> None:
    schema = {"type": "object", "properties": {"f": {"contains": {"type": "integer"}}}}
    (entry,) = validate_params(schema, {"f": [_BAD]})
    assert entry["validator"] == "contains"
    assert entry["expected"] == "value that satisfies the schema keyword 'contains'"
    assert "search_operations" in entry["remediation"]
    assert _SECRET not in json.dumps(entry)


def test_pattern_hint_carries_the_field_description_not_the_value() -> None:
    description = "Switch moid, like 'dvs-31'. Not the name. Read the id with some.read.op."
    schema = {
        "type": "object",
        "properties": {
            "dvs": {"type": "string", "pattern": "^dvs-[0-9]+$", "description": description}
        },
    }
    (entry,) = validate_params(schema, {"dvs": _BAD})
    assert entry["validator"] == "pattern"
    assert entry["remediation"] == (
        "change the value so it matches the pattern. Field: " + description
    )
    assert _SECRET not in json.dumps(entry)


def test_pattern_hint_without_description_stays_fixed() -> None:
    schema = {"type": "object", "properties": {"f": {"type": "string", "pattern": "^x$"}}}
    (entry,) = validate_params(schema, {"f": _BAD})
    assert entry["remediation"] == "change the value so it matches the pattern"


# ------------------------------------ one rule: only a declared name keeps its text

_INT = {"type": "integer"}


@pytest.mark.parametrize(
    ("schema", "params", "path"),
    [
        ({"properties": {"count": _INT}}, {"count": "x"}, "$.count"),
        (
            {"properties": {"spec": {"properties": {"size": _INT}}}},
            {"spec": {"size": "x"}},
            "$.spec.size",
        ),
        ({"allOf": [{"properties": {"count": _INT}}]}, {"count": "x"}, "$.count"),
        (
            {"$ref": "#/$defs/a~1b", "$defs": {"a/b": {"properties": {"count": _INT}}}},
            {"count": "x"},
            "$.count",
        ),
        (
            {"properties": {"list": {"prefixItems": [{"properties": {"n": _INT}}]}}},
            {"list": [{"n": "x"}]},
            "$.list[0].n",
        ),
        (
            {"properties": {"env": {"additionalProperties": {"properties": {"ref": _INT}}}}},
            {"env": {_BAD: {"ref": "x"}}},
            "$.env.<key>.ref",
        ),
        (
            # The name is declared, but at another spot.
            {"properties": {"name": {}, "labels": {"additionalProperties": _INT}}},
            {"labels": {"name": "x"}},
            "$.labels.<key>",
        ),
        (
            # A property that has the name of a schema word is a plain name.
            {"properties": {"properties": {"additionalProperties": _INT}}},
            {"properties": {"items": "x"}},
            "$.properties.<key>",
        ),
        ({"propertyNames": {"maxLength": 3}}, {_BAD: 1}, "$"),
    ],
    ids=[
        "top-level",
        "nested",
        "all-of",
        "ref",
        "list-item",
        "declared-below-a-sent-key",
        "declared-at-another-spot",
        "named-like-a-schema-word",
        "rule-for-the-key-itself",
    ],
)
def test_a_key_keeps_its_name_only_where_the_schema_declares_it(
    schema: dict[str, Any], params: dict[str, Any], path: str
) -> None:
    (entry,) = validate_params(schema, params)
    assert entry["path"] == path
    assert _SECRET not in json.dumps(entry)


def test_the_mark_does_not_depend_on_the_order_of_the_keys() -> None:
    """The database can store the keys of a map in another order than they were sent."""
    schema = {"properties": {"labels": {"additionalProperties": {"type": "string"}}}}
    sent = validate_params(schema, {"labels": {"z": 7, "a": "ok"}})
    stored = validate_params(schema, {"labels": {"a": "ok", "z": 7}})
    assert sent == stored
    assert sent[0]["path"] == "$.labels.<key>"


def test_each_undeclared_key_has_its_own_mark_and_the_list_is_bounded() -> None:
    schema = {"additionalProperties": False}
    (two,) = validate_params(schema, {"a": 1, "b": 2})
    (many,) = validate_params(schema, {f"k{n}": n for n in range(12)})
    assert "undeclared property: <key>, <key> (" in two["expected"]
    assert "<key> (+2 more) (" in many["expected"]


@pytest.mark.parametrize(
    "schema",
    [
        None,
        {},
        [],
        "text",
        {"properties": None},
        {"properties": ["name"]},
        {"allOf": "text", "anyOf": None, "dependentSchemas": []},
        {"$ref": "#/$defs/none"},
        {"$ref": "https://example.com/schema.json"},
        {"$ref": "#name", "$defs": {"a": {"$anchor": "name"}}},
        {"$ref": 7},
        {"$ref": "#"},
    ],
)
def test_a_schema_the_walk_cannot_read_declares_nothing(schema: object) -> None:
    assert schema_path(["name", 0, ""], schema) == f"$.{KEY_MARK}[0].{KEY_MARK}"


def test_a_schema_that_refers_to_itself_is_walked_to_the_end() -> None:
    node: dict[str, Any] = {"properties": {"child": {"$ref": "#/$defs/node"}, "size": _INT}}
    schema = {"$ref": "#/$defs/node", "$defs": {"node": node}}
    (entry,) = validate_params(schema, {"child": {"child": {"size": "x"}}})
    assert entry["path"] == "$.child.child.size"
