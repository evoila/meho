# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``GET /ui/topology/api/expand``: parameters, sign-in, role, scope, tenant, and errors.

The sessions hold real signed access tokens. What a page holds is tested in
``test_topology_expand.py``.
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import respx
from sqlalchemy.exc import OperationalError
from structlog.testing import capture_logs

from meho_backplane.auth.operator import TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import (
    GraphEdge,
    GraphNode,
    ServicePrincipalReadScope,
    Target,
    Tenant,
)
from meho_backplane.targets.caller_view import NoTargetViewError
from meho_backplane.ui.auth.session_store import create_session
from meho_backplane.ui.routes.topology import expand as expand_route
from tests import test_ui_operator_read_floor as floor_tests
from tests._oidc_jwt_helpers import (
    make_rsa_keypair,
    mint_token,
    mock_discovery_and_jwks,
    public_jwks,
)
from tests.test_ui_operator_read_floor import _client

_bff_env = floor_tests._bff_env

_URL = "/ui/topology/api/expand"
_TENANT_A = uuid.UUID("11111111-1111-1111-1111-111111111111")
_TENANT_B = uuid.UUID("22222222-2222-2222-2222-222222222222")
_KEY = make_rsa_keypair("kid-expand")
_NOW = datetime(2026, 12, 1, tzinfo=UTC)


@dataclass(frozen=True)
class _Seeded:
    rack: uuid.UUID
    allowed_target: uuid.UUID
    hidden_target: uuid.UUID
    allowed_node: uuid.UUID
    hidden_node: uuid.UUID


async def _seed_all() -> _Seeded:
    """Tenant A: unassigned rack (3 VMs), allowed target, hidden target + boundary edges.

    Tenant B: empty tenant row.
    """
    rack = uuid.uuid4()
    allowed_target = uuid.uuid4()
    hidden_target = uuid.uuid4()
    allowed_node = uuid.uuid4()
    hidden_node = uuid.uuid4()

    async with get_sessionmaker()() as session, session.begin():
        session.add_all(
            [
                Tenant(id=_TENANT_A, slug="tenant-a", name="Tenant A"),
                Tenant(id=_TENANT_B, slug="tenant-b", name="Tenant B"),
            ]
        )
        await session.flush()
        session.add_all(
            [
                Target(
                    id=allowed_target,
                    tenant_id=_TENANT_A,
                    name="allowed-1",
                    product="vmware",
                    host="allowed.example.test",
                ),
                Target(
                    id=hidden_target,
                    tenant_id=_TENANT_A,
                    name="hidden-1",
                    product="vmware",
                    host="hidden.example.test",
                ),
            ]
        )
        await session.flush()
        rack_row = GraphNode(
            id=rack,
            tenant_id=_TENANT_A,
            kind="rack",
            name="rack-1",
            source="curated",
            discovered_by="test",
            first_seen=_NOW,
            last_seen=_NOW,
        )
        allowed_row = GraphNode(
            id=allowed_node,
            tenant_id=_TENANT_A,
            kind="vm",
            name="app-allowed",
            target_id=allowed_target,
            source="auto",
            discovered_by="test",
            first_seen=_NOW,
            last_seen=_NOW,
        )
        hidden_row = GraphNode(
            id=hidden_node,
            tenant_id=_TENANT_A,
            kind="host",
            name="host-hidden",
            target_id=hidden_target,
            source="auto",
            discovered_by="test",
            first_seen=_NOW,
            last_seen=_NOW,
        )
        session.add_all([rack_row, allowed_row, hidden_row])
        vms = [
            GraphNode(
                id=uuid.uuid4(),
                tenant_id=_TENANT_A,
                kind="vm",
                name=name,
                source="curated",
                discovered_by="test",
                first_seen=_NOW,
                last_seen=_NOW,
            )
            for name in ("app-1", "app-2", "app-3")
        ]
        session.add_all(vms)
        await session.flush()
        session.add_all(
            [
                *(
                    GraphEdge(
                        id=uuid.uuid4(),
                        tenant_id=_TENANT_A,
                        from_node_id=vm.id,
                        to_node_id=rack,
                        kind="belongs-to",
                        source="curated",
                        discovered_by="test",
                        first_seen=_NOW,
                        last_seen=_NOW,
                    )
                    for vm in vms
                ),
                GraphEdge(
                    id=uuid.uuid4(),
                    tenant_id=_TENANT_A,
                    from_node_id=allowed_node,
                    to_node_id=hidden_node,
                    kind="runs-on",
                    source="auto",
                    discovered_by="test",
                    first_seen=_NOW,
                    last_seen=_NOW,
                ),
                GraphEdge(
                    id=uuid.uuid4(),
                    tenant_id=_TENANT_A,
                    from_node_id=allowed_node,
                    to_node_id=rack,
                    kind="depends-on",
                    source="curated",
                    discovered_by="test",
                    first_seen=_NOW,
                    last_seen=_NOW,
                ),
            ]
        )
    return _Seeded(
        rack=rack,
        allowed_target=allowed_target,
        hidden_target=hidden_target,
        allowed_node=allowed_node,
        hidden_node=hidden_node,
    )


@pytest.fixture
def seeded(_bff_env: None) -> _Seeded:
    return asyncio.run(_seed_all())


def _get(
    tenant_id: uuid.UUID,
    *,
    role: TenantRole = TenantRole.OPERATOR,
    kind: str | None = None,
    **params: object,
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
        return _client(session_id).get(_URL, params=params)  # type: ignore[arg-type]


def test_a_view_opens_the_group_then_the_node_page_by_page(seeded: _Seeded) -> None:
    top = _get(_TENANT_A, group="unassigned")
    assert top.status_code == 200, top.text
    assert top.headers["cache-control"] == "no-store"
    assert [(n["name"], n["child_count"]) for n in top.json()["nodes"]] == [("rack-1", 3)]

    first = _get(_TENANT_A, parent=seeded.rack, limit=2).json()
    last = _get(_TENANT_A, parent=seeded.rack, limit=2, cursor=first["next_cursor"]).json()

    assert (first["complete"], first["limit_reason"]) == (False, "page_limit")
    assert (last["complete"], last["limit_reason"], last["next_cursor"]) == (True, None, None)
    names = [node["name"] for page in (first, last) for node in page["nodes"]]
    assert sorted(names) == ["app-1", "app-2", "app-3"]
    assert (first["total_count"], first["returned_count"], last["returned_count"]) == (3, 2, 1)


def test_a_wrong_cursor_is_refused_and_not_read_as_the_first_page(seeded: _Seeded) -> None:
    cursor = _get(_TENANT_A, parent=seeded.rack, limit=1).json()["next_cursor"]
    for tenant_id, params in (
        (_TENANT_A, {"parent": seeded.rack, "cursor": cursor[:-6] + "AAAA=="}),
        (_TENANT_A, {"parent": seeded.rack, "cursor": "app-1"}),
        (_TENANT_A, {"group": "unassigned", "cursor": cursor}),
        (_TENANT_B, {"parent": seeded.rack, "cursor": cursor}),
    ):
        response = _get(tenant_id, **params)
        assert response.status_code == 400
        assert response.json() == {"detail": "topology_cursor_invalid"}


def test_a_node_of_another_tenant_looks_like_one_that_never_existed(seeded: _Seeded) -> None:
    answers = [_get(_TENANT_B, parent=seeded.rack), _get(_TENANT_B, parent=uuid.uuid4())]
    answers += [_get(_TENANT_A, group=uuid.uuid4())]
    for response in answers:
        assert response.status_code == 404
        assert response.json() == {"detail": "topology_place_not_found"}
    assert _get(_TENANT_B, group="unassigned").json()["nodes"] == []


def test_a_service_login_sees_only_its_read_scope(seeded: _Seeded) -> None:
    async def _scope() -> None:
        async with get_sessionmaker()() as session, session.begin():
            session.add(
                ServicePrincipalReadScope(
                    tenant_id=_TENANT_A,
                    principal_sub="login-operator-service",
                    entries=[{"target_name_pattern": "allowed-*"}],
                    set_by_sub="person-admin",
                    set_at=_NOW,
                )
            )

    asyncio.run(_scope())

    allowed = _get(_TENANT_A, kind="service", group=seeded.allowed_target)
    assert allowed.status_code == 200, allowed.text
    body = allowed.json()
    assert [n["name"] for n in body["nodes"]] == ["app-allowed"]
    assert (body["edges"], body["edges_total_count"], body["other_nodes"]) == ([], 0, [])
    assert str(seeded.hidden_target) not in allowed.text
    assert "host-hidden" not in allowed.text
    assert "rack-1" not in allowed.text

    for denied_params in (
        {"group": seeded.hidden_target},
        {"group": "unassigned"},
        {"parent": seeded.hidden_node},
        {"parent": seeded.rack},
    ):
        response = _get(_TENANT_A, kind="service", **denied_params)
        assert response.status_code == 404
        assert response.json() == {"detail": "topology_place_not_found"}


@pytest.mark.parametrize(
    "params",
    [
        {},
        {"group": "unassigned", "parent": str(uuid.uuid4())},
        {"group": ""},
        {"group": "Unassigned"},
        {"parent": "unassigned"},
        {"parent": "not-an-id"},
        {"group": "unassigned", "limit": "0"},
        {"group": "unassigned", "limit": "251"},
        {"group": "unassigned", "limit": "all"},
        {"group": "unassigned", "cursor": ""},
        {"group": "unassigned", "cursor": "A" * 1025},
    ],
)
def test_wrong_parameters_get_422(seeded: _Seeded, params: dict[str, str]) -> None:
    assert _get(_TENANT_A, **params).status_code == 422


@pytest.mark.parametrize("error", ["database", "network", "no_target_view"])
def test_a_failed_read_is_503_without_nodes_or_details(
    seeded: _Seeded, monkeypatch: pytest.MonkeyPatch, error: str
) -> None:
    secret = "made-up-password-4751"

    async def _fail(*_args: object, **_kwargs: object) -> None:
        if error == "network":
            raise ConnectionRefusedError(secret)
        if error == "no_target_view":
            raise NoTargetViewError()
        raise OperationalError("SELECT 1", {"password": secret}, Exception(secret))

    monkeypatch.setattr(expand_route, "read_expansion", _fail)
    with capture_logs() as logs:
        response = _get(_TENANT_A, parent=seeded.rack)

    assert response.status_code == 503
    assert response.json() == {"detail": "topology_expand_unavailable"}
    assert any(entry["event"] == "ui_topology_expand_unavailable" for entry in logs)
    assert secret not in str(logs)


def test_a_reader_and_a_caller_without_a_session_get_nothing(seeded: _Seeded) -> None:
    refused = _get(_TENANT_A, role=TenantRole.READ_ONLY, parent=seeded.rack)
    assert (refused.status_code, refused.json()) == (403, {"detail": "operator_required"})

    response = _client(uuid.uuid4()).get(_URL, params={"parent": str(seeded.rack)})
    assert response.status_code in (302, 303, 307, 401)
    assert "app-1" not in response.text
