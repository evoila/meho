# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A connector package names its logins with the kit's ``login_request``.

The made-up package class imports MEHO only through the connector kit. It sends its
login itself, outside ``auth_headers``, with ``kit.send_login_request``. Once
it declares ``names_its_logins = True``:

* the login follows a redirect on the same scheme, host and port, and no
  redirect to another host, scheme or port;
* a change request of the package gets the change rule, also inside
  ``kit.login_request()``.

Names and addresses are made up; every answer comes from ``respx``.
"""

from __future__ import annotations

import types
from collections.abc import Iterator
from typing import Any
from uuid import UUID

import httpx
import meho_connector_kit as kit
import pytest
import respx
from scripts.write_connector_kit_names import build_names, compare

from meho_backplane import connector_packages
from meho_backplane.auth.operator import TenantRole
from meho_backplane.settings import get_settings

_BASE = "https://kitpkg.example.test"
#: A made-up connector folder that a made-up package installed.
_FOLDER = "mehotestkitloginfolder"


def _operator() -> kit.Operator:
    return kit.Operator(
        sub="op-kit-login",
        name=None,
        email=None,
        raw_jwt="made-up.jwt",
        tenant_id=UUID(int=0),
        tenant_role=TenantRole.OPERATOR,
    )


def _target() -> Any:
    return types.SimpleNamespace(
        name="kitpkg",
        host="kitpkg.example.test",
        port=443,
        id="33333333-3333-3333-3333-333333333333",
        tenant_id="00000000-0000-0000-0000-000000000000",
        auth_model="impersonation",
        verify_tls=True,
        tls_ca_pin=None,
        tls_server_name=None,
        extras={},
        secret_ref=None,
    )


class _KitPackageConnector(kit.HttpConnector):
    """A connector of a package that names its login through the kit."""

    product = "kit-login-test"
    names_its_logins = True

    async def auth_headers(self, target: Any, operator: kit.Operator) -> dict[str, str]:
        return {"Authorization": "Bearer made-up"}

    async def fingerprint(self, target: Any, operator: Any = None) -> Any:  # type: ignore[override]
        raise NotImplementedError

    async def probe(self, target: Any) -> Any:
        raise NotImplementedError

    async def execute(self, target: Any, op_id: str, params: dict[str, Any]) -> Any:  # type: ignore[override]
        raise NotImplementedError

    async def log_in(self, target: Any) -> httpx.Response:
        """The package's own login, outside ``auth_headers``, sent with the kit."""
        return await kit.send_login_request(
            self, target, "POST", "/api/session", json={"user": "made-up"}
        )


@pytest.fixture(autouse=True, scope="module")
def _class_in_the_made_up_folder() -> Iterator[None]:
    """Place the test class in the made-up folder while this file's tests run.

    The version-range test walks every connector class in
    ``meho_backplane.connectors.``. The class gets its own module name back
    when this file ends, so that test never sees it.
    """
    saved = _KitPackageConnector.__module__
    _KitPackageConnector.__module__ = f"meho_backplane.connectors.{_FOLDER}.connector"
    yield
    _KitPackageConnector.__module__ = saved


@pytest.fixture(autouse=True)
def _settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    monkeypatch.delenv("REDIRECT_ON_CHANGE_RESULT", raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture(autouse=True)
def _installed_package() -> Iterator[None]:
    """Record the made-up folder as installed by a package, as the start check does."""
    saved = dict(connector_packages._installed_folders)
    connector_packages.record_installed_connector_packages(
        {**saved, _FOLDER: "made-up-kit-login-package"}
    )
    yield
    connector_packages.record_installed_connector_packages(saved)


def test_the_kit_exports_login_request() -> None:
    assert "login_request" in kit.__all__
    assert "send_login_request" in kit.__all__
    assert _KitPackageConnector.uses_change_rule() is True


def test_the_login_names_raise_only_the_second_kit_number() -> None:
    names = build_names()
    older = {
        name: entry
        for name, entry in names.items()
        if name not in ("login_request", "send_login_request")
    }
    changes = compare(older, names)
    assert changes.added == ["login_request", "send_login_request"]
    assert changes.level == "second"


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
async def test_a_login_named_through_the_kit_follows_a_same_origin_redirect(status: int) -> None:
    conn = _KitPackageConnector()
    async with respx.mock(base_url=_BASE, assert_all_called=False) as mock:
        mock.post("/api/session").respond(status, headers={"Location": "/api/v2/session"})
        again = mock.route(path="/api/v2/session").respond(200, json={"token": "made-up"})
        resp = await conn.log_in(_target())
    await conn.aclose()
    assert resp.status_code == 200
    assert again.call_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "location",
    [
        "https://other.example.test/api/v2/session",
        "http://kitpkg.example.test/api/v2/session",
        "https://kitpkg.example.test:8443/api/v2/session",
    ],
    ids=["other-host", "other-scheme", "other-port"],
)
async def test_a_login_named_through_the_kit_never_goes_to_another_origin(location: str) -> None:
    conn = _KitPackageConnector()
    with respx.mock(assert_all_called=False) as mock:
        mock.post(f"{_BASE}/api/session").respond(307, headers={"Location": location})
        elsewhere = mock.route(url=location).respond(200, json={"token": "made-up"})
        resp = await conn.log_in(_target())
    await conn.aclose()
    assert resp.status_code == 307
    assert elsewhere.call_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [301, 302, 303])
async def test_a_change_of_the_package_gets_the_change_rule(status: int) -> None:
    conn = _KitPackageConnector()
    async with respx.mock(base_url=_BASE, assert_all_called=False) as mock:
        mock.put("/items/7").respond(status, headers={"Location": "/jobs/42"})
        job = mock.route(path="/jobs/42").respond(200, json={"ok": True})
        with pytest.raises(httpx.HTTPStatusError) as ended:
            await conn._post_json(_target(), "/items/7", operator=_operator(), verb="PUT")
    await conn.aclose()
    assert ended.value.response.status_code == status
    assert job.call_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [301, 302, 303])
async def test_an_operation_inside_the_login_block_gets_the_change_rule(status: int) -> None:
    conn = _KitPackageConnector()
    async with respx.mock(base_url=_BASE, assert_all_called=False) as mock:
        mock.put("/items/7").respond(status, headers={"Location": "/jobs/42"})
        job = mock.route(path="/jobs/42").respond(200, json={"ok": True})
        with kit.login_request(), pytest.raises(httpx.HTTPStatusError) as ended:
            await conn._post_json(_target(), "/items/7", operator=_operator(), verb="PUT")
    await conn.aclose()
    assert ended.value.response.status_code == status
    assert job.call_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    ["/api/session", f"{_BASE}/api/session", f"{_BASE}:443/api/session"],
    ids=["path", "full-address-same-host", "full-address-same-host-port-named"],
)
async def test_a_login_on_the_target_host_uses_the_tls_server_name(url: str) -> None:
    conn = _KitPackageConnector()
    target = _target()
    target.tls_server_name = "appliance.example.test"
    async with respx.mock(base_url=_BASE) as mock:
        login = mock.post("/api/session").respond(200, json={"token": "made-up"})
        await kit.send_login_request(conn, target, "POST", url, json={"user": "made-up"})
    await conn.aclose()
    assert login.calls.last.request.extensions["sni_hostname"] == "appliance.example.test"


@pytest.mark.asyncio
async def test_a_login_on_another_host_has_no_tls_server_name() -> None:
    conn = _KitPackageConnector()
    target = _target()
    target.tls_server_name = "appliance.example.test"
    with respx.mock() as mock:
        login = mock.post("https://sso.example.test/api/session").respond(200, json={})
        await kit.send_login_request(
            conn, target, "POST", "https://sso.example.test/api/session", json={}
        )
    await conn.aclose()
    assert "sni_hostname" not in login.calls.last.request.extensions


@pytest.mark.asyncio
async def test_a_login_on_another_port_of_the_target_host_has_no_tls_server_name() -> None:
    conn = _KitPackageConnector()
    target = _target()
    target.tls_server_name = "appliance.example.test"
    with respx.mock() as mock:
        login = mock.post(f"{_BASE}:8443/api/session").respond(200, json={})
        await kit.send_login_request(conn, target, "POST", f"{_BASE}:8443/api/session", json={})
    await conn.aclose()
    assert "sni_hostname" not in login.calls.last.request.extensions
