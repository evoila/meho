# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The run form built from the parameter schema of an operation.

First the two directions on their own: schema to fields, answers to params.
Then the routes: what a Run sends, what a wrong answer says, that no answer
repeats a typed secret, and that a second tenant's operation stays unknown.
``tests/browser/activity_hub_browser.py`` drives the form in a real browser.
"""

from __future__ import annotations

import asyncio
import html
import re
import uuid
from collections.abc import Callable
from typing import Any

import pytest
from sqlalchemy import select

from meho_backplane.auth.jwt import clear_jwks_cache
from meho_backplane.auth.operator import TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AuditLog, EndpointDescriptor
from meho_backplane.operations._validate import validate_params
from meho_backplane.ui.routes.operations.param_form import (
    ParamField,
    ParamFormError,
    param_form,
    param_problems,
    params_from_form,
)
from meho_backplane.ui.routes.operations.preview_secrets import hide_secret_params
from tests.test_ui_operations import (  # noqa: F401 -- the fixtures apply by import
    _OP_OPERATOR,
    _TENANT_A,
    _TENANT_B,
    _bff_env,
    _client_with_role,
    _client_with_role_and_csrf,
    _csrf_headers,
    _patch_call_operation,
    _register_recording_gh_connector,
    _seed_gh_target,
    _seed_ingested_op,
    _seed_tenant,
    _wait_for_the_answer,
)

_SECRET = "made-up-secret-5e21"
_OP = "POST:/repos/{owner}/{repo}/issues"

_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["owner", "repo", "body"],
    "properties": {
        "owner": {"type": "string", "x-meho-param-loc": "path"},
        "repo": {"type": "string", "x-meho-param-loc": "path"},
        "body": {
            "type": "object",
            "x-meho-param-loc": "body",
            "required": ["title"],
            "properties": {
                "title": {"type": "string", "description": "Shown in the list"},
                "count": {"type": "integer", "minimum": 1, "maximum": 9, "default": 3},
                "ratio": {"type": "number"},
                "open": {"type": "boolean"},
                "level": {"type": "string", "enum": ["low", "high"]},
                "labels": {"type": "array", "items": {"type": "string"}},
                "password": {"type": "string"},
                "extra": {"type": "object"},
            },
        },
    },
}
_MINIMAL = {"p:/owner": "evoila", "p:/repo": "meho", "p:/body/title": "Hello"}


def _one(schema: dict[str, Any], name: str = "x", *, required: bool = False) -> ParamField:
    root = {"type": "object", "properties": {name: schema}, "required": [name] * required}
    return param_form(root).fields[0]


def _read(schema: dict[str, Any], *texts: str, required: bool = False) -> dict[str, Any]:
    field = _one(schema, required=required)
    return params_from_form([field], [(field.wire, text) for text in texts])


# --- schema to fields -------------------------------------------------------


@pytest.mark.parametrize(
    ("schema", "kind"),
    [
        ({"type": "string"}, "text"),
        ({"type": ["string", "null"]}, "text"),
        ({"type": "integer"}, "integer"),
        ({"type": "number"}, "number"),
        ({"type": ["integer", "number"]}, "number"),
        ({"type": ["string", "integer"]}, "scalar"),
        ({"type": "boolean"}, "boolean"),
        ({"enum": ["a", 1, None]}, "choice"),
        ({"const": "a"}, "choice"),
        ({"type": "array", "items": {"type": "string"}}, "lines"),
        ({"type": "array", "items": {"type": "integer"}}, "integers"),
        ({"type": "array", "items": {"enum": ["a", "b"]}}, "choices"),
        ({"type": "array", "items": {"type": "object"}}, "json"),
        ({"type": "array"}, "json"),
        ({"type": "object"}, "json"),
        ({"type": "object", "properties": {"a": {}}}, "group"),
        ({"anyOf": [{"type": "integer"}, {"type": "null"}]}, "integer"),
        ({"anyOf": [{"type": "integer"}, {"type": "string"}]}, "json"),
        ({"allOf": [{"type": "string"}, {"minLength": 2}]}, "text"),
        # Schemas that say nothing or are broken still get a field.
        ({}, "json"),
        ({"type": 7}, "json"),
        ({"enum": []}, "json"),
        ({"enum": [{"a": 1}]}, "json"),
        ({"$ref": "#/nowhere"}, "json"),
        ({"$ref": "https://example.test/schema"}, "json"),
        ({"type": "object", "properties": ["a"]}, "json"),
    ],
)
def test_each_shape_gets_its_control(schema: dict[str, Any], kind: str) -> None:
    assert _one(schema).kind == kind


@pytest.mark.parametrize("schema", [None, [], "x", {}, {"type": "object"}, {"properties": None}])
def test_a_schema_without_inputs_leaves_only_the_json_view(schema: object) -> None:
    form = param_form(schema)
    assert (form.fields, form.drawable) == ((), False)


def test_an_operation_that_takes_nothing_needs_no_json() -> None:
    form = param_form({"type": "object", "additionalProperties": False})
    assert (form.fields, form.drawable) == ((), True)


def test_a_schema_that_refers_to_itself_ends_in_a_json_field() -> None:
    node = {"type": "object", "properties": {"next": {"$ref": "#/$defs/node"}}}
    schema = {"$defs": {"node": node}, "properties": {"a": {"$ref": "#/$defs/node"}}}
    kinds = [(f.dotted, f.kind) for f in param_form(schema).flat]
    assert kinds == [("a", "group"), ("a.next", "group"), ("a.next.next", "json")]
    for loop in ({"$ref": "#"}, {"allOf": [{"$ref": "#"}]}, {"anyOf": [{"$ref": "#"}]}):
        assert param_form(loop).fields == ()


def test_parts_of_a_schema_are_joined() -> None:
    schema = {
        "$defs": {"base": {"properties": {"a": {"type": "string"}}, "required": ["a"]}},
        "allOf": [{"$ref": "#/$defs/base"}, {"properties": {"b": {"type": "integer"}}}],
    }
    fields = param_form(schema).fields
    assert [(f.name, f.kind, f.required) for f in fields] == [
        ("a", "text", True),
        ("b", "integer", False),
    ]


_PASSWORD_MARKS = [{"writeOnly": True}, {"format": "password"}]

#: Two parts of a schema that describe the same input ``code``. The first one
#: says that it is a secret.
_OVERLAPS: dict[str, Callable[[Any, Any], dict[str, Any]]] = {
    "allOf": lambda one, two: {"allOf": [one, two]},
    "allOf, other order": lambda one, two: {"allOf": [two, one]},
    "allOf beside properties": lambda one, two: {"allOf": [one], **two},
    "allOf in allOf": lambda one, two: {"allOf": [{"allOf": [one, {}]}, {"allOf": [two]}]},
    "$ref beside properties": lambda one, two: {"$ref": "#/$defs/one", **two},
    "$ref beside allOf": lambda one, two: {"$ref": "#/$defs/all", "allOf": [two]},
    "lone anyOf": lambda one, two: {"anyOf": [one, {"type": "null"}], **two},
}


def _overlap(how: str, mark: dict[str, Any], more: dict[str, Any]) -> dict[str, Any]:
    """An object whose ``code`` is marked in one part, and gets *more* in another."""
    one = {"properties": {"code": {"type": "string", "default": _SECRET, **mark}}}
    two = {"properties": {"code": more}}
    defs = {"one": one, "all": {"allOf": [one]}}
    return {"type": "object", "$defs": defs, **_OVERLAPS[how](one, two)}


@pytest.mark.parametrize("mark", _PASSWORD_MARKS)
@pytest.mark.parametrize("how", _OVERLAPS)
@pytest.mark.parametrize(
    "more",
    [
        {"type": "string", "minLength": 4},
        {"writeOnly": False, "format": "uuid"},
        {"description": "x"},
        {},
        True,
    ],
)
def test_a_secret_stays_one_when_two_parts_describe_it(
    how: str, mark: dict[str, Any], more: Any
) -> None:
    (field,) = param_form(_overlap(how, mark, more)).fields
    assert (field.name, field.kind, field.secret) == ("code", "text", True)
    assert _SECRET not in repr(field)


def test_parts_that_describe_the_same_input_keep_all_they_say() -> None:
    one = {"type": "integer", "minimum": 3, "maximum": 9, "description": "How many"}
    parts = [
        {"properties": {"n": one, "in": {"properties": {"a": {}}}, "off": {}}, "required": ["n"]},
        {"properties": {"n": {"minimum": 1, "maximum": 5}, "in": {"properties": {"b": {}}}}},
        {"properties": {"off": False}},
    ]
    count, inner = param_form({"allOf": parts}).fields
    assert (count.kind, count.required) == ("integer", True)
    assert (count.hint, count.description) == ("3 to 5", "How many")
    assert [child.name for child in inner.children] == ["a", "b"]


@pytest.mark.parametrize(
    ("name", "schema", "secret"),
    [
        ("password", {"type": "string"}, True),
        ("client_secret", {"type": "string"}, True),
        # Nothing in this name says it: only the mark of the schema does.
        ("unlock_code", {"type": "string", "format": "password"}, True),
        ("unlock_code", {"type": "string", "writeOnly": True}, True),
        ("unlock_code", {"type": "integer", "writeOnly": True}, True),
        ("unlock_code", {"type": "string"}, False),
        ("name", {"type": "string"}, False),
    ],
)
def test_a_secret_is_known_by_its_name_or_its_mark(
    name: str, schema: dict[str, Any], secret: bool
) -> None:
    field = _one({**schema, "default": _SECRET, "examples": [_SECRET]}, name)
    assert field.secret is secret
    assert (_SECRET in repr(field)) is not secret


@pytest.mark.parametrize(
    ("name", "schema"),
    [
        ("generate_password", {"type": "boolean"}),
        ("password_type", {"enum": ["a", "b"]}),
        ("password_types", {"type": "array", "items": {"enum": ["a", "b"]}}),
        ("password_policy", {"type": "object", "properties": {"rounds": {"type": "integer"}}}),
    ],
)
def test_a_field_that_takes_no_typed_value_is_not_called_a_secret(
    name: str, schema: dict[str, Any]
) -> None:
    field = _one(schema, name)
    assert not field.secret
    assert "secret" not in field.type_label
    assert [child.secret for child in field.children] == [False] * len(field.children)


def test_the_mark_of_an_object_counts_for_the_fields_in_it() -> None:
    inner = {"code": {"type": "string", "default": _SECRET}, "on": {"type": "boolean"}}
    field = _one({"type": "object", "writeOnly": True, "properties": inner}, "unlock")
    assert [(child.name, child.secret) for child in field.children] == [
        ("code", True),
        ("on", False),
    ]
    assert _SECRET not in repr(field)


def test_the_free_data_of_a_secret_write_is_hidden_too() -> None:
    schema = {"properties": {"path": {"type": "string"}, "data": {"type": "object"}}}
    assert [f.secret for f in param_form(schema, "credential_write").fields] == [False, True]
    assert [f.secret for f in param_form(schema).fields] == [False, False]


def test_a_long_form_folds_its_optional_fields() -> None:
    names = [f"n{i}" for i in range(6)]
    schema = {"properties": {n: {"type": "string"} for n in names}, "required": ["n4"]}
    form = param_form(schema)
    assert [f.name for f in form.first] == ["n4"]
    assert [f.name for f in form.folded] == ["n0", "n1", "n2", "n3", "n5"]
    short = param_form({"properties": {"a": {}, "b": {}}})
    assert (len(short.first), short.folded) == (2, ())


# --- answers to params ------------------------------------------------------


@pytest.mark.parametrize(
    ("schema", "texts", "value"),
    [
        ({"type": "string"}, ["12"], "12"),
        ({"type": "string"}, [" a "], " a "),
        ({"type": "string"}, ["pasted\r\n"], "pasted"),
        ({"type": "string"}, ["BEGIN\r\nabc\r\nEND\r\n"], "BEGIN\nabc\nEND\n"),
        ({"type": "integer"}, [" -4 "], -4),
        ({"type": "number"}, ["5"], 5),
        ({"type": "number"}, ["2.5e1"], 25.0),
        ({"type": ["string", "integer"]}, ["5"], 5),
        ({"type": ["string", "integer"]}, ["25%"], "25%"),
        ({"type": ["string", "integer"]}, ["007"], "007"),
        ({"type": "boolean"}, ["false"], False),
        ({"enum": ["1", 1]}, ["1"], 1),
        ({"enum": ["1", 1]}, ['"1"'], "1"),
        ({"type": "array", "items": {"type": "string"}}, ["a b\r\n\r\nc"], ["a b", "c"]),
        ({"type": "array", "items": {"type": "integer"}}, ["1\n2"], [1, 2]),
        ({"type": "array", "items": {"enum": ["a", "b"]}}, ['"a"', '"b"'], ["a", "b"]),
        ({"type": "object"}, ['{"a": [1]}'], {"a": [1]}),
    ],
)
def test_an_answer_gets_the_type_of_the_schema(
    schema: dict[str, Any], texts: list[str], value: Any
) -> None:
    got = _read(schema, *texts)
    assert got == {"x": value}
    assert type(got["x"]) is type(value)


@pytest.mark.parametrize(
    ("schema", "text"),
    [
        ({"type": "integer"}, "1.5"),
        ({"type": "integer"}, "1_000"),
        ({"type": "integer"}, "٣"),
        ({"type": "integer"}, "9" * 5000),
        ({"type": "number"}, "nan"),
        ({"type": "number"}, "1e999"),
        ({"type": "number"}, "1,5"),
        ({"type": "boolean"}, "True"),
        ({"enum": [1]}, "true"),
        ({"enum": ["a"]}, "a"),
        ({"type": "array", "items": {"type": "integer"}}, "1\ntwo"),
        ({"type": "array", "items": {"enum": ["a"]}}, '"c"'),
        ({"type": "object"}, "{"),
        ({"type": "object"}, '{"a": NaN}'),
        ({"type": "object"}, "[" * 60_000),
    ],
)
def test_an_answer_that_does_not_fit_stops_the_call(schema: dict[str, Any], text: str) -> None:
    with pytest.raises(ParamFormError) as refused:
        _read(schema, text)
    (problem,) = refused.value.problems
    assert problem["field"] == "p:/x"
    assert len(text) < 3 or text not in problem["text"] + str(refused.value)


@pytest.mark.parametrize("text", ["", "  ", "\r\n"])
def test_a_blank_answer_is_left_out_or_asked_for(text: str) -> None:
    schema = {"type": "string", "default": "d"}
    assert _read(schema, text) == {}
    with pytest.raises(ParamFormError, match="did not send"):
        _read(schema, text, required=True)


def test_an_optional_group_counts_only_when_something_in_it_is_filled_in() -> None:
    inner = {"properties": {"a": {"type": "string"}, "b": {"type": "string"}}, "required": ["a"]}
    schema = {"type": "object", "properties": {"g": {"type": "object", **inner}}}
    fields = param_form(schema).fields
    assert params_from_form(fields, [("p:/g/a", ""), ("p:/g/b", "")]) == {}
    assert params_from_form(fields, [("p:/g/a", "1")]) == {"g": {"a": "1"}}
    with pytest.raises(ParamFormError) as refused:
        params_from_form(fields, [("p:/g/b", "1")])
    assert [p["name"] for p in refused.value.problems] == ["g.a"]


def test_a_field_that_nobody_asked_for_stops_the_call() -> None:
    fields = param_form(_SCHEMA).fields
    for name in ("p:/gone", "p:/body", "p:"):
        with pytest.raises(ParamFormError) as refused:
            params_from_form(fields, [*_MINIMAL.items(), (name, _SECRET)])
        assert "out of date" in refused.value.problems[0]["text"]
        assert _SECRET not in str(refused.value.problems)
    with pytest.raises(ParamFormError, match="did not send"):
        params_from_form(fields, [*_MINIMAL.items(), ("p:/owner", "twice")])


def test_names_with_special_characters_come_back_as_they_are() -> None:
    names = ["a/b", "c~d", "filter[name]", "with space", "ü"]
    fields = param_form({"properties": {n: {"type": "string"} for n in names}}).fields
    assert params_from_form(fields, [(f.wire, "v") for f in fields]) == dict.fromkeys(names, "v")
    assert all(f.uid.replace("-", "").isalnum() for f in fields)


def test_the_problems_of_the_dispatcher_point_at_the_fields() -> None:
    params = {"owner": "a", "body": {"title": "t", "count": 99, "password": 5}}
    envelope = {"extras": {"validation_errors": validate_params(_SCHEMA, params)}}
    found = {p["field"]: p["text"] for p in param_problems(envelope)}
    assert set(found) == {"p:/body/count", "p:/body/password", ""}
    assert "number <= 9" in found["p:/body/count"]
    assert '"repo"' in found[""]
    names = {"dry-run": {"type": "integer"}, "it's a/b": {"type": "integer"}}
    schema = {"type": "object", "properties": {"o": {"type": "object", "properties": names}}}
    entries = validate_params(schema, {"o": {"dry-run": "x", "it's a/b": "x"}})
    found = {
        p["field"]: p["name"] for p in param_problems({"extras": {"validation_errors": entries}})
    }
    assert found == {"p:/o/dry-run": "o.dry-run", "p:/o/it's a~1b": "o.it's a/b"}
    assert set(found) == {f.wire for f in param_form(schema).fields[0].children}
    listed = {"extras": {"validation_errors": [{"path": "$.o[2].x"}, {"path": '$["dry-run"]'}]}}
    assert [(p["field"], p["name"]) for p in param_problems(listed)] == [
        ("p:/o", "o[2].x"),
        ("p:/dry-run", "dry-run"),
    ]
    for odd in ({}, {"extras": None}, {"extras": {"validation_errors": "x"}}):
        assert param_problems(odd) == []
    assert param_problems({"extras": {"validation_errors": [None]}})[0]["field"] == ""


# --- the routes -------------------------------------------------------------


def _post(
    path: str,
    answers: dict[str, str],
    *,
    mode: str = "form",
    tenant: Any = _TENANT_A,
    files: dict[str, Any] | None = None,
) -> Any:
    clear_jwks_cache()  # each login of a test has its own key
    client, mock, csrf = _client_with_role_and_csrf(
        tenant_id=tenant, operator_sub=_OP_OPERATOR, role=TenantRole.OPERATOR
    )
    data = {"connector_id": "gh-rest-3", "op_id": _OP, "target": "gh-prod", "params_mode": mode}
    with mock:
        return client.post(path, headers=_csrf_headers(csrf), data={**data, **answers}, files=files)


def _audit_text() -> str:
    async def _do() -> str:
        async with get_sessionmaker()() as session:
            rows = (await session.execute(select(AuditLog))).scalars().all()
            return "\n".join(f"{row.path} {row.payload} {row.raw_payload}" for row in rows)

    return asyncio.run(_do())


def test_the_windows_draw_a_field_for_each_parameter() -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    schema = {**_SCHEMA, "properties": {**_SCHEMA["properties"], "<b>x</b>": {"type": "string"}}}
    desc_id = _seed_ingested_op(tenant_id=None, parameter_schema=schema)
    client, mock = _client_with_role(
        tenant_id=_TENANT_A, operator_sub=_OP_OPERATOR, role=TenantRole.OPERATOR
    )
    with mock:
        pages = [
            client.get(f"/ui/operations/{window}/{desc_id}") for window in ("run", "descriptor")
        ]
    for page in pages:
        assert page.status_code == 200, page.text
        for name in _MINIMAL:
            assert f'name="{name}"' in page.text
        assert "1 to 9 · default: 3" in page.text
        assert "<b>x</b>" not in page.text
        assert html.escape("<b>x</b>") in page.text
        # A browser must not stop the form, or drop a value, on its own.
        assert " required " not in page.text.replace("aria-required", "")
        assert 'type="number"' not in page.text
        assert page.text.count("data-secret-param") == 1


def test_a_secret_number_is_masked_while_it_is_typed() -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    schema = {"properties": {"unlock_code": {"type": "integer", "writeOnly": True}}}
    desc_id = _seed_ingested_op(tenant_id=None, parameter_schema=schema)
    client, mock = _client_with_role(
        tenant_id=_TENANT_A, operator_sub=_OP_OPERATOR, role=TenantRole.OPERATOR
    )
    with mock:
        page = client.get(f"/ui/operations/run/{desc_id}").text
    (control,) = re.findall(r'<input[^>]* name="p:/unlock_code"[^>]*>', page)
    assert "data-secret-param" in control
    assert "[-webkit-text-security:disc]" in control
    assert 'aria-label="Show unlock_code"' in page


def test_a_run_sends_the_typed_params(monkeypatch: pytest.MonkeyPatch) -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_ingested_op(tenant_id=None, parameter_schema=_SCHEMA)
    received = _patch_call_operation(monkeypatch, {"status": "ok", "op_id": _OP, "result": {}})
    answers = {
        **_MINIMAL,
        "p:/body/count": "4",
        "p:/body/open": "false",
        "p:/body/level": '"high"',
        "p:/body/labels": "a\r\nb",
        "p:/body/password": "",
        # The text of the closed JSON view is not sent.
        "params": '{"owner": "someone-else"}',
    }
    response = _post("/ui/operations/call", answers)
    assert response.status_code == 200, response.text
    assert received[0]["params"] == {
        "owner": "evoila",
        "repo": "meho",
        "body": {
            "title": "Hello",
            "count": 4,
            "open": False,
            "level": "high",
            "labels": ["a", "b"],
        },
    }
    assert "/ui/audit?op_id=POST%3A/repos/%7Bowner%7D/%7Brepo%7D/issues" in response.text


def test_the_json_view_sends_only_its_text(monkeypatch: pytest.MonkeyPatch) -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_ingested_op(tenant_id=None, parameter_schema=_SCHEMA)
    received = _patch_call_operation(monkeypatch, {"status": "ok", "op_id": _OP, "result": {}})
    response = _post("/ui/operations/call", {**_MINIMAL, "params": '{"owner": "b"}'}, mode="json")
    assert response.status_code == 200, response.text
    assert received[0]["params"] == {"owner": "b"}


@pytest.mark.parametrize("path", ["/ui/operations/call", "/ui/operations/preview"])
@pytest.mark.parametrize(
    ("mode", "answers", "says"),
    [
        ("form", {"p:/body/count": "many"}, "whole number"),
        ("form", {"p:/owner": ""}, "This parameter is required."),
        ("form", {"p:/gone": "x"}, "out of date"),
        ("form", {"p:/body/title": "x" * 66_000}, "too long"),
        ("", {}, "not complete"),
        ("xml", {}, "not complete"),
        ("json", {"params": "[" * 60_000}, "params is "),
    ],
)
def test_a_wrong_form_sends_nothing_and_repeats_no_secret(
    monkeypatch: pytest.MonkeyPatch, path: str, mode: str, answers: dict[str, str], says: str
) -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_ingested_op(tenant_id=None, parameter_schema=_SCHEMA)
    received = _patch_call_operation(monkeypatch, {"status": "ok", "op_id": _OP, "result": {}})
    response = _post(path, {**_MINIMAL, "p:/body/password": _SECRET, **answers}, mode=mode)
    assert response.status_code == 400, response.text
    assert says in response.text
    assert received == []
    assert _SECRET not in response.text + _audit_text()


def test_a_real_run_refuses_a_value_out_of_range_and_keeps_the_secret_out(
    caplog: pytest.LogCaptureFixture, capfd: pytest.CaptureFixture[str]
) -> None:
    """The dispatcher refuses it: the page names the field, nobody shows the password."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_gh_target(tenant_id=_TENANT_A)
    connector = _register_recording_gh_connector()
    _seed_ingested_op(tenant_id=None, parameter_schema=_SCHEMA)
    answers = {**_MINIMAL, "p:/body/count": "99", "p:/body/password": _SECRET}
    response = _post("/ui/operations/call", answers)
    assert response.status_code == 200, response.text
    assert "data-run-error-code>invalid_params" in response.text
    assert 'data-param-problem="p:/body/count"' in response.text
    assert connector.calls == []
    printed = capfd.readouterr()
    assert _SECRET not in response.text + _audit_text() + caplog.text + printed.out + printed.err


def test_a_preview_of_the_form_hides_the_secret() -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_gh_target(tenant_id=_TENANT_A)
    connector = _register_recording_gh_connector()
    _seed_ingested_op(tenant_id=None, parameter_schema=_SCHEMA)
    response = _post("/ui/operations/preview", {**_MINIMAL, "p:/body/password": _SECRET})
    assert response.status_code == 200, response.text
    assert "/repos/evoila/meho/issues" in response.text
    assert "Hello" in response.text
    assert '"password"' in response.text
    assert connector.calls == []
    assert _SECRET not in response.text + _audit_text()


def _preview_page(schema: dict[str, Any], answers: dict[str, str], **op: Any) -> str:
    """The shown preview of the form, and the hash the page keeps for the Run."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_gh_target(tenant_id=_TENANT_A)
    connector = _register_recording_gh_connector()
    _seed_ingested_op(tenant_id=None, parameter_schema=schema, **op)
    response = _post("/ui/operations/preview", answers)
    assert response.status_code == 200, response.text
    assert 'data-preview-status="ok"' in response.text
    assert connector.calls == []
    assert _SECRET not in response.text + _audit_text()
    return html.unescape(response.text)


@pytest.mark.parametrize("mark", _PASSWORD_MARKS)
def test_a_preview_hides_what_the_schema_marks_as_a_secret(mark: dict[str, Any]) -> None:
    """No name says it. In the query, the body, a list, a choice and free keys."""
    code = {"type": "string", **mark}
    body = {
        "title": {"type": "string"},
        "unlock_code": code,
        "steps": {"type": "array", "items": {"type": "object", "properties": {"code": code}}},
        "either": {"anyOf": [{"type": "object", "properties": {"code": code}}, {"type": "string"}]},
        "free": {"type": "object", "additionalProperties": code},
    }
    schema = {
        "type": "object",
        "$defs": {"code": code},
        "properties": {
            "owner": {"type": "string", "x-meho-param-loc": "path"},
            "repo": {"type": "string", "x-meho-param-loc": "path"},
            "hint": {"$ref": "#/$defs/code", "x-meho-param-loc": "query"},
            "page": {"type": "integer", "x-meho-param-loc": "query"},
            "body": {"type": "object", "x-meho-param-loc": "body", "properties": body},
        },
    }
    page = _preview_page(
        schema,
        {
            **_MINIMAL,
            "p:/hint": _SECRET,
            "p:/page": "7",
            "p:/body/unlock_code": _SECRET,
            "p:/body/steps": f'[{{"code": "{_SECRET}", "at": "first"}}]',
            "p:/body/either": f'{{"code": "{_SECRET}"}}',
            "p:/body/free": f'{{"any": "{_SECRET}"}}',
        },
    )
    assert page.count("[REDACTED:param_name]") == 5
    for kept in ("/repos/evoila/meho/issues", '"page": 7', '"title": "Hello"', '"at": "first"'):
        assert kept in page


@pytest.mark.parametrize("mark", _PASSWORD_MARKS)
@pytest.mark.parametrize("how", _OVERLAPS)
def test_a_preview_hides_a_secret_that_two_parts_describe(how: str, mark: dict[str, Any]) -> None:
    schema = _overlap(how, mark, {"type": "string", "minLength": 4})
    schema["properties"] = {**schema.get("properties", {}), "page": {"type": "integer"}}
    page = _preview_page(schema, {"p:/code": _SECRET, "p:/page": "7"}, path="/x")
    assert '"code": "[REDACTED:param_name]"' in page
    assert '"page": 7' in page


@pytest.mark.parametrize("mark", _PASSWORD_MARKS)
@pytest.mark.parametrize(
    ("one", "two", "value"),
    [
        ({"items": {}}, {"items": {"minLength": 4}}, [_SECRET]),
        ({"additionalProperties": {}}, {"additionalProperties": {"minLength": 4}}, {"k": _SECRET}),
        ({"additionalProperties": {}}, {"additionalProperties": True}, {"k": _SECRET}),
        ({"anyOf": [{}, {"type": "integer"}]}, {"anyOf": [{"minLength": 4}, {}]}, _SECRET),
    ],
)
def test_a_preview_hides_a_secret_below_two_parts(
    mark: dict[str, Any], one: dict[str, Any], two: dict[str, Any], value: Any
) -> None:
    """The mark is on the entries of a list, on free keys, or on one of the choices."""
    ((word, inner),) = one.items()
    marked = {word: [mark, *inner[1:]] if isinstance(inner, list) else mark}
    for parts in ([marked, two], [two, marked]):
        schema = {"allOf": [{"properties": {"x": part}} for part in parts]}
        descriptor = EndpointDescriptor(op_id="t.op", source_kind="typed", parameter_schema=schema)
        envelope = {"status": "ok", "redacted_body": {"x": value}, "plan_note": f"to {_SECRET}"}
        assert _SECRET not in repr(hide_secret_params(envelope, descriptor, {"x": value}))


@pytest.mark.parametrize("path", ["/repos/{owner}/{repo}/issues", "/repos/{owner}/{+repo}"])
@pytest.mark.parametrize(
    ("name", "mark"), [("repo", mark) for mark in _PASSWORD_MARKS] + [("token", {})]
)
def test_a_preview_hides_a_secret_in_the_path(path: str, name: str, mark: dict[str, Any]) -> None:
    path = path.replace("repo}", f"{name}}}")
    schema = {
        "type": "object",
        "properties": {
            "owner": {"type": "string", "x-meho-param-loc": "path"},
            name: {"type": "string", "x-meho-param-loc": "path", **mark},
        },
    }
    # The same text in the first part of the path is no secret, and stays.
    page = _preview_page(schema, {"p:/owner": "a", f"p:/{name}": f"a/{_SECRET}"}, path=path)
    assert "/repos/a/[REDACTED:param_name]" in page
    assert "[REDACTED:param_name]" + path.partition(f"{name}}}")[2] + "<" in page


def test_a_preview_hides_a_marked_number_and_the_hash_still_stands_for_it() -> None:
    schema = {
        "type": "object",
        "properties": {"unlock_code": {"type": "integer", "writeOnly": True}},
    }
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_gh_target(tenant_id=_TENANT_A)
    _register_recording_gh_connector()
    _seed_ingested_op(tenant_id=None, parameter_schema=schema, path="/x")
    pages = [
        _post("/ui/operations/preview", {"p:/unlock_code": code}).text
        for code in ("48213", "48213", "48214")
    ]
    assert "48213" not in pages[0]
    assert '"unlock_code": "[REDACTED:param_name]"' in html.unescape(pages[0])
    hashes = [re.search(r"data-preview-hash>([0-9a-f]+)<", page)[1] for page in pages]  # type: ignore[index]
    assert hashes[0] == hashes[1] != hashes[2]


def test_a_preview_hides_the_free_data_of_a_secret_write() -> None:
    descriptor = EndpointDescriptor(
        op_id="vault.kv.put",
        source_kind="typed",
        parameter_schema={"properties": {"path": {"type": "string"}, "data": {"type": "object"}}},
    )
    params = {"path": "app/x", "data": {"note": _SECRET}}
    envelope = {
        "status": "ok",
        "resolved_path": "vault.kv.put",
        "redacted_body": params,
        "proposed_effect": {"writes": [f"note={_SECRET}", "app/x"], "keys": 1},
        "preview_hash": "h",
    }
    shown = hide_secret_params(envelope, descriptor, params)
    assert _SECRET not in repr(shown)
    assert shown["redacted_body"] == {"path": "app/x", "data": "[REDACTED:param_name]"}
    assert shown["proposed_effect"]["writes"][1] == "app/x"
    assert (shown["resolved_path"], shown["preview_hash"]) == ("vault.kv.put", "h")
    assert _SECRET in repr(envelope), "the envelope itself is not changed"


def test_the_class_stored_on_the_row_hides_the_free_data() -> None:
    """The name of an imported operation says nothing; a connector stored the class."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_gh_target(tenant_id=_TENANT_A)
    _register_recording_gh_connector()
    desc_id = _seed_ingested_op(tenant_id=None, parameter_schema=_SCHEMA)

    async def _store() -> None:
        async with get_sessionmaker()() as session, session.begin():
            row = await session.get_one(EndpointDescriptor, desc_id)
            row.op_class = "credential_write"

    asyncio.run(_store())
    client, mock = _client_with_role(
        tenant_id=_TENANT_A, operator_sub=_OP_OPERATOR, role=TenantRole.OPERATOR
    )
    with mock:
        page = client.get(f"/ui/operations/run/{desc_id}").text
    (control,) = re.findall(r'<textarea[^>]* name="p:/body/extra"[^>]*>', page)
    assert "data-secret-param" in control
    response = _post(
        "/ui/operations/preview", {**_MINIMAL, "p:/body/extra": f'{{"a": "{_SECRET}"}}'}
    )
    assert response.status_code == 200, response.text
    assert '"extra": "[REDACTED:param_name]"' in html.unescape(response.text)
    assert _SECRET not in response.text + _audit_text()


@pytest.mark.parametrize("schema", [None, [], {}, {"properties": None}, {"properties": {"a": 7}}])
def test_a_preview_with_a_broken_schema_is_shown_as_it_is(schema: Any) -> None:
    descriptor = EndpointDescriptor(op_id="t.op", source_kind="typed", parameter_schema=schema)
    envelope = {"status": "ok", "redacted_body": {"a": [1, None]}, "query": None}
    assert hide_secret_params(envelope, descriptor, {"a": [1, None]}) == envelope


@pytest.mark.parametrize("path", ["/ui/operations/call", "/ui/operations/preview"])
@pytest.mark.parametrize("mode", ["form", "json"])
@pytest.mark.parametrize("levels", [90, 900, 4_000])
def test_deeply_nested_json_is_hidden_or_refused(levels: int, mode: str, path: str) -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_gh_target(tenant_id=_TENANT_A)
    _register_recording_gh_connector()
    _seed_ingested_op(tenant_id=None, parameter_schema=_SCHEMA)
    nested = '{"a":' * levels + f'{{"password": "{_SECRET}"}}' + "}" * levels
    minimal = '{"owner": "a", "repo": "b", "body": {"title": "t", "extra": '
    response = _post(
        path, {**_MINIMAL, "p:/body/extra": nested, "params": minimal + nested + "}}"}, mode=mode
    )
    if levels > 100:
        assert response.status_code == 400, response.text
        assert "nested too deep" in response.text
    else:
        assert response.status_code == 200, response.text
        assert "nested too deep" not in response.text
    assert _SECRET not in response.text + _audit_text()


@pytest.mark.parametrize("path", ["/ui/operations/call", "/ui/operations/preview"])
@pytest.mark.parametrize("name", ["p:/body/labels", "p:/gone", "params_mode"])
@pytest.mark.parametrize("mode", ["form", "json"])
def test_a_file_in_place_of_an_answer_stops_the_call(
    monkeypatch: pytest.MonkeyPatch, path: str, name: str, mode: str
) -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_ingested_op(tenant_id=None, parameter_schema=_SCHEMA)
    received = _patch_call_operation(monkeypatch, {"status": "ok", "op_id": _OP, "result": {}})
    response = _post(path, _MINIMAL, mode=mode, files={name: ("a.txt", _SECRET.encode())})
    assert response.status_code == 400, response.text
    assert "not complete" in response.text
    assert received == []
    assert _SECRET not in response.text + _audit_text()


def test_the_operation_of_a_second_tenant_stays_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tenant B cannot open, run or learn the parameters of an operation of tenant A."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_tenant(_TENANT_B, "tenant-b")
    desc_id = _seed_ingested_op(tenant_id=_TENANT_A, parameter_schema=_SCHEMA)
    received = _patch_call_operation(monkeypatch, {"status": "ok", "op_id": _OP, "result": {}})
    client, mock = _client_with_role(
        tenant_id=_TENANT_B, operator_sub="op-tenant-b", role=TenantRole.TENANT_ADMIN
    )
    with mock:
        for window in ("run", "descriptor"):
            assert client.get(f"/ui/operations/{window}/{desc_id}").status_code == 404
    # A wrong answer: it would name the field, if the schema were read.
    answers = {**_MINIMAL, "p:/body/count": "many"}
    for path in ("/ui/operations/call", "/ui/operations/preview"):
        response = _post(path, answers, tenant=_TENANT_B)
        assert response.status_code == 400, response.text
        assert "not available any more" in response.text
        assert "count" not in response.text
    assert received == []


def test_an_unknown_descriptor_is_not_found() -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    client, mock = _client_with_role(
        tenant_id=_TENANT_A, operator_sub=_OP_OPERATOR, role=TenantRole.OPERATOR
    )
    with mock:
        assert client.get(f"/ui/operations/run/{uuid.uuid4()}").status_code == 404
