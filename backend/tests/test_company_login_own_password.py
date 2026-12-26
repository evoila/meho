# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A company login person's own Keycloak password does not open MEHO.

Signed tokens go through REST, ``/mcp`` and the check the web console uses. What
Keycloak puts into them is proved on a real Keycloak in
``tests/integration/test_core_company_login_keycloak.py``.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import respx
from fastapi import HTTPException
from fastapi.testclient import TestClient

from meho_backplane.auth.company_login_claim import (
    COMPANY_LOGIN_REQUIRED,
    LOGIN_VIA_CLAIM,
    company_login_role,
)
from meho_backplane.auth.jwt import clear_jwks_cache, verify_jwt_for_audience
from meho_backplane.main import app
from meho_backplane.settings import get_settings

from ._oidc_jwt_helpers import (
    AUDIENCE,
    ISSUER,
    make_rsa_keypair,
    mint_token,
    mock_discovery_and_jwks,
    public_jwks,
)

_KEY = make_rsa_keypair("kid-company-login")
_ROLE = company_login_role("company")
_TENANT_A = "aaaaaaaa-0d0d-4d0d-8d0d-aaaaaaaaaaaa"
_TENANT_B = "bbbbbbbb-0d0d-4d0d-8d0d-bbbbbbbbbbbb"
_REALM = Path(__file__).parents[2] / "deploy/charts/meho/charts/keycloak/files/meho-realm.json"


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", ISSUER)
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", AUDIENCE)
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    monkeypatch.setenv("BACKPLANE_URL", "https://meho.test")
    get_settings.cache_clear()
    clear_jwks_cache()
    yield
    clear_jwks_cache()
    get_settings.cache_clear()


def _token(claims: dict[str, Any], *, tenant: str = _TENANT_A, audience: str = AUDIENCE) -> str:
    return mint_token(_KEY, sub="jane", tenant_id=tenant, audience=audience, extra_claims=claims)


def _call(method: str, path: str, token: str, **kwargs: Any) -> Any:
    with respx.mock(assert_all_called=False) as router:
        mock_discovery_and_jwks(router, public_jwks(_KEY))
        return TestClient(app).request(
            method, path, headers={"Authorization": f"Bearer {token}"}, **kwargs
        )


def _company(**claims: Any) -> dict[str, Any]:
    return {"realm_access": {"roles": ["offline_access", _ROLE]}, **claims}


@pytest.mark.parametrize("tenant", [_TENANT_A, _TENANT_B])
@pytest.mark.parametrize(
    "claims",
    [
        _company(),
        _company(**{LOGIN_VIA_CLAIM: None}),
        _company(**{LOGIN_VIA_CLAIM: ""}),
        _company(**{LOGIN_VIA_CLAIM: 7}),
        _company(**{LOGIN_VIA_CLAIM: ["company"]}),
        _company(**{LOGIN_VIA_CLAIM: "another-login"}),
        {"realm_access": {"roles": [7, None, _ROLE]}},
        # A role without an alias does not match an empty claim.
        {"realm_access": {"roles": [company_login_role(""), _ROLE]}, LOGIN_VIA_CLAIM: ""},
    ],
    ids=[
        "no-claim",
        "null",
        "empty",
        "number",
        "list",
        "another-login",
        "odd-role-entries",
        "empty-alias",
    ],
)
def test_a_company_person_with_a_keycloak_password_is_refused(
    claims: dict[str, Any], tenant: str
) -> None:
    token = _token(claims, tenant=tenant)
    answer = _call("GET", "/api/v1/targets", token)
    assert answer.status_code == 403
    assert answer.json()["detail"] == COMPANY_LOGIN_REQUIRED
    assert token not in answer.text


@pytest.mark.parametrize("tenant", [_TENANT_A, _TENANT_B])
@pytest.mark.parametrize(
    "claims",
    [
        _company(**{LOGIN_VIA_CLAIM: "company"}),
        # A local account, also one that linked itself to the company login.
        {"realm_access": {"roles": ["offline_access"]}},
        {"realm_access": {"roles": ["offline_access"]}, LOGIN_VIA_CLAIM: "company"},
        # A login server without these roles.
        {},
    ],
    ids=["company-login", "local", "linked-local", "no-roles"],
)
def test_the_company_login_and_a_local_account_get_in(claims: dict[str, Any], tenant: str) -> None:
    answer = _call("GET", "/api/v1/targets", _token(claims, tenant=tenant))
    assert answer.status_code == 200, answer.text


def test_mcp_refuses_it_too() -> None:
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    token = _token(_company(), audience="https://meho.test/mcp")
    answer = _call("POST", "/mcp", token, json=body)
    assert answer.status_code == 403
    assert "company_login_required" in answer.text


async def test_the_check_of_the_web_console_refuses_it_too() -> None:
    with respx.mock(assert_all_called=False) as router:
        mock_discovery_and_jwks(router, public_jwks(_KEY))
        with pytest.raises(HTTPException) as refused:
            await verify_jwt_for_audience(
                f"Bearer {_token(_company())}", expected_audience=AUDIENCE, allow_unchosen=True
            )
    assert (refused.value.status_code, refused.value.detail) == (403, COMPANY_LOGIN_REQUIRED)


def test_every_login_client_of_the_realm_sends_the_mark() -> None:
    """The role and the claim travel in the client scope ``roles``."""
    clients = json.loads(_REALM.read_text(encoding="utf-8"))["clients"]
    people = [client for client in clients if client["standardFlowEnabled"]]
    assert len(people) >= 7
    assert [c["clientId"] for c in people if "roles" not in c["defaultClientScopes"]] == []
