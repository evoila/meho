# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``GET /ui/topology/api/status``: limits, sign-in, tenant, and errors.

What the numbers mean is tested in ``test_topology_estate_status.py``.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import httpx
import pytest
from sqlalchemy.exc import OperationalError
from structlog.testing import capture_logs

from meho_backplane.ui.routes.topology import status as status_route
from meho_backplane.ui.routes.topology.status import MAX_STATUS_GROUPS, MAX_STATUS_NODES
from tests import test_ui_topology_graph as graph_tests
from tests.test_ui_topology_graph import (
    _TENANT_A,
    _TENANT_B,
    _authenticated_client,
    _seed_edge,
    _seed_node,
    _seed_sensor,
    _seed_session_sync,
    _seed_tenant_row,
)

#: The console sign-in setup of the graph tests holds for this module too.
_bff_env = graph_tests._bff_env
_ui_operator_role = graph_tests._ui_operator_role

_URL = "/ui/topology/api/status"


@pytest.fixture
def two_tenants(_bff_env: None) -> Iterator[dict[str, uuid.UUID]]:
    """Tenant A: a failing host with a VM on it. Tenant B: one VM, same name."""
    _seed_tenant_row(_TENANT_A, "tenant-a")
    _seed_tenant_row(_TENANT_B, "tenant-b")
    host = _seed_node(tenant_id=_TENANT_A, kind="host", name="esxi-01")
    vm = _seed_node(tenant_id=_TENANT_A, kind="vm", name="app-01")
    _seed_edge(tenant_id=_TENANT_A, from_node_id=vm, to_node_id=host, kind="runs-on")
    _seed_sensor(tenant_id=_TENANT_A, graph_node_id=host, last_state="critical")
    yield {
        "host": host,
        "vm": vm,
        "vm_b": _seed_node(tenant_id=_TENANT_B, kind="vm", name="app-01"),
    }


def _get(tenant_id: uuid.UUID, **params: object) -> httpx.Response:
    client = _authenticated_client(_seed_session_sync(tenant_id=tenant_id))
    return client.get(_URL, params=params)  # type: ignore[arg-type]


def test_status_of_the_named_nodes_and_groups(two_tenants: dict[str, uuid.UUID]) -> None:
    ids = two_tenants
    response = _get(_TENANT_A, node=[str(ids["vm"]), str(ids["vm_b"])], group=["unassigned"])

    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert [(n["id"], n["status"], n["impact"], n["impact_from"]) for n in body["nodes"]] == [
        (str(ids["vm"]), "unmonitored", "critical", ["esxi-01"])
    ]
    assert body["missing_nodes"] == [str(ids["vm_b"])]
    health = body["estate"]["health"]
    assert (health["nodes"], health["critical"], health["impacted_critical"]) == (2, 1, 1)
    assert [g["id"] for g in body["groups"]] == ["unassigned"]


def test_a_second_tenant_gets_only_its_own(two_tenants: dict[str, uuid.UUID]) -> None:
    ids = two_tenants
    response = _get(_TENANT_B, node=[str(ids["host"]), str(ids["vm"])])

    body = response.json()
    assert body["nodes"] == []
    assert body["missing_nodes"] == [str(ids["host"]), str(ids["vm"])]
    assert body["estate"]["health"]["nodes"] == 1
    assert body["estate"]["health"]["critical"] == 0
    assert "esxi-01" not in response.text


def test_without_ids_only_the_estate_is_answered(two_tenants: dict[str, uuid.UUID]) -> None:
    body = _get(_TENANT_A).json()
    assert body["estate"]["health"]["nodes"] == 2
    assert (body["nodes"], body["groups"], body["missing_nodes"]) == ([], [], [])


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        ({"node": [str(uuid.uuid4()) for _ in range(MAX_STATUS_NODES)]}, 200),
        ({"node": [str(uuid.uuid4()) for _ in range(MAX_STATUS_NODES + 1)]}, 422),
        ({"group": [str(uuid.uuid4()) for _ in range(MAX_STATUS_GROUPS)]}, 200),
        ({"group": [str(uuid.uuid4()) for _ in range(MAX_STATUS_GROUPS + 1)]}, 422),
        ({"node": ["not-an-id"]}, 422),
        ({"node": [""]}, 422),
        ({"node": ["unassigned"]}, 422),
        ({"group": ["Unassigned"]}, 422),
    ],
)
def test_limits_and_wrong_ids(
    two_tenants: dict[str, uuid.UUID], params: dict[str, list[str]], expected: int
) -> None:
    assert _get(_TENANT_A, **params).status_code == expected


def test_the_largest_call_fits_a_common_proxy_limit() -> None:
    one = f"node={uuid.uuid4()}&"
    other = f"group={uuid.uuid4()}&"
    page = f"structure=true&cursor={uuid.uuid4()}"
    assert (
        len(_URL) + len(page) + MAX_STATUS_NODES * len(one) + MAX_STATUS_GROUPS * len(other) < 8_000
    )


@pytest.mark.parametrize("error", ["database", "network"])
def test_a_failed_read_is_503_without_counts_or_details(
    two_tenants: dict[str, uuid.UUID], monkeypatch: pytest.MonkeyPatch, error: str
) -> None:
    secret = "made-up-password-7461"

    async def _fail(*_args: object, **_kwargs: object) -> None:
        if error == "network":
            raise ConnectionRefusedError(secret)
        raise OperationalError("SELECT 1", {"password": secret}, Exception(secret))

    monkeypatch.setattr(status_route, "read_topology_status", _fail)
    with capture_logs() as logs:
        response = _get(_TENANT_A)

    assert response.status_code == 503
    assert response.json() == {"detail": "topology_status_unavailable"}
    assert any(entry["event"] == "ui_topology_status_unavailable" for entry in logs)
    assert secret not in str(logs)


def test_without_a_session_there_is_no_status(two_tenants: dict[str, uuid.UUID]) -> None:
    client = _authenticated_client(uuid.uuid4())
    response = client.get(_URL)
    assert response.status_code in (302, 303, 307, 401)
    assert "estate" not in response.text


def test_the_page_tells_unknown_from_unmonitored(two_tenants: dict[str, uuid.UUID]) -> None:
    spare = _seed_node(tenant_id=_TENANT_A, kind="vm", name="spare")
    _seed_node(tenant_id=_TENANT_A, kind="vm", name="bare")
    _seed_sensor(tenant_id=_TENANT_A, graph_node_id=spare, name="spare-1", last_state="unknown")
    client = _authenticated_client(_seed_session_sync(tenant_id=_TENANT_A))

    page = client.get("/ui/topology?view=graph").text

    assert 'data-health-unknown="1"' in page
    assert 'data-health-unmonitored="1"' in page
    assert 'data-health-critical="2"' in page
