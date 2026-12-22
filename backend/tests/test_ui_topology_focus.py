# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``GET /ui/topology/api/focus``: parameters, sign-in, tenant, and errors.

What the walk finds is tested in ``test_topology_focus.py``.
"""

from __future__ import annotations

import uuid

import httpx
import pytest
from sqlalchemy.exc import OperationalError
from structlog.testing import capture_logs

from meho_backplane.ui.routes.topology import focus as focus_route
from tests import test_ui_topology_graph as graph_tests
from tests.test_ui_topology_graph import (
    _TENANT_A,
    _TENANT_B,
    _authenticated_client,
    _seed_edge,
    _seed_node,
    _seed_session_sync,
    _seed_tenant_row,
)

#: The console sign-in setup of the graph tests holds for this module too.
_bff_env = graph_tests._bff_env
_ui_operator_role = graph_tests._ui_operator_role

_URL = "/ui/topology/api/focus"


@pytest.fixture
def host(_bff_env: None) -> uuid.UUID:
    """Tenant A: two machines on a host, and the host in a rack. Tenant B: nothing."""
    _seed_tenant_row(_TENANT_A, "tenant-a")
    _seed_tenant_row(_TENANT_B, "tenant-b")
    host = _seed_node(tenant_id=_TENANT_A, kind="host", name="host-1")
    rack = _seed_node(tenant_id=_TENANT_A, kind="rack", name="rack-1")
    _seed_edge(tenant_id=_TENANT_A, from_node_id=host, to_node_id=rack, kind="belongs-to")
    for name in ("app-1", "app-2"):
        vm = _seed_node(tenant_id=_TENANT_A, kind="vm", name=name)
        _seed_edge(tenant_id=_TENANT_A, from_node_id=vm, to_node_id=host, kind="runs-on")
    return host


def _get(tenant_id: uuid.UUID, **params: object) -> httpx.Response:
    client = _authenticated_client(_seed_session_sync(tenant_id=tenant_id))
    return client.get(_URL, params=params)  # type: ignore[arg-type]


def _names(response: httpx.Response) -> list[str]:
    assert response.status_code == 200, response.text
    return [node["name"] for node in response.json()["nodes"]]


def test_a_view_asks_for_each_side_or_both(host: uuid.UUID) -> None:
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
        'vm "app-1" runs on host "host-1".'
    )

    assert _names(_get(_TENANT_A, node=host, mode="dependencies")) == ["host-1", "rack-1"]
    both = _get(_TENANT_A, node=host, mode="dependencies", direction="both")
    assert _names(both) == ["host-1", "app-1", "app-2", "rack-1"]
    one_kind = {"node": host, "direction": "both", "relation": ["mounts", "belongs-to"]}
    assert _names(_get(_TENANT_A, mode="blast_radius", **one_kind)) == ["host-1", "rack-1"]


def test_the_hops_are_passed_on_and_the_limit_is_named(host: uuid.UUID) -> None:
    nodes = _get(_TENANT_A, node=host, mode="blast_radius").json()["nodes"]
    vm = next(node["id"] for node in nodes if node["name"] == "app-1")
    near = _get(_TENANT_A, node=vm, mode="dependencies", hops=1)
    assert _names(near) == ["app-1", "host-1"]
    assert near.json()["upstream"] == {
        "returned_count": 1,
        "complete": False,
        "limit_reason": "hop_limit",
    }
    assert _names(_get(_TENANT_A, node=vm, mode="dependencies")) == ["app-1", "host-1", "rack-1"]


def test_a_node_of_another_tenant_looks_like_one_that_never_existed(host: uuid.UUID) -> None:
    for tenant_id, node in (
        (_TENANT_B, host),
        (_TENANT_B, uuid.uuid4()),
        (_TENANT_A, uuid.UUID(int=0)),
    ):
        response = _get(tenant_id, node=node, mode="blast_radius")
        assert response.status_code == 404
        assert response.json() == {"detail": "topology_node_not_found"}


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
def test_wrong_parameters_get_422(host: uuid.UUID, params: dict[str, object]) -> None:
    asked = {"node": str(host), "mode": "blast_radius", **params}
    asked = {name: value for name, value in asked.items() if value is not None}
    assert _get(_TENANT_A, **asked).status_code == 422


@pytest.mark.parametrize("error", ["database", "network"])
def test_a_failed_read_is_503_without_nodes_or_details(
    host: uuid.UUID, monkeypatch: pytest.MonkeyPatch, error: str
) -> None:
    secret = "made-up-password-4772"

    async def _fail(*_args: object, **_kwargs: object) -> None:
        if error == "network":
            raise ConnectionRefusedError(secret)
        raise OperationalError("SELECT 1", {"password": secret}, Exception(secret))

    monkeypatch.setattr(focus_route, "read_focus", _fail)
    with capture_logs() as logs:
        response = _get(_TENANT_A, node=host, mode="blast_radius")

    assert response.status_code == 503
    assert response.json() == {"detail": "topology_focus_unavailable"}
    assert any(entry["event"] == "ui_topology_focus_unavailable" for entry in logs)
    assert secret not in str(logs)


def test_without_a_session_nothing_is_listed(host: uuid.UUID) -> None:
    client = _authenticated_client(uuid.uuid4())
    response = client.get(_URL, params={"node": str(host), "mode": "blast_radius"})
    assert response.status_code in (302, 303, 307, 401)
    assert "app-1" not in response.text
