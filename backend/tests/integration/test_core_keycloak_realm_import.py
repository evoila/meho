# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""#4040 — the built-in Keycloak's realm file gives the right claims at login.

The realm file of the Keycloak subchart
(``deploy/charts/meho/charts/keycloak/files/meho-realm.json``) is imported
into a real Keycloak with ``--import-realm``, with the same ``${...}``
environment values the subchart's StatefulSet sets. Then:

1. A person in MEHO-Readers logs in through ``meho-cli``. The backplane's
   own JWT check accepts the token as a ``read_only`` operator of the first
   tenant, without the approver flag. The token also carries the MCP
   audience.
2. The realm has three role groups and no MEHO-SA-Operators or
   MEHO-Approvers group, and no client has an ``approver`` mapper. MEHO
   refuses a person of a MEHO-Approvers group that an admin adds.
3. The three confidential clients authenticate with the secrets from the
   environment, so Keycloak filled the placeholders. ``meho-admin`` can read
   the realm's clients; ``meho-check-runner`` tokens carry only their own
   audience, not ``meho-backplane``.
4. The sign-in page has the MEHO look: its CSS loads from this
   Keycloak, and its fields and security headers are the same as without
   the theme.
5. A device login on ``meho-cli`` starts without PKCE, as ``meho login``
   starts it, and gets a device code.

The login uses the password grant, switched on for ``meho-cli`` by this test
only (people use the device flow); the client's mappers and scopes are the
ones from the file.

The image is the subchart's own pin (``charts/keycloak/values.yaml``). Set
``MEHO_TEST_CORE_KEYCLOAK_IMAGE`` to use a mirror of the same version; the
realm file needs Keycloak 26.6 or newer. Skips when Docker is missing or the
container cannot start.
"""

from __future__ import annotations

import base64
import json
import os
import re
import secrets
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx
import pytest
import yaml
from fastapi import HTTPException

from meho_backplane.auth.agent_token import get_client_credentials_token
from meho_backplane.auth.jwt import clear_jwks_cache, verify_jwt_for_audience
from meho_backplane.auth.keycloak_admin import KeycloakAdminClient
from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.settings import get_settings
from tests._container_ready import start_test_container
from tests.integration.conftest import DOCKER_AVAILABLE, SKIP_REASON

_SUBCHART = (
    Path(__file__).resolve().parents[3] / "deploy" / "charts" / "meho" / "charts" / "keycloak"
)
_PUBLIC_URL = "https://meho.example.test"
_TENANT_ID = "6b0d7c55-41a8-4b52-9a8e-2f3c1d0e9a77"


@dataclass(frozen=True)
class _Keycloak:
    base_url: str
    bootstrap_id: str
    bootstrap_secret: str
    client_secrets: dict[str, str]


def _subchart_image() -> str:
    image = yaml.safe_load((_SUBCHART / "values.yaml").read_text())["image"]
    return f"{image['repository']}@{image['digest']}"


def _wait_for_realm(base_url: str, timeout: float = 120.0) -> None:
    """Poll the realm's discovery document until Keycloak serves it."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            if httpx.get(f"{base_url}/realms/meho/.well-known/openid-configuration").is_success:
                return
        except httpx.TransportError:
            pass
        if time.monotonic() > deadline:
            pytest.fail("Keycloak did not serve realm meho in time")
        time.sleep(2)


def _token(base_url: str, realm: str, data: dict[str, str]) -> httpx.Response:
    return httpx.post(f"{base_url}/realms/{realm}/protocol/openid-connect/token", data=data)


def _bootstrap_headers(kc: _Keycloak) -> dict[str, str]:
    resp = _token(
        kc.base_url,
        "master",
        {
            "grant_type": "client_credentials",
            "client_id": kc.bootstrap_id,
            "client_secret": kc.bootstrap_secret,
        },
    )
    resp.raise_for_status()
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


@contextmanager
def _run_keycloak(**extra_env: str) -> Iterator[_Keycloak]:
    """Start Keycloak with the subchart's realm file imported."""
    if not DOCKER_AVAILABLE:
        pytest.skip(SKIP_REASON)

    from testcontainers.core.container import DockerContainer

    from tests._strategies import wait_for_log_message

    image = os.environ.get("MEHO_TEST_CORE_KEYCLOAK_IMAGE") or _subchart_image()
    kc = _Keycloak(
        base_url="",
        bootstrap_id="meho-bootstrap",
        bootstrap_secret=secrets.token_hex(16),
        client_secrets={
            "meho-admin": secrets.token_hex(16),
            "meho-web": secrets.token_hex(16),
            "meho-check-runner": secrets.token_hex(16),
        },
    )

    # Same values the StatefulSet sets, except the database (the built-in
    # dev store is enough here) and, unless *extra_env* sets them, the
    # fixed public hostname.
    def make() -> DockerContainer:
        container = (
            DockerContainer(image)
            .with_command("start-dev --import-realm")
            .with_env("KC_HTTP_RELATIVE_PATH", "/auth")
            .with_env("KC_BOOTSTRAP_ADMIN_CLIENT_ID", kc.bootstrap_id)
            .with_env("KC_BOOTSTRAP_ADMIN_CLIENT_SECRET", kc.bootstrap_secret)
            .with_env("MEHO_REALM_PUBLIC_URL", _PUBLIC_URL)
            .with_env("MEHO_REALM_TENANT_ID", _TENANT_ID)
            .with_env("MEHO_REALM_TENANT_NAME", "main")
            .with_env("MEHO_REALM_ADMIN_CLIENT_SECRET", kc.client_secrets["meho-admin"])
            .with_env("MEHO_REALM_WEB_CLIENT_SECRET", kc.client_secrets["meho-web"])
            .with_env(
                "MEHO_REALM_CHECK_RUNNER_CLIENT_SECRET", kc.client_secrets["meho-check-runner"]
            )
            .with_volume_mapping(str(_SUBCHART / "files"), "/opt/keycloak/data/import", "ro")
            .with_volume_mapping(
                str(_SUBCHART / "files" / "theme" / "meho"), "/opt/keycloak/themes/meho", "ro"
            )
            .with_exposed_ports(8080)
        )
        for name, value in extra_env.items():
            container = container.with_env(name, value)
        return container

    container = start_test_container(
        make,
        image=image,
        what="Keycloak",
        probe=lambda c: wait_for_log_message(c, "Listening on:", timeout=240),
        timeout=240,
        second_timeout=240,
    )
    try:
        host = container.get_container_host_ip()
        base_url = f"http://{host}:{container.get_exposed_port(8080)}/auth"
        _wait_for_realm(base_url)
        yield _Keycloak(
            base_url=base_url,
            bootstrap_id=kc.bootstrap_id,
            bootstrap_secret=kc.bootstrap_secret,
            client_secrets=kc.client_secrets,
        )
    finally:
        container.stop()


@pytest.fixture(scope="module")
def keycloak() -> Iterator[_Keycloak]:
    """Keycloak without a fixed hostname: the issuer follows the URL the test calls."""
    with _run_keycloak() as kc:
        yield kc


@pytest.fixture(scope="module")
def keycloak_behind_ingress() -> Iterator[_Keycloak]:
    """Keycloak as the subchart starts it: a fixed public address, back channel dynamic.

    The test reaches it on the container port, as a pod reaches the Service.
    """
    with _run_keycloak(
        KC_HOSTNAME=f"{_PUBLIC_URL}/auth",
        KC_HOSTNAME_BACKCHANNEL_DYNAMIC="true",
        KC_PROXY_HEADERS="xforwarded",
    ) as kc:
        yield kc


def _add_person(kc: _Keycloak, username: str, group: str) -> str:
    headers = _bootstrap_headers(kc)
    admin = f"{kc.base_url}/admin/realms/meho"
    password = secrets.token_urlsafe(18)
    httpx.post(
        f"{admin}/users",
        headers=headers,
        json={
            "username": username,
            "enabled": True,
            "email": f"{username}@example.com",
            "emailVerified": True,
            "firstName": "Test",
            "lastName": username,
            "credentials": [{"type": "password", "value": password, "temporary": False}],
        },
    ).raise_for_status()
    user_id = httpx.get(
        f"{admin}/users", headers=headers, params={"username": username, "exact": "true"}
    ).json()[0]["id"]
    group_id = next(
        g["id"]
        for g in httpx.get(f"{admin}/groups", headers=headers, params={"search": group}).json()
        if g["name"] == group
    )
    httpx.put(f"{admin}/users/{user_id}/groups/{group_id}", headers=headers).raise_for_status()
    return password


def _allow_password_grant_on_cli(kc: _Keycloak) -> None:
    headers = _bootstrap_headers(kc)
    admin = f"{kc.base_url}/admin/realms/meho"
    client = httpx.get(f"{admin}/clients", headers=headers, params={"clientId": "meho-cli"}).json()[
        0
    ]
    client["directAccessGrantsEnabled"] = True
    httpx.put(f"{admin}/clients/{client['id']}", headers=headers, json=client).raise_for_status()


async def _login(
    kc: _Keycloak, username: str, group: str, monkeypatch: pytest.MonkeyPatch, audience: str
) -> Operator:
    password = _add_person(kc, username, group)
    _allow_password_grant_on_cli(kc)
    resp = _token(
        kc.base_url,
        "meho",
        {
            "grant_type": "password",
            "client_id": "meho-cli",
            "username": username,
            "password": password,
            "scope": "openid",
        },
    )
    resp.raise_for_status()
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", f"{kc.base_url}/realms/meho")
    get_settings.cache_clear()
    clear_jwks_cache()
    return await verify_jwt_for_audience(
        f"Bearer {resp.json()['access_token']}", expected_audience=audience
    )


async def test_reader_gets_tenant_and_role_from_the_group(
    keycloak: _Keycloak, monkeypatch: pytest.MonkeyPatch
) -> None:
    operator = await _login(keycloak, "reader", "MEHO-Readers", monkeypatch, "meho-backplane")
    assert str(operator.tenant_id) == _TENANT_ID
    assert operator.tenant_role is TenantRole.READ_ONLY
    assert operator.approver is False


def test_the_realm_has_three_role_groups_and_no_approver_group(keycloak: _Keycloak) -> None:
    groups = httpx.get(
        f"{keycloak.base_url}/admin/realms/meho/groups", headers=_bootstrap_headers(keycloak)
    ).json()
    names = {g["name"] for g in groups}
    assert {"MEHO-Readers", "MEHO-Operators", "MEHO-Admins", "MEHO-Platform-Admins"} <= names
    assert not names & {"MEHO-SA-Operators", "MEHO-Approvers"}


async def test_a_person_of_a_retired_group_is_refused(
    keycloak: _Keycloak, monkeypatch: pytest.MonkeyPatch
) -> None:
    admin = f"{keycloak.base_url}/admin/realms/meho"
    httpx.post(
        f"{admin}/groups",
        headers=_bootstrap_headers(keycloak),
        json={
            "name": "MEHO-Approvers",
            "attributes": {
                "tenant_id": [_TENANT_ID],
                "tenant_role": ["read_only"],
                "approver": ["true"],
            },
        },
    ).raise_for_status()
    with pytest.raises(HTTPException) as refused:
        await _login(keycloak, "approver", "MEHO-Approvers", monkeypatch, f"{_PUBLIC_URL}/mcp")
    assert refused.value.status_code == 401
    assert str(refused.value.detail).startswith("retired_role_group: ")
    assert "MEHO-Approvers" in str(refused.value.detail)


def _token_claims(access_token: str) -> dict[str, Any]:
    payload = access_token.split(".")[1]
    claims: dict[str, Any] = json.loads(
        base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
    )
    return claims


def test_one_tenant_login_lists_one_tenant(keycloak: _Keycloak) -> None:
    """The ``meho-tenants`` mapper lists the one tenant; the old claims stay."""
    password = _add_person(keycloak, "operator-one", "MEHO-Operators")
    _allow_password_grant_on_cli(keycloak)
    resp = _token(
        keycloak.base_url,
        "meho",
        {
            "grant_type": "password",
            "client_id": "meho-cli",
            "username": "operator-one",
            "password": password,
            "scope": "openid",
        },
    )
    resp.raise_for_status()
    claims = _token_claims(resp.json()["access_token"])
    assert claims["meho_tenants"] == [f"{_TENANT_ID}:main:Operators"]
    assert claims["tenant_id"] == _TENANT_ID
    assert claims["tenant_role"] == "operator"
    assert "approver" not in claims
    # The realm names its sign-in levels (#6281), but a normal login keeps
    # acr "1": only the approval sign-in flow reaches the named level 2.
    assert claims["acr"] == "1"


def test_confidential_clients_use_the_secrets_from_the_environment(keycloak: _Keycloak) -> None:
    introspect = f"{keycloak.base_url}/realms/meho/protocol/openid-connect/token/introspect"

    def client_check(client_id: str, secret: str) -> int:
        # The introspection endpoint checks the client's secret first.
        return httpx.post(
            introspect, data={"token": "x", "client_id": client_id, "client_secret": secret}
        ).status_code

    for client_id, secret in keycloak.client_secrets.items():
        assert client_check(client_id, secret) == 200, client_id
        assert client_check(client_id, "wrong-secret") == 401, client_id

    def grant(client_id: str) -> httpx.Response:
        return _token(
            keycloak.base_url,
            "meho",
            {
                "grant_type": "client_credentials",
                "client_id": client_id,
                "client_secret": keycloak.client_secrets[client_id],
            },
        )

    admin = grant("meho-admin")
    assert admin.status_code == 200, admin.text
    clients = httpx.get(
        f"{keycloak.base_url}/admin/realms/meho/clients",
        headers={"Authorization": f"Bearer {admin.json()['access_token']}"},
        params={"clientId": "meho-cli"},
    )
    assert clients.status_code == 200
    assert clients.json()[0]["clientId"] == "meho-cli"

    runner = grant("meho-check-runner")
    assert runner.status_code == 200, runner.text
    claims = httpx.post(
        introspect,
        data={
            "token": runner.json()["access_token"],
            "client_id": "meho-check-runner",
            "client_secret": keycloak.client_secrets["meho-check-runner"],
        },
    ).json()
    audience = claims["aud"] if isinstance(claims["aud"], list) else [claims["aud"]]
    assert "meho-check-runner" in audience
    assert "meho-backplane" not in audience


def test_device_login_on_the_cli_client_needs_no_pkce(keycloak: _Keycloak) -> None:
    """``meho login`` starts a device login without PKCE and gets a device code.

    Keycloak checks PKCE at the device login the same way as at the browser
    sign-in. A required PKCE method on ``meho-cli`` refuses the request with
    ``invalid_request`` ("Missing parameter: code_challenge_method").
    """
    resp = httpx.post(
        f"{keycloak.base_url}/realms/meho/protocol/openid-connect/auth/device",
        data={"client_id": "meho-cli", "scope": "openid"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["device_code"]
    assert body["user_code"]
    assert body["verification_uri"]


def test_imported_realm_remembers_the_browser_and_offers_passkeys(keycloak: _Keycloak) -> None:
    """Keycloak reads the remember-me and passkey settings of the realm file.

    The browser flow of a new realm has the step that skips the one-time code
    after a passkey login, and people can add a passkey themselves.
    """
    headers = _bootstrap_headers(keycloak)
    admin = f"{keycloak.base_url}/admin/realms/meho"
    realm = httpx.get(admin, headers=headers).json()
    assert realm["rememberMe"] is True
    assert realm["ssoSessionIdleTimeoutRememberMe"] == 30 * 24 * 3600
    assert realm["ssoSessionMaxLifespanRememberMe"] == 30 * 24 * 3600
    assert realm["webAuthnPolicyPasswordlessPasskeysEnabled"] is True
    assert realm["webAuthnPolicyPasswordlessUserVerificationRequirement"] == "required"
    assert realm["webAuthnPolicyPasswordlessResidentKey"] == "required"

    executions = httpx.get(
        f"{admin}/authentication/flows/browser/executions", headers=headers
    ).json()
    assert "conditional-credential" in {e.get("providerId") for e in executions}

    register = httpx.get(
        f"{admin}/authentication/required-actions/webauthn-register-passwordless",
        headers=headers,
    ).json()
    assert register["enabled"] is True


async def test_backplane_reaches_keycloak_through_the_service_address(
    keycloak_behind_ingress: _Keycloak, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#4591: discovery and tokens over the Service address, the public issuer in tokens.

    The backplane's settings are the ones the chart derives for the built-in
    Keycloak; the test talks plain HTTP to the container port, as a pod does
    to the Service.
    """
    kc = keycloak_behind_ingress
    internal = f"{kc.base_url}/realms/meho"
    issuer = f"{_PUBLIC_URL}/auth/realms/meho"

    discovery = httpx.get(f"{internal}/.well-known/openid-configuration").json()
    assert discovery["issuer"] == issuer
    assert discovery["authorization_endpoint"].startswith(issuer)
    assert discovery["jwks_uri"].startswith(internal)
    assert discovery["token_endpoint"].startswith(internal)

    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", issuer)
    monkeypatch.setenv("KEYCLOAK_DISCOVERY_URL", internal)
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("KEYCLOAK_ADMIN_URL", f"{kc.base_url}/admin/realms/meho")
    monkeypatch.setenv("KEYCLOAK_ADMIN_CLIENT_ID", "meho-admin")
    monkeypatch.setenv("KEYCLOAK_ADMIN_CLIENT_SECRET", kc.client_secrets["meho-admin"])
    get_settings.cache_clear()
    clear_jwks_cache()
    settings = get_settings()

    # The Admin REST API with the meho-admin client: register an agent
    # principal, then log in as it through the token endpoint the agent
    # runs use, and check its token with the backplane's own JWT check.
    async with KeycloakAdminClient.from_settings(settings) as admin:
        internal_id = await admin.create_client(
            client_id="agent:service-url-check",
            name="service-url-check",
            tenant_id=_TENANT_ID,
            owner_sub="test",
            audience="meho-backplane",
            tenant_role="operator",
        )
        secret = await admin.get_client_secret(internal_id)
    token = await get_client_credentials_token(
        issuer_url=settings.keycloak_discovery_base,
        client_id="agent:service-url-check",
        client_secret=secret,
        audience="meho-backplane",
    )
    operator = await verify_jwt_for_audience(f"Bearer {token}", expected_audience="meho-backplane")
    assert str(operator.tenant_id) == _TENANT_ID
    assert operator.tenant_role is TenantRole.OPERATOR


def _set_ssl_required(kc: _Keycloak, value: str) -> None:
    httpx.put(
        f"{kc.base_url}/admin/realms/meho",
        headers=_bootstrap_headers(kc),
        json={"sslRequired": value},
    ).raise_for_status()


def _admin_grant_status(kc: _Keycloak) -> int:
    return _token(
        kc.base_url,
        "meho",
        {
            "grant_type": "client_credentials",
            "client_id": "meho-admin",
            "client_secret": kc.client_secrets["meho-admin"],
        },
    ).status_code


def test_fixed_https_address_lets_pods_call_over_plain_http(
    keycloak_behind_ingress: _Keycloak,
) -> None:
    """#4591: the realm's ``sslRequired`` never blocks the Service address.

    Keycloak checks the scheme of the frontend address, which
    ``KC_HOSTNAME=https://<host>/auth`` fixes to https. So a pod's plain HTTP
    call through the Service passes even with ``sslRequired: all``, whatever
    the pod's own address.
    """
    _set_ssl_required(keycloak_behind_ingress, "all")
    try:
        assert _admin_grant_status(keycloak_behind_ingress) == 200
    finally:
        _set_ssl_required(keycloak_behind_ingress, "external")


def test_without_a_fixed_address_the_check_does_apply(keycloak: _Keycloak) -> None:
    """The control for the test above: without ``KC_HOSTNAME`` the request decides."""
    _set_ssl_required(keycloak, "all")
    try:
        assert _admin_grant_status(keycloak) == 403
    finally:
        _set_ssl_required(keycloak, "external")


_SECURITY_HEADERS = (
    "content-security-policy",
    "content-security-policy-report-only",
    "referrer-policy",
    "strict-transport-security",
    "x-content-type-options",
    "x-frame-options",
    "x-robots-tag",
)


def _set_login_theme(kc: _Keycloak, theme: str) -> None:
    httpx.put(
        f"{kc.base_url}/admin/realms/meho",
        headers=_bootstrap_headers(kc),
        json={"loginTheme": theme},
    ).raise_for_status()


def _sign_in_page(kc: _Keycloak) -> httpx.Response:
    page = httpx.get(
        f"{kc.base_url}/realms/meho/protocol/openid-connect/auth",
        params={
            "client_id": "meho-web",
            "response_type": "code",
            "redirect_uri": f"{_PUBLIC_URL}/ui/auth/callback",
            "scope": "openid",
            "state": "s",
            "code_challenge": "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM",
            "code_challenge_method": "S256",
        },
    )
    assert page.status_code == 200, page.text
    return page


def _style_sheets(page: httpx.Response) -> list[str]:
    links = re.findall(r'<link href="([^"]+)" rel="stylesheet"', page.text)
    return [urljoin(str(page.url), link) for link in links]


def test_the_sign_in_page_has_the_meho_look_and_loads_it_from_this_keycloak(
    keycloak: _Keycloak,
) -> None:
    page = _sign_in_page(keycloak)
    sheets = _style_sheets(page)
    own = [url for url in sheets if "/login/meho/" in url]
    assert [url.rsplit("/", 1)[1] for url in own] == [
        "styles.css",
        "meho-brand.css",
        "meho-login.css",
    ]

    host = urlsplit(keycloak.base_url).netloc
    for sheet in sheets:
        assert urlsplit(sheet).netloc == host
        reply = httpx.get(sheet)
        assert reply.status_code == 200, sheet
        if sheet.endswith(("meho-brand.css", "meho-login.css")):
            assert "url(" not in reply.text


def test_the_theme_changes_no_field_and_no_security_header(keycloak: _Keycloak) -> None:
    def seen() -> tuple[list[str], dict[str, str | None], bool]:
        page = _sign_in_page(keycloak)
        fields = re.findall(r'<input[^>]*?name="([^"]+)"', page.text)
        headers = {name: page.headers.get(name) for name in _SECURITY_HEADERS}
        return fields, headers, "/login/meho/" in page.text

    fields, headers, themed = seen()
    assert themed
    assert {"username", "password", "rememberMe"} <= set(fields)
    assert headers["content-security-policy"]
    _set_login_theme(keycloak, "keycloak.v2")
    try:
        assert seen() == (fields, headers, False)
    finally:
        _set_login_theme(keycloak, "meho")
