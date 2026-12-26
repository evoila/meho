# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``GET /ui/topology/api/overview``: sign-in, role, tenant, fields and errors.

The sessions hold real signed access tokens. What the numbers mean is tested
in ``test_topology_overview.py``.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import respx
from sqlalchemy.exc import OperationalError
from structlog.testing import capture_logs

from meho_backplane.auth.operator import TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import GraphEdge, GraphNode, ServicePrincipalReadScope, Target, Tenant
from meho_backplane.ui.auth.session_store import create_session
from meho_backplane.ui.routes.topology import overview as overview_route
from tests import test_ui_operator_read_floor as floor_tests
from tests._oidc_jwt_helpers import (
    make_rsa_keypair,
    mint_token,
    mock_discovery_and_jwks,
    public_jwks,
)
from tests.test_ui_operator_read_floor import _client

_bff_env = floor_tests._bff_env

_URL = "/ui/topology/api/overview"
_TENANT_A = uuid.UUID("11111111-1111-1111-1111-111111111111")
_TENANT_B = uuid.UUID("22222222-2222-2222-2222-222222222222")
_SECRET = "made-up-password-7461"
_KEY = make_rsa_keypair("kid-overview")
_NOW = datetime(2026, 12, 1, tzinfo=UTC)


async def _seed(tenant_id: uuid.UUID, targets: tuple[str, ...], secret: str = "") -> None:
    """Targets with one machine each, and a link from the first to every other one."""
    async with get_sessionmaker()() as session, session.begin():
        session.add(Tenant(id=tenant_id, slug=f"t-{tenant_id.hex[:4]}", name="Tenant"))
        await session.flush()
        machines = []
        for name in targets:
            target = Target(
                id=uuid.uuid4(),
                tenant_id=tenant_id,
                name=name,
                product="vmware",
                host=f"{secret}.example.test",
                secret_ref=f"kv/{secret}",
                notes=secret,
                extras={"password": secret},
            )
            machine = GraphNode(
                id=uuid.uuid4(),
                tenant_id=tenant_id,
                kind="vm",
                name=f"vm-{secret}-{name}",
                target_id=target.id,
                source="auto",
                properties={"password": secret},
                discovered_by="test",
                first_seen=_NOW,
                last_seen=_NOW,
            )
            session.add_all([target, machine])
            machines.append(machine)
        await session.flush()
        session.add_all(
            GraphEdge(
                id=uuid.uuid4(),
                tenant_id=tenant_id,
                from_node_id=machines[0].id,
                to_node_id=other.id,
                kind="runs-on",
                source="auto",
                properties={"token": secret},
                discovered_by="test",
                first_seen=_NOW,
                last_seen=_NOW,
            )
            for other in machines[1:]
        )


@pytest.fixture
def two_tenants(_bff_env: None) -> Iterator[None]:
    asyncio.run(_seed(_TENANT_A, ("alpha", "beta"), secret=_SECRET))
    asyncio.run(_seed(_TENANT_B, ("gamma",)))
    yield


def _get(
    tenant_id: uuid.UUID,
    *,
    role: TenantRole = TenantRole.OPERATOR,
    kind: str | None = None,
    params: dict[str, str] | None = None,
) -> httpx.Response:
    sub = f"login-{role.value}-{kind}"
    token = mint_token(
        _KEY,
        sub=sub,
        tenant_id=str(tenant_id),
        tenant_role=role.value,
        principal_kind=kind,
        extra_claims={"azp": f"{sub}-client"} if kind else None,
    )

    async def _session() -> uuid.UUID:
        async with get_sessionmaker()() as session, session.begin():
            row = await create_session(
                session,
                operator_sub=sub,
                tenant_id=tenant_id,
                access_token=token,
                refresh_token="made-up-refresh-token",
                lifetime=timedelta(hours=1),
            )
            return row.id

    session_id = asyncio.run(_session())
    with respx.mock(assert_all_called=False) as mock:
        mock_discovery_and_jwks(mock, public_jwks(_KEY))
        return _client(session_id).get(_URL, params=params)


def _keys(value: Any, prefix: str = "") -> set[str]:
    """Every field name in *value*, with its path."""
    if isinstance(value, dict):
        return {f"{prefix}{key}" for key in value} | {
            path for key, item in value.items() for path in _keys(item, f"{prefix}{key}.")
        }
    if isinstance(value, list):
        return {path for item in value for path in _keys(item, prefix)}
    return set()


def test_only_the_listed_fields_leave_meho(two_tenants: None) -> None:
    response = _get(_TENANT_A)

    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    page = {
        "as_of",
        "complete",
        "limit_reason",
        "total_count",
        "returned_count",
        "next_cursor",
        "items",
    }
    group = {"id", "name", "product", "removed", "node_count", "asset_count"}
    link = {"a", "b", "link_count", "same_asset_count", "relations"}
    assert _keys(response.json()) == (
        {"as_of", "totals", "groups", "links"}
        | {f"totals.{key}" for key in ("targets", "nodes", "assets")}
        | {f"groups.{key}" for key in page}
        | {f"groups.items.{key}" for key in group}
        | {f"links.{key}" for key in page}
        | {f"links.items.{key}" for key in link}
        | {f"links.items.relations.{key}" for key in ("relation_class", "a_to_b", "b_to_a")}
    )
    assert _SECRET not in response.text
    assert "example.test" not in response.text


def test_a_second_tenant_gets_only_its_own(two_tenants: None) -> None:
    first, second = _get(_TENANT_A).json(), _get(_TENANT_B).json()
    assert {g["name"] for g in first["groups"]["items"]} == {"alpha", "beta"}
    assert {g["name"] for g in second["groups"]["items"]} == {"gamma"}
    assert (first["totals"]["nodes"], second["totals"]["nodes"]) == (2, 1)
    assert (first["links"]["total_count"], second["links"]["total_count"]) == (1, 0)
    # A tenant in the request changes nothing.
    assert _get(_TENANT_B, params={"tenant_id": str(_TENANT_A)}).json()["totals"]["nodes"] == 1


def test_a_service_login_sees_only_its_read_scope(two_tenants: None) -> None:
    async def _scope() -> None:
        async with get_sessionmaker()() as session, session.begin():
            session.add(
                ServicePrincipalReadScope(
                    tenant_id=_TENANT_A,
                    principal_sub="login-operator-service",
                    entries=[{"target_name_pattern": "alpha"}],
                    set_by_sub="person-admin",
                    set_at=_NOW,
                )
            )

    asyncio.run(_scope())
    body = _get(_TENANT_A, kind="service").json()
    assert body["totals"] == {"targets": 1, "nodes": 1, "assets": 1}
    assert [g["name"] for g in body["groups"]["items"]] == ["alpha"]
    assert body["links"]["total_count"] == 0


def test_a_reader_and_a_caller_without_a_session_get_nothing(two_tenants: None) -> None:
    refused = _get(_TENANT_A, role=TenantRole.READ_ONLY)
    assert (refused.status_code, refused.json()) == (403, {"detail": "operator_required"})
    unknown = _client(uuid.uuid4()).get(_URL)
    assert unknown.status_code == 302
    assert "totals" not in unknown.text
    ended = _client(uuid.uuid4()).get(_URL, headers={"HX-Request": "true"})
    assert ended.status_code == 204
    assert "/ui/auth/login" in ended.headers["hx-redirect"]


_SOME_ID = "0a0a0a0a-0a0a-0a0a-0a0a-0a0a0a0a0a0a"


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        ({"groups_cursor": _SOME_ID}, 200),
        ({"links_cursor": f"{_SOME_ID}.{_SOME_ID}"}, 200),
        ({"links_cursor": f"{_SOME_ID}.unassigned"}, 200),
        ({"groups_cursor": ""}, 422),
        ({"groups_cursor": "unassigned"}, 422),
        ({"groups_cursor": f"{_SOME_ID}\n"}, 422),
        ({"groups_cursor": f"{_SOME_ID}.{_SOME_ID}"}, 422),
        ({"links_cursor": _SOME_ID}, 422),
        ({"links_cursor": f"unassigned.{_SOME_ID}"}, 422),
        ({"links_cursor": "' OR 1=1 --"}, 422),
    ],
)
def test_cursors(two_tenants: None, params: dict[str, str], expected: int) -> None:
    assert _get(_TENANT_A, params=params).status_code == expected


@pytest.mark.parametrize("error", ["database", "network", "timeout"])
def test_a_failed_read_is_503_without_counts_or_details(
    two_tenants: None, monkeypatch: pytest.MonkeyPatch, error: str
) -> None:
    async def _fail(*_args: object, **_kwargs: object) -> None:
        if error == "network":
            raise ConnectionRefusedError(_SECRET)
        if error == "timeout":
            raise TimeoutError(_SECRET)
        raise OperationalError("SELECT 1", {"password": _SECRET}, Exception(_SECRET))

    monkeypatch.setattr(overview_route, "read_topology_overview", _fail)
    with capture_logs() as logs:
        response = _get(_TENANT_A)

    assert response.status_code == 503
    assert response.json() == {"detail": "topology_overview_unavailable"}
    assert any(entry["event"] == "ui_topology_overview_unavailable" for entry in logs)
    assert _SECRET not in str(logs)
