# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests for :mod:`meho_backplane.topology.drift`, the drift reader without a renderer."""

from __future__ import annotations

import ast
import dataclasses
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any

import pytest

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import (
    GraphEdge,
    GraphEdgeHistory,
    GraphNode,
    GraphNodeHistory,
    Tenant,
)
from meho_backplane.settings import get_settings
from meho_backplane.topology import drift as drift_mod
from meho_backplane.topology import query
from meho_backplane.topology.drift import (
    DriftReport,
    RemovedAssetDetail,
    compute_drift,
    removed_asset_detail,
)
from meho_backplane.topology.visibility import EVERY_NODE

#: The tests here ask for the whole tenant. Who sees what is in test_ui_topology_read_scope.py.
query_diff = partial(query.query_diff, visibility=EVERY_NODE)

NOW = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
SINCE = NOW - timedelta(hours=24)


@pytest.fixture(autouse=True)
def _settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


class Estate:
    """Collects the rows of one tenant and writes them in one transaction."""

    def __init__(self) -> None:
        self.tenant_id = uuid.uuid4()
        self._live: list[Any] = []
        self._history: list[Any] = []

    def live_node(self, name: str, *, kind: str = "vm", **extra: Any) -> uuid.UUID:
        extra.setdefault("last_seen", NOW)
        node = GraphNode(
            id=extra.pop("id", None) or uuid.uuid4(),
            tenant_id=self.tenant_id,
            kind=kind,
            name=name,
            discovered_by="vmware",
            **extra,
        )
        self._live.append(node)
        return node.id

    def live_edge(self, from_id: uuid.UUID, to_id: uuid.UUID) -> uuid.UUID:
        edge = GraphEdge(
            id=uuid.uuid4(),
            tenant_id=self.tenant_id,
            from_node_id=from_id,
            to_node_id=to_id,
            kind="runs-on",
            source="auto",
            discovered_by="vmware",
            last_seen=NOW,
        )
        self._live.append(edge)
        return edge.id

    def node_change(
        self,
        node_id: uuid.UUID | None,
        change_kind: str,
        before: Any = None,
        after: Any = None,
        *,
        hours: float = 1,
    ) -> None:
        """A history row; *node_id* ``None`` is the row a hard delete leaves behind."""
        self._history.append(
            GraphNodeHistory(
                tenant_id=self.tenant_id,
                node_id=node_id,
                change_kind=change_kind,
                snapshot={"before": before, "after": after},
                valid_from=NOW - timedelta(hours=hours),
            )
        )

    def edge_change(
        self,
        edge_id: uuid.UUID | None,
        change_kind: str,
        before: Any = None,
        after: Any = None,
        *,
        hours: float = 1,
    ) -> None:
        self._history.append(
            GraphEdgeHistory(
                tenant_id=self.tenant_id,
                edge_id=edge_id,
                change_kind=change_kind,
                snapshot={"before": before, "after": after},
                valid_from=NOW - timedelta(hours=hours),
            )
        )

    async def save(self) -> None:
        async with get_sessionmaker()() as session, session.begin():
            session.add(Tenant(id=self.tenant_id, slug=self.tenant_id.hex, name="Drift"))
            await session.flush()
            for model in (GraphNode, GraphEdge):
                session.add_all([row for row in self._live if isinstance(row, model)])
                await session.flush()
            for row in self._history:
                session.add(row)
                await session.flush()

    async def drift(self, **kwargs: Any) -> DriftReport:
        kwargs = {"since": SINCE, "now": NOW} | kwargs
        async with get_sessionmaker()() as session:
            return await compute_drift(session, tenant_id=self.tenant_id, **kwargs)

    async def detail(self, node_id: uuid.UUID) -> RemovedAssetDetail | None:
        async with get_sessionmaker()() as session:
            return await removed_asset_detail(
                session, tenant_id=self.tenant_id, node_id=node_id, since=SINCE
            )


def node(node_id: uuid.UUID, name: str = "vm-1", *, kind: str = "vm", **extra: Any) -> dict:
    return {"id": str(node_id), "kind": kind, "name": name, "properties": {}} | extra


def edge(edge_id: uuid.UUID, a: uuid.UUID, b: uuid.UUID, **extra: Any) -> dict:
    ends = {"from_node_id": str(a), "to_node_id": str(b)}
    return {"id": str(edge_id), "kind": "runs-on", "source": "auto", "properties": {}, **ends} | (
        extra
    )


def ids(changes: Any, change_kind: str) -> set[uuid.UUID | None]:
    return {c.id for c in changes if c.change_kind == change_kind}


async def diff_ids(estate: Estate, source: str, change_kind: str) -> set[uuid.UUID | None]:
    operator = Operator(
        sub="operator-test",
        name="Test Operator",
        email=None,
        raw_jwt="not-a-real-token",
        tenant_id=estate.tenant_id,
        tenant_role=TenantRole.OPERATOR,
    )
    result = await query_diff(operator, ts1=SINCE, ts2=NOW, changed_only=True)
    assert result.truncated is False
    return {
        e.resource_id for e in result.entries if e.source == source and e.change_kind == change_kind
    }


# ---------------------------------------------------------------------------
# Parity with query_diff
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("estate_graph", ["true", "false"])
async def test_same_window_names_the_same_assets_as_query_diff(
    monkeypatch: pytest.MonkeyPatch, estate_graph: str
) -> None:
    monkeypatch.setenv("TOPOLOGY_ESTATE_GRAPH", estate_graph)
    get_settings.cache_clear()
    e = Estate()
    host = e.live_node("host-1", kind="host")
    new, changed, seen_again = (e.live_node(n) for n in ("new", "changed", "seen-again"))
    returned, back_and_forth, at_since = (
        e.live_node(n) for n in ("returned", "back-and-forth", "at-since")
    )
    soft_gone = e.live_node("soft-gone", last_seen=None)
    hard_gone, short_lived, no_id = uuid.uuid4(), uuid.uuid4(), None

    e.node_change(at_since, "created", None, node(at_since), hours=24)  # exactly at `since`
    e.node_change(new, "created", None, node(new), hours=5)
    e.node_change(new, "updated", node(new), node(new, properties={"cpu": 4}), hours=4)
    e.node_change(changed, "updated", node(changed, "old"), node(changed, "changed"))
    e.node_change(
        seen_again,
        "updated",
        node(seen_again, last_seen="2026-12-19T00:00:00+00:00"),
        node(seen_again, last_seen="2026-12-20T00:00:00+00:00"),
    )
    e.node_change(returned, "removed", node(returned), hours=6)
    e.node_change(returned, "updated", node(returned, last_seen=None), node(returned), hours=5)
    on, off = {"power": "on"}, {"power": "off"}
    for before, after, hours in ((on, off, 3), (off, on, 2)):
        e.node_change(
            back_and_forth,
            "updated",
            node(back_and_forth, properties=before),
            node(back_and_forth, properties=after),
            hours=hours,
        )
    e.node_change(soft_gone, "removed", node(soft_gone))
    e.node_change(None, "removed", node(hard_gone))
    e.node_change(None, "created", None, node(short_lived), hours=3)
    e.node_change(None, "removed", node(short_lived), hours=2)
    e.node_change(no_id, "removed", {"kind": "vm", "name": "no-id"})

    new_edge, gone_edge, stitched_edge = e.live_edge(new, host), uuid.uuid4(), uuid.uuid4()
    e.edge_change(new_edge, "created", None, edge(new_edge, new, host))
    e.edge_change(None, "removed", edge(gone_edge, hard_gone, host))
    e.edge_change(
        None, "removed", edge(stitched_edge, changed, host, discovered_by="stitcher"), hours=2
    )
    await e.save()

    report = await e.drift()

    for source, changes in (("node", report.nodes), ("edge", report.edges)):
        for change_kind in ("created", "removed"):
            assert ids(changes, change_kind) == await diff_ids(e, source, change_kind)
    assert ids(report.nodes, "created") == {new}
    assert ids(report.nodes, "removed") == {soft_gone, hard_gone, short_lived, None}
    expected_gone = {gone_edge, stitched_edge} if estate_graph == "true" else {gone_edge}
    assert ids(report.edges, "removed") == expected_gone

    # The one difference on this window: an asset that is again as it was is no drift.
    assert ids(report.nodes, "updated") == {changed}
    assert await diff_ids(e, "node", "updated") == {changed, returned, back_and_forth}
    assert report.node_counts == {"created": 1, "updated": 1, "removed": 4}
    assert report.window_state == "complete"


async def test_first_and_last_row_decide_when_timestamps_are_equal() -> None:
    """One refresh gives all its rows one time; the row number then decides."""
    e = Estate()
    swapped, gone = e.live_node("swapped"), e.live_node("gone", last_seen=None)
    e.node_change(swapped, "removed", node(swapped))
    e.node_change(swapped, "created", None, node(swapped, properties={"v": 2}))
    e.node_change(gone, "created", None, node(gone))
    e.node_change(gone, "removed", node(gone))
    await e.save()

    report = await e.drift()
    assert ids(report.nodes, "removed") == {gone} == await diff_ids(e, "node", "removed")
    assert ids(report.nodes, "updated") == {swapped} == await diff_ids(e, "node", "updated")


# ---------------------------------------------------------------------------
# What counts as drift
# ---------------------------------------------------------------------------


async def test_changed_keys_name_fields_and_properties_but_not_the_seen_times() -> None:
    e = Estate()
    moved, seen, nested = e.live_node("moved"), e.live_node("seen"), e.live_node("nested")
    target = uuid.uuid4()
    e.node_change(
        moved,
        "updated",
        node(moved, target_id=None, first_seen="a", properties={"cpu": 2, "last_seen": 1}),
        node(moved, target_id=str(target), first_seen="b", properties={"cpu": 4, "last_seen": 2}),
    )
    e.node_change(
        seen,
        "updated",
        node(seen, properties={"first_seen": 1}),
        node(seen, properties={"first_seen": 2}),
    )
    e.node_change(
        nested,
        "updated",
        node(nested, properties={"properties": "v1"}),
        node(nested, properties={"properties": "v2"}),
    )
    await e.save()

    report = await e.drift()
    assert {(n.id, n.changed_keys, n.target_id) for n in report.nodes} == {
        (moved, ("cpu", "target_id"), target),
        (nested, ("properties",), None),
    }


async def test_asset_that_came_back_changed_is_updated_and_a_live_one_is_never_removed() -> None:
    e = Estate()
    back, live = e.live_node("back"), e.live_node("live")
    e.node_change(back, "removed", node(back, properties={"cpu": 2}), hours=3)
    e.node_change(back, "updated", node(back), node(back, properties={"cpu": 8}), hours=2)
    e.node_change(live, "removed", node(live))
    await e.save()

    report = await e.drift()
    assert [(n.id, n.change_kind, n.changed_keys) for n in report.nodes] == [
        (back, "updated", ("cpu",))
    ]


async def test_unreadable_history_does_not_crash_or_invent_a_change() -> None:
    e = Estate()
    broken = e.live_node("broken")
    e.node_change(broken, "updated", None, node(broken))
    e.node_change(None, "removed", "not-a-dict", ["bad"])
    e.node_change(None, "removed", {"id": "not-a-uuid", "kind": None, "name": None})
    e.node_change(None, "removed", {"id": "x", "properties": "text", "target_id": 7})
    e.node_change(None, "removed", {"id": "", "kind": None, "name": None})
    e.node_change(None, "removed", {"id": "", "kind": None, "name": None})
    e.edge_change(None, "removed", {"id": 1, "from_node_id": "bad", "to_node_id": None})
    await e.save()

    report = await e.drift()
    # Five removals did happen (including two with empty string ids that must not collide).
    assert [(n.id, n.change_kind, n.kind, n.name) for n in report.nodes] == [
        (None, "removed", "unknown", None)
    ] * 5
    assert [(x.id, x.from_node_id, x.to_node_id) for x in report.edges] == [(None, None, None)]


async def test_rows_set_aside_by_the_scope_cut_over_are_left_out() -> None:
    e = Estate()
    host = e.live_node("host", kind="host")
    aside_id = uuid.uuid4()
    aside = e.live_node("aside", id=aside_id, last_seen=None, source_scope=f"legacy:{aside_id}")
    deleted, edge_a, edge_b = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    e.node_change(aside, "removed", node(aside))  # only the live row says legacy
    e.node_change(None, "removed", node(deleted, source_scope=f"legacy:{deleted}"))
    e.edge_change(None, "removed", edge(edge_a, aside, host))
    e.edge_change(None, "removed", edge(edge_b, host, deleted))
    await e.save()

    report = await e.drift()
    assert (report.nodes, report.edges) == ((), ())
    assert await e.detail(aside) is None
    assert await e.detail(deleted) is None


async def test_filters_apply_to_nodes_and_to_both_ends_of_an_edge() -> None:
    e = Estate()
    web, db = e.live_node("vm-WEB"), e.live_node("vm-db")
    host = e.live_node("host-web", kind="host")
    gone_web = uuid.uuid4()
    for node_id, name, kind in ((web, "vm-WEB", "vm"), (db, "vm-db", "vm"), (host, "h", "host")):
        e.node_change(node_id, "created", None, node(node_id, name, kind=kind))
    e.node_change(None, "removed", node(gone_web, "old-web"))
    kept, to_host, to_unknown = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    e.edge_change(None, "removed", edge(kept, web, gone_web))
    e.edge_change(None, "removed", edge(to_host, web, host))
    e.edge_change(None, "removed", edge(to_unknown, web, uuid.uuid4()))
    await e.save()

    report = await e.drift(kind="vm", name_contains="Web")
    assert {n.id for n in report.nodes} == {web, gone_web}
    assert {x.id for x in report.edges} == {kept}
    everything = await e.drift(kind="", name_contains="")
    assert everything.edge_counts["removed"] == 3


# ---------------------------------------------------------------------------
# How complete the window is
# ---------------------------------------------------------------------------


async def test_capped_window_keeps_the_newest_and_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    e = Estate()
    gone = [uuid.uuid4() for _ in range(4)]
    for age, node_id in enumerate(gone, start=1):
        e.node_change(None, "removed", node(node_id), hours=age)
    await e.save()

    monkeypatch.setattr(drift_mod, "MAX_CHANGED", 4)
    exact = await e.drift()
    assert (exact.window_state, exact.node_counts["removed"]) == ("complete", 4)

    monkeypatch.setattr(drift_mod, "MAX_CHANGED", 3)
    capped = await e.drift()
    assert (capped.window_state, capped.capped) == ("capped", True)
    assert [n.id for n in capped.nodes] == gone[:3]
    # A filter that matches nothing does not turn a capped window into a complete one.
    assert (await e.drift(kind="host")).window_state == "capped"


async def test_an_asset_that_came_back_is_not_removed_when_the_window_is_capped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Many newer rows of another asset must not push out the row that says "back again"."""
    e = Estate()
    busy, a, b = e.live_node("busy"), e.live_node("a"), e.live_node("b")
    back, gone, link = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    e.node_change(None, "removed", node(gone), hours=3)
    e.node_change(back, "removed", node(back), hours=2)
    e.node_change(back, "created", None, node(back), hours=2)
    e.edge_change(link, "removed", edge(link, a, b), hours=2)
    e.edge_change(link, "created", None, edge(link, a, b), hours=2)
    for minutes in range(6):
        e.node_change(busy, "updated", node(busy), node(busy), hours=minutes / 60)
    # The history keeps the id of a row only while the row is there.
    e.live_node("back", id=back, last_seen=None)
    e._live.append(
        GraphEdge(
            id=link,
            tenant_id=e.tenant_id,
            from_node_id=a,
            to_node_id=b,
            kind="runs-on",
            source="auto",
            discovered_by="vmware",
            last_seen=None,
        )
    )
    await e.save()

    monkeypatch.setattr(drift_mod, "MAX_CHANGED", 3)
    report = await e.drift()
    assert ids(report.nodes, "removed") == {gone}
    assert ids(report.edges, "removed") == set()


async def test_edges_alone_can_cap_the_window(monkeypatch: pytest.MonkeyPatch) -> None:
    e = Estate()
    for _ in range(2):
        e.edge_change(None, "removed", edge(uuid.uuid4(), uuid.uuid4(), uuid.uuid4()))
    await e.save()
    monkeypatch.setattr(drift_mod, "MAX_CHANGED", 1)
    assert (await e.drift()).window_state == "capped"


@pytest.mark.parametrize(
    ("retention_days", "window_days", "state"),
    [
        ("7", 7, "complete"),
        ("7", 8, "older_than_history"),
        ("0", 3000, "complete"),  # 0 keeps history for ever
    ],
)
async def test_window_older_than_the_kept_history(
    monkeypatch: pytest.MonkeyPatch, retention_days: str, window_days: int, state: str
) -> None:
    monkeypatch.setenv("TOPOLOGY_HISTORY_RETENTION_DAYS", retention_days)
    get_settings.cache_clear()
    e = Estate()
    await e.save()
    report = await e.drift(since=NOW - timedelta(days=window_days))
    assert (report.window_state, report.nodes, report.capped) == (state, (), False)


async def test_both_limits_stay_readable_together(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TOPOLOGY_HISTORY_RETENTION_DAYS", "1")
    get_settings.cache_clear()
    monkeypatch.setattr(drift_mod, "MAX_CHANGED", 1)
    e = Estate()
    for _ in range(2):
        e.node_change(None, "removed", node(uuid.uuid4()))
    await e.save()
    report = await e.drift(since=NOW - timedelta(days=2))
    assert (report.capped, report.older_than_history) == (True, True)
    assert report.window_state == "older_than_history"


async def test_empty_or_future_window_is_refused_and_a_naive_time_is_utc() -> None:
    e = Estate()
    await e.save()
    for since in (NOW, NOW + timedelta(seconds=1)):
        with pytest.raises(ValueError, match="since < now"):
            await e.drift(since=since)
    assert (await e.drift(since=SINCE.replace(tzinfo=None))).since == SINCE


# ---------------------------------------------------------------------------
# Tenant boundary, renderer boundary
# ---------------------------------------------------------------------------


async def test_second_tenant_never_shows_up_even_with_the_same_ids() -> None:
    a, b = Estate(), Estate()
    shared, end, shared_edge = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    for estate, name in ((a, "vm-of-a"), (b, "vm-of-b")):
        estate.node_change(None, "removed", node(shared, name))
        estate.edge_change(None, "removed", edge(shared_edge, shared, end, note=name))
    only_b, live_b = uuid.uuid4(), b.live_node("live-of-b")
    b.node_change(None, "removed", node(only_b, "only-b"))
    # A row of tenant A that names a node of tenant B learns nothing about it.
    a.node_change(live_b, "removed", node(live_b, "stale-name"))
    await b.save()
    await a.save()

    report = await a.drift()
    assert sorted((n.name or "") for n in report.nodes) == ["stale-name", "vm-of-a"]
    assert len(report.edges) == 1
    assert [n.name for n in (await b.drift()).nodes if n.id == shared] == ["vm-of-b"]

    detail = await a.detail(shared)
    assert detail is not None and detail.name == "vm-of-a"
    assert await a.detail(only_b) is None


def test_service_knows_nothing_about_a_renderer() -> None:
    source = Path(drift_mod.__file__).read_text(encoding="utf-8")
    imported = {
        name
        for item in ast.walk(ast.parse(source))
        for name in (
            [item.module or ""]
            if isinstance(item, ast.ImportFrom)
            else [alias.name for alias in item.names]
            if isinstance(item, ast.Import)
            else []
        )
    }
    assert not [name for name in imported if name.startswith("meho_backplane.ui")]
    assert "cytoscape" not in source.lower()
    fields = {
        f.name
        for cls in (drift_mod.DriftReport, drift_mod.NodeDrift, drift_mod.EdgeDrift)
        for f in dataclasses.fields(cls)
    }
    assert not fields & {"group", "data", "classes", "source", "target"}


# ---------------------------------------------------------------------------
# Detail of a removed asset
# ---------------------------------------------------------------------------

FAKE_SECRET = "made-up-" + "secret-4711"


async def test_removed_asset_detail_is_read_only_and_hides_secrets() -> None:
    e = Estate()
    gone, target = uuid.uuid4(), uuid.uuid4()
    properties = {
        "cpu": 4,
        "password": FAKE_SECRET,
        "secret_pin": 847291,
        "guest": {"api_token": FAKE_SECRET, "os": "linux"},
        "disks": [{"name": "d1", "secret": FAKE_SECRET}],
        "note": f"login with password={FAKE_SECRET} please",
    }
    before = node(
        gone,
        "vm-old",
        target_id=str(target),
        source="auto",
        discovered_by="vmware",
        first_seen="2026-11-01T00:00:00+00:00",
        last_seen="2026-12-19T23:00:00+00:00",
        properties=properties,
    )
    e.node_change(None, "removed", before, hours=2)
    await e.save()

    detail = await e.detail(gone)
    assert detail is not None
    assert (detail.id, detail.kind, detail.name, detail.target_id) == (gone, "vm", "vm-old", target)
    assert (detail.source, detail.discovered_by) == ("auto", "vmware")
    assert (detail.first_seen, detail.last_seen) == (before["first_seen"], before["last_seen"])
    assert detail.removed_at == NOW - timedelta(hours=2)
    assert detail.properties["cpu"] == 4
    assert detail.properties["guest"]["os"] == "linux"
    assert detail.properties["disks"][0]["name"] == "d1"
    assert FAKE_SECRET not in repr(detail)
    assert "847291" not in repr(detail)
    assert FAKE_SECRET not in repr(await e.drift())

    assert detail.read_only is True
    with pytest.raises(dataclasses.FrozenInstanceError):
        detail.read_only = False  # type: ignore[misc]
    with pytest.raises(TypeError):
        dataclasses.replace(detail, read_only=False)


async def test_removed_asset_detail_is_empty_for_anything_not_removed_in_the_window() -> None:
    e = Estate()
    live, back = e.live_node("live"), e.live_node("back")
    long_gone = e.live_node("long-gone", last_seen=None)
    e.node_change(live, "updated", node(live, "a"), node(live, "b"))
    e.node_change(back, "removed", node(back), hours=3)
    e.node_change(back, "updated", node(back), node(back, "renamed"), hours=2)
    e.node_change(long_gone, "removed", node(long_gone), hours=48)
    await e.save()
    for node_id in (live, back, long_gone, uuid.uuid4()):
        assert await e.detail(node_id) is None


async def test_removed_asset_detail_fails_when_secrets_cannot_be_hidden(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    e = Estate()
    gone = uuid.uuid4()
    e.node_change(None, "removed", node(gone, properties={"password": FAKE_SECRET}))
    await e.save()

    def broken(*_: Any, **__: Any) -> Any:
        raise RuntimeError("redaction unavailable")

    monkeypatch.setattr(drift_mod, "redact", broken)
    with pytest.raises(RuntimeError, match="redaction unavailable"):
        await e.detail(gone)
