# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A token of the approval client is good for approvals only."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any

import pytest
import respx
from fastapi import HTTPException
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from starlette.requests import Request

from meho_backplane.auth.approval_token_routes import (
    APPROVAL_TOKEN_CLOSED,
    APPROVAL_TOKEN_ROUTES,
    CONSOLE_APPROVAL_TOKEN_REFUSED,
    reject_approval_token_off_its_routes,
)
from meho_backplane.auth.jwt import clear_jwks_cache
from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.main import app
from meho_backplane.settings import get_settings
from tests._route_tree_helpers import iter_routes

from ._oidc_jwt_helpers import (
    APPROVAL_CLIENT_ID,
    AUDIENCE,
    ISSUER,
    make_rsa_keypair,
    mint_token,
    mock_discovery_and_jwks,
    public_jwks,
)

_KEY = make_rsa_keypair("kid-approval-routes")
_TENANT_A = "aaaaaaaa-0d0d-4d0d-8d0d-aaaaaaaaaaaa"
_TENANT_B = "bbbbbbbb-0d0d-4d0d-8d0d-bbbbbbbbbbbb"
_ID = "00000000-0000-4000-8000-000000000001"


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", ISSUER)
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", AUDIENCE)
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    monkeypatch.setenv("BACKPLANE_URL", "https://meho.test")
    monkeypatch.setenv("KEYCLOAK_CLI_CLIENT_ID", "meho-cli")
    monkeypatch.delenv("KEYCLOAK_CLI_APPROVE_CLIENT_ID", raising=False)
    monkeypatch.delenv("UI_KEYCLOAK_APPROVE_CLIENT_ID", raising=False)
    monkeypatch.setenv("UI_KEYCLOAK_CLIENT_ID", "meho-web")
    get_settings.cache_clear()
    clear_jwks_cache()
    yield
    clear_jwks_cache()
    get_settings.cache_clear()


def _call(
    method: str, path: str, *, azp: str | None = APPROVAL_CLIENT_ID, body: Any = None, **token: Any
) -> Any:
    claims = {**token.pop("claims", {}), **({"azp": azp} if azp else {})}
    raw = mint_token(_KEY, sub="ann", extra_claims=claims, **token)
    with respx.mock(assert_all_called=False) as router:
        mock_discovery_and_jwks(router, public_jwks(_KEY))
        return TestClient(app).request(
            method, path, json=body, headers={"Authorization": f"Bearer {raw}"}
        )


@pytest.mark.parametrize("tenant", [_TENANT_A, _TENANT_B])
@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/api/v1/targets"),
        ("GET", "/api/v1/health"),
        ("POST", "/api/v1/operations/call"),
        ("POST", f"/api/v1/approvals/{_ID}/rerun"),
        ("POST", "/api/v1/service-principals/run-approvals"),
        ("PATCH", f"/api/v1/approvals/chatops-channels/{_ID}"),
        ("POST", "/api/v1/principals/blocked"),
    ],
)
def test_other_routes_refuse_the_approval_token(method: str, path: str, tenant: str) -> None:
    answer = _call(method, path, tenant_id=tenant, tenant_role="tenant_admin", body={})
    assert answer.status_code == 403
    assert answer.json()["detail"] == APPROVAL_TOKEN_CLOSED


def test_the_approval_routes_take_it() -> None:
    assert _call("GET", "/api/v1/approvals", tenant_role="tenant_admin").status_code == 200
    decide = _call(
        "POST",
        f"/api/v1/approvals/{_ID}/decide",
        tenant_role="tenant_admin",
        principal_kind="user",
        body={"decision": "rejected"},
    )
    # The token passes; there is no such request.
    assert decide.status_code == 404, decide.text


@pytest.mark.parametrize(
    ("method", "path"),
    [
        # Every call that the command line sends with this token.
        ("POST", f"/api/v1/approvals/{_ID}/decide"),
        ("POST", f"/api/v1/service-principals/run-approvals/{_ID}/approve"),
        ("DELETE", "/api/v1/principals/blocked/ann"),
        ("POST", "/api/v1/connectors/linux-ssh-1.x/groups/files/confirm-attributes"),
        # And the reads, links and take-backs that belong to an approve.
        ("GET", f"/api/v1/approvals/{_ID}/result"),
        ("POST", f"/api/v1/approvals/{_ID}/withdraw"),
        ("POST", "/api/v1/approvals/lists"),
        ("GET", f"/api/v1/approvals/lists/{_ID}"),
        ("GET", "/api/v1/service-principals/run-approvals"),
    ],
)
def test_the_calls_of_the_command_line_stay_open(method: str, path: str) -> None:
    answer = _call(method, path, tenant_role="tenant_admin", principal_kind="user", body={})
    assert "approval_token_route_closed" not in answer.text


@pytest.mark.parametrize("azp", ["meho-cli", "meho-mcp", "meho-cli-approve-2", None])
def test_every_other_client_is_untouched(azp: str | None) -> None:
    assert _call("GET", "/api/v1/targets", azp=azp).status_code == 200


def test_mcp_refuses_the_approval_token() -> None:
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    answer = _call("POST", "/mcp", audience="https://meho.test/mcp", body=body)
    assert answer.status_code == 403
    assert "approval_token_route_closed" in answer.text


@pytest.mark.parametrize("tenant", [_TENANT_A, _TENANT_B])
@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/api/v1/targets"),
        ("GET", "/api/v1/health"),
        # Also what the command line's approval token may do.
        ("GET", "/api/v1/approvals"),
        ("POST", f"/api/v1/approvals/{_ID}/decide"),
    ],
)
def test_no_route_takes_the_token_of_the_consoles_approval_sign_in(
    method: str, path: str, tenant: str
) -> None:
    answer = _call(
        method, path, azp="meho-web-approve", tenant_id=tenant, tenant_role="tenant_admin", body={}
    )
    assert answer.status_code == 403
    assert answer.json()["detail"] == CONSOLE_APPROVAL_TOKEN_REFUSED


def test_mcp_refuses_the_token_of_the_consoles_approval_sign_in() -> None:
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    audience = "https://meho.test/mcp"
    answer = _call("POST", "/mcp", azp="meho-web-approve", audience=audience, body=body)
    assert answer.status_code == 403
    assert "console_approval_token_refused" in answer.text


@pytest.mark.parametrize("shared_with", ["KEYCLOAK_CLI_CLIENT_ID", "UI_KEYCLOAK_CLIENT_ID"])
def test_a_console_client_that_is_also_a_normal_login_is_not_refused(
    monkeypatch: pytest.MonkeyPatch, shared_with: str
) -> None:
    monkeypatch.setenv(shared_with, "meho-web-approve")
    get_settings.cache_clear()
    assert _call("GET", "/api/v1/targets", azp="meho-web-approve").status_code == 200


def test_the_status_route_refuses_it_also_without_a_chosen_tenant() -> None:
    tenants = [f"{_TENANT_A}:a:Operators", f"{_TENANT_B}:b:Operators"]
    claims = {"meho_tenants": tenants}
    assert _call("GET", "/api/v1/health", azp="meho-cli", claims=claims).status_code == 200
    answer = _call("GET", "/api/v1/health", claims=claims)
    assert answer.status_code == 403
    assert _TENANT_B not in answer.text


def test_an_install_with_one_client_for_both_keeps_its_command_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("KEYCLOAK_CLI_CLIENT_ID", APPROVAL_CLIENT_ID)
    get_settings.cache_clear()
    assert _call("GET", "/api/v1/targets").status_code == 200


def test_every_route_of_the_app_is_closed_unless_it_is_on_the_list() -> None:
    operator = Operator(
        sub="ann",
        raw_jwt="made-up",
        tenant_id=uuid.UUID(_TENANT_A),
        tenant_role=TenantRole.TENANT_ADMIN,
        azp=APPROVAL_CLIENT_ID,
    )
    opened = set()
    for route in iter_routes(app.routes):
        for method in route.methods if isinstance(route, APIRoute) else ():
            request = Request({"type": "http", "method": method, "route": route, "headers": []})
            try:
                reject_approval_token_off_its_routes(operator, request)
            except HTTPException:
                continue
            opened.add((method, route.path))
    # Equal, so the list names no route that does not exist.
    assert opened == APPROVAL_TOKEN_ROUTES
