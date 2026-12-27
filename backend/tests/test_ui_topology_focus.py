# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``GET /ui/topology/api/focus``: parameters, sign-in, role, scope, tenant, and errors.

The sessions hold real signed access tokens. What the walk finds is tested in
``test_topology_focus.py``, ``test_topology_focus_path.py`` and
``test_topology_focus_unhealthy.py``.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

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
    Sensor,
    ServicePrincipalReadScope,
    Target,
    Tenant,
)
from meho_backplane.operations import _target_connector_limit
from meho_backplane.operations._target_connector_limit import connector_limit
from meho_backplane.targets.caller_view import NoTargetViewError
from meho_backplane.topology import focus_unhealthy
from meho_backplane.ui.auth.session_store import create_session
from meho_backplane.ui.routes.topology import focus as focus_route
from tests import test_ui_operator_read_floor as floor_tests
from tests._oidc_jwt_helpers import (
    make_rsa_keypair,
    mint_token,
    mock_discovery_and_jwks,
    public_jwks,
)
from tests.test_ui_operator_read_floor import _client

_bff_env = floor_tests._bff_env

_URL = "/ui/topology/api/focus"
_TENANT_A = uuid.UUID("11111111-1111-1111-1111-111111111111")
_TENANT_B = uuid.UUID("22222222-2222-2222-2222-222222222222")
_KEY = make_rsa_keypair("kid-focus")
_NOW = datetime(2026, 12, 1, tzinfo=UTC)


async def _seed_graph() -> dict[str, uuid.UUID]:
    """Tenant A: two targets (visible, hidden) + an unassigned rack. Tenant B: empty."""
    async with get_sessionmaker()() as session, session.begin():
        session.add_all(
            [
                Tenant(id=_TENANT_A, slug="tenant-a", name="Tenant A"),
                Tenant(id=_TENANT_B, slug="tenant-b", name="Tenant B"),
            ]
        )
        await session.flush()
        vis_target = Target(
            id=uuid.uuid4(),
            tenant_id=_TENANT_A,
            name="vc-visible",
            product="vmware",
            host="vc-visible.example.test",
            port=443,
            auth_model="shared_service_account",
        )
        hid_target = Target(
            id=uuid.uuid4(),
            tenant_id=_TENANT_A,
            name="vc-hidden",
            product="vmware",
            host="vc-hidden.example.test",
            port=443,
            auth_model="shared_service_account",
        )
        session.add_all([vis_target, hid_target])
        await session.flush()

        def _node(kind: str, name: str, target_id: uuid.UUID | None) -> GraphNode:
            return GraphNode(
                id=uuid.uuid4(),
                tenant_id=_TENANT_A,
                kind=kind,
                name=name,
                target_id=target_id,
                source="auto" if target_id else "curated",
                properties={},
                discovered_by="test",
                first_seen=_NOW,
                last_seen=_NOW,
            )

        host = _node("host", "host-1", vis_target.id)
        app1 = _node("vm", "app-1", vis_target.id)
        app2 = _node("vm", "app-2", vis_target.id)
        rack = _node("rack", "rack-1", None)
        hidden_host = _node("host", "secret-host", hid_target.id)
        session.add_all([host, app1, app2, rack, hidden_host])
        await session.flush()
        session.add_all(
            [
                GraphEdge(
                    id=uuid.uuid4(),
                    tenant_id=_TENANT_A,
                    from_node_id=host.id,
                    to_node_id=rack.id,
                    kind="belongs-to",
                    source="auto",
                    properties={},
                    discovered_by="test",
                    first_seen=_NOW,
                    last_seen=_NOW,
                ),
                GraphEdge(
                    id=uuid.uuid4(),
                    tenant_id=_TENANT_A,
                    from_node_id=app1.id,
                    to_node_id=host.id,
                    kind="runs-on",
                    source="auto",
                    properties={},
                    discovered_by="test",
                    first_seen=_NOW,
                    last_seen=_NOW,
                ),
                GraphEdge(
                    id=uuid.uuid4(),
                    tenant_id=_TENANT_A,
                    from_node_id=app2.id,
                    to_node_id=host.id,
                    kind="runs-on",
                    source="auto",
                    properties={},
                    discovered_by="test",
                    first_seen=_NOW,
                    last_seen=_NOW,
                ),
                GraphEdge(
                    id=uuid.uuid4(),
                    tenant_id=_TENANT_A,
                    from_node_id=host.id,
                    to_node_id=hidden_host.id,
                    kind="depends-on",
                    source="auto",
                    properties={},
                    discovered_by="test",
                    first_seen=_NOW,
                    last_seen=_NOW,
                ),
            ]
        )
        return {
            "host": host.id,
            "app1": app1.id,
            "rack": rack.id,
            "hidden_host": hidden_host.id,
            "vis_target": vis_target.id,
            "hid_target": hid_target.id,
        }


@pytest.fixture
def graph(_bff_env: None) -> dict[str, uuid.UUID]:
    return asyncio.run(_seed_graph())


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


def _names(response: httpx.Response) -> list[str]:
    assert response.status_code == 200, response.text
    return [node["name"] for node in response.json()["nodes"]]


def test_a_view_asks_for_each_side_or_both(graph: dict[str, uuid.UUID]) -> None:
    host = graph["host"]
    affected = _get(_TENANT_A, node=host, mode="blast_radius")
    assert affected.headers["cache-control"] == "no-store"
    assert _names(affected) == ["host-1", "app-1", "app-2"]
    assert affected.json()["downstream"] == {
        "returned_count": 2,
        "complete": True,
        "limit_reason": None,
    }
    assert affected.json()["upstream"] is None
    assert affected.json()["nodes"][1]["downstream"]["explanation"] == (
        'vm "app-1" (vc-visible) runs on host "host-1" (vc-visible).'
    )

    assert _names(_get(_TENANT_A, node=host, mode="dependencies")) == [
        "host-1",
        "rack-1",
        "secret-host",
    ]
    both = _get(_TENANT_A, node=host, mode="dependencies", direction="both")
    assert _names(both) == ["host-1", "app-1", "app-2", "rack-1", "secret-host"]
    one_kind = {"node": host, "direction": "both", "relation": ["mounts", "belongs-to"]}
    assert _names(_get(_TENANT_A, mode="blast_radius", **one_kind)) == ["host-1", "rack-1"]


def test_the_hops_are_passed_on_and_the_limit_is_named(graph: dict[str, uuid.UUID]) -> None:
    vm = graph["app1"]
    near = _get(_TENANT_A, node=vm, mode="dependencies", hops=1)
    assert _names(near) == ["app-1", "host-1"]
    assert near.json()["upstream"] == {
        "returned_count": 1,
        "complete": False,
        "limit_reason": "hop_limit",
    }
    assert _names(_get(_TENANT_A, node=vm, mode="dependencies")) == [
        "app-1",
        "host-1",
        "rack-1",
        "secret-host",
    ]


def test_a_node_of_another_tenant_looks_like_one_that_never_existed(
    graph: dict[str, uuid.UUID],
) -> None:
    host = graph["host"]
    for tenant_id, node in (
        (_TENANT_B, host),
        (_TENANT_B, uuid.uuid4()),
        (_TENANT_A, uuid.UUID(int=0)),
    ):
        response = _get(tenant_id, node=node, mode="blast_radius")
        assert response.status_code == 404
        assert response.json() == {"detail": "topology_node_not_found"}


def test_a_path_goes_between_two_node_ids(graph: dict[str, uuid.UUID]) -> None:
    ends = {"mode": "path", "node": graph["app1"], "to": graph["rack"]}
    found = _get(_TENANT_A, **ends)
    assert found.headers["cache-control"] == "no-store"
    assert _names(found) == ["app-1", "host-1", "rack-1"]
    body = found.json()
    assert (body["mode"], body["status"], body["total_hops"]) == ("path", "found", 2)
    assert (body["from_node"]["name"], body["to_node"]["name"]) == ("app-1", "rack-1")
    assert all(edge["explanation"] for edge in body["edges"])

    near = _get(_TENANT_A, **ends, max_hops=1).json()
    assert (near["status"], near["limit_reason"]) == ("limit_reached", "hop_limit")
    none = _get(_TENANT_A, **ends, relation="mounts").json()
    assert (none["status"], none["limit_reason"], none["nodes"]) == ("no_path", None, [])
    # The page names both assets, also when nothing connects them.
    assert (none["from_node"]["name"], none["to_node"]["name"]) == ("app-1", "rack-1")

    # Either end of another tenant looks like one that never existed.
    for tenant_id, node, to in (
        (_TENANT_B, graph["app1"], graph["rack"]),
        (_TENANT_A, graph["app1"], uuid.uuid4()),
        (_TENANT_A, uuid.uuid4(), graph["rack"]),
    ):
        response = _get(tenant_id, mode="path", node=node, to=to)
        assert response.status_code == 404
        assert response.json() == {"detail": "topology_node_not_found"}


def test_unhealthy_lists_failures_and_says_when_no_sensor_can_tell(
    graph: dict[str, uuid.UUID],
) -> None:
    before = _get(_TENANT_A, mode="unhealthy")
    assert _names(before) == []
    assert before.json()["sensor_health"] == "unavailable"

    async def _fail() -> None:
        async with get_sessionmaker()() as session, session.begin():
            session.add(
                Sensor(
                    tenant_id=_TENANT_A,
                    name="host-check",
                    connector_id="vmware-rest-9.x",
                    op_id="vmware.host.get",
                    graph_node_id=graph["host"],
                    target={},
                    params={},
                    assertion={"path": "$.status", "op": "eq", "value": "green"},
                    cadence_kind="interval",
                    interval_seconds=60,
                    severity="critical",
                    status="active",
                    last_state="critical",
                    created_by_sub="test-person",
                )
            )

    asyncio.run(_fail())
    after = _get(_TENANT_A, mode="unhealthy")
    assert after.headers["cache-control"] == "no-store"
    assert _names(after) == ["host-1", "app-1", "app-2", "rack-1", "secret-host"]
    body = after.json()
    assert (body["mode"], body["sensor_health"], body["complete"]) == (
        "unhealthy",
        "available",
        True,
    )
    assert [node["context"] for node in body["nodes"]] == [False, False, False, True, True]
    assert [node["impact_from"] for node in body["nodes"][:3]] == [[], ["host-1"], ["host-1"]]
    other = _get(_TENANT_B, mode="unhealthy")
    assert (_names(other), other.json()["counts"]["critical"]) == ([], 0)


def test_a_service_login_sees_only_its_read_scope(graph: dict[str, uuid.UUID]) -> None:
    async def _scope() -> None:
        async with get_sessionmaker()() as session, session.begin():
            session.add(
                ServicePrincipalReadScope(
                    tenant_id=_TENANT_A,
                    principal_sub="login-operator-service",
                    entries=[{"target_name_pattern": "vc-visible"}],
                    set_by_sub="person-admin",
                    set_at=_NOW,
                )
            )

    asyncio.run(_scope())

    # Hidden target and unassigned anchors look identical to nonexistent: 404.
    for hidden_id in (graph["hidden_host"], graph["rack"]):
        denied = _get(_TENANT_A, kind="service", node=hidden_id, mode="dependencies")
        assert denied.status_code == 404
        assert denied.json() == {"detail": "topology_node_not_found"}

    # Walk from the visible target never crosses into the hidden target or unassigned rack.
    visible = _get(
        _TENANT_A, kind="service", node=graph["host"], mode="dependencies", direction="both"
    )
    assert _names(visible) == ["host-1", "app-1", "app-2"]
    for secret_text in ("secret-host", "vc-hidden", "rack-1", str(graph["hid_target"])):
        assert secret_text not in visible.text

    # mode=path enforces the same read scope: hidden target/unassigned end is 404.
    for hidden_id in (graph["hidden_host"], graph["rack"]):
        denied_path = _get(_TENANT_A, kind="service", mode="path", node=graph["app1"], to=hidden_id)
        assert denied_path.status_code == 404
        assert denied_path.json() == {"detail": "topology_node_not_found"}
    allowed_path = _get(
        _TENANT_A, kind="service", mode="path", node=graph["app1"], to=graph["host"]
    )
    assert _names(allowed_path) == ["app-1", "host-1"]

    # mode=unhealthy also excludes hidden targets and unassigned context nodes.
    async def _seed_failing_sensor() -> None:
        async with get_sessionmaker()() as session, session.begin():
            session.add(
                Sensor(
                    tenant_id=_TENANT_A,
                    name="host-check",
                    connector_id="vmware-rest-9.x",
                    op_id="vmware.host.get",
                    graph_node_id=graph["host"],
                    target={},
                    params={},
                    assertion={"path": "$.status", "op": "eq", "value": "green"},
                    cadence_kind="interval",
                    interval_seconds=60,
                    severity="critical",
                    status="active",
                    last_state="critical",
                    created_by_sub="test-person",
                )
            )

    asyncio.run(_seed_failing_sensor())
    unhealthy = _get(_TENANT_A, kind="service", mode="unhealthy")
    assert _names(unhealthy) == ["host-1", "app-1", "app-2"]
    for secret_text in ("secret-host", "vc-hidden", "rack-1", str(graph["hid_target"])):
        assert secret_text not in unhealthy.text


def test_restricted_target_view_hides_targets_and_unassigned_on_the_route(
    graph: dict[str, uuid.UUID], monkeypatch: pytest.MonkeyPatch
) -> None:
    class _Allowed:
        impl_id, version, product = "allowed", "1.0", "allowed"

    async def _pick(target: Any, *, ingested: bool) -> Any:
        return _Allowed if target.name == "vc-visible" else None

    monkeypatch.setattr(_target_connector_limit, "_picked_connector_class", _pick)
    with connector_limit(frozenset({"allowed-1.0"})):
        for hidden_id in (graph["hidden_host"], graph["rack"]):
            denied = _get(_TENANT_A, node=hidden_id, mode="dependencies")
            assert denied.status_code == 404
            assert denied.json() == {"detail": "topology_node_not_found"}

        visible = _get(_TENANT_A, node=graph["host"], mode="dependencies", direction="both")
        assert _names(visible) == ["host-1", "app-1", "app-2"]
        for secret_text in ("secret-host", "vc-hidden", "rack-1", str(graph["hid_target"])):
            assert secret_text not in visible.text


@pytest.mark.parametrize(
    "params",
    [
        {"node": None},
        {"node": ""},
        {"node": "host-1"},
        {"mode": None},
        {"mode": ""},
        {"mode": "impact"},
        {"direction": ""},
        {"direction": "sideways"},
        {"hops": "0"},
        {"hops": "4"},
        {"hops": "all"},
        {"relation": ""},
        {"relation": "Runs-On"},
        {"relation": "runs-on' OR 1=1"},
        {"relation": "a" * 64},
        {"relation": ["runs-on"] * 21},
    ],
)
def test_wrong_parameters_get_422(graph: dict[str, uuid.UUID], params: dict[str, object]) -> None:
    asked = {"node": str(graph["host"]), "mode": "blast_radius", **params}
    asked = {name: value for name, value in asked.items() if value is not None}
    assert _get(_TENANT_A, **asked).status_code == 422


@pytest.mark.parametrize(
    ("params", "said"),
    [
        ({"mode": "path"}, "mode=path needs: node"),
        ({"mode": "path", "node": uuid.UUID(int=1)}, "mode=path needs: to"),
        ({"mode": "dependencies"}, "mode=dependencies needs: node"),
        (
            {"mode": "blast_radius", "node": uuid.UUID(int=1), "to": uuid.UUID(int=2)},
            "mode=blast_radius does not use: to",
        ),
        (
            {"mode": "path", "node": uuid.UUID(int=1), "to": uuid.UUID(int=2), "hops": 2},
            "mode=path does not use: hops",
        ),
        (
            {"mode": "unhealthy", "node": uuid.UUID(int=1), "relation": "runs-on"},
            "mode=unhealthy does not use: node, relation",
        ),
    ],
)
def test_a_parameter_that_is_missing_or_not_for_the_mode_is_named(
    graph: dict[str, uuid.UUID], params: dict[str, object], said: str
) -> None:
    response = _get(_TENANT_A, **params)
    assert response.status_code == 422
    assert response.json() == {"detail": said}


@pytest.mark.parametrize(
    "params",
    [{"to": "rack-1"}, {"to": ""}, {"max_hops": "0"}, {"max_hops": "17"}, {"relation": "Runs-On"}],
)
def test_wrong_parameters_of_a_path_get_422(
    graph: dict[str, uuid.UUID], params: dict[str, object]
) -> None:
    ends = {"mode": "path", "node": graph["app1"], "to": graph["rack"]}
    assert _get(_TENANT_A, **{**ends, **params}).status_code == 422


def test_health_that_cannot_be_read_has_its_own_503(
    graph: dict[str, uuid.UUID], monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "made-up-password-4783"

    async def _fail(*_args: object, **_kwargs: object) -> None:
        raise OperationalError("SELECT 1", {"password": secret}, Exception(secret))

    monkeypatch.setattr(focus_unhealthy, "load_estate_health", _fail)
    with capture_logs() as logs:
        response = _get(_TENANT_A, mode="unhealthy")
    assert response.status_code == 503
    assert response.json() == {"detail": "topology_health_unavailable"}
    (entry,) = [e for e in logs if e["event"] == "ui_topology_focus_unavailable"]
    assert (entry["mode"], entry["error_class"]) == ("unhealthy", "OperationalError")
    assert secret not in str(logs)


@pytest.mark.parametrize("error", ["database", "network", "no_target_view"])
def test_a_failed_read_is_503_without_nodes_or_details(
    graph: dict[str, uuid.UUID], monkeypatch: pytest.MonkeyPatch, error: str
) -> None:
    secret = "made-up-password-4772"

    async def _fail(*_args: object, **_kwargs: object) -> None:
        if error == "network":
            raise ConnectionRefusedError(secret)
        if error == "no_target_view":
            raise NoTargetViewError
        raise OperationalError("SELECT 1", {"password": secret}, Exception(secret))

    monkeypatch.setattr(focus_route, "read_focus", _fail)
    with capture_logs() as logs:
        response = _get(_TENANT_A, node=graph["host"], mode="blast_radius")

    assert response.status_code == 503
    assert response.json() == {"detail": "topology_focus_unavailable"}
    assert any(entry["event"] == "ui_topology_focus_unavailable" for entry in logs)
    assert secret not in str(logs)


def test_a_read_only_session_gets_403_operator_required(graph: dict[str, uuid.UUID]) -> None:
    response = _get(_TENANT_A, role=TenantRole.READ_ONLY, node=graph["host"], mode="blast_radius")
    assert response.status_code == 403
    assert response.json() == {"detail": "operator_required"}
    assert "app-1" not in response.text


def test_without_a_session_nothing_is_listed(graph: dict[str, uuid.UUID]) -> None:
    client = _client(uuid.uuid4())
    response = client.get(_URL, params={"node": str(graph["host"]), "mode": "blast_radius"})
    assert response.status_code in (302, 303, 307, 401)
    assert "app-1" not in response.text
