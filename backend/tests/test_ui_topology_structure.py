# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The structure mark: the estate page has one, and the status route tells when it changed.

``GET /ui/topology/estate`` puts the mark in the page. ``GET
/ui/topology/api/status?structure=true`` gives the mark of now. The helpers and
the two tenants come from the test of the JSON overview.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.exc import OperationalError
from structlog.testing import capture_logs

from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import GraphEdge, GraphNode, ServicePrincipalReadScope, Target
from meho_backplane.targets.caller_view import NoTargetViewError
from meho_backplane.topology import overview as overview_module
from meho_backplane.ui.routes.topology import status as status_route
from tests import test_ui_topology_overview as overview_tests

_bff_env = overview_tests._bff_env
two_tenants = overview_tests.two_tenants

_TENANT_A, _TENANT_B = overview_tests._TENANT_A, overview_tests._TENANT_B
_SECRET = overview_tests._SECRET
_STATUS = "/ui/topology/api/status"
_LATER = datetime(2026, 12, 2, tzinfo=UTC)


def _get(url: str, tenant_id: uuid.UUID, **options: object) -> httpx.Response:
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(overview_tests, "_URL", url)
        return overview_tests._get(tenant_id, **options)  # type: ignore[arg-type]


def _mark(tenant_id: uuid.UUID, *, cursor: str | None = None, kind: str | None = None) -> str:
    params = {"structure": "true"} | ({"cursor": cursor} if cursor else {})
    response = _get(_STATUS, tenant_id, params=params, kind=kind)
    assert response.status_code == 200, response.text
    mark = response.json()["structure"]
    assert re.fullmatch("[0-9a-f]{32}", mark)
    return str(mark)


def _drawn(tenant_id: uuid.UUID, **params: str) -> str:
    html = _get("/ui/topology/estate", tenant_id, params=params).text
    (mark,) = re.findall(r'data-structure="(.*?)"', html)
    return str(mark)


def _write(*statements: sa.Executable) -> None:
    async def _run() -> None:
        async with get_sessionmaker()() as session, session.begin():
            for statement in statements:
                await session.execute(statement)

    asyncio.run(_run())


def _ids(model: type[Target] | type[GraphNode], tenant_id: uuid.UUID) -> dict[str, uuid.UUID]:
    """Name -> id. A node is named by the last part of its name."""

    async def _run() -> dict[str, uuid.UUID]:
        async with get_sessionmaker()() as session:
            rows = await session.execute(
                sa.select(model.name, model.id).where(model.tenant_id == tenant_id)
            )
            return {name.rpartition("-")[2]: row_id for name, row_id in rows}

    return asyncio.run(_run())


def _node(tenant_id: uuid.UUID, target_id: uuid.UUID | None, name: str) -> sa.Executable:
    return sa.insert(GraphNode).values(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        kind="vm",
        name=name,
        target_id=target_id,
        source="auto",
        properties={},
        discovered_by="test",
        first_seen=_LATER,
        last_seen=_LATER,
    )


def _edge(tenant_id: uuid.UUID, start: uuid.UUID, end: uuid.UUID, seen: datetime) -> sa.Executable:
    return sa.insert(GraphEdge).values(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        from_node_id=start,
        to_node_id=end,
        kind="belongs-to",
        source="auto",
        properties={},
        discovered_by="test",
        first_seen=seen,
        last_seen=seen,
    )


def test_the_page_and_the_status_have_the_same_mark(two_tenants: None) -> None:
    assert _drawn(_TENANT_A) == _mark(_TENANT_A) == _mark(_TENANT_A)
    assert _drawn(_TENANT_B) == _mark(_TENANT_B) != _mark(_TENANT_A)


def test_without_the_question_there_is_no_mark(two_tenants: None) -> None:
    assert _get(_STATUS, _TENANT_A).json()["structure"] is None


def test_a_new_read_of_the_same_things_keeps_the_mark(two_tenants: None) -> None:
    before = _mark(_TENANT_A)
    _write(
        sa.update(GraphNode).values(last_seen=_LATER, properties={"power": "off"}),
        sa.update(GraphEdge).values(last_seen=_LATER),
    )
    assert _mark(_TENANT_A) == before


def test_everything_that_changes_the_map_changes_the_mark(two_tenants: None) -> None:
    targets, nodes = _ids(Target, _TENANT_A), _ids(GraphNode, _TENANT_A)
    seen = [_mark(_TENANT_A)]
    alpha = targets["alpha"]
    for name, change in {
        "a new node": _node(_TENANT_A, alpha, "new-host"),
        "a node without a target": _node(_TENANT_A, None, "loose"),
        "a new name": sa.update(Target).where(Target.id == alpha).values(name="alpha-2"),
        "a new target": sa.insert(Target).values(
            id=uuid.uuid4(), tenant_id=_TENANT_A, name="late", product="k8s", host="late.example"
        ),
        "a deleted target": sa.update(Target)
        .where(Target.id == targets["beta"])
        .values(deleted_at=_LATER),
        "a link that went": sa.update(GraphEdge)
        .where(GraphEdge.tenant_id == _TENANT_A)
        .values(last_seen=None),
        "a node that went": sa.update(GraphNode)
        .where(GraphNode.id == nodes["beta"])
        .values(last_seen=None),
    }.items():
        _write(change)
        seen.append(_mark(_TENANT_A))
        assert len(set(seen)) == len(seen), name


def test_a_node_that_moved_inside_its_target_changes_the_mark(two_tenants: None) -> None:
    """The number of nodes and links is the same before and after."""
    alpha = _ids(Target, _TENANT_A)["alpha"]
    _write(*(_node(_TENANT_A, alpha, f"host-{name}") for name in ("one", "two")))
    nodes = _ids(GraphNode, _TENANT_A)
    _write(_edge(_TENANT_A, nodes["alpha"], nodes["one"], _LATER))
    before = _mark(_TENANT_A)
    _write(
        sa.update(GraphEdge).where(GraphEdge.to_node_id == nodes["one"]).values(last_seen=None),
        _edge(_TENANT_A, nodes["alpha"], nodes["two"], _LATER + timedelta(hours=1)),
    )
    assert _mark(_TENANT_A) != before


def test_a_change_of_a_second_tenant_is_not_told(two_tenants: None) -> None:
    before, other = _mark(_TENANT_A), _mark(_TENANT_B)
    _write(_node(_TENANT_B, _ids(Target, _TENANT_B)["gamma"], "new-host"))
    assert _mark(_TENANT_A) == before
    assert _mark(_TENANT_B) != other
    asked = {"structure": "true", "tenant_id": str(_TENANT_B)}
    assert _get(_STATUS, _TENANT_A, params=asked).json()["structure"] == before


def test_a_change_the_caller_may_not_see_is_not_told(two_tenants: None) -> None:
    targets, nodes = _ids(Target, _TENANT_A), _ids(GraphNode, _TENANT_A)

    async def _scope() -> None:
        async with get_sessionmaker()() as session, session.begin():
            session.add(
                ServicePrincipalReadScope(
                    tenant_id=_TENANT_A,
                    principal_sub="login-operator-service",
                    entries=[{"target_name_pattern": "alpha"}],
                    set_by_sub="person-admin",
                    set_at=_LATER,
                )
            )

    asyncio.run(_scope())
    before, whole = _mark(_TENANT_A, kind="service"), _mark(_TENANT_A)
    assert before != whole
    _write(_node(_TENANT_A, targets["beta"], "hidden"), _node(_TENANT_A, None, "hidden-too"))
    _write(_edge(_TENANT_A, nodes["beta"], _ids(GraphNode, _TENANT_A)["hidden"], _LATER))
    assert _mark(_TENANT_A, kind="service") == before
    assert _mark(_TENANT_A) != whole
    _write(_node(_TENANT_A, targets["alpha"], "in-scope"))
    assert _mark(_TENANT_A, kind="service") != before


def test_each_page_of_the_targets_has_its_own_mark(
    two_tenants: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(overview_module, "MAX_GROUPS", 1)
    cursor = min(str(target_id) for target_id in _ids(Target, _TENANT_A).values())
    assert _drawn(_TENANT_A) == _mark(_TENANT_A)
    assert _drawn(_TENANT_A, cursor=cursor) == _mark(_TENANT_A, cursor=cursor) != _mark(_TENANT_A)


def test_a_wrong_cursor_is_refused(two_tenants: None) -> None:
    params = {"structure": "true", "cursor": "' OR 1=1 --"}
    assert _get(_STATUS, _TENANT_A, params=params).status_code == 422


@pytest.mark.parametrize("error", ["database", "network", "view"])
def test_a_failed_read_is_503_without_a_mark(
    two_tenants: None, monkeypatch: pytest.MonkeyPatch, error: str
) -> None:
    async def _fail(*_args: object, **_kwargs: object) -> None:
        if error == "network":
            raise ConnectionRefusedError(_SECRET)
        if error == "view":
            raise NoTargetViewError
        raise OperationalError("SELECT 1", {"password": _SECRET}, Exception(_SECRET))

    monkeypatch.setattr(status_route, "read_estate", _fail)
    with capture_logs() as logs:
        response = _get(_STATUS, _TENANT_A, params={"structure": "true"})
    assert response.status_code == 503
    assert response.json() == {"detail": "topology_status_unavailable"}
    assert _SECRET not in str(logs)
