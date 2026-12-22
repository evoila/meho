# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""#4590 — the login role groups work on the Keycloak MEHO ships.

The Keycloak subchart imports
``deploy/charts/meho/charts/keycloak/files/meho-realm.json`` and the realm
stage of the ``bootstrap`` Job makes the first admin (as in
``test_core_keycloak_realm_import.py`` and ``test_core_bootstrap_keycloak.py``).
Against that real Keycloak:

1. A new person in exactly one of the three role groups logs in and gets
   that group's ``tenant_id``, ``tenant_role`` and ``approver``; the
   backplane's own JWT check accepts the token with the same role.
2. Once the person leaves the group, the next login has no ``tenant_id``
   and MEHO answers ``401 missing_tenant_claim``. A refresh of the session
   from before the change loses the claim too: Keycloak runs the client's
   mappers again on every refresh, with the person's current groups.
3. The first admin is in MEHO-Admins and MEHO-Platform-Admins, and the
   realm has no approver login and no MEHO-SA-Operators or MEHO-Approvers
   group. A person in MEHO-Operators clears the approvals plane. (The full
   ask-and-approve path through the REST API runs on the built-in realm in
   ``test_core_bootstrap_keycloak.py``.)
4. The team groups of the policy file's bindings, set up as
   ``docs-site/install/keycloak-realm.md`` says (full group paths on, the
   ``meho-groups`` mapper): a person only in the sub-group
   ``/MEHO-Operators/Network`` gets the full path in ``groups``, the group
   attribute in ``meho_groups`` and the tenant and role of the parent
   group, and a binding by path and one by attribute both match. The test
   puts the client's mappers back when it is done.

The login is the authorization-code + PKCE sign-in on ``meho-cli`` (the
client's own standard flow, with no password grant switched on).

It uses the subchart's image (``MEHO_TEST_CORE_KEYCLOAK_IMAGE`` for a
mirror) and skips when Docker is missing.
"""

from __future__ import annotations

import base64
import hashlib
import html
import json
import os
import re
import secrets
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi import HTTPException

from meho_backplane.auth.jwt import clear_jwks_cache, verify_jwt_for_audience
from meho_backplane.auth.operator import Operator, PrincipalKind, RoleGroup, TenantRole
from meho_backplane.auth.rbac import require_approvals_access
from meho_backplane.core.keycloak import (
    ADMIN_SECRET_ENV,
    BOOTSTRAP_ID_ENV,
    BOOTSTRAP_SECRET_ENV,
    HttpAdmin,
    finish_realm,
)
from meho_backplane.policy.bindings import bind, bindings_from_document, token_groups
from meho_backplane.settings import get_settings
from tests._container_ready import start_test_container
from tests.integration.conftest import DOCKER_AVAILABLE, SKIP_REASON
from tests.integration.test_core_bootstrap_keycloak import _FakeStore, _plan
from tests.integration.test_core_keycloak_realm_import import _subchart_image, _wait_for_realm

_REALM_FILE = (
    Path(__file__).resolve().parents[3]
    / "deploy"
    / "charts"
    / "meho"
    / "charts"
    / "keycloak"
    / "files"
    / "meho-realm.json"
)
_PUBLIC_URL = "https://meho.example.test"
_TENANT_ID = "6b0d7c55-41a8-4b52-9a8e-2f3c1d0e9a77"
_BACKPLANE_AUDIENCE = "meho-backplane"
_LOGIN_CLIENT = "meho-cli"

# The three role groups and what a member must get (docs/decisions/login-role-groups.md).
# The second value says whether the token carries the `approver` claim.
_ROLE_GROUPS = {
    "MEHO-Readers": (TenantRole.READ_ONLY, False),
    "MEHO-Operators": (TenantRole.OPERATOR, False),
    "MEHO-Admins": (TenantRole.TENANT_ADMIN, False),
}


@dataclass
class _Site:
    """One Keycloak realm set up the way MEHO sets it up."""

    base_url: str
    realm: str
    headers: Callable[[], dict[str, str]]
    admin_username: str
    admin_password: str

    @property
    def admin_url(self) -> str:
        return f"{self.base_url}/admin/realms/{self.realm}"

    @property
    def issuer(self) -> str:
        return f"{self.base_url}/realms/{self.realm}"


# --- Keycloak Admin API helpers ----------------------------------------------


def _token(site: _Site, data: dict[str, str]) -> httpx.Response:
    return httpx.post(f"{site.issuer}/protocol/openid-connect/token", data=data)


def _claims(access_token: str) -> dict[str, Any]:
    """The token's payload, unverified (the backplane check verifies it)."""
    payload = access_token.split(".")[1]
    return dict(json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))))


def _group_id(site: _Site, name: str) -> str:
    groups = httpx.get(
        f"{site.admin_url}/groups", headers=site.headers(), params={"search": name}
    ).json()
    return str(next(g["id"] for g in groups if g["name"] == name))


def _user_id(site: _Site, username: str) -> str:
    users = httpx.get(
        f"{site.admin_url}/users",
        headers=site.headers(),
        params={"username": username, "exact": "true"},
    ).json()
    assert len(users) == 1, username
    return str(users[0]["id"])


def _user_groups(site: _Site, username: str) -> set[str]:
    resp = httpx.get(
        f"{site.admin_url}/users/{_user_id(site, username)}/groups", headers=site.headers()
    )
    resp.raise_for_status()
    return {g["name"] for g in resp.json()}


def _add_person(site: _Site, username: str, group: str) -> tuple[str, str]:
    """Make a person with a full profile, only in *group*; return (id, password)."""
    password = secrets.token_urlsafe(18)
    httpx.post(
        f"{site.admin_url}/users",
        headers=site.headers(),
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
    user_id = _user_id(site, username)
    httpx.put(
        f"{site.admin_url}/users/{user_id}/groups/{_group_id(site, group)}",
        headers=site.headers(),
    ).raise_for_status()
    assert _user_groups(site, username) == {group}
    return user_id, password


_CLI_REDIRECT_URI = "http://127.0.0.1:18765/cb"


def _form_action(page: httpx.Response, form_id: str) -> str:
    match = re.search(rf'<form[^>]*id="{form_id}"[^>]*action="([^"]+)"', page.text) or re.search(
        rf'<form[^>]*action="([^"]+)"[^>]*id="{form_id}"', page.text
    )
    assert match, f"no form {form_id!r} in page (HTTP {page.status_code}): {page.text[:400]}"
    return html.unescape(match.group(1))


def _finish_first_login(site: _Site, username: str) -> None:
    """What the person's first browser login does, minus a new password.

    Clears required actions (password change, TOTP setup) and fills the
    profile so the sign-in completes with username and password alone.
    """
    user_id = _user_id(site, username)
    user = httpx.get(f"{site.admin_url}/users/{user_id}", headers=site.headers()).json()
    user["requiredActions"] = []
    user.setdefault("firstName", "Test")
    user.setdefault("lastName", username)
    user.setdefault("email", f"{username}@example.com")
    httpx.put(
        f"{site.admin_url}/users/{user_id}", headers=site.headers(), json=user
    ).raise_for_status()


def _browser_login(site: _Site, username: str, password: str) -> dict[str, Any]:
    """Run ``meho-cli``'s authorization-code + PKCE sign-in; return the token response.

    Keycloak stamps ``auth_time`` on interactive browser/device sessions (via
    its ``basic`` scope) and omits it on direct password grants. MEHO requires
    ``auth_time`` to count a token as a person.
    """
    oidc = f"{site.issuer}/protocol/openid-connect"
    verifier = secrets.token_urlsafe(48)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    )
    jar: dict[str, str] = {}

    def send(
        client: httpx.Client,
        method: str,
        url: str,
        *,
        params: dict[str, str] | None = None,
        data: dict[str, str] | None = None,
    ) -> httpx.Response:
        cookie = "; ".join(f"{name}={value}" for name, value in jar.items())
        resp = client.request(method, url, params=params, data=data, headers={"Cookie": cookie})
        jar.update(resp.cookies.items())
        return resp

    with httpx.Client(follow_redirects=False, timeout=30) as client:
        page = send(
            client,
            "GET",
            f"{oidc}/auth",
            params={
                "client_id": _LOGIN_CLIENT,
                "response_type": "code",
                "redirect_uri": _CLI_REDIRECT_URI,
                "scope": "openid",
                "state": secrets.token_urlsafe(12),
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            },
        )
        assert page.status_code == 200, f"{username}: HTTP {page.status_code}: {page.text[:400]}"
        resp = send(
            client,
            "POST",
            _form_action(page, "kc-form-login"),
            data={"username": username, "password": password},
        )
        location = resp.headers.get("location", "")
        query = parse_qs(urlparse(location).query)
        assert "code" in query, f"{username}: no code (HTTP {resp.status_code}): {location}"
        token = _token(
            site,
            {
                "grant_type": "authorization_code",
                "client_id": _LOGIN_CLIENT,
                "code": query["code"][0],
                "redirect_uri": _CLI_REDIRECT_URI,
                "code_verifier": verifier,
            },
        )
        assert token.status_code == 200, f"{username}: {token.text}"
        return dict(token.json())


async def _verify(site: _Site, access_token: str, monkeypatch: pytest.MonkeyPatch) -> Operator:
    """Check *access_token* with the backplane's own JWT check."""
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", site.issuer)
    get_settings.cache_clear()
    clear_jwks_cache()
    return await verify_jwt_for_audience(
        f"Bearer {access_token}", expected_audience=_BACKPLANE_AUDIENCE
    )


# --- The site ------------------------------------------------------------------


@pytest.fixture(scope="module")
def site() -> Iterator[_Site]:
    """The subchart's realm file imported, then the bootstrap Job's realm stage."""
    if not DOCKER_AVAILABLE:
        pytest.skip(SKIP_REASON)

    import asyncio

    from testcontainers.core.container import DockerContainer

    from tests._strategies import wait_for_log_message

    env = {
        BOOTSTRAP_ID_ENV: "meho-bootstrap",
        BOOTSTRAP_SECRET_ENV: secrets.token_hex(16),
        "MEHO_REALM_PUBLIC_URL": _PUBLIC_URL,
        "MEHO_REALM_TENANT_ID": _TENANT_ID,
        "MEHO_REALM_TENANT_NAME": "main",
        ADMIN_SECRET_ENV: secrets.token_hex(16),
        "MEHO_REALM_WEB_CLIENT_SECRET": secrets.token_hex(16),
        "MEHO_REALM_CHECK_RUNNER_CLIENT_SECRET": secrets.token_hex(16),
    }
    image = os.environ.get("MEHO_TEST_CORE_KEYCLOAK_IMAGE") or _subchart_image()

    def make() -> DockerContainer:
        return (
            DockerContainer(image)
            .with_command("start-dev --import-realm")
            .with_env("KC_HTTP_RELATIVE_PATH", "/auth")
            .with_env("KC_BOOTSTRAP_ADMIN_CLIENT_ID", env[BOOTSTRAP_ID_ENV])
            .with_env("KC_BOOTSTRAP_ADMIN_CLIENT_SECRET", env[BOOTSTRAP_SECRET_ENV])
            .with_env("MEHO_REALM_PUBLIC_URL", _PUBLIC_URL)
            .with_env("MEHO_REALM_TENANT_ID", _TENANT_ID)
            .with_env("MEHO_REALM_TENANT_NAME", "main")
            .with_env("MEHO_REALM_ADMIN_CLIENT_SECRET", env[ADMIN_SECRET_ENV])
            .with_env("MEHO_REALM_WEB_CLIENT_SECRET", env["MEHO_REALM_WEB_CLIENT_SECRET"])
            .with_env(
                "MEHO_REALM_CHECK_RUNNER_CLIENT_SECRET",
                env["MEHO_REALM_CHECK_RUNNER_CLIENT_SECRET"],
            )
            .with_volume_mapping(str(_REALM_FILE.parent), "/opt/keycloak/data/import", "ro")
            .with_exposed_ports(8080)
        )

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

        store = _FakeStore()

        async def run_stage() -> None:
            async with httpx.AsyncClient(base_url=base_url, timeout=30) as http:
                await finish_realm(_plan(), env, HttpAdmin(http), store)

        asyncio.run(run_stage())
        first_login = store.secrets["rel-core-first-login"]

        def headers() -> dict[str, str]:
            resp = httpx.post(
                f"{base_url}/realms/meho/protocol/openid-connect/token",
                data={
                    "grant_type": "client_credentials",
                    "client_id": "meho-admin",
                    "client_secret": env[ADMIN_SECRET_ENV],
                },
            )
            resp.raise_for_status()
            return {"Authorization": f"Bearer {resp.json()['access_token']}"}

        site = _Site(
            base_url=base_url,
            realm="meho",
            headers=headers,
            admin_username=first_login["admin_username"],
            admin_password=first_login["admin_password"],
        )
        yield site
    finally:
        container.stop()


# --- 1. Each group gives its tenant and role ---------------------------------


@pytest.mark.parametrize("group", list(_ROLE_GROUPS))
async def test_member_of_one_group_gets_its_tenant_and_role(
    site: _Site, group: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    want_role, want_approver = _ROLE_GROUPS[group]
    username = f"member-{group.lower()}"
    _, password = _add_person(site, username, group)

    access_token = _browser_login(site, username, password)["access_token"]
    claims = _claims(access_token)
    assert claims.get("tenant_id") == _TENANT_ID
    assert claims.get("tenant_role") == want_role.value
    if want_approver:
        assert claims.get("approver") is True
    else:
        assert "approver" not in claims
    assert "platform_admin" not in claims

    operator = await _verify(site, access_token, monkeypatch)
    assert str(operator.tenant_id) == _TENANT_ID
    assert operator.tenant_role is want_role
    assert operator.approver is False
    assert operator.self_approver is False
    assert operator.platform_admin is False


# --- 2. Leaving the group takes the access away -------------------------------


async def test_leaving_the_group_removes_the_tenant_from_new_logins_and_refreshes(
    site: _Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    username = "leaver"
    user_id, password = _add_person(site, username, "MEHO-Operators")

    before = _browser_login(site, username, password)
    operator = await _verify(site, before["access_token"], monkeypatch)
    assert operator.tenant_role is TenantRole.OPERATOR

    httpx.delete(
        f"{site.admin_url}/users/{user_id}/groups/{_group_id(site, 'MEHO-Operators')}",
        headers=site.headers(),
    ).raise_for_status()
    assert _user_groups(site, username) == set()

    # A new login has no tenant, and MEHO refuses it.
    after = _browser_login(site, username, password)
    claims = _claims(after["access_token"])
    for claim in ("tenant_id", "tenant_role", "approver"):
        assert claim not in claims, claim
    with pytest.raises(HTTPException) as refused:
        await _verify(site, after["access_token"], monkeypatch)
    assert refused.value.status_code == 401
    assert str(refused.value.detail).startswith("missing_tenant_claim"), refused.value.detail

    # The session from before the change: Keycloak accepts the refresh (the
    # session is still valid) but builds the new access token from the
    # person's current groups, so the tenant is gone there too. The access
    # token issued before the change stays valid until it expires.
    refreshed = _token(
        site,
        {
            "grant_type": "refresh_token",
            "client_id": _LOGIN_CLIENT,
            "refresh_token": before["refresh_token"],
        },
    )
    assert refreshed.status_code == 200, refreshed.text
    claims = _claims(refreshed.json()["access_token"])
    for claim in ("tenant_id", "tenant_role", "approver"):
        assert claim not in claims, claim
    with pytest.raises(HTTPException) as refused:
        await _verify(site, refreshed.json()["access_token"], monkeypatch)
    assert str(refused.value.detail).startswith("missing_tenant_claim"), refused.value.detail


# --- 3. The one person the setup makes ---------------------------------------


async def test_first_admin_gets_its_groups_and_the_realm_has_no_approver_login(
    site: _Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _user_groups(site, site.admin_username) == {"MEHO-Admins", "MEHO-Platform-Admins"}
    users = httpx.get(f"{site.admin_url}/users", headers=site.headers()).json()
    assert site.admin_username in {user["username"] for user in users}
    assert "approver" not in {user["username"] for user in users}
    groups = {
        g["name"] for g in httpx.get(f"{site.admin_url}/groups", headers=site.headers()).json()
    }
    assert not groups & {"MEHO-SA-Operators", "MEHO-Approvers"}

    _finish_first_login(site, site.admin_username)

    admin_token = _browser_login(site, site.admin_username, site.admin_password)
    admin = await _verify(site, admin_token["access_token"], monkeypatch)
    assert str(admin.tenant_id) == _TENANT_ID
    assert admin.principal_kind is PrincipalKind.USER
    assert admin.auth_time is not None
    assert admin.tenant_role is TenantRole.TENANT_ADMIN
    assert admin.platform_admin is True
    assert admin.approver is False


async def test_a_member_of_operators_clears_the_approvals_plane(
    site: _Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, password = _add_person(site, "plane-operator", "MEHO-Operators")

    token = _browser_login(site, "plane-operator", password)["access_token"]
    operator = await _verify(site, token, monkeypatch)

    assert require_approvals_access(operator) is operator


# --- 4. Team groups for the policy file's bindings ----------------------------

_TEAM_ATTRIBUTE = "tenant-a-network"


def _cli_mappers_url(site: _Site) -> str:
    client = httpx.get(
        f"{site.admin_url}/clients", headers=site.headers(), params={"clientId": _LOGIN_CLIENT}
    ).json()[0]
    return f"{site.admin_url}/clients/{client['id']}/protocol-mappers/models"


def _set_full_group_path(site: _Site, on: bool) -> None:
    url = _cli_mappers_url(site)
    mapper = next(
        m for m in httpx.get(url, headers=site.headers()).json() if m["name"] == "groups-claim"
    )
    mapper["config"]["full.path"] = "true" if on else "false"
    httpx.put(f"{url}/{mapper['id']}", headers=site.headers(), json=mapper).raise_for_status()


def _add_meho_groups_mapper(site: _Site) -> str:
    """The ``meho-groups`` mapper of the docs; returns its id."""
    url = _cli_mappers_url(site)
    httpx.post(
        url,
        headers=site.headers(),
        json={
            "name": "meho-groups",
            "protocol": "openid-connect",
            "protocolMapper": "oidc-usermodel-attribute-mapper",
            "config": {
                "user.attribute": "meho_group",
                "claim.name": "meho_groups",
                "jsonType.label": "String",
                "multivalued": "true",
                "aggregate.attrs": "true",
                "access.token.claim": "true",
                "id.token.claim": "false",
                "userinfo.token.claim": "false",
            },
        },
    ).raise_for_status()
    mappers = httpx.get(url, headers=site.headers()).json()
    return str(next(m["id"] for m in mappers if m["name"] == "meho-groups"))


def _add_team_group(site: _Site) -> str:
    """The sub-group ``/MEHO-Operators/Network`` with a ``meho_group`` value; its id."""
    parent = _group_id(site, "MEHO-Operators")
    httpx.post(
        f"{site.admin_url}/groups/{parent}/children",
        headers=site.headers(),
        json={"name": "Network", "attributes": {"meho_group": [_TEAM_ATTRIBUTE]}},
    ).raise_for_status()
    children = httpx.get(
        f"{site.admin_url}/groups/{parent}/children", headers=site.headers()
    ).json()
    return str(next(g["id"] for g in children if g["name"] == "Network"))


async def test_a_person_only_in_a_team_group_gets_the_claims_bindings_match(
    site: _Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    team = _add_team_group(site)
    user_id, password = _add_person(site, "network-member", "MEHO-Readers")
    httpx.delete(
        f"{site.admin_url}/users/{user_id}/groups/{_group_id(site, 'MEHO-Readers')}",
        headers=site.headers(),
    ).raise_for_status()
    httpx.put(
        f"{site.admin_url}/users/{user_id}/groups/{team}", headers=site.headers()
    ).raise_for_status()
    assert _user_groups(site, "network-member") == {"Network"}

    _set_full_group_path(site, True)
    mapper = _add_meho_groups_mapper(site)
    try:
        access_token = _browser_login(site, "network-member", password)["access_token"]
    finally:
        httpx.delete(
            f"{_cli_mappers_url(site)}/{mapper}", headers=site.headers()
        ).raise_for_status()
        _set_full_group_path(site, False)

    claims = _claims(access_token)
    assert claims.get("groups") == ["/MEHO-Operators/Network"]
    assert claims.get("meho_groups") == [_TEAM_ATTRIBUTE]
    # The tenant and the role come from the parent group.
    assert claims.get("tenant_id") == _TENANT_ID
    assert claims.get("tenant_role") == "operator"
    assert claims.get("meho_tenants") == [f"{_TENANT_ID}:main:Operators"]
    assert token_groups(claims) == (
        frozenset({"/MEHO-Operators/Network"}),
        frozenset({_TEAM_ATTRIBUTE}),
    )

    operator = await _verify(site, access_token, monkeypatch)
    assert operator.tenant_role is TenantRole.OPERATOR
    for match in ({"group": "/MEHO-Operators/Network"}, {"attribute": _TEAM_ATTRIBUTE}):
        entries = bindings_from_document(
            {"bindings": [{"match": match, "kind": "SA-Operators", "categories": ["network"]}]}
        )
        bound = bind(operator, claims, entries)
        assert bound.bound_kind is RoleGroup.OPERATORS, match
        assert bound.bound_categories == frozenset({"network"})
    short = {"match": {"group": "/Network"}, "kind": "SA-Operators", "categories": ["*"]}
    assert bind(operator, claims, bindings_from_document({"bindings": [short]})).bound_kind is None
