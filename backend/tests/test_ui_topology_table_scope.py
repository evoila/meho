# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Who sees which node on ``GET /ui/topology`` and in the node drawer.

The sessions hold real signed access tokens. Sort, filter and markup of the
table are tested in ``test_ui_topology_table.py``.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import respx
import sqlalchemy as sa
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
from meho_backplane.targets.caller_view import TargetView
from meho_backplane.topology import visibility as visibility_module
from meho_backplane.ui.auth import middleware
from meho_backplane.ui.auth.session_store import create_session
from meho_backplane.ui.routes.topology import detail as detail_route
from meho_backplane.ui.routes.topology import old_graph as old_graph_route
from meho_backplane.ui.routes.topology import table as table_route
from tests import test_ui_operator_read_floor as floor_tests
from tests._oidc_jwt_helpers import (
    make_rsa_keypair,
    mint_token,
    mock_discovery_and_jwks,
    public_jwks,
)
from tests.test_ui_operator_read_floor import _client

_bff_env = floor_tests._bff_env

_TABLE = "/ui/topology"
_ESTATE = "/ui/topology/estate"
_TENANT_A = uuid.UUID("11111111-1111-1111-1111-111111111111")
_TENANT_B = uuid.UUID("22222222-2222-2222-2222-222222222222")
_SECRET = "made-up-password-7716"
_KEY = make_rsa_keypair("kid-table-scope")
_NOW = datetime(2026, 12, 1, tzinfo=UTC)
_HTMX = {"HX-Request": "true"}
_SERVICE = "service"
_EVERY_NAME = ["alpha-host", "alpha-vm", "beta-node", "rack-node", "stray-node"]
_ALPHA: dict[str, object] = {"target_name_pattern": "alpha"}

type _Ids = dict[str, uuid.UUID]


def _node(name: str, target_id: uuid.UUID | None, *, kind: str, tenant: uuid.UUID) -> GraphNode:
    return GraphNode(
        id=uuid.uuid4(),
        tenant_id=tenant,
        kind=kind,
        name=name,
        target_id=target_id,
        source="auto",
        properties={},
        discovered_by="test",
        first_seen=_NOW,
        last_seen=_NOW,
    )


def _edge(from_node: uuid.UUID, to_node: uuid.UUID) -> GraphEdge:
    return GraphEdge(
        id=uuid.uuid4(),
        tenant_id=_TENANT_A,
        from_node_id=from_node,
        to_node_id=to_node,
        kind="depends-on",
        source="auto",
        properties={"token": _SECRET},
        discovered_by="test",
        first_seen=_NOW,
        last_seen=_NOW,
    )


async def _seed() -> _Ids:
    """Tenant A: nodes on alpha, on beta, on no target, and on a target that is gone.

    ``alpha-host`` has one inbound edge from each of the other nodes. Tenant B
    has one node.
    """
    async with get_sessionmaker()() as session, session.begin():
        session.add_all(
            Tenant(id=tenant, slug=f"t-{tenant.hex[:4]}", name="Tenant")
            for tenant in (_TENANT_A, _TENANT_B)
        )
        await session.flush()
        alpha, beta, gamma = (
            Target(
                id=uuid.uuid4(),
                tenant_id=tenant,
                name=name,
                product="vmware",
                host=f"{_SECRET}.example.test",
                port=443,
                auth_model="shared_service_account",
                secret_ref=f"kv/{_SECRET}",
                notes=_SECRET,
            )
            for name, tenant in (("alpha", _TENANT_A), ("beta", _TENANT_A), ("gamma", _TENANT_B))
        )
        session.add_all([alpha, beta, gamma])
        await session.flush()
        nodes = [
            _node("alpha-host", alpha.id, kind="host", tenant=_TENANT_A),
            _node("alpha-vm", alpha.id, kind="vm", tenant=_TENANT_A),
            _node("beta-node", beta.id, kind="datastore", tenant=_TENANT_A),
            _node("rack-node", None, kind="network", tenant=_TENANT_A),
            _node("stray-node", None, kind="cluster", tenant=_TENANT_A),
            _node("gamma-node", gamma.id, kind="vm", tenant=_TENANT_B),
        ]
        for node in nodes:
            node.properties = {"password": _SECRET}
        session.add_all(nodes)
        await session.flush()
        session.add_all(_edge(node.id, nodes[0].id) for node in nodes[1:5])
        return {node.name: node.id for node in nodes} | {"alpha": alpha.id, "beta": beta.id}


async def _lose_the_target_of_the_stray_node() -> None:
    """Point ``stray-node`` at a target id that no row has.

    The read must not count such a node as one without a target.
    """
    async with get_sessionmaker()() as session:
        await session.execute(sa.text("PRAGMA foreign_keys = OFF"))
        await session.execute(
            sa.update(GraphNode)
            .where(GraphNode.name == "stray-node")
            .values(target_id=uuid.uuid4())
        )
        await session.commit()


async def _delete_targets(*names: str) -> None:
    """Delete target rows for good. Their nodes keep the id of a target that is gone."""
    async with get_sessionmaker()() as session:
        await session.execute(sa.text("PRAGMA foreign_keys = OFF"))
        await session.execute(sa.delete(Target).where(Target.name.in_(names)))
        await session.commit()


async def _add_failing_dependency(ids: _Ids, name: str, *, on: str) -> None:
    """The node *name* depends on the node *on*, and a sensor of that one fails."""
    async with get_sessionmaker()() as session, session.begin():
        session.add_all(
            [
                _edge(ids[name], ids[on]),
                Sensor(
                    tenant_id=_TENANT_A,
                    name="check",
                    connector_id="vmware-rest-9.x",
                    op_id="vmware.host.get",
                    graph_node_id=ids[on],
                    target={},
                    params={},
                    assertion={"path": "$.status", "op": "eq", "value": "green"},
                    cadence_kind="interval",
                    interval_seconds=60,
                    severity="critical",
                    status="active",
                    last_state="critical",
                    created_by_sub="test-person",
                ),
            ]
        )


@pytest.fixture
def ids(_bff_env: None) -> _Ids:
    found = asyncio.run(_seed())
    asyncio.run(_lose_the_target_of_the_stray_node())
    return found


def _scope(*entries: dict[str, object]) -> None:
    async def _save() -> None:
        async with get_sessionmaker()() as session, session.begin():
            session.add(
                ServicePrincipalReadScope(
                    tenant_id=_TENANT_A,
                    principal_sub=f"login-{_SERVICE}",
                    entries=list(entries),
                    set_by_sub="person-admin",
                    set_at=_NOW,
                )
            )

    asyncio.run(_save())


def _get(
    url: str = _TABLE,
    *,
    tenant_id: uuid.UUID = _TENANT_A,
    login: str | None = None,
    headers: dict[str, str] | None = None,
    **params: str,
) -> httpx.Response:
    sub = f"login-{login}"
    token = mint_token(
        _KEY,
        sub=sub,
        tenant_id=str(tenant_id),
        tenant_role=TenantRole.OPERATOR.value,
        principal_kind=login,
        extra_claims={"azp": f"{sub}-client"} if login else None,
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
        return _client(session_id).get(url, params=params, headers=headers, follow_redirects=False)


def _rows(response: httpx.Response) -> dict[str, int]:
    """The name of every row, with its "Children" count."""
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    name, count = r'<span class="font-mono text-sm">(.*?)</span>', r'tabular-nums">(\d+)</td>'
    rows = re.findall(f"{name}.*?{count}", response.text, re.S)
    assert len(rows) == response.text.count("<tr\n        data-node-id=")
    return {found: int(children) for found, children in rows}


def _assert_hidden(response: httpx.Response, ids: _Ids, *names: str) -> None:
    for name in names:
        assert name not in response.text
        assert str(ids[name]) not in response.text


@pytest.mark.parametrize("headers", [None, _HTMX], ids=["page", "fragment"])
def test_a_service_login_sees_only_the_targets_of_its_read_scope(
    ids: _Ids, headers: dict[str, str] | None
) -> None:
    _scope(_ALPHA)
    listed = _get(login=_SERVICE, headers=headers)
    # The hidden nodes that depend on the host are not counted either.
    assert _rows(listed) == {"alpha-host": 1, "alpha-vm": 0}
    _assert_hidden(listed, ids, "beta-node", "rack-node", "stray-node", "beta")

    for name in ("beta-node", "rack-node", "stray-node"):
        found = _get(login=_SERVICE, headers=headers, q=name)
        assert _rows(found) == {}
        assert "No nodes match the current filter." in found.text
        assert str(ids[name]) not in found.text
    # The kind of a hidden node finds nothing, like a kind that no node has.
    for kind in ("datastore", "no-such-kind"):
        assert _rows(_get(login=_SERVICE, headers=headers, kind=kind)) == {}


@pytest.mark.parametrize("headers", [None, _HTMX], ids=["page", "fragment"])
def test_a_selected_hidden_node_looks_like_one_that_never_existed(
    ids: _Ids, headers: dict[str, str] | None
) -> None:
    """The row of a selected node outside the list keeps the limit too."""
    _scope(_ALPHA)

    def _selected(node_id: uuid.UUID, **params: str) -> httpx.Response:
        return _get(login=_SERVICE, headers=headers, selected=str(node_id), **params)

    for name in ("beta-node", "rack-node", "stray-node"):
        hidden = _selected(ids[name])
        assert _rows(hidden) == {"alpha-host": 1, "alpha-vm": 0}
        assert "The selected node was not found." in hidden.text
        assert name not in hidden.text and "data-selected" not in hidden.text
    # A visible one still comes first, and its count leaves out hidden nodes.
    pinned = _selected(ids["alpha-host"], kind="vm")
    assert "selected-pinned" in pinned.text
    assert _rows(pinned) == {"alpha-host": 1, "alpha-vm": 0}


def test_the_kinds_to_pick_do_not_depend_on_what_is_hidden(ids: _Ids) -> None:
    def _kinds() -> list[str]:
        html = _get(login=_SERVICE).text
        return re.findall(r'<option value="(.*?)"', html.split('name="kind"')[1])

    before = _kinds()
    _scope(_ALPHA)
    assert _kinds() == before and "datastore" in before


@pytest.mark.parametrize("headers", [None, _HTMX], ids=["page", "fragment"])
def test_a_no_target_entry_adds_only_nodes_without_a_target(
    ids: _Ids, headers: dict[str, str] | None
) -> None:
    _scope(_ALPHA, {"no_target": True})
    listed = _get(login=_SERVICE, headers=headers)
    assert _rows(listed) == {"alpha-host": 2, "alpha-vm": 0, "rack-node": 0}
    _assert_hidden(listed, ids, "beta-node", "stray-node", "beta")


def test_a_limit_does_not_cut_visible_rows_behind_hidden_ones(ids: _Ids) -> None:
    _scope({"no_target": True})
    # Two alpha nodes and one of beta sort before it.
    assert list(_rows(_get(login=_SERVICE, sort="name", limit="1"))) == ["rack-node"]


def test_a_person_and_a_service_login_without_a_scope_see_the_whole_tenant(ids: _Ids) -> None:
    person = _rows(_get())
    assert sorted(person) == _EVERY_NAME
    assert person["alpha-host"] == 4
    # Rows, counts and the old graph address agree, also on the node of a deleted target.
    assert _rows(_get(login=_SERVICE)) == person
    old = _get(login=_SERVICE, view="graph", **{"from": "stray-node"})
    assert old.status_code == 303, old.text
    assert old.headers["location"] == f"{_ESTATE}?mode=impact&focus={ids['stray-node']}"
    # A scope is for a service login only.
    _scope(_ALPHA)
    assert sorted(_rows(_get(headers=_HTMX))) == _EVERY_NAME


@pytest.fixture
def only_alpha_in_view(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A bound view that keeps the connector of ``alpha`` only."""

    class _Allowed:
        impl_id, version, product = "allowed", "1.0", "allowed"

    async def _pick(target: Any, *, ingested: bool) -> Any:
        return _Allowed if target.name == "alpha" else None

    monkeypatch.setattr(_target_connector_limit, "_picked_connector_class", _pick)
    with connector_limit(frozenset({"allowed-1.0"})):
        yield


@pytest.mark.parametrize("headers", [None, _HTMX], ids=["page", "fragment"])
def test_a_limited_target_view_holds(
    ids: _Ids, only_alpha_in_view: None, headers: dict[str, str] | None
) -> None:
    listed = _get(headers=headers)
    assert _rows(listed) == {"alpha-host": 1, "alpha-vm": 0}
    _assert_hidden(listed, ids, "beta-node", "rack-node", "stray-node", "beta")
    assert _rows(_get(headers=headers, q="beta-node")) == {}


def test_the_view_and_the_read_scope_count_together(ids: _Ids, only_alpha_in_view: None) -> None:
    _scope({"target_name_pattern": "beta"}, {"no_target": True})
    assert _rows(_get(login=_SERVICE)) == {}


@pytest.mark.parametrize("headers", [None, _HTMX], ids=["page", "fragment"])
def test_a_view_that_sees_nothing_gets_no_row(
    ids: _Ids, monkeypatch: pytest.MonkeyPatch, headers: dict[str, str] | None
) -> None:
    monkeypatch.setattr(middleware, "WHOLE_TENANT", TargetView("asker", sees_nothing=True))
    listed = _get(headers=headers)
    assert _rows(listed) == {}
    assert "No nodes match the current filter." in listed.text
    _assert_hidden(listed, ids, *_EVERY_NAME)


def test_a_second_tenant_sees_only_its_own_nodes(ids: _Ids) -> None:
    assert list(_rows(_get(tenant_id=_TENANT_B))) == ["gamma-node"]
    assert _rows(_get(tenant_id=_TENANT_B, q="alpha", tenant=str(_TENANT_A))) == {}
    stolen = _get(f"{_TABLE}/node/{ids['alpha-host']}", tenant_id=_TENANT_B)
    assert stolen.status_code == 404
    assert "alpha-host" not in stolen.text


def test_no_secret_of_a_target_or_a_node_is_in_the_table(ids: _Ids) -> None:
    for headers in (None, _HTMX):
        assert _SECRET not in _get(headers=headers).text


def test_the_drawer_of_a_hidden_node_looks_like_one_that_never_existed(ids: _Ids) -> None:
    _scope(_ALPHA)

    def _text(node_id: uuid.UUID) -> str:
        response = _get(f"{_TABLE}/node/{node_id}", login=_SERVICE)
        assert response.status_code == 404
        assert response.headers["cache-control"] == "no-store"
        return response.text.replace(str(node_id), "")

    nowhere = _text(uuid.uuid4())
    for name in ("beta-node", "rack-node", "stray-node"):
        assert _text(ids[name]) == nowhere


def test_the_drawer_of_a_visible_node_names_no_hidden_one(ids: _Ids) -> None:
    asyncio.run(_add_failing_dependency(ids, "alpha-host", on="beta-node"))
    url = f"{_TABLE}/node/{ids['alpha-host']}"
    person = _get(url)
    assert person.status_code == 200, person.text
    assert "Impacted by upstream" in person.text
    for name in ("alpha-vm", "beta-node", "rack-node"):
        assert name in person.text

    _scope(_ALPHA)
    limited = _get(url, login=_SERVICE)
    assert limited.status_code == 200, limited.text
    assert limited.headers["cache-control"] == "no-store"
    assert "alpha-vm" in limited.text
    assert "Impacted by upstream" not in limited.text
    _assert_hidden(limited, ids, "beta-node", "rack-node", "stray-node", "beta")


def _assert_old_address_leads_to(ids: _Ids, address: str, **params: str) -> None:
    """Where ``view=graph`` sends a service login: a page, and an old page that polls.

    The address may repeat a name that the caller sent. It never holds the id of a node.
    """
    page = _get(login=_SERVICE, view="graph", **params)
    assert (page.status_code, page.headers.get("location")) == (303, address)
    poll = _get(login=_SERVICE, headers=_HTMX, view="graph", **params)
    assert (poll.status_code, poll.headers.get("hx-redirect")) == (204, address)
    for response in (page, poll):
        assert response.headers["cache-control"] == "no-store"
        _assert_hidden(response, ids, *_EVERY_NAME)
        for name in _EVERY_NAME:
            assert str(ids[name]) not in str(response.headers)


@pytest.mark.parametrize(
    ("params", "address"),
    [
        ({}, _ESTATE),
        ({"q": "beta-node"}, f"{_ESTATE}?q=beta-node"),
        ({"from": "beta-node"}, f"{_TABLE}?view=table&q=beta-node"),
        ({"from": "alpha-vm", "to": "beta-node"}, f"{_TABLE}?view=table&q=beta-node"),
        ({"drift": "24h"}, f"{_ESTATE}?drift=24h"),
    ],
    ids=["all", "search", "dependents", "path", "drift"],
)
def test_the_old_graph_address_tells_a_limited_caller_nothing(
    ids: _Ids, params: dict[str, str], address: str
) -> None:
    _scope(_ALPHA)
    _assert_old_address_leads_to(ids, address, **params)
    # A person who sees the whole tenant does get to the node.
    person = _get(view="graph", **{"from": "beta-node"})
    assert person.headers["location"] == f"{_ESTATE}?mode=impact&focus={ids['beta-node']}"


@pytest.mark.parametrize(
    ("entries", "deleted", "visible", "rows"),
    [
        (
            [_ALPHA, {"no_target": True}],
            ["beta"],
            "alpha-host",
            {"alpha-host": 2, "alpha-vm": 0, "rack-node": 0},
        ),
        ([{"no_target": True}], ["alpha", "beta"], "rack-node", {"rack-node": 0}),
        (
            [{"target_name_pattern": "*"}, {"no_target": True}],
            [],
            "alpha-host",
            {"alpha-host": 3, "alpha-vm": 0, "beta-node": 0, "rack-node": 0},
        ),
    ],
    ids=["only-alpha-exists", "no-target-exists", "every-target-covered"],
)
def test_a_scope_that_covers_every_target_still_hides_nodes_of_deleted_ones(
    ids: _Ids,
    entries: list[dict[str, object]],
    deleted: list[str],
    visible: str,
    rows: dict[str, int],
) -> None:
    async def _prepare() -> None:
        await _delete_targets(*deleted)
        await _add_failing_dependency(ids, visible, on="stray-node")
        if visible != "alpha-host":  # The host has this edge already.
            async with get_sessionmaker()() as session, session.begin():
                session.add(_edge(ids["stray-node"], ids[visible]))

    asyncio.run(_prepare())
    url = f"{_TABLE}/node/{ids[visible]}"
    # A person sees the stray node in the count, the edges and the health.
    assert _rows(_get())[visible] > rows[visible]
    person = _get(url)
    assert "stray-node" in person.text and "Impacted by upstream" in person.text

    _scope(*entries)
    hidden = [name for name in _EVERY_NAME if name not in rows]
    assert "stray-node" in hidden
    listed = _get(login=_SERVICE)
    assert _rows(listed) == rows
    _assert_hidden(listed, ids, *hidden)

    drawer = _get(url, login=_SERVICE)
    assert drawer.status_code == 200, drawer.text
    assert "Impacted by upstream" not in drawer.text
    _assert_hidden(drawer, ids, *hidden)
    assert _get(f"{_TABLE}/node/{ids['stray-node']}", login=_SERVICE).status_code == 404

    _assert_old_address_leads_to(ids, _ESTATE)
    nowhere = f"{_TABLE}?view=table&q=stray-node"
    _assert_old_address_leads_to(ids, nowhere, **{"from": "stray-node"})
    _assert_old_address_leads_to(ids, nowhere, **{"from": visible, "to": "stray-node"})


def _assert_unavailable(
    response: httpx.Response, logs: list[Any], error_class: str, *, old_graph: bool
) -> None:
    assert response.status_code == 503
    assert response.headers["cache-control"] == "no-store"
    assert "location" not in response.headers and "hx-redirect" not in response.headers
    for text in (*_EVERY_NAME, "No nodes match", _SECRET):
        assert text not in response.text
    event = f"ui_topology_{'old_graph' if old_graph else 'read'}_unavailable"
    (entry,) = [entry for entry in logs if entry["event"] == event]
    assert entry == {
        "event": event,
        "log_level": "warning",
        "tenant_id": str(_TENANT_A),
        "error_class": error_class,
    }
    assert _SECRET not in str(logs)


_PAGES = pytest.mark.parametrize(
    ("path", "params", "headers"),
    [
        ("", {}, None),
        ("", {}, _HTMX),
        ("", {"view": "graph", "from": "alpha-host"}, None),
        ("", {"view": "graph", "from": "alpha-host"}, _HTMX),
        ("", {"view": "graph", "from": "alpha-vm", "to": "alpha-host"}, None),
        ("", {"view": "graph", "from": "alpha-vm", "to": "alpha-host"}, _HTMX),
        ("/node/{alpha-host}", {}, _HTMX),
    ],
    ids=["page", "fragment", "old-name", "old-name-poll", "old-path", "old-path-poll", "drawer"],
)


@_PAGES
def test_without_a_bound_view_nothing_is_listed(
    ids: _Ids,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    params: dict[str, str],
    headers: dict[str, str] | None,
) -> None:
    monkeypatch.setattr(middleware, "bound_target_view", lambda _view: contextlib.nullcontext())
    with capture_logs() as logs:
        response = _get(_TABLE + path.format_map(ids), headers=headers, **params)
    old_graph = "view" in params
    _assert_unavailable(response, logs, "NoTargetViewError", old_graph=old_graph)
    if not path and not headers and not old_graph:
        assert 'data-test="topology-unavailable"' in response.text


@pytest.mark.parametrize("part", ["scope", "nodes"])
@pytest.mark.parametrize("error", ["database", "network"])
@_PAGES
def test_a_failed_read_is_503_and_never_an_empty_table(
    ids: _Ids,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    params: dict[str, str],
    headers: dict[str, str] | None,
    error: str,
    part: str,
) -> None:
    async def _fail(*_args: object, **_kwargs: object) -> None:
        if error == "network":
            raise ConnectionRefusedError(_SECRET)
        raise OperationalError("SELECT 1", {"password": _SECRET}, Exception(_SECRET))

    if part == "scope":
        monkeypatch.setattr(visibility_module, "split_by_read_scope", _fail)
    else:
        monkeypatch.setattr(table_route, "list_nodes", _fail)
        monkeypatch.setattr(detail_route, "_fetch_node", _fail)
        monkeypatch.setattr(old_graph_route, "_find_node", _fail)
    with capture_logs() as logs:
        response = _get(
            _TABLE + path.format_map(ids), login=_SERVICE, headers=headers, q=_SECRET, **params
        )
    expected = "ConnectionRefusedError" if error == "network" else "OperationalError"
    _assert_unavailable(response, logs, expected, old_graph="view" in params)
