# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests for Topology UI v2 visual drift overlay and large-estate graph features."""

from __future__ import annotations

import asyncio
import json
import re
import uuid
import warnings
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import respx
from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.testclient import TestClient

from meho_backplane.auth.jwt import clear_jwks_cache
from meho_backplane.auth.operator import TenantRole
from meho_backplane.db.engine import get_sessionmaker, reset_engine_for_testing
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
from meho_backplane.topology import drift as drift_service
from meho_backplane.topology.query import TopologyNodeListEntry
from meho_backplane.ui.auth import SESSION_COOKIE_NAME, UISessionMiddleware
from meho_backplane.ui.auth import build_router as build_ui_auth_router
from meho_backplane.ui.auth.flow import (
    clear_discovery_cache,
    reset_verifier_store_for_testing,
)
from meho_backplane.ui.auth.session_store import (
    create_session,
    reset_fernet_cache_for_testing,
)
from meho_backplane.ui.csrf import CSRFMiddleware
from meho_backplane.ui.paths import static_root_dir
from meho_backplane.ui.routes import build_router as build_ui_router
from meho_backplane.ui.routes.topology import drift as drift_mod
from meho_backplane.ui.routes.topology import graph as graph_mod
from meho_backplane.ui.routes.topology.drift import compute_graph_drift, parse_drift_window
from meho_backplane.ui.routes.topology.graph import _build_elements, _GraphEdgeRow
from meho_backplane.ui.templating import reset_templating_for_testing
from tests._oidc_jwt_helpers import AUDIENCE as _AUDIENCE
from tests._oidc_jwt_helpers import ISSUER as _ISSUER
from tests._oidc_jwt_helpers import (
    make_rsa_keypair,
    mint_token,
    mock_discovery_and_jwks,
    public_jwks,
)
from tests._ui_role_helpers import allow_ui_operator_role

_TENANT_A = uuid.UUID("aaaaaaaa-1111-1111-1111-111111111111")
_TENANT_B = uuid.UUID("bbbbbbbb-2222-2222-2222-222222222222")


def _reset_caches() -> None:
    get_settings.cache_clear()
    reset_fernet_cache_for_testing()
    reset_verifier_store_for_testing()
    reset_templating_for_testing()
    clear_discovery_cache()
    clear_jwks_cache()
    reset_engine_for_testing()


@pytest.fixture(autouse=True)
def _required_settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", _ISSUER)
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", _AUDIENCE)
    monkeypatch.setenv("VAULT_ADDR", "https://vault.example.test")
    monkeypatch.setenv("BACKPLANE_URL", "https://meho.example.test")
    monkeypatch.setenv("UI_SESSION_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("UI_KEYCLOAK_CLIENT_ID", "meho-web")
    monkeypatch.setenv("UI_KEYCLOAK_CLIENT_SECRET", "test-client-secret")
    _reset_caches()
    yield
    _reset_caches()


def _build_app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(CSRFMiddleware)
    app.add_middleware(UISessionMiddleware)
    app.mount(
        "/ui/static",
        StaticFiles(directory=str(static_root_dir()), check_dir=False),
        name="ui_static",
    )
    app.include_router(build_ui_auth_router())
    app.include_router(build_ui_router())
    return app


def _seed_session_sync(
    *,
    tenant_id: uuid.UUID,
    operator_sub: str = "op-drift-42",
    access_token: str = "access-token-plaintext",
) -> uuid.UUID:
    async def _do() -> uuid.UUID:
        async with get_sessionmaker()() as session, session.begin():
            decrypted = await create_session(
                session,
                operator_sub=operator_sub,
                tenant_id=tenant_id,
                access_token=access_token,
                refresh_token="refresh-token-plaintext",
                lifetime=timedelta(hours=1),
            )
            return decrypted.id

    return asyncio.run(_do())


def _authenticated_client(session_id: uuid.UUID) -> TestClient:
    client = TestClient(_build_app(), follow_redirects=False)
    client.cookies.set(SESSION_COOKIE_NAME, str(session_id))
    return client


def _extract_data_island(body: str, island_id: str) -> Any:
    pattern = re.compile(
        rf'<script type="application/json" id="{re.escape(island_id)}">(.*?)</script>',
        re.DOTALL,
    )
    match = pattern.search(body)
    assert match is not None, f"data island {island_id!r} not found in body"
    return json.loads(match.group(1))


# ---------------------------------------------------------------------------
# Unit tests: parse_drift_window & compute_graph_drift
# ---------------------------------------------------------------------------


def test_parse_drift_window_presets_iso_clamp_and_future() -> None:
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

    # Present or future ISO timestamps disable drift cleanly without hitting the DB.
    assert parse_drift_window(now.isoformat(), now=now) == ("", None)
    assert parse_drift_window("2026-12-07T12:00:00Z", now=now) == ("", None)

    # Ancient ISO timestamps are clamped to 30 days.
    clamped_label, clamped_cutoff = parse_drift_window("2020-01-01T00:00:00Z", now=now)
    expected_floor = now - timedelta(days=30)
    assert clamped_cutoff == expected_floor
    assert clamped_label == expected_floor.isoformat()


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

    assert drift.truncated is False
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
    assert "drift_keys" not in by_id[str(modified_id)]["data"]  # type: ignore[operator]
    assert "drift-removed" in str(by_id[str(removed_id)]["classes"])
    assert "drift-added" in str(by_id[str(added_edge_id)]["classes"])
    assert "drift-removed" in str(by_id[str(removed_edge_id)]["classes"])


@pytest.mark.asyncio
async def test_compute_graph_drift_excludes_legacy_resurrected_and_applies_filters() -> None:
    now = datetime.now(UTC)
    since = now - timedelta(hours=24)
    tenant_id = uuid.uuid4()

    live_resurrected_id = uuid.uuid4()
    live_anchor_id = uuid.uuid4()
    resurrected_edge_id = uuid.uuid4()
    legacy_removed_id = uuid.uuid4()
    vm_match_removed_id = uuid.uuid4()
    host_other_removed_id = uuid.uuid4()
    soft_deleted_removed_id = uuid.uuid4()

    maker = get_sessionmaker()
    async with maker() as session, session.begin():
        session.add(Tenant(id=tenant_id, slug=f"drift-f-{tenant_id.hex[:6]}", name="Drift Filter"))
        await session.flush()
        session.add_all(
            [
                # Currently LIVE node (excluded from live_node_ids on purpose, simulating 500-cap)
                GraphNode(
                    id=live_resurrected_id,
                    tenant_id=tenant_id,
                    kind="vm",
                    name="vm-web-resurrected",
                    source="auto",
                    properties={},
                    discovered_by="vmware",
                    first_seen=now - timedelta(days=2),
                    last_seen=now,
                ),
                GraphNode(
                    id=live_anchor_id,
                    tenant_id=tenant_id,
                    kind="host",
                    name="host-anchor",
                    source="auto",
                    properties={},
                    discovered_by="vmware",
                    first_seen=now - timedelta(days=2),
                    last_seen=now,
                ),
                # Soft-deleted node (last_seen=None): SHOULD appear as removed ghost
                GraphNode(
                    id=soft_deleted_removed_id,
                    tenant_id=tenant_id,
                    kind="vm",
                    name="vm-web-softdel",
                    source="auto",
                    properties={},
                    discovered_by="vmware",
                    first_seen=now - timedelta(days=2),
                    last_seen=None,
                ),
                # Live edge that had an earlier removal row: must NOT appear as ghost edge
                GraphEdge(
                    id=resurrected_edge_id,
                    tenant_id=tenant_id,
                    from_node_id=soft_deleted_removed_id,
                    to_node_id=live_anchor_id,
                    kind="runs-on",
                    source="auto",
                    properties={},
                    discovered_by="vmware",
                    first_seen=now - timedelta(days=2),
                    last_seen=now,
                ),
            ]
        )
        await session.flush()

        session.add_all(
            [
                # Removed then resurrected live node
                GraphNodeHistory(
                    tenant_id=tenant_id,
                    node_id=live_resurrected_id,
                    change_kind=GraphHistoryChangeKind.REMOVED.value,
                    valid_from=now - timedelta(hours=3),
                    snapshot={
                        "before": {
                            "id": str(live_resurrected_id),
                            "name": "vm-web-resurrected",
                            "kind": "vm",
                        },
                        "after": None,
                    },
                ),
                # Legacy-scoped removed snapshot must NEVER appear
                GraphNodeHistory(
                    tenant_id=tenant_id,
                    node_id=None,
                    change_kind=GraphHistoryChangeKind.REMOVED.value,
                    valid_from=now - timedelta(hours=2),
                    snapshot={
                        "before": {
                            "id": str(legacy_removed_id),
                            "name": "vm-web-legacy",
                            "kind": "vm",
                            "source_scope": f"legacy:{legacy_removed_id}",
                        },
                        "after": None,
                    },
                ),
                # Matching vm removed node
                GraphNodeHistory(
                    tenant_id=tenant_id,
                    node_id=None,
                    change_kind=GraphHistoryChangeKind.REMOVED.value,
                    valid_from=now - timedelta(hours=2),
                    snapshot={
                        "before": {
                            "id": str(vm_match_removed_id),
                            "name": "vm-WEB-gone",
                            "kind": "vm",
                        },
                        "after": None,
                    },
                ),
                # Non-matching kind removed node
                GraphNodeHistory(
                    tenant_id=tenant_id,
                    node_id=None,
                    change_kind=GraphHistoryChangeKind.REMOVED.value,
                    valid_from=now - timedelta(hours=2),
                    snapshot={
                        "before": {
                            "id": str(host_other_removed_id),
                            "name": "host-web-gone",
                            "kind": "host",
                        },
                        "after": None,
                    },
                ),
                # Soft-deleted vm removed node
                GraphNodeHistory(
                    tenant_id=tenant_id,
                    node_id=soft_deleted_removed_id,
                    change_kind=GraphHistoryChangeKind.REMOVED.value,
                    valid_from=now - timedelta(hours=1),
                    snapshot={
                        "before": {
                            "id": str(soft_deleted_removed_id),
                            "name": "vm-web-softdel",
                            "kind": "vm",
                        },
                        "after": None,
                    },
                ),
                # Removed edge history for a currently live edge -> must NOT appear as ghost
                GraphEdgeHistory(
                    tenant_id=tenant_id,
                    edge_id=resurrected_edge_id,
                    change_kind=GraphHistoryChangeKind.REMOVED.value,
                    valid_from=now - timedelta(hours=2),
                    snapshot={
                        "before": {
                            "id": str(resurrected_edge_id),
                            "from_node_id": str(soft_deleted_removed_id),
                            "to_node_id": str(live_anchor_id),
                            "kind": "runs-on",
                        },
                        "after": None,
                    },
                ),
            ]
        )

    async with maker() as session:
        # Deliberately omit live_resurrected_id from live_node_ids and
        # resurrected_edge_id from live_edge_ids to prove DB liveness check protects them.
        drift = await compute_graph_drift(
            session,
            tenant_id=tenant_id,
            live_node_ids={live_anchor_id},
            live_edge_ids=set(),
            window="24h",
            since=since,
            target_group_by_id={},
            kind="vm",
            name_contains="web",
        )

    ghost_ids = {n["data"]["id"] for n in drift.removed_nodes}  # type: ignore[index]
    assert ghost_ids == {str(vm_match_removed_id), str(soft_deleted_removed_id)}
    assert str(live_resurrected_id) not in ghost_ids
    assert str(legacy_removed_id) not in ghost_ids
    assert str(host_other_removed_id) not in ghost_ids
    assert drift.removed_edges == []


@pytest.mark.asyncio
async def test_compute_graph_drift_enforces_ghost_caps_and_scan_truncation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime.now(UTC)
    since = now - timedelta(hours=24)
    tenant_id = uuid.uuid4()
    anchor_id = uuid.uuid4()

    monkeypatch.setattr(drift_mod, "_MAX_GHOST_NODES", 3)
    monkeypatch.setattr(drift_mod, "_MAX_GHOST_EDGES", 2)
    monkeypatch.setattr(drift_service, "_MAX_CHANGED", 4)

    removed_node_ids = [uuid.uuid4() for _ in range(6)]
    maker = get_sessionmaker()
    async with maker() as session, session.begin():
        session.add(Tenant(id=tenant_id, slug=f"drift-cap-{tenant_id.hex[:6]}", name="Drift Cap"))
        await session.flush()
        session.add(
            GraphNode(
                id=anchor_id,
                tenant_id=tenant_id,
                kind="host",
                name="host-cap",
                source="auto",
                properties={},
                discovered_by="vmware",
                first_seen=now - timedelta(days=1),
                last_seen=now,
            )
        )
        await session.flush()

        for idx, rid in enumerate(removed_node_ids):
            session.add(
                GraphNodeHistory(
                    tenant_id=tenant_id,
                    node_id=None,
                    change_kind=GraphHistoryChangeKind.REMOVED.value,
                    valid_from=now - timedelta(minutes=60 - idx),
                    snapshot={
                        "before": {"id": str(rid), "name": f"vm-gone-{idx}", "kind": "vm"},
                        "after": None,
                    },
                )
            )
        # Add 3 removed edges targeting the newest 3 removed nodes (which survive the node cap)
        for idx, rid in enumerate(removed_node_ids[-3:]):
            eid = uuid.uuid4()
            session.add(
                GraphEdgeHistory(
                    tenant_id=tenant_id,
                    edge_id=None,
                    change_kind=GraphHistoryChangeKind.REMOVED.value,
                    valid_from=now - timedelta(minutes=10 - idx),
                    snapshot={
                        "before": {
                            "id": str(eid),
                            "from_node_id": str(rid),
                            "to_node_id": str(anchor_id),
                            "kind": "runs-on",
                        },
                        "after": None,
                    },
                )
            )

    async with maker() as session:
        drift = await compute_graph_drift(
            session,
            tenant_id=tenant_id,
            live_node_ids={anchor_id},
            live_edge_ids=set(),
            window="24h",
            since=since,
            target_group_by_id={},
        )

    assert drift.truncated is True
    assert drift.ghosts_cut is True
    assert drift.summary["removed"] == 4
    assert len(drift.removed_nodes) == 3
    # Newest removals win (valid_from DESC ordering).
    returned_names = [n["data"]["name"] for n in drift.removed_nodes]  # type: ignore[index]
    assert returned_names == ["vm-gone-5", "vm-gone-4", "vm-gone-3"]
    assert len(drift.removed_edges) == 2


@pytest.mark.asyncio
async def test_compute_graph_drift_counts_stay_whole_when_only_ghost_limits_cut(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The drawing limits cut the drawn list and set their own mark, never the counts."""
    now = datetime.now(UTC)
    since = now - timedelta(hours=24)
    tenant_id = uuid.uuid4()
    anchor_id = uuid.uuid4()

    monkeypatch.setattr(drift_mod, "_MAX_GHOST_NODES", 3)
    monkeypatch.setattr(drift_mod, "_MAX_GHOST_EDGES", 2)

    removed_node_ids = [uuid.uuid4() for _ in range(6)]
    maker = get_sessionmaker()
    async with maker() as session, session.begin():
        session.add(Tenant(id=tenant_id, slug=f"drift-lim-{tenant_id.hex[:6]}", name="Drift Lim"))
        await session.flush()
        session.add(
            GraphNode(
                id=anchor_id,
                tenant_id=tenant_id,
                kind="host",
                name="host-lim",
                source="auto",
                properties={},
                discovered_by="vmware",
                first_seen=now - timedelta(days=1),
                last_seen=now,
            )
        )
        await session.flush()
        for idx, rid in enumerate(removed_node_ids):
            session.add(
                GraphNodeHistory(
                    tenant_id=tenant_id,
                    node_id=None,
                    change_kind=GraphHistoryChangeKind.REMOVED.value,
                    valid_from=now - timedelta(minutes=60 - idx),
                    snapshot={
                        "before": {"id": str(rid), "name": f"vm-lim-{idx}", "kind": "vm"},
                        "after": None,
                    },
                )
            )
        for idx, rid in enumerate(removed_node_ids[-3:]):
            session.add(
                GraphEdgeHistory(
                    tenant_id=tenant_id,
                    edge_id=None,
                    change_kind=GraphHistoryChangeKind.REMOVED.value,
                    valid_from=now - timedelta(minutes=10 - idx),
                    snapshot={
                        "before": {
                            "id": str(uuid.uuid4()),
                            "from_node_id": str(rid),
                            "to_node_id": str(anchor_id),
                            "kind": "runs-on",
                        },
                        "after": None,
                    },
                )
            )

    async def _drift() -> Any:
        async with maker() as session:
            return await compute_graph_drift(
                session,
                tenant_id=tenant_id,
                live_node_ids={anchor_id},
                live_edge_ids=set(),
                window="24h",
                since=since,
                target_group_by_id={},
            )

    # Both drawing limits cut: the counts still hold every removal.
    drift = await _drift()
    assert (len(drift.removed_nodes), len(drift.removed_edges)) == (3, 2)
    assert drift.summary["removed"] == 6
    assert drift.summary["edges_removed"] == 3
    assert (drift.ghosts_cut, drift.truncated) == (True, False)

    # Only the removed-edge limit cuts.
    monkeypatch.setattr(drift_mod, "_MAX_GHOST_NODES", 10)
    drift = await _drift()
    assert (len(drift.removed_nodes), len(drift.removed_edges)) == (6, 2)
    assert drift.summary["edges_removed"] == 3
    assert (drift.ghosts_cut, drift.truncated) == (True, False)

    # No limit cuts: no mark.
    monkeypatch.setattr(drift_mod, "_MAX_GHOST_EDGES", 10)
    drift = await _drift()
    assert len(drift.removed_edges) == 3
    assert (drift.ghosts_cut, drift.truncated) == (False, False)


# ---------------------------------------------------------------------------
# End-to-end HTTP TestClient tests
# ---------------------------------------------------------------------------


def test_http_drift_unauthenticated_and_read_only_rbac() -> None:
    # 1. Unauthenticated request redirects to login.
    with respx.mock(assert_all_called=False):
        anon_client = TestClient(_build_app(), follow_redirects=False)
        anon_resp = anon_client.get("/ui/topology?view=graph&drift=24h")
    assert anon_resp.status_code == 302
    assert anon_resp.headers["location"].startswith("/ui/auth/login?return_to=")

    # 2. Real signed JWT with read_only role -> 403; operator role -> 200.
    async def _seed_tenant() -> None:
        async with get_sessionmaker()() as session, session.begin():
            session.add(Tenant(id=_TENANT_A, slug="rbac-a", name="Tenant RBAC A"))

    asyncio.run(_seed_tenant())

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        keypair = make_rsa_keypair(f"drift-kid-{uuid.uuid4().hex[:8]}")
    jwks = public_jwks(keypair)

    ro_token = mint_token(
        keypair,
        sub="ro-user",
        tenant_id=str(_TENANT_A),
        tenant_role=TenantRole.READ_ONLY.value,
    )
    op_token = mint_token(
        keypair,
        sub="op-user",
        tenant_id=str(_TENANT_A),
        tenant_role=TenantRole.OPERATOR.value,
    )
    ro_sid = _seed_session_sync(tenant_id=_TENANT_A, operator_sub="ro-user", access_token=ro_token)
    op_sid = _seed_session_sync(tenant_id=_TENANT_A, operator_sub="op-user", access_token=op_token)

    with respx.mock(assert_all_called=False) as router:
        mock_discovery_and_jwks(router, jwks)
        ro_resp = _authenticated_client(ro_sid).get("/ui/topology?view=graph&drift=24h")
        assert ro_resp.status_code == 403

        op_resp = _authenticated_client(op_sid).get("/ui/topology?view=graph&drift=24h")
        assert op_resp.status_code == 200, op_resp.text


def test_http_drift_cross_tenant_isolation_and_filters(monkeypatch: pytest.MonkeyPatch) -> None:
    allow_ui_operator_role(monkeypatch)
    now = datetime.now(UTC)
    a_vm_id = uuid.uuid4()
    a_removed_vm_id = uuid.uuid4()
    a_removed_host_id = uuid.uuid4()
    a_resurrected_id = uuid.uuid4()
    b_vm_id = uuid.uuid4()
    b_removed_id = uuid.uuid4()

    async def _seed() -> None:
        async with get_sessionmaker()() as session, session.begin():
            session.add_all(
                [
                    Tenant(id=_TENANT_A, slug="iso-a", name="Tenant A"),
                    Tenant(id=_TENANT_B, slug="iso-b", name="Tenant B"),
                ]
            )
            await session.flush()
            session.add_all(
                [
                    GraphNode(
                        id=a_vm_id,
                        tenant_id=_TENANT_A,
                        kind="vm",
                        name="alpha-app-01",
                        source="auto",
                        properties={"version": "2.0"},
                        discovered_by="vmware",
                        first_seen=now - timedelta(days=3),
                        last_seen=now,
                    ),
                    GraphNode(
                        id=a_resurrected_id,
                        tenant_id=_TENANT_A,
                        kind="host",
                        name="alpha-resurrected-host",
                        source="auto",
                        properties={},
                        discovered_by="vmware",
                        first_seen=now - timedelta(days=3),
                        last_seen=now,
                    ),
                    GraphNode(
                        id=b_vm_id,
                        tenant_id=_TENANT_B,
                        kind="vm",
                        name="bravo-secret-live",
                        source="auto",
                        properties={},
                        discovered_by="vmware",
                        first_seen=now,
                        last_seen=now,
                    ),
                ]
            )
            await session.flush()
            session.add_all(
                [
                    GraphNodeHistory(
                        tenant_id=_TENANT_A,
                        node_id=a_vm_id,
                        change_kind=GraphHistoryChangeKind.UPDATED.value,
                        valid_from=now - timedelta(hours=2),
                        snapshot={
                            "before": {
                                "id": str(a_vm_id),
                                "name": "alpha-app-01",
                                "kind": "vm",
                                "source": "auto",
                                "properties": {"version": "1.0"},
                            },
                            "after": {
                                "id": str(a_vm_id),
                                "name": "alpha-app-01",
                                "kind": "vm",
                                "source": "auto",
                                "properties": {"version": "2.0"},
                            },
                        },
                    ),
                    GraphNodeHistory(
                        tenant_id=_TENANT_A,
                        node_id=None,
                        change_kind=GraphHistoryChangeKind.REMOVED.value,
                        valid_from=now - timedelta(hours=1),
                        snapshot={
                            "before": {
                                "id": str(a_removed_vm_id),
                                "name": "alpha-retired-vm",
                                "kind": "vm",
                            },
                            "after": None,
                        },
                    ),
                    GraphNodeHistory(
                        tenant_id=_TENANT_A,
                        node_id=None,
                        change_kind=GraphHistoryChangeKind.REMOVED.value,
                        valid_from=now - timedelta(hours=1),
                        snapshot={
                            "before": {
                                "id": str(a_removed_host_id),
                                "name": "alpha-retired-host",
                                "kind": "host",
                            },
                            "after": None,
                        },
                    ),
                    # Resurrected host has an earlier REMOVED row -> must NOT render as ghost
                    GraphNodeHistory(
                        tenant_id=_TENANT_A,
                        node_id=a_resurrected_id,
                        change_kind=GraphHistoryChangeKind.REMOVED.value,
                        valid_from=now - timedelta(hours=3),
                        snapshot={
                            "before": {
                                "id": str(a_resurrected_id),
                                "name": "alpha-resurrected-host",
                                "kind": "host",
                            },
                            "after": None,
                        },
                    ),
                    # Tenant B history must NEVER leak into Tenant A
                    GraphNodeHistory(
                        tenant_id=_TENANT_B,
                        node_id=b_vm_id,
                        change_kind=GraphHistoryChangeKind.CREATED.value,
                        valid_from=now - timedelta(hours=1),
                        snapshot={
                            "before": None,
                            "after": {"id": str(b_vm_id), "name": "bravo-secret-live"},
                        },
                    ),
                    GraphNodeHistory(
                        tenant_id=_TENANT_B,
                        node_id=None,
                        change_kind=GraphHistoryChangeKind.REMOVED.value,
                        valid_from=now - timedelta(hours=1),
                        snapshot={
                            "before": {
                                "id": str(b_removed_id),
                                "name": "bravo-secret-ghost",
                                "kind": "vm",
                            },
                            "after": None,
                        },
                    ),
                ]
            )

    asyncio.run(_seed())
    session_a = _seed_session_sync(tenant_id=_TENANT_A)

    with respx.mock(assert_all_called=False):
        client = _authenticated_client(session_a)
        resp = client.get("/ui/topology?view=graph&drift=24h")
        assert resp.status_code == 200, resp.text
        assert "bravo-secret-live" not in resp.text
        assert "bravo-secret-ghost" not in resp.text
        assert 'data-test="drift-status"' in resp.text
        assert "+0 added" in resp.text
        assert "~1 modified" in resp.text
        assert "&minus;2 removed" in resp.text

        elements = _extract_data_island(resp.text, "topology-graph-data")
        by_id = {e["data"]["id"]: e for e in elements if e.get("group") == "nodes"}
        assert str(b_vm_id) not in by_id
        assert str(b_removed_id) not in by_id
        assert by_id[str(a_vm_id)]["data"]["drift"] == "modified"
        assert "drift_keys" not in by_id[str(a_vm_id)]["data"]
        assert by_id[str(a_removed_vm_id)]["data"]["drift"] == "removed"
        assert by_id[str(a_removed_host_id)]["data"]["drift"] == "removed"
        assert by_id[str(a_resurrected_id)]["data"].get("drift") is None

        # ?kind=vm&q=retired filters ghost nodes identically to live nodes
        filtered = client.get("/ui/topology?view=graph&drift=24h&kind=vm&q=retired")
        assert filtered.status_code == 200, filtered.text
        f_elements = _extract_data_island(filtered.text, "topology-graph-data")
        f_names = {e["data"]["name"] for e in f_elements if e.get("group") == "nodes"}
        assert f_names == {"alpha-retired-vm"}
        assert "&minus;1 removed" in filtered.text


def test_http_drift_validation_custom_iso_and_truncation_banner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    allow_ui_operator_role(monkeypatch)
    now = datetime.now(UTC)

    async def _seed() -> None:
        async with get_sessionmaker()() as session, session.begin():
            session.add(Tenant(id=_TENANT_A, slug="val-a", name="Tenant Val"))
            await session.flush()
            for idx in range(4):
                session.add(
                    GraphNodeHistory(
                        tenant_id=_TENANT_A,
                        node_id=None,
                        change_kind=GraphHistoryChangeKind.REMOVED.value,
                        valid_from=now - timedelta(hours=1),
                        snapshot={
                            "before": {
                                "id": str(uuid.uuid4()),
                                "name": f"vm-trunc-{idx}",
                                "kind": "vm",
                            },
                            "after": None,
                        },
                    )
                )

    asyncio.run(_seed())
    session_a = _seed_session_sync(tenant_id=_TENANT_A)

    with respx.mock(assert_all_called=False):
        client = _authenticated_client(session_a)

        # >64 chars -> 422
        assert client.get("/ui/topology?view=graph&drift=" + ("a" * 65)).status_code == 422

        # Unknown token -> 200 with drift off
        unk = client.get("/ui/topology?view=graph&drift=not-a-window")
        assert unk.status_code == 200
        assert 'data-test="drift-status"' not in unk.text
        assert 'data-drift-window=""' in unk.text

        # Future ISO timestamp -> 200 with drift off
        future_iso = (now + timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        fut = client.get(f"/ui/topology?view=graph&drift={future_iso}")
        assert fut.status_code == 200
        assert 'data-test="drift-status"' not in fut.text

        # Ancient ISO timestamp -> clamped to 30d and preserved as custom <option selected>
        anc = client.get("/ui/topology?view=graph&drift=2020-01-01T00:00:00Z")
        assert anc.status_code == 200
        assert 'data-test="drift-status"' in anc.text
        assert ">Custom (" in anc.text
        assert "2020-01-01" not in anc.text

        # More changed assets than one report reads surfaces "(window capped)" badge
        monkeypatch.setattr(drift_service, "_MAX_CHANGED", 2)
        capped = client.get("/ui/topology?view=graph&drift=24h")
        assert capped.status_code == 200
        assert 'data-test="drift-truncated"' in capped.text
        assert "(window capped)" in capped.text
        assert 'data-test="drift-older-than-history"' not in capped.text
        assert 'data-test="drift-ghosts-cut"' not in capped.text

        # The drawing limit and the kept history each have their own badge
        monkeypatch.setattr(drift_mod, "_MAX_GHOST_NODES", 1)
        monkeypatch.setenv("TOPOLOGY_HISTORY_RETENTION_DAYS", "1")
        get_settings.cache_clear()
        both = client.get("/ui/topology?view=graph&drift=7d")
        assert both.status_code == 200
        assert 'data-test="drift-older-than-history"' in both.text
        assert 'data-test="drift-ghosts-cut"' in both.text
        assert 'data-drift-older-than-history="true"' in both.text
        # A window as long as the kept history is still inside it
        exact = client.get("/ui/topology?view=graph&drift=24h")
        assert 'data-test="drift-older-than-history"' not in exact.text


def test_http_drift_empty_live_graph_htmx_polling_and_estate_switch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    allow_ui_operator_role(monkeypatch)
    now = datetime.now(UTC)
    ghost_id = uuid.uuid4()

    async def _seed() -> None:
        async with get_sessionmaker()() as session, session.begin():
            session.add(Tenant(id=_TENANT_A, slug="empty-a", name="Tenant Empty"))
            await session.flush()
            session.add(
                GraphNodeHistory(
                    tenant_id=_TENANT_A,
                    node_id=None,
                    change_kind=GraphHistoryChangeKind.REMOVED.value,
                    valid_from=now - timedelta(hours=2),
                    snapshot={
                        "before": {"id": str(ghost_id), "name": "vm-sole-ghost", "kind": "vm"},
                        "after": None,
                    },
                )
            )

    asyncio.run(_seed())
    session_a = _seed_session_sync(tenant_id=_TENANT_A)

    # 1. When ?drift= is omitted, compute_graph_drift must NOT be called at all.
    called = False
    orig_compute = graph_mod.compute_graph_drift

    async def _spy(*args: Any, **kwargs: Any) -> Any:
        nonlocal called
        called = True
        return await orig_compute(*args, **kwargs)

    monkeypatch.setattr(graph_mod, "compute_graph_drift", _spy)

    with respx.mock(assert_all_called=False):
        client = _authenticated_client(session_a)

        no_drift = client.get("/ui/topology?view=graph")
        assert no_drift.status_code == 200
        assert called is False

        # 2. Works with both TOPOLOGY_ESTATE_GRAPH=false and true, even with 0 live nodes.
        for flag in ("false", "true"):
            monkeypatch.setenv("TOPOLOGY_ESTATE_GRAPH", flag)
            get_settings.cache_clear()
            called = False
            resp = client.get("/ui/topology?view=graph&drift=24h")
            assert resp.status_code == 200, resp.text
            assert called is True
            elements = _extract_data_island(resp.text, "topology-graph-data")
            assert [e["data"]["id"] for e in elements] == [str(ghost_id)]
            assert "&minus;1 removed" in resp.text

        # 3. HX-Request: true returns the data-island fragment with
        #    data-drift-window & drift= preserved in refresh_url.
        frag = client.get(
            "/ui/topology?view=graph&drift=24h&kind=vm",
            headers={"HX-Request": "true"},
        )
        assert frag.status_code == 200, frag.text
        assert "<html" not in frag.text
        assert 'id="topology-graph-data-wrapper"' in frag.text
        assert 'data-drift-window="24h"' in frag.text
        assert "drift=24h" in frag.text
        assert "kind=vm" in frag.text


def test_http_target_labels_and_drift_scope_badge_across_cap_and_filters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Target labels survive GRAPH_NODE_CAP & filters, and capped drift shows scope badge."""
    allow_ui_operator_role(monkeypatch)
    monkeypatch.setattr(graph_mod, "GRAPH_NODE_CAP", 3)
    now = datetime.now(UTC)
    target_a_id = uuid.uuid4()
    target_z_id = uuid.uuid4()
    target_other_tenant_id = uuid.uuid4()
    aa_vm_id = uuid.uuid4()
    off_page_id = uuid.uuid4()

    async def _seed() -> None:
        async with get_sessionmaker()() as session, session.begin():
            session.add_all(
                [
                    Tenant(id=_TENANT_A, slug="cap-a", name="Cap Tenant A"),
                    Tenant(id=_TENANT_B, slug="cap-b", name="Cap Tenant B"),
                ]
            )
            await session.flush()
            session.add_all(
                [
                    Target(
                        id=target_a_id,
                        tenant_id=_TENANT_A,
                        name="aaa-vcenter",
                        product="vmware",
                        host="aaa-vc.example.test",
                        port=443,
                        secret_ref="vault:secret/data/aaa-vc",
                        auth_model="shared_service_account",
                    ),
                    Target(
                        id=target_z_id,
                        tenant_id=_TENANT_A,
                        name="zzz-vcenter",
                        product="vmware",
                        host="zzz-vc.example.test",
                        port=443,
                        secret_ref="vault:secret/data/zzz-vc",
                        auth_model="shared_service_account",
                    ),
                    Target(
                        id=target_other_tenant_id,
                        tenant_id=_TENANT_B,
                        name="other-tenant-target",
                        product="vmware",
                        host="other-vc.example.test",
                        port=443,
                        secret_ref="vault:secret/data/other-vc",
                        auth_model="shared_service_account",
                    ),
                ]
            )
            await session.flush()
            session.add_all(
                [
                    GraphNode(
                        id=aa_vm_id,
                        tenant_id=_TENANT_A,
                        target_id=target_z_id,
                        kind="vm",
                        name="aa-vm",
                        source="auto",
                        properties={},
                        discovered_by="vmware",
                        first_seen=now - timedelta(days=1),
                        last_seen=now,
                    ),
                    GraphNode(
                        id=uuid.uuid4(),
                        tenant_id=_TENANT_A,
                        target_id=target_a_id,
                        kind="vm",
                        name="bb-vm",
                        source="auto",
                        properties={},
                        discovered_by="vmware",
                        first_seen=now - timedelta(days=1),
                        last_seen=now,
                    ),
                    GraphNode(
                        id=uuid.uuid4(),
                        tenant_id=_TENANT_A,
                        target_id=target_a_id,
                        kind="vm",
                        name="cc-vm",
                        source="auto",
                        properties={},
                        discovered_by="vmware",
                        first_seen=now - timedelta(days=1),
                        last_seen=now,
                    ),
                    # Sorts after GRAPH_NODE_CAP=3 so it is omitted from the 3-node slice
                    GraphNode(
                        id=off_page_id,
                        tenant_id=_TENANT_A,
                        target_id=target_z_id,
                        kind="target",
                        name="zzz-vcenter",
                        source="auto",
                        properties={},
                        discovered_by="vmware",
                        first_seen=now - timedelta(days=1),
                        last_seen=now,
                    ),
                ]
            )
            for node_id, name, kind in (
                (aa_vm_id, "aa-vm", "vm"),
                (off_page_id, "zzz-vcenter", "target"),
            ):
                session.add(
                    GraphNodeHistory(
                        tenant_id=_TENANT_A,
                        node_id=node_id,
                        change_kind=GraphHistoryChangeKind.CREATED.value,
                        valid_from=now - timedelta(hours=1),
                        snapshot={
                            "before": None,
                            "after": {"id": str(node_id), "name": name, "kind": kind},
                        },
                    )
                )

    asyncio.run(_seed())
    session_a = _seed_session_sync(tenant_id=_TENANT_A)

    with respx.mock(assert_all_called=False):
        client = _authenticated_client(session_a)

        # 1. Capped estate (>3 nodes): aa-vm keeps zzz-vcenter label & drift shows scope badge
        capped = client.get("/ui/topology?view=graph&drift=24h")
        assert capped.status_code == 200, capped.text
        assert 'data-test="drift-scope-capped"' in capped.text
        assert "(shown 3 nodes only)" in capped.text
        assert "other-tenant-target" not in capped.text
        # The change on the node the page leaves out is counted all the same
        assert "+2 added" in capped.text
        assert str(off_page_id) not in capped.text
        elements = _extract_data_island(capped.text, "topology-graph-data")
        aa_el = next(e for e in elements if e["data"]["id"] == str(aa_vm_id))
        assert aa_el["data"].get("group_label") == "zzz-vcenter"

        # 2. Filtered view (?kind=vm&q=aa-vm) excludes kind="target" rows but preserves label
        filtered = client.get("/ui/topology?view=graph&kind=vm&q=aa-vm&drift=24h")
        assert filtered.status_code == 200, filtered.text
        assert 'data-test="drift-scope-capped"' not in filtered.text
        f_elements = _extract_data_island(filtered.text, "topology-graph-data")
        assert len(f_elements) == 1
        assert f_elements[0]["data"].get("group_label") == "zzz-vcenter"


@pytest.mark.asyncio
async def test_compute_graph_drift_resurrection_exact_under_high_churn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Resurrected nodes/edges are never missed as ghosts even when churn exceeds the asset cap."""
    monkeypatch.setattr(drift_service, "_MAX_CHANGED", 3)
    now = datetime.now(UTC)
    nid_later = uuid.uuid4()
    nid_same_ts = uuid.uuid4()
    nid_still_gone = uuid.uuid4()
    ep_a = uuid.uuid4()
    ep_b = uuid.uuid4()
    eid_tie_resurrected = uuid.uuid4()
    same_ts = now - timedelta(hours=2)

    async with get_sessionmaker()() as session, session.begin():
        session.add(Tenant(id=_TENANT_A, slug="res-a", name="Resurrection Tenant"))
        await session.flush()
        session.add_all(
            [
                GraphNode(
                    id=ep_a,
                    tenant_id=_TENANT_A,
                    kind="vm",
                    name="ep-a",
                    source="auto",
                    properties={},
                    discovered_by="vmware",
                    first_seen=now - timedelta(days=1),
                    last_seen=now,
                ),
                GraphNode(
                    id=ep_b,
                    tenant_id=_TENANT_A,
                    kind="vm",
                    name="ep-b",
                    source="auto",
                    properties={},
                    discovered_by="vmware",
                    first_seen=now - timedelta(days=1),
                    last_seen=now,
                ),
            ]
        )
        await session.flush()
        # Exactly 3 removed nodes (<= _MAX_CHANGED=3) so ALL 3 enter resurrection check!
        session.add(
            GraphNodeHistory(
                tenant_id=_TENANT_A,
                node_id=nid_later,
                change_kind=GraphHistoryChangeKind.REMOVED.value,
                valid_from=now - timedelta(hours=4),
                snapshot={
                    "before": {"id": str(nid_later), "name": "vm-later", "kind": "vm"},
                    "after": None,
                },
            )
        )
        session.add(
            GraphNodeHistory(
                tenant_id=_TENANT_A,
                node_id=nid_same_ts,
                change_kind=GraphHistoryChangeKind.REMOVED.value,
                valid_from=same_ts,
                snapshot={
                    "before": {"id": str(nid_same_ts), "name": "vm-same-ts", "kind": "vm"},
                    "after": None,
                },
            )
        )
        session.add(
            GraphNodeHistory(
                tenant_id=_TENANT_A,
                node_id=nid_still_gone,
                change_kind=GraphHistoryChangeKind.REMOVED.value,
                valid_from=now - timedelta(hours=3),
                snapshot={
                    "before": {"id": str(nid_still_gone), "name": "vm-gone", "kind": "vm"},
                    "after": None,
                },
            )
        )
        session.add(
            GraphEdgeHistory(
                tenant_id=_TENANT_A,
                edge_id=eid_tie_resurrected,
                change_kind=GraphHistoryChangeKind.REMOVED.value,
                valid_from=same_ts,
                snapshot={
                    "before": {
                        "id": str(eid_tie_resurrected),
                        "from_node_id": str(ep_a),
                        "to_node_id": str(ep_b),
                        "kind": "depends-on",
                    },
                    "after": None,
                },
            )
        )
        await session.flush()

        # 6 non-removed churn rows on nid_later (> _MAX_CHANGED=3) plus an exact same-ts
        # tie on nid_same_ts whose timestamp is older than nid_later's churn so a flat LIMIT 4
        # scan would miss nid_same_ts and wrongly render it as a ghost.
        for idx in range(6):
            session.add(
                GraphNodeHistory(
                    tenant_id=_TENANT_A,
                    node_id=nid_later,
                    change_kind=GraphHistoryChangeKind.UPDATED.value,
                    valid_from=now - timedelta(minutes=30 - idx),
                    snapshot={
                        "before": {"id": str(nid_later), "name": "vm-later", "kind": "vm"},
                        "after": {"id": str(nid_later), "name": "vm-later", "kind": "vm"},
                    },
                )
            )
        session.add(
            GraphNodeHistory(
                tenant_id=_TENANT_A,
                node_id=nid_same_ts,
                change_kind=GraphHistoryChangeKind.CREATED.value,
                valid_from=same_ts,
                snapshot={
                    "before": None,
                    "after": {"id": str(nid_same_ts), "name": "vm-same-ts", "kind": "vm"},
                },
            )
        )
        # Edge resurrection tested purely via exact same_ts higher history_id (no later updates)
        session.add(
            GraphEdgeHistory(
                tenant_id=_TENANT_A,
                edge_id=eid_tie_resurrected,
                change_kind=GraphHistoryChangeKind.CREATED.value,
                valid_from=same_ts,
                snapshot={"before": None, "after": {"id": str(eid_tie_resurrected)}},
            )
        )

    async with get_sessionmaker()() as session:
        overlay = await compute_graph_drift(
            session,
            tenant_id=_TENANT_A,
            live_node_ids={ep_a, ep_b},
            live_edge_ids=set(),
            window="24h",
            since=now - timedelta(hours=24),
            target_group_by_id={},
        )

    ghost_ids = {str(el["data"]["id"]) for el in overlay.removed_nodes}
    assert ghost_ids == {str(nid_still_gone)}
    assert overlay.removed_edges == []


def test_http_drift_malformed_snapshots_and_secret_canary_non_leakage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Malformed snapshots never crash drift, and secret canaries never appear in HTML/JSON."""
    allow_ui_operator_role(monkeypatch)
    now = datetime.now(UTC)
    live_id = uuid.uuid4()
    valid_ghost_id = uuid.uuid4()
    canary_live = "".join(("canary", "-live-", "secret-9991"))
    canary_ghost = "".join(("canary", "-ghost-", "secret-8882"))

    async def _seed() -> None:
        async with get_sessionmaker()() as session, session.begin():
            session.add(Tenant(id=_TENANT_A, slug="mal-a", name="Malformed & Canary Tenant"))
            await session.flush()
            session.add(
                GraphNode(
                    id=live_id,
                    tenant_id=_TENANT_A,
                    kind="vm",
                    name="vm-canary-live",
                    source="auto",
                    properties={"api_token": canary_live, "status": "running"},
                    discovered_by="vmware",
                    first_seen=now - timedelta(days=1),
                    last_seen=now,
                )
            )
            await session.flush()
            session.add_all(
                [
                    # Live modified node carrying a secret canary in properties
                    GraphNodeHistory(
                        tenant_id=_TENANT_A,
                        node_id=live_id,
                        change_kind=GraphHistoryChangeKind.UPDATED.value,
                        valid_from=now - timedelta(hours=2),
                        snapshot={
                            "before": {
                                "id": str(live_id),
                                "name": "vm-canary-live",
                                "kind": "vm",
                                "properties": {"api_token": "old", "status": "stopped"},
                            },
                            "after": {
                                "id": str(live_id),
                                "name": "vm-canary-live",
                                "kind": "vm",
                                "properties": {"api_token": canary_live, "status": "running"},
                            },
                        },
                    ),
                    # Valid removed ghost carrying a secret canary + malformed target_id UUID
                    GraphNodeHistory(
                        tenant_id=_TENANT_A,
                        node_id=valid_ghost_id,
                        change_kind=GraphHistoryChangeKind.REMOVED.value,
                        valid_from=now - timedelta(hours=1),
                        snapshot={
                            "before": {
                                "id": str(valid_ghost_id),
                                "name": "vm-canary-ghost",
                                "kind": "vm",
                                "target_id": "not-a-valid-uuid",
                                "properties": {"password": canary_ghost},
                            },
                            "after": None,
                        },
                    ),
                    # Malformed snapshots: non-dict before/after/properties, bad IDs
                    GraphNodeHistory(
                        tenant_id=_TENANT_A,
                        node_id=None,
                        change_kind=GraphHistoryChangeKind.REMOVED.value,
                        valid_from=now - timedelta(hours=1),
                        snapshot={"before": "not-a-dict", "after": ["bad"]},
                    ),
                    GraphNodeHistory(
                        tenant_id=_TENANT_A,
                        node_id=None,
                        change_kind=GraphHistoryChangeKind.UPDATED.value,
                        valid_from=now - timedelta(hours=1),
                        snapshot={
                            "before": {
                                "id": "bad-uuid",
                                "name": "broken",
                                "properties": "not-a-dict",
                            },
                            "after": {"id": "bad-uuid", "properties": 123},
                        },
                    ),
                    GraphEdgeHistory(
                        tenant_id=_TENANT_A,
                        edge_id=None,
                        change_kind=GraphHistoryChangeKind.REMOVED.value,
                        valid_from=now - timedelta(hours=1),
                        snapshot={
                            "before": {
                                "id": "not-a-uuid",
                                "from_node_id": "bad-from",
                                "to_node_id": "bad-to",
                                "kind": "depends-on",
                            },
                            "after": None,
                        },
                    ),
                ]
            )

    asyncio.run(_seed())
    session_a = _seed_session_sync(tenant_id=_TENANT_A)

    with respx.mock(assert_all_called=False):
        client = _authenticated_client(session_a)
        resp = client.get("/ui/topology?view=graph&drift=24h")
        assert resp.status_code == 200, resp.text
        assert canary_live not in resp.text
        assert canary_ghost not in resp.text
        elements = _extract_data_island(resp.text, "topology-graph-data")
        by_id = {e["data"]["id"]: e["data"] for e in elements}
        assert by_id[str(live_id)]["drift"] == "modified"
        assert by_id[str(valid_ghost_id)]["drift"] == "removed"
        assert "properties" not in by_id[str(valid_ghost_id)]
        assert "group_label" not in by_id[str(valid_ghost_id)]


def test_drift_extreme_iso_timestamps_malformed_updated_legacy_edges_and_polling_attrs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Extreme ISO dates, malformed UPDATED rows, legacy edges, and polling drift attributes."""
    allow_ui_operator_role(monkeypatch)
    now = datetime.now(UTC)
    assert parse_drift_window("0001-01-01T00:00:00+01:00", now=now) == ("", None)
    assert parse_drift_window("9999-12-31T23:59:59-01:00", now=now) == ("", None)

    malformed_live_id = uuid.uuid4()
    legacy_node_id = uuid.uuid4()
    normal_node_id = uuid.uuid4()
    malformed_edge_id = uuid.uuid4()
    legacy_edge_id = uuid.uuid4()

    async def _seed() -> None:
        async with get_sessionmaker()() as session, session.begin():
            session.add(Tenant(id=_TENANT_A, slug="edge-a", name="Edge Cases Tenant"))
            await session.flush()
            session.add_all(
                [
                    GraphNode(
                        id=malformed_live_id,
                        tenant_id=_TENANT_A,
                        kind="vm",
                        name="vm-malformed-update",
                        source="auto",
                        properties={},
                        discovered_by="vmware",
                        first_seen=now - timedelta(days=2),
                        last_seen=now,
                    ),
                    GraphNode(
                        id=normal_node_id,
                        tenant_id=_TENANT_A,
                        kind="vm",
                        name="vm-normal",
                        source="auto",
                        properties={},
                        discovered_by="vmware",
                        first_seen=now - timedelta(days=2),
                        last_seen=now,
                    ),
                    GraphNode(
                        id=legacy_node_id,
                        tenant_id=_TENANT_A,
                        kind="vm",
                        name="vm-legacy-retained",
                        source="auto",
                        source_scope=f"legacy:{legacy_node_id}",
                        properties={},
                        discovered_by="vmware",
                        first_seen=now - timedelta(days=2),
                        last_seen=now,
                    ),
                ]
            )
            await session.flush()
            session.add(
                GraphEdge(
                    id=malformed_edge_id,
                    tenant_id=_TENANT_A,
                    from_node_id=malformed_live_id,
                    to_node_id=normal_node_id,
                    kind="depends-on",
                    source="auto",
                    properties={},
                    discovered_by="vmware",
                    first_seen=now - timedelta(days=2),
                    last_seen=now,
                )
            )
            await session.flush()
            # Malformed UPDATED rows (non-dict OR explicit null before) must NOT count as added
            session.add(
                GraphNodeHistory(
                    tenant_id=_TENANT_A,
                    node_id=malformed_live_id,
                    change_kind=GraphHistoryChangeKind.UPDATED.value,
                    valid_from=now - timedelta(hours=1),
                    snapshot={"before": None, "after": {"id": str(malformed_live_id)}},
                )
            )
            session.add(
                GraphEdgeHistory(
                    tenant_id=_TENANT_A,
                    edge_id=malformed_edge_id,
                    change_kind=GraphHistoryChangeKind.UPDATED.value,
                    valid_from=now - timedelta(hours=1),
                    snapshot={"before": None, "after": {"id": str(malformed_edge_id)}},
                )
            )
            # Soft-deleted legacy node must NOT appear as a ghost node or bump removed counts
            legacy_soft_del_id = uuid.uuid4()
            session.add(
                GraphNode(
                    id=legacy_soft_del_id,
                    tenant_id=_TENANT_A,
                    kind="vm",
                    name="vm-legacy-soft-deleted",
                    source="auto",
                    source_scope=f"legacy:{legacy_soft_del_id}",
                    properties={},
                    discovered_by="vmware",
                    first_seen=now - timedelta(days=2),
                    last_seen=None,
                )
            )
            session.add(
                GraphNodeHistory(
                    tenant_id=_TENANT_A,
                    node_id=legacy_soft_del_id,
                    change_kind=GraphHistoryChangeKind.REMOVED.value,
                    valid_from=now - timedelta(hours=1),
                    snapshot={
                        "before": {
                            "id": str(legacy_soft_del_id),
                            "name": "vm-legacy",
                            "kind": "vm",
                        },
                        "after": None,
                    },
                )
            )
            # Removed edge pointing to a legacy node must NEVER reappear as a ghost
            session.add(
                GraphEdgeHistory(
                    tenant_id=_TENANT_A,
                    edge_id=legacy_edge_id,
                    change_kind=GraphHistoryChangeKind.REMOVED.value,
                    valid_from=now - timedelta(hours=1),
                    snapshot={
                        "before": {
                            "id": str(legacy_edge_id),
                            "from_node_id": str(legacy_node_id),
                            "to_node_id": str(normal_node_id),
                            "kind": "runs-on",
                        },
                        "after": None,
                    },
                )
            )

    asyncio.run(_seed())

    # Direct compute_graph_drift check even when caller includes legacy_node_id in live_node_ids
    async def _direct_drift() -> Any:
        async with get_sessionmaker()() as session:
            return await compute_graph_drift(
                session,
                tenant_id=_TENANT_A,
                live_node_ids={malformed_live_id, normal_node_id, legacy_node_id},
                live_edge_ids={malformed_edge_id},
                window="24h",
                since=now - timedelta(hours=24),
                target_group_by_id={},
            )

    overlay = asyncio.run(_direct_drift())
    assert malformed_live_id not in overlay.node_status
    assert malformed_edge_id not in overlay.edge_status
    assert overlay.removed_edges == []

    # HTTP + HTMX data-island fragment exposes fresh drift counts & cap attrs for polling
    session_a = _seed_session_sync(tenant_id=_TENANT_A)
    with respx.mock(assert_all_called=False):
        client = _authenticated_client(session_a)
        for flag in ("false", "true"):
            monkeypatch.setenv("TOPOLOGY_ESTATE_GRAPH", flag)
            get_settings.cache_clear()
            frag = client.get(
                "/ui/topology?view=graph&drift=24h",
                headers={"HX-Request": "true"},
            )
            assert frag.status_code == 200, frag.text
            assert 'data-drift-added="0"' in frag.text
            assert 'data-drift-removed="0"' in frag.text
            assert 'data-drift-truncated="false"' in frag.text
            assert 'data-drift-scope-capped="false"' in frag.text
            assert str(legacy_edge_id) not in frag.text

        # A present-timestamp ?drift=<now> disables drift cleanly (never raises 500).
        class _FixedDateTime(datetime):
            @classmethod
            def now(cls, tz: Any = None) -> datetime:
                return now if tz is None else now.astimezone(tz)

        monkeypatch.setattr(graph_mod, "datetime", _FixedDateTime)
        same_now_resp = client.get(
            f"/ui/topology?view=graph&drift={now.isoformat().replace('+00:00', 'Z')}",
            headers={"HX-Request": "true"},
        )
        assert same_now_resp.status_code == 200, same_now_resp.text

    # JS contract checks: All-hops uses Infinity, impact skips removed edges, polling updates drift
    js_src = (static_root_dir() / "src" / "app" / "topology-graph.js").read_text(encoding="utf-8")
    assert "normalizedHops > 0 ? normalizedHops : Infinity" in js_src
    assert 'edge.data("drift") === "removed"' in js_src
    assert "updateDriftSummaryFromIsland();" in js_src
