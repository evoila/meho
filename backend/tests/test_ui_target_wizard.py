# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The "Add target" wizard: the page, the list of Vault secrets, adding, testing.

The secrets come from the real ``vault.kv.list`` operation with its tenant folder
rule; only the Vault client is a stand-in. The clicks and the look are in
``tests/browser/target_wizard_browser.py``.
"""

from __future__ import annotations

import asyncio
import html
import ipaddress
import re
import uuid
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock, Mock

import hvac.exceptions
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from meho_backplane.auth.jwt import clear_jwks_cache
from meho_backplane.auth.operator import TenantRole
from meho_backplane.connectors.registry import register_connector_v2
from meho_backplane.connectors.result_handle_store import ResultHandleStore
from meho_backplane.connectors.schemas import FingerprintResult
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AuditLog, Target
from meho_backplane.operations import jsonflux_reducer, result_query, set_default_reducer
from meho_backplane.operations.jsonflux_reducer import JsonFluxReducer
from meho_backplane.operations.reducer import PassThroughReducer
from meho_backplane.settings import get_settings
from meho_backplane.targets import ssrf_guard
from meho_backplane.ui.auth import SESSION_COOKIE_NAME
from meho_backplane.ui.csrf import CSRF_COOKIE_NAME, mint_csrf_token
from meho_backplane.ui.routes.connectors import secret_folder, target_wizard
from meho_backplane.ui.routes.vault import routes as vault_routes
from tests._vault_fakes import _FakeClient, empty_list_404, install_fake_client
from tests.test_operations_jsonflux_reducer_parts import _Valkey
from tests.test_ui_connectors_test_connection import _PING, _NeedsCredential, _op_row, _versions
from tests.test_ui_vault import (  # noqa: F401  (_bff_env runs for every test here)
    _bff_env,
    _client_with_role,
    _register_vault,
    _seed_tenant,
    _seed_vault_descriptor,
    _stub_embedding_service,
)

_A = uuid.UUID("11111111-1111-1111-1111-111111111111")
_B = uuid.UUID("22222222-2222-2222-2222-222222222222")
_NEW = "/ui/connectors/target-form/new"
_SECRETS = "/ui/connectors/target-form/secrets"
_PASSWORD = "made-up-password-4d1b"
_NAMES = ["vcenter-login", "network/", "backup login & more", "network"]
_FORM = {
    "product": "tcprod",
    "name": "vcenter-1",
    "host": "vcenter-1.example.test",
    "port": "8443",
    "login": "later",
    "auth_model": "shared_service_account",
}


class _System(_NeedsCredential):
    """A made-up product that needs a login and has a first read."""


@pytest.fixture(autouse=True)
def installed(_bff_env: None, _stub_embedding_service: AsyncMock) -> None:  # noqa: F811
    _seed_tenant(_A, "tenant-a")
    _seed_tenant(_B, "tenant-b")
    # As the shipped connectors do: one entry for a target whose version is not known yet.
    register_connector_v2(product="tcprod", version="", impl_id="", cls=_System)
    register_connector_v2(product="tcprod", version="3", impl_id="tcprod-rest", cls=_System)
    _seed_vault_descriptor()
    _register_vault(_stub_embedding_service)


@pytest.fixture
def vault(monkeypatch: pytest.MonkeyPatch) -> _FakeClient:
    return install_fake_client(monkeypatch, keys=list(_NAMES), secret={"password": _PASSWORD})


def _call(
    method: str,
    path: str,
    *,
    tenant: uuid.UUID = _A,
    role: TenantRole = TenantRole.TENANT_ADMIN,
    htmx: bool = True,
    csrf: str | None = None,
    **more: Any,
) -> Any:
    clear_jwks_cache()  # each call signs in with a key of its own
    client: TestClient
    client, mock = _client_with_role(tenant_id=tenant, operator_sub="op-admin", role=role)
    token = mint_csrf_token(str(client.cookies[SESSION_COOKIE_NAME]))
    client.cookies.set(CSRF_COOKIE_NAME, token)
    with mock:
        headers = {"X-CSRF-Token": token if csrf is None else csrf} | (
            {"HX-Request": "true"} if htmx else {}
        )
        return client.request(method, path, headers=headers, **more)


def _add(tenant: uuid.UUID = _A, **changes: str) -> Any:
    return _call("POST", _NEW, tenant=tenant, data=_FORM | changes)


def _list(folder: str = "", tenant: uuid.UUID = _A, **more: str) -> str:
    response = _call("GET", _SECRETS, tenant=tenant, params={"folder": folder, **more})
    assert response.status_code == 200, response.text
    return html.unescape(response.text)


def _targets() -> list[Target]:
    async def read() -> list[Target]:
        async with get_sessionmaker()() as session:
            return list((await session.execute(select(Target))).scalars().all())

    return asyncio.run(read())


def _audit_rows() -> list[AuditLog]:
    async def read() -> list[AuditLog]:
        async with get_sessionmaker()() as session:
            return list((await session.execute(select(AuditLog))).scalars().all())

    return asyncio.run(read())


def _refs(body: str) -> list[str]:
    return re.findall(r'name="secret_ref" value="([^"]*)"', body)


def _open_step(body: str) -> list[str]:
    return re.findall(r'data-wizard-step="(\d)" >', body)


def _problems(body: str) -> set[str]:
    return set(re.findall(r'data-error-for="(\w+)"', body))


# --- who may use it ---------------------------------------------------------


@pytest.mark.parametrize("role", [TenantRole.READ_ONLY, TenantRole.OPERATOR])
def test_only_an_admin_may_open_it_list_secrets_or_add(
    vault: _FakeClient, role: TenantRole
) -> None:
    answers = [
        _call("GET", _NEW, role=role),
        _call("GET", _SECRETS, role=role),
        _call("POST", _NEW, role=role, data=_FORM),
    ]
    assert [a.status_code for a in answers] == [403, 403, 403]
    assert vault.secrets.kv.v2.list_calls == []
    assert _targets() == []


@pytest.mark.parametrize("csrf", ["", "made-up-token"])
def test_a_form_without_the_token_of_the_page_adds_nothing(csrf: str) -> None:
    answer = _call("POST", _NEW, csrf=csrf, data=_FORM)
    assert answer.status_code == 403, answer.text
    assert _targets() == []


def test_the_page_opens_at_step_one_and_reads_no_secret_list(vault: _FakeClient) -> None:
    page = _call("GET", _NEW)
    assert page.status_code == 200, page.text
    assert _open_step(page.text) == ["1"]
    assert '<option value="tcprod"' in page.text
    assert vault.secrets.kv.v2.list_calls == []


def test_only_an_admin_sees_the_button_on_the_targets_page() -> None:
    assert f'href="{_NEW}"' in _call("GET", "/ui/connectors", htmx=False).text
    operator = _call("GET", "/ui/connectors", role=TenantRole.OPERATOR, htmx=False)
    assert operator.status_code == 200, operator.text
    assert _NEW not in operator.text


# --- the list of secrets ----------------------------------------------------


def test_the_list_starts_in_the_tenants_folder_and_holds_names_only(vault: _FakeClient) -> None:
    body = _list()
    root = f"tenants/{_A}"
    assert vault.secrets.kv.v2.list_calls == [{"path": root, "mount_point": "secret"}]
    assert _refs(body) == [
        f"{root}/backup login & more",
        f"{root}/network",
        f"{root}/vcenter-login",
    ]
    assert f"folder={root}/network" in body
    assert vault.secrets.kv.v2.read_calls == []
    assert _PASSWORD not in body


def test_a_folder_shows_its_place_and_the_picked_secret(vault: _FakeClient) -> None:
    ref = f"tenants/{_A}/network/fw/vcenter-login"
    body = _list(f"tenants/{_A}/network/fw", picked=ref)
    assert re.findall(r"font-mono\">([\w-]+)</button>", body) == ["network", "fw"]
    assert re.findall(r'value="([^"]*)"[^>]*checked', body) == [ref]


def test_the_folder_of_another_tenant_is_refused_before_vault_is_asked(vault: _FakeClient) -> None:
    for folder in (f"tenants/{_A}", f"tenants/{_B}/../{_A}", f"tenants/{_B}x", "shared"):
        body = _list(folder, tenant=_B)
        assert 'data-secrets-state="error"' in body, folder
        assert _refs(body) == []
    assert vault.secrets.kv.v2.list_calls == []


@pytest.mark.parametrize(
    "fault", [hvac.exceptions.Forbidden("no"), hvac.exceptions.VaultDown("down"), TimeoutError()]
)
def test_a_failed_read_is_an_error_and_never_an_empty_folder(
    monkeypatch: pytest.MonkeyPatch, fault: Exception
) -> None:
    install_fake_client(monkeypatch, list_exc=fault)
    body = _list()
    assert 'data-secrets-state="error"' in body
    assert "Try again" in body
    assert "No secrets in this folder" not in body


def test_an_empty_folder_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    install_fake_client(monkeypatch, list_exc=empty_list_404())
    assert "No secrets in this folder" in _list()


@pytest.mark.parametrize(
    ("answer", "text"),
    [
        ({"status": "ok", "result": None}, "could not read the whole answer"),
        ({"status": "ok", "result": {"keys": "vcenter"}}, "could not read the whole answer"),
        ({"status": "ok", "result": {"keys": [None]}}, "could not read the whole answer"),
        ({"status": "ok", "result": ["vcenter"]}, "could not read the whole answer"),
        ({"status": "ok", "result": "vcenter"}, "could not read the whole answer"),
        ({"status": "error", "error": "No answer.", "extras": "text"}, "No answer."),
        ({"status": "awaiting_approval", "extras": {}}, "waits for approval"),
        ({"status": "denied", "error": "Refused.", "extras": {}}, "Refused."),
    ],
)
def test_an_answer_that_is_no_list_of_names_shows_no_secrets(
    monkeypatch: pytest.MonkeyPatch, answer: dict[str, Any], text: str
) -> None:
    monkeypatch.setattr(secret_folder, "_dispatch", AsyncMock(return_value=answer))
    body = _list()
    assert 'data-secrets-state="error"' in body
    assert text in body


@pytest.mark.parametrize("row", ["vcenter", None, ["vcenter"], {"name": "vcenter"}])
def test_a_stored_list_with_a_row_that_holds_no_name_is_an_error(
    monkeypatch: pytest.MonkeyPatch, row: Any
) -> None:
    answer = {"status": "ok", "handle": {"handle_id": str(uuid.uuid4())}}
    monkeypatch.setattr(secret_folder, "_dispatch", AsyncMock(return_value=answer))
    page = AsyncMock(return_value={"rows": [{"value": "esx"}, row], "total_rows": 2})
    monkeypatch.setattr(secret_folder, "read_result_window", page)
    body = _list()
    assert "could not read the whole answer" in body
    assert _refs(body) == []


@pytest.mark.parametrize("kind", [hvac.exceptions.Forbidden, hvac.exceptions.VaultDown, OSError])
def test_the_text_of_a_vault_error_stays_out_of_the_page_and_the_audit(
    monkeypatch: pytest.MonkeyPatch, kind: type[Exception]
) -> None:
    install_fake_client(monkeypatch, list_exc=kind(f"password={_PASSWORD}"))
    body = _list()
    assert 'data-secrets-state="error"' in body
    assert _PASSWORD not in body
    listed = [r for r in _audit_rows() if (r.payload or {}).get("op_id") == "vault.kv.list"]
    assert len(listed) == 1
    assert _PASSWORD not in str(listed[0].payload)


def test_without_a_vault_connector_it_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(secret_folder, "_vault_connector_id", AsyncMock(return_value=None))
    assert "No Vault connector available" in _list()


def test_a_name_from_vault_shows_as_text(monkeypatch: pytest.MonkeyPatch) -> None:
    install_fake_client(monkeypatch, keys=['"><img src=x onerror=alert(1)>', "<b>/"])
    raw = _call("GET", _SECRETS).text
    assert "<img" not in raw
    assert "<b>" not in raw


@pytest.fixture
def long_lists(monkeypatch: pytest.MonkeyPatch) -> Iterator[ResultHandleStore]:
    """Long answers go to the store of results, like in production."""
    store = ResultHandleStore(_Valkey())  # type: ignore[arg-type]
    for module in (jsonflux_reducer, result_query):
        monkeypatch.setattr(module, "get_result_handle_store", lambda: store)
    set_default_reducer(JsonFluxReducer())
    yield store
    set_default_reducer(PassThroughReducer())


@pytest.mark.parametrize(("count", "shown"), [(60, 60), (620, 620), (1000, 1000), (1001, 1000)])
def test_a_long_folder_is_read_to_its_end_or_says_that_names_are_missing(
    monkeypatch: pytest.MonkeyPatch, long_lists: ResultHandleStore, count: int, shown: int
) -> None:
    install_fake_client(monkeypatch, keys=[f"login-{n:04}" for n in range(count)])
    body = _list()
    assert len(_refs(body)) == shown
    assert ("This folder has more names than MEHO shows here" in body) is (count > shown)


def test_a_lost_stored_list_is_an_error(
    monkeypatch: pytest.MonkeyPatch, long_lists: ResultHandleStore
) -> None:
    install_fake_client(monkeypatch, keys=[f"login-{n}" for n in range(60)])
    empty = ResultHandleStore(_Valkey())  # type: ignore[arg-type]
    monkeypatch.setattr(result_query, "get_result_handle_store", lambda: empty)
    body = _list()
    assert "could not read the whole answer" in body
    assert _refs(body) == []


def test_another_default_store_gets_the_word_vault_in_front(
    vault: _FakeClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CREDENTIAL_BACKEND", "gsm")
    get_settings.cache_clear()
    ref = _refs(_list())[-1]
    assert ref == f"vault:tenants/{_A}/vcenter-login"
    assert secret_folder.folder_of(ref) == f"tenants/{_A}"
    assert _add(login="stored", secret_ref=ref).status_code == 200


# --- adding -----------------------------------------------------------------


def test_a_login_for_later_opens_the_credential_card_and_starts_no_test() -> None:
    answer = _add(secret_ref=f"tenants/{_A}/left-over", vpn_required="true", aliases="vc, prod")
    assert answer.status_code == 200, answer.text
    assert answer.headers["HX-Push-Url"] == "/ui/connectors/target/vcenter-1"
    assert "vcenter-1 is added" in answer.text
    assert 'hx-get="/ui/connectors/target/vcenter-1/credential"' in answer.text
    assert 'hx-trigger="load, click"' not in answer.text
    (row,) = _targets()
    # Not the path of a list that the person left again.
    assert row.secret_ref == f"tenants/{_A}/vcenter-1"
    assert (row.port, row.vpn_required, row.aliases) == (8443, True, ["vc", "prod"])


@pytest.mark.parametrize(
    ("login", "field"), [("stored", "secret_ref"), ("typed", "typed_secret_ref")]
)
def test_a_stored_login_is_used_and_the_test_starts_by_itself(login: str, field: str) -> None:
    ref = f"tenants/{_A}/network/vcenter-login"
    answer = _add(login=login, **{field: ref})
    assert answer.status_code == 200, answer.text
    assert 'hx-trigger="load, click"' in answer.text
    assert [t.secret_ref for t in _targets()] == [ref]


@pytest.mark.parametrize(
    ("changes", "problems", "step"),
    [
        ({"name": "", "host": " ", "product": ""}, {"name", "host", "product"}, "1"),
        ({"product": "no-such-product"}, {"product"}, "1"),
        ({"port": "80a"}, {"port"}, "1"),
        ({"port": "0"}, {"port"}, "1"),
        ({"port": "65536"}, {"port"}, "1"),
        ({"port": "٤٤٣"}, {"port"}, "1"),
        ({"name": "x" * 201}, {"name"}, "1"),
        ({"product": "keycloak"}, {"managed_realm"}, "1"),
        ({"login": "stored"}, {"secret_ref"}, "2"),
        ({"login": "typed", "typed_secret_ref": "  "}, {"secret_ref"}, "2"),
        ({"login": "typed", "secret_ref": "from-the-list"}, {"secret_ref"}, "2"),
        ({"login": "stored", "secret_ref": f"tenants/{_B}/theirs"}, {"secret_ref"}, "2"),
        ({"login": "stored", "secret_ref": f"tenants/{_A}/../{_B}/x"}, {"secret_ref"}, "2"),
        ({"login": "typed", "typed_secret_ref": "gsm:no-such-project/x"}, {"secret_ref"}, "2"),
        ({"login": "unknown"}, {"login"}, "2"),
        ({"auth_model": "everybody"}, {"auth_model"}, "2"),
        ({"login": "stored", "port": "x"}, {"secret_ref", "port"}, "1"),
    ],
)
def test_a_refused_form_opens_the_step_with_the_problem_and_adds_nothing(
    changes: dict[str, str], problems: set[str], step: str
) -> None:
    answer = _add(**{"notes": "keep <this>", **changes})
    assert answer.status_code == 422, answer.text
    assert _problems(answer.text) == problems
    assert _open_step(answer.text) == [step]
    assert "keep &lt;this&gt;" in answer.text
    assert _targets() == []


@pytest.mark.parametrize("field", ["name", "secret_ref"])
def test_a_character_that_postgresql_cannot_store_is_refused(field: str) -> None:
    answer = _add(login="stored", **{field: "vc\x00enter"})
    assert answer.status_code == 422, answer.text
    assert _problems(answer.text) == {"_form"}
    assert "MEHO cannot store" in answer.text
    assert "picked=%00" not in answer.text and "picked=vc" not in answer.text
    assert _targets() == []


@pytest.mark.parametrize("host", ["127.0.0.1", "169.254.169.254", "[::1]", "inside.example.test"])
def test_a_host_that_meho_may_not_reach_is_refused_with_the_reason(
    monkeypatch: pytest.MonkeyPatch, host: str
) -> None:
    monkeypatch.delenv("MEHO_TARGET_SSRF_ALLOWLIST")
    inside = ipaddress.ip_address("10.20.30.40")
    monkeypatch.setattr(
        ssrf_guard,
        "_resolve_addrs",
        lambda name: [inside] if name.startswith("inside") else [],
    )
    answer = _add(host=host)
    assert answer.status_code == 422, answer.text
    assert _problems(answer.text) == {"host"}
    assert _open_step(answer.text) == ["1"]
    assert "Target destination is not a public address" in answer.text
    assert "Value error" not in answer.text
    assert str(inside) not in answer.text
    assert _targets() == []


@pytest.mark.parametrize(
    ("changes", "problem", "step"),
    [
        ({"port": "9" * 17}, "port", "1"),
        ({"port": "9" * 5000}, "port", "1"),
        ({"name": "x" * 201}, "name", "1"),
        ({"product": "x" * 101}, "product", "1"),
        ({"host": "x" * 513}, "host", "1"),
        ({"aliases": "x" * 2049}, "aliases", "1"),
        ({"notes": "x" * 8193}, "notes", "1"),
        ({"managed_realm": "x" * 201}, "managed_realm", "1"),
        ({"login": "stored", "secret_ref": "x" * 1025}, "secret_ref", "2"),
        ({"login": "typed", "typed_secret_ref": "x" * 1025}, "secret_ref", "2"),
        # These have no field on the open page, so the error is above the form.
        ({"secret_ref": "x" * 1025}, "_form", "1"),
        ({"login": "typed", "typed_secret_ref": "x", "secret_ref": "x" * 1025}, "_form", "1"),
        ({"preferred_impl_id": "x" * 201}, "_form", "1"),
    ],
)
def test_a_text_that_is_too_long_is_refused_and_adds_nothing(
    changes: dict[str, str], problem: str, step: str
) -> None:
    answer = _add(**changes)
    assert answer.status_code == 422, answer.text
    assert _problems(answer.text) == {problem}
    assert "too long. MEHO takes at most" in answer.text
    assert _open_step(answer.text) == [step]
    assert "picked=x" not in answer.text  # the list of secrets would refuse it
    assert _targets() == []


def test_a_text_of_the_longest_length_is_added() -> None:
    assert _add(name="x" * 200, notes="n" * 8192, port="0" * 12 + "8443").status_code == 200
    assert [(t.port, len(t.notes or "")) for t in _targets()] == [(8443, 8192)]


def test_a_refusal_without_a_field_shows_above_the_form(monkeypatch: pytest.MonkeyPatch) -> None:
    too_many = {"list": list(range(100_000))}
    monkeypatch.setattr(
        target_wizard, "_read_declared", AsyncMock(return_value=(None, too_many, None, {}))
    )
    answer = _add()
    assert answer.status_code == 422, answer.text
    assert _problems(answer.text) == {"_form"}
    assert "extras may hold at most" in answer.text
    assert _open_step(answer.text) == ["1"]
    assert _targets() == []


def test_a_value_that_cannot_be_read_is_refused_without_its_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(target_wizard, "_create_body", Mock(side_effect=ValueError(_PASSWORD)))
    answer = _add()
    assert answer.status_code == 422, answer.text
    assert _problems(answer.text) == {"_form"}
    assert _PASSWORD not in answer.text
    assert _targets() == []


def test_a_form_without_any_field_is_refused() -> None:
    answer = _call("POST", _NEW, data={})
    assert answer.status_code == 422, answer.text
    assert _targets() == []


def test_a_refused_secret_opens_its_folder_again() -> None:
    ref = f"tenants/{_A}/network/vcenter-login"
    body = html.unescape(_add(login="stored", secret_ref=ref, name="").text)
    assert f"{_SECRETS}?folder=tenants/{_A}/network&picked={ref}" in body


def test_a_name_is_taken_in_its_own_tenant_only() -> None:
    assert _add().status_code == 200
    again = _add(host="other.example.test")
    assert again.status_code == 422, again.text
    assert _problems(again.text) == {"name"}
    assert _add(tenant=_B).status_code == 200
    assert {(t.tenant_id, t.host) for t in _targets()} == {
        (_A, "vcenter-1.example.test"),
        (_B, "vcenter-1.example.test"),
    }


# --- testing the new target -------------------------------------------------


def _test_it(tenant: uuid.UUID = _A) -> Any:
    return _call("POST", "/ui/connectors/target/vcenter-1/test-connection", tenant=tenant)


def _states(body: str) -> list[str]:
    return re.findall(r'data-step-state="(\w+)"', body)


@pytest.fixture
def ready(vault: _FakeClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """A first read, and a secret that is stored in Vault.

    The answer about the stored secret is a stand-in: SQLite cannot write its audit
    row while the check holds the target.
    """
    monkeypatch.setattr(vault_routes, "call_operation", _versions())

    async def save() -> None:
        async with get_sessionmaker()() as session, session.begin():
            session.add(_op_row(_PING))

    asyncio.run(save())


def test_the_new_target_can_be_tested_at_once_and_only_by_its_tenant(ready: None) -> None:
    assert _add(login="stored", secret_ref=f"tenants/{_A}/vcenter-login").status_code == 200
    body = _test_it().text
    assert _states(body) == ["ok", "ok", "ok"], body
    assert 'hx-trigger="load' not in body  # the answer does not start the next test
    assert _PASSWORD not in body
    assert _test_it(tenant=_B).status_code == 404


def test_a_system_that_does_not_answer_is_never_shown_as_ok(
    ready: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fails(self: Any, target: Any, operator: Any = None) -> FingerprintResult:
        raise ConnectionError(f"refused {_PASSWORD}")

    monkeypatch.setattr(_System, "fingerprint", fails)
    assert _add(login="stored", secret_ref=f"tenants/{_A}/vcenter-login").status_code == 200
    body = _test_it().text
    assert _states(body) == ["ok", "failed", "not_run"], body
    assert _PASSWORD not in body
    assert [t.name for t in _targets()] == ["vcenter-1"]


def test_adding_and_listing_leave_an_audit_row(vault: _FakeClient) -> None:
    _list()
    assert _add().status_code == 200
    rows = _audit_rows()
    assert [r.tenant_id for r in rows if (r.payload or {}).get("op_id") == "vault.kv.list"] == [_A]
    added = [r for r in rows if r.path == _NEW and r.method == "POST"]
    assert [r.target_id for r in added] == [_targets()[0].id]
