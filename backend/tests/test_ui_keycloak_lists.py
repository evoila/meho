# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A Keycloak page never says "none" for a list that it did not read, or cut."""

from __future__ import annotations

from typing import Any

import pytest

from meho_backplane.auth.operator import TenantRole
from meho_backplane.ui.routes.keycloak.rows import ListRead, read_rows
from tests.test_ui_keycloak import (  # noqa: F401 -- the fixtures apply by import
    _OP_OPERATOR,
    _TARGET_NAME,
    _TENANT_A,
    _TENANT_B,
    _bff_env,
    _client_with_role,
    _index_envelopes,
    _ok,
    _patch_call_operation,
    _seed_keycloak_target,
    _seed_tenant,
    _seed_user_target_and_envs,
)

_ID = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
_FAILED = {"status": "error", "error": "connector_error: 503", "result": None, "extras": {}}


def _handle(op_id: str, total: object, rows: object) -> dict[str, Any]:
    envelope = _ok(op_id, {"summary": "many"})
    envelope["handle"] = {"handle_id": "h-1", "total_rows": total, "sample_rows": rows}
    return envelope


def _with_complete(envelope: dict[str, Any], complete: object) -> dict[str, Any]:
    envelope["result"]["complete"] = complete
    return envelope


@pytest.mark.parametrize(
    ("envelope", "expected"),
    [
        (_FAILED, ListRead()),
        ({}, ListRead()),
        ({"status": "awaiting_approval", "result": {"rows": []}}, ListRead()),
        ({"status": "ok", "result": None}, ListRead()),
        ({"status": "ok", "result": ["a"]}, ListRead()),
        ({"status": "ok", "result": {"rows": None}}, ListRead()),
        ({"status": "ok", "result": {"rows": []}}, ListRead([], 0, True)),
        ({"status": "ok", "result": {"rows": [{"id": 1}]}}, ListRead([{"id": 1}], 1, True)),
        (
            {"status": "ok", "result": {"rows": [{"id": 1}], "complete": False}},
            ListRead([{"id": 1}], None, True),
        ),
        # A row of a shape MEHO does not know is left out, and the list is a part.
        ({"status": "ok", "result": {"rows": ["x", {"id": 1}]}}, ListRead([{"id": 1}], None, True)),
        (_handle("x", 300, [{"id": 1}]), ListRead([{"id": 1}], 300, True)),
        (_handle("x", None, []), ListRead([], None, True)),
        (_handle("x", 300, None), ListRead([], 300, True)),
        # "complete" is a bool or it is no answer, for a short and for a long list.
        *(
            (_with_complete(answer, wrong), ListRead())
            for wrong in (None, "false", "true", 0, 1)
            for answer in (
                {"status": "ok", "result": {"rows": [{"id": 1}]}},
                _handle("x", 300, [{"id": 1}]),
            )
        ),
        (_with_complete(_handle("x", 300, [{"id": 1}]), True), ListRead([{"id": 1}], 300, True)),
        # The connector stopped early: 300 counts only what it read.
        (_with_complete(_handle("x", 300, [{"id": 1}]), False), ListRead([{"id": 1}], None, True)),
        (_with_complete(_handle("x", 1, [{"id": 1}]), False), ListRead([{"id": 1}], None, True)),
        # A sample that is no list.
        *((_handle("x", 300, wrong), ListRead()) for wrong in (7, 0, "", "rows", {}, {"id": 1})),
        (_handle("x", 2, ["x", {"id": 1}]), ListRead([{"id": 1}], None, True)),
        # A total that cannot be one.
        *(
            (_handle("x", wrong, [{"id": 1}]), ListRead([{"id": 1}], None, True))
            for wrong in (-1, 0, True, "300", 1.0)
        ),
        (_handle("x", -1, []), ListRead([], None, True)),
    ],
)
def test_the_rows_of_an_answer(envelope: dict[str, Any], expected: ListRead) -> None:
    assert read_rows(envelope) == expected


def test_a_whole_list_is_no_part() -> None:
    assert ListRead([], 0, True).is_part is False
    assert ListRead([{}], 1, True).is_part is False
    assert ListRead([{}], 2, True).is_part is True
    assert ListRead([{}], None, True).is_part is True
    assert ListRead().is_part is False


def _get(address: str, role: TenantRole = TenantRole.OPERATOR) -> str:
    client, mock = _client_with_role(tenant_id=_TENANT_A, operator_sub=_OP_OPERATOR, role=role)
    with mock:
        answer = client.get(address)
    assert answer.status_code == 200, answer.text
    return answer.text


def _seed_realm() -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_keycloak_target(tenant_id=_TENANT_A)


def test_a_failed_client_list_is_not_an_empty_realm(monkeypatch: pytest.MonkeyPatch) -> None:
    _seed_realm()
    envelopes = _index_envelopes()
    envelopes["keycloak.client.list"] = dict(_FAILED)
    _patch_call_operation(monkeypatch, envelopes)
    html = _get("/ui/keycloak")
    assert "could not read the clients" in html
    assert "No clients in this realm" not in html
    assert "Clients (0)" not in html


def test_a_long_client_list_shows_its_part_and_the_total(monkeypatch: pytest.MonkeyPatch) -> None:
    _seed_realm()
    envelopes = _index_envelopes()
    envelopes["keycloak.client.list"] = _handle(
        "keycloak.client.list", 300, [{"id": "c-1", "clientId": "shop-web", "enabled": True}]
    )
    _patch_call_operation(monkeypatch, envelopes)
    html = _get("/ui/keycloak")
    assert "shop-web" in html
    assert "(1 of 300)" in html
    assert "This is a part of the clients" in html
    assert "No clients in this realm" not in html


def test_a_long_user_list_without_a_sample_is_not_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    _seed_realm()
    _patch_call_operation(
        monkeypatch, {"keycloak.user.list": _handle("keycloak.user.list", 90, [])}
    )
    html = _get("/ui/keycloak/users")
    assert "(0 of 90)" in html
    assert "No users in this realm" not in html


@pytest.mark.parametrize("complete", [None, "false"])
def test_a_client_list_that_does_not_say_if_it_is_whole_is_not_known(
    monkeypatch: pytest.MonkeyPatch, complete: object
) -> None:
    _seed_realm()
    envelopes = _index_envelopes()
    envelopes["keycloak.client.list"] = _with_complete(
        _ok("keycloak.client.list", {"rows": []}), complete
    )
    _patch_call_operation(monkeypatch, envelopes)
    html = _get("/ui/keycloak")
    assert "could not read the clients" in html
    assert "No clients in this realm" not in html


@pytest.mark.parametrize("result", [None, [], "text", 7, {}, {"realm": None}, {"realm": ["x"]}])
def test_a_realm_answer_of_another_shape_is_not_known(
    monkeypatch: pytest.MonkeyPatch, result: object
) -> None:
    _seed_realm()
    envelopes = _index_envelopes()
    envelopes["keycloak.realm.get"]["result"] = result
    _patch_call_operation(monkeypatch, envelopes)
    assert "MEHO could not read the realm settings." in _get("/ui/keycloak")


def test_a_failed_realm_read_shows_nothing_of_its_result(monkeypatch: pytest.MonkeyPatch) -> None:
    _seed_realm()
    envelopes = _index_envelopes()
    envelopes["keycloak.realm.get"] = {**_FAILED, "result": {"realm": {"realm": "stale-realm"}}}
    _patch_call_operation(monkeypatch, envelopes)
    html = _get("/ui/keycloak")
    assert "MEHO could not read the realm settings." in html
    assert "stale-realm" not in html


@pytest.mark.parametrize("result", [None, ["x"], {"client": ["x"]}])
def test_a_client_answer_of_another_shape_is_no_client(
    monkeypatch: pytest.MonkeyPatch, result: object
) -> None:
    _seed_realm()
    envelope = _ok("keycloak.client.get", {}) | {"result": result}
    _patch_call_operation(monkeypatch, {"keycloak.client.get": envelope})
    assert "Client not found." in _get(f"/ui/keycloak/clients/{_ID}?target={_TARGET_NAME}")


@pytest.mark.parametrize(
    ("result", "known"),
    [
        ({"role_mappings": {}}, True),
        ({"role_mappings": {"realmMappings": []}}, True),
        ({"role_mappings": {"clientMappings": {}}}, True),
        *(
            ({"role_mappings": {"realmMappings": wrong}}, False)
            for wrong in (None, False, 0, 7, "", "admin", {}, {"name": "ok"})
        ),
        ({"role_mappings": None}, False),
        ({"summary": "many"}, False),
        (["x"], False),
        (None, False),
    ],
)
def test_the_roles_window_says_none_only_when_it_knows(
    monkeypatch: pytest.MonkeyPatch, result: object, known: bool
) -> None:
    _seed_realm()
    envelope = _ok("keycloak.role_mapping.get", {}) | {"result": result}
    _patch_call_operation(monkeypatch, {"keycloak.role_mapping.get": envelope})
    html = _get(
        f"/ui/keycloak/users/{_ID}/roles/assign?target={_TARGET_NAME}", TenantRole.TENANT_ADMIN
    )
    assert ("Could not read current roles" in html) is not known
    assert ("data-keycloak-current-roles" in html) is known


def _roles_window(monkeypatch: pytest.MonkeyPatch, rows: object) -> str:
    _seed_realm()
    answer = _ok("keycloak.role_mapping.get", {"role_mappings": {"realmMappings": rows}})
    _patch_call_operation(monkeypatch, {"keycloak.role_mapping.get": answer})
    return _get(
        f"/ui/keycloak/users/{_ID}/roles/assign?target={_TARGET_NAME}", TenantRole.TENANT_ADMIN
    )


def test_the_roles_window_names_every_role(monkeypatch: pytest.MonkeyPatch) -> None:
    html = _roles_window(monkeypatch, [{"name": "role-one"}, {"name": "role-two"}])
    assert "role-one" in html and "role-two" in html
    assert "Could not read current roles" not in html


@pytest.mark.parametrize(
    "bad", ["bad", None, 7, [], {}, {"name": None}, {"name": 7}, {"name": ""}, {"name": "  "}]
)
@pytest.mark.parametrize("bad_first", [True, False])
def test_one_bad_role_row_makes_the_whole_list_unknown(
    monkeypatch: pytest.MonkeyPatch, bad: object, bad_first: bool
) -> None:
    good = {"name": "role-one"}
    html = _roles_window(monkeypatch, [bad, good] if bad_first else [good, bad])
    assert "the answer has a malformed role entry" in html
    assert "role-one" not in html
    assert "data-keycloak-current-roles" not in html


def test_an_empty_realm_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_call_operation(monkeypatch, _seed_user_target_and_envs(users=[]))
    assert "No users in this realm." in _get("/ui/keycloak/users")


def test_off_is_no_and_missing_is_a_dash(monkeypatch: pytest.MonkeyPatch) -> None:
    """A setting that is off used to look like one that Keycloak did not name."""
    _seed_realm()
    envelopes = _index_envelopes()
    envelopes["keycloak.realm.get"]["result"]["realm"] = {
        "realm": "example-realm",
        "enabled": True,
        "registrationAllowed": False,
        "loginWithEmailAllowed": True,
    }
    _patch_call_operation(monkeypatch, envelopes)
    html = _get("/ui/keycloak")
    realm = html[html.index("data-keycloak-realm") : html.index("data-keycloak-clients")]
    facts = {
        name.strip(): text
        for name, text in (
            part.split("</dt>", 1) for part in realm.replace("<dt", "\0<dt").split("\0")[1:]
        )
        for name in [name.rsplit(">", 1)[1]]
    }
    assert ">no<" in facts["People can register"]
    assert ">yes<" in facts["Sign in with email"]
    assert "—" in facts["Login theme"]
    assert "True" not in realm and "False" not in realm and "None" not in realm


def test_the_views_keep_the_target_and_never_one_of_another_tenant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_realm()
    _seed_tenant(_TENANT_B, "tenant-b")
    _seed_keycloak_target(tenant_id=_TENANT_B, name="other-keycloak")
    received = _patch_call_operation(monkeypatch, _index_envelopes())
    html = _get("/ui/keycloak?target=other-keycloak")
    assert "other-keycloak" not in html
    assert all("other-keycloak" not in str(call) for call in received)
