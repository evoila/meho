# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests for Topology UI v2 visual drift overlay and large-estate graph features."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest

from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import (
    GraphEdge,
    GraphEdgeHistory,
    GraphHistoryChangeKind,
    GraphNode,
    GraphNodeHistory,
    Target,
    Tenant,
)
from meho_backplane.settings import get_settings
from meho_backplane.topology.query import TopologyNodeListEntry
from meho_backplane.ui.routes.topology.drift import compute_graph_drift, parse_drift_window
from meho_backplane.ui.routes.topology.graph import _build_elements, _GraphEdgeRow


@pytest.fixture(autouse=True)
def _required_settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://auth.example.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-api")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.example.test")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_parse_drift_window_presets_and_iso() -> None:
    now = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
    assert parse_drift_window(None, now=now) == ("", None)
    assert parse_drift_window("", now=now) == ("", None)
    assert parse_drift_window("invalid", now=now) == ("", None)

    label, cutoff = parse_drift_window("24h", now=now)
    assert label == "24h"
    assert cutoff == now - timedelta(hours=24)

    iso_label, iso_cutoff = parse_drift_window("2026-12-05T10:00:00Z", now=now)
    assert iso_cutoff == datetime(2026, 12, 5, 10, 0, tzinfo=UTC)
    assert iso_label.startswith("2026-12-05T10:00:00")


@pytest.mark.asyncio
async def test_compute_graph_drift_classifies_added_modified_removed_and_ignores_noise() -> None:
    now = datetime.now(UTC)
    since = now - timedelta(hours=24)
    tenant_id = uuid.uuid4()
    other_tenant_id = uuid.uuid4()
    target_id = uuid.uuid4()

    added_id = uuid.uuid4()
    modified_id = uuid.uuid4()
    noisy_id = uuid.uuid4()
    removed_id = uuid.uuid4()
    other_tenant_node_id = uuid.uuid4()
    added_edge_id = uuid.uuid4()
    removed_edge_id = uuid.uuid4()

    maker = get_sessionmaker()
    async with maker() as session, session.begin():
        session.add_all(
            [
                Tenant(id=tenant_id, slug=f"drift-t1-{tenant_id.hex[:6]}", name="Drift T1"),
                Tenant(
                    id=other_tenant_id,
                    slug=f"drift-t2-{other_tenant_id.hex[:6]}",
                    name="Drift T2",
                ),
            ]
        )
        session.add(
            Target(
                id=target_id,
                tenant_id=tenant_id,
                name="vc-drift-01",
                product="vmware",
                host="vc-drift.example.test",
                port=443,
                secret_ref="vault:secret/data/vc-drift",
                auth_model="shared_service_account",
            )
        )
        await session.flush()

        # Live nodes: added, modified, noisy (only last_seen changed)
        session.add_all(
            [
                GraphNode(
                    id=added_id,
                    tenant_id=tenant_id,
                    kind="vm",
                    name="vm-new-01",
                    target_id=target_id,
                    source="auto",
                    properties={"power_state": "POWERED_ON"},
                    discovered_by="vmware",
                    first_seen=now,
                    last_seen=now,
                ),
                GraphNode(
                    id=modified_id,
                    tenant_id=tenant_id,
                    kind="host",
                    name="esxi-01",
                    target_id=target_id,
                    source="auto",
                    properties={"cpu_count": 32, "version": "9.0.1"},
                    discovered_by="vmware",
                    first_seen=now - timedelta(days=5),
                    last_seen=now,
                ),
                GraphNode(
                    id=noisy_id,
                    tenant_id=tenant_id,
                    kind="datastore",
                    name="ds-unchanged",
                    target_id=target_id,
                    source="auto",
                    properties={"capacity_gb": 4096},
                    discovered_by="vmware",
                    first_seen=now - timedelta(days=5),
                    last_seen=now,
                ),
                GraphEdge(
                    id=added_edge_id,
                    tenant_id=tenant_id,
                    from_node_id=added_id,
                    to_node_id=modified_id,
                    kind="runs-on",
                    source="auto",
                    properties={},
                    discovered_by="vmware",
                    first_seen=now,
                    last_seen=now,
                ),
            ]
        )
        await session.flush()

        # History rows within the 24h window
        session.add_all(
            [
                GraphNodeHistory(
                    tenant_id=tenant_id,
                    node_id=added_id,
                    change_kind=GraphHistoryChangeKind.CREATED.value,
                    valid_from=now - timedelta(hours=2),
                    snapshot={"before": None, "after": {"id": str(added_id), "name": "vm-new-01"}},
                ),
                GraphNodeHistory(
                    tenant_id=tenant_id,
                    node_id=modified_id,
                    change_kind=GraphHistoryChangeKind.UPDATED.value,
                    valid_from=now - timedelta(hours=3),
                    snapshot={
                        "before": {
                            "id": str(modified_id),
                            "name": "esxi-01",
                            "kind": "host",
                            "source": "auto",
                            "properties": {"cpu_count": 32, "version": "9.0.0"},
                        },
                        "after": {
                            "id": str(modified_id),
                            "name": "esxi-01",
                            "kind": "host",
                            "source": "auto",
                            "properties": {"cpu_count": 32, "version": "9.0.1"},
                        },
                    },
                ),
                GraphNodeHistory(
                    tenant_id=tenant_id,
                    node_id=noisy_id,
                    change_kind=GraphHistoryChangeKind.UPDATED.value,
                    valid_from=now - timedelta(hours=1),
                    snapshot={
                        "before": {
                            "id": str(noisy_id),
                            "name": "ds-unchanged",
                            "kind": "datastore",
                            "source": "auto",
                            "properties": {"capacity_gb": 4096},
                        },
                        "after": {
                            "id": str(noisy_id),
                            "name": "ds-unchanged",
                            "kind": "datastore",
                            "source": "auto",
                            "properties": {"capacity_gb": 4096},
                        },
                    },
                ),
                GraphNodeHistory(
                    tenant_id=tenant_id,
                    node_id=None,
                    change_kind=GraphHistoryChangeKind.REMOVED.value,
                    valid_from=now - timedelta(hours=4),
                    snapshot={
                        "before": {
                            "id": str(removed_id),
                            "name": "vm-retired-99",
                            "kind": "vm",
                            "target_id": str(target_id),
                            "source": "auto",
                            "properties": {},
                        },
                        "after": None,
                    },
                ),
                # Cross-tenant history row must NEVER leak into tenant_id's drift
                GraphNodeHistory(
                    tenant_id=other_tenant_id,
                    node_id=None,
                    change_kind=GraphHistoryChangeKind.REMOVED.value,
                    valid_from=now - timedelta(hours=1),
                    snapshot={
                        "before": {
                            "id": str(other_tenant_node_id),
                            "name": "other-tenant-secret-vm",
                            "kind": "vm",
                        },
                        "after": None,
                    },
                ),
                GraphEdgeHistory(
                    tenant_id=tenant_id,
                    edge_id=added_edge_id,
                    change_kind=GraphHistoryChangeKind.CREATED.value,
                    valid_from=now - timedelta(hours=2),
                    snapshot={"before": None, "after": {"id": str(added_edge_id)}},
                ),
                GraphEdgeHistory(
                    tenant_id=tenant_id,
                    edge_id=None,
                    change_kind=GraphHistoryChangeKind.REMOVED.value,
                    valid_from=now - timedelta(hours=4),
                    snapshot={
                        "before": {
                            "id": str(removed_edge_id),
                            "from_node_id": str(removed_id),
                            "to_node_id": str(modified_id),
                            "kind": "runs-on",
                            "discovered_by": "vmware",
                        },
                        "after": None,
                    },
                ),
            ]
        )

    async with maker() as session:
        drift = await compute_graph_drift(
            session,
            tenant_id=tenant_id,
            live_node_ids={added_id, modified_id, noisy_id},
            live_edge_ids={added_edge_id},
            window="24h",
            since=since,
            target_group_by_id={target_id: "vc-drift-01"},
        )

    assert drift.node_status == {added_id: "added", modified_id: "modified"}
    assert noisy_id not in drift.node_status
    assert drift.node_changed_keys[modified_id] == ["version"]
    assert len(drift.removed_nodes) == 1
    assert drift.removed_nodes[0]["data"]["name"] == "vm-retired-99"  # type: ignore[index]
    assert drift.removed_nodes[0]["data"]["group_label"] == "vc-drift-01"  # type: ignore[index]
    assert drift.edge_status == {added_edge_id: "added"}
    assert len(drift.removed_edges) == 1
    assert drift.summary == {
        "added": 1,
        "modified": 1,
        "removed": 1,
        "edges_added": 1,
        "edges_removed": 1,
        "total": 3,
    }

    # Verify _build_elements stamps drift classes & appends ghost elements
    entries = [
        TopologyNodeListEntry(
            id=added_id,
            kind="vm",
            name="vm-new-01",
            source="auto",
            target_id=target_id,
            discovered_by="vmware",
            first_seen=now,
            last_seen=now,
            children_count=0,
        ),
        TopologyNodeListEntry(
            id=modified_id,
            kind="host",
            name="esxi-01",
            source="auto",
            target_id=target_id,
            discovered_by="vmware",
            first_seen=now,
            last_seen=now,
            children_count=0,
        ),
    ]
    edges = [
        _GraphEdgeRow(
            id=added_edge_id,
            kind="runs-on",
            source="auto",
            from_id=added_id,
            to_id=modified_id,
            stitched=False,
        )
    ]
    elements = _build_elements(entries, edges, drift_overlay=drift)
    by_id = {e["data"]["id"]: e for e in elements}  # type: ignore[index]
    assert "drift-added" in str(by_id[str(added_id)]["classes"])
    assert "drift-modified" in str(by_id[str(modified_id)]["classes"])
    assert "drift-removed" in str(by_id[str(removed_id)]["classes"])
    assert "drift-added" in str(by_id[str(added_edge_id)]["classes"])
    assert "drift-removed" in str(by_id[str(removed_edge_id)]["classes"])
