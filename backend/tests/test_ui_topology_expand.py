# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``GET /ui/topology/api/expand``: parameters, sign-in, tenant, and errors.

What a page holds is tested in ``test_topology_expand.py``.
"""

from __future__ import annotations

import uuid

import httpx
import pytest
from sqlalchemy.exc import OperationalError
from structlog.testing import capture_logs

from meho_backplane.ui.routes.topology import expand as expand_route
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

_URL = "/ui/topology/api/expand"


@pytest.fixture
def rack(_bff_env: None) -> uuid.UUID:
    """Tenant A: a rack with three machines in it. Tenant B: nothing."""
    _seed_tenant_row(_TENANT_A, "tenant-a")
    _seed_tenant_row(_TENANT_B, "tenant-b")
    rack = _seed_node(tenant_id=_TENANT_A, kind="rack", name="rack-1")
    for name in ("app-1", "app-2", "app-3"):
        vm = _seed_node(tenant_id=_TENANT_A, kind="vm", name=name)
        _seed_edge(tenant_id=_TENANT_A, from_node_id=vm, to_node_id=rack, kind="belongs-to")
    return rack


def _get(tenant_id: uuid.UUID, **params: object) -> httpx.Response:
    client = _authenticated_client(_seed_session_sync(tenant_id=tenant_id))
    return client.get(_URL, params=params)  # type: ignore[arg-type]


def test_a_view_opens_the_group_then_the_node_page_by_page(rack: uuid.UUID) -> None:
    top = _get(_TENANT_A, group="unassigned")
    assert top.status_code == 200, top.text
    assert top.headers["cache-control"] == "no-store"
    assert [(n["name"], n["child_count"]) for n in top.json()["nodes"]] == [("rack-1", 3)]

    first = _get(_TENANT_A, parent=rack, limit=2).json()
    last = _get(_TENANT_A, parent=rack, limit=2, cursor=first["next_cursor"]).json()

    assert (first["complete"], first["limit_reason"]) == (False, "page_limit")
    assert (last["complete"], last["limit_reason"], last["next_cursor"]) == (True, None, None)
    names = [node["name"] for page in (first, last) for node in page["nodes"]]
    assert sorted(names) == ["app-1", "app-2", "app-3"]
    assert (first["total_count"], first["returned_count"], last["returned_count"]) == (3, 2, 1)


def test_a_wrong_cursor_is_refused_and_not_read_as_the_first_page(rack: uuid.UUID) -> None:
    cursor = _get(_TENANT_A, parent=rack, limit=1).json()["next_cursor"]
    for tenant_id, params in (
        (_TENANT_A, {"parent": rack, "cursor": cursor[:-6] + "AAAA=="}),
        (_TENANT_A, {"parent": rack, "cursor": "app-1"}),
        (_TENANT_A, {"group": "unassigned", "cursor": cursor}),
        (_TENANT_B, {"parent": rack, "cursor": cursor}),
    ):
        response = _get(tenant_id, **params)
        assert response.status_code == 400
        assert response.json() == {"detail": "topology_cursor_invalid"}


def test_a_node_of_another_tenant_looks_like_one_that_never_existed(rack: uuid.UUID) -> None:
    answers = [_get(_TENANT_B, parent=rack), _get(_TENANT_B, parent=uuid.uuid4())]
    answers += [_get(_TENANT_A, group=uuid.uuid4())]
    for response in answers:
        assert response.status_code == 404
        assert response.json() == {"detail": "topology_place_not_found"}
    assert _get(_TENANT_B, group="unassigned").json()["nodes"] == []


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
def test_wrong_parameters_get_422(rack: uuid.UUID, params: dict[str, str]) -> None:
    assert _get(_TENANT_A, **params).status_code == 422


@pytest.mark.parametrize("error", ["database", "network"])
def test_a_failed_read_is_503_without_nodes_or_details(
    rack: uuid.UUID, monkeypatch: pytest.MonkeyPatch, error: str
) -> None:
    secret = "made-up-password-4751"

    async def _fail(*_args: object, **_kwargs: object) -> None:
        if error == "network":
            raise ConnectionRefusedError(secret)
        raise OperationalError("SELECT 1", {"password": secret}, Exception(secret))

    monkeypatch.setattr(expand_route, "read_expansion", _fail)
    with capture_logs() as logs:
        response = _get(_TENANT_A, parent=rack)

    assert response.status_code == 503
    assert response.json() == {"detail": "topology_expand_unavailable"}
    assert any(entry["event"] == "ui_topology_expand_unavailable" for entry in logs)
    assert secret not in str(logs)


def test_without_a_session_nothing_is_listed(rack: uuid.UUID) -> None:
    client = _authenticated_client(uuid.uuid4())
    response = client.get(_URL, params={"parent": str(rack)})
    assert response.status_code in (302, 303, 307, 401)
    assert "app-1" not in response.text
