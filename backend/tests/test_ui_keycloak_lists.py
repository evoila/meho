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

_FAILED = {"status": "error", "error": "connector_error: 503", "result": None, "extras": {}}


def _handle(op_id: str, total: int | None, rows: list[dict[str, Any]]) -> dict[str, Any]:
    envelope = _ok(op_id, {"summary": "many"})
    envelope["handle"] = {"handle_id": "h-1", "total_rows": total, "sample_rows": rows}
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
