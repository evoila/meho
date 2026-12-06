# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""End-to-end tests for topology identity indexing, nested VCF auto-stitching,
passive read harvesting, live sensor health overlays, and agent exploration
(``search`` / ``inspect`` / ``impact``).
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.connectors.schemas import EdgeHint, IdentityHint, NodeHint, TopologyHints
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import (
    GraphEdge,
    GraphNode,
    GraphNodeIdentity,
    Sensor,
    Target,
    Tenant,
)
from meho_backplane.settings import get_settings
from meho_backplane.topology.explore import analyze_impact, inspect_node, search_nodes
from meho_backplane.topology.health import compute_propagated_health, load_tenant_node_health
from meho_backplane.topology.identity import extract_node_identities, normalize_identity
from meho_backplane.topology.observe import (
    clear_read_projectors_for_testing,
    harvest_read_operation,
    register_read_projector,
    upsert_observed_topology,
)


@pytest.fixture(autouse=True)
def _required_settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://auth.example.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-api")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.example.test")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _op(tenant_id: uuid.UUID, sub: str = "topology-test-operator") -> Operator:
    return Operator(
        sub=sub,
        raw_jwt="test-jwt",
        tenant_id=tenant_id,
        tenant_role=TenantRole.TENANT_ADMIN,
        in_code_kind="person",
    )


def test_normalize_and_extract_identities() -> None:
    assert normalize_identity("ip", "10.42.10.21/24") == ("ip", "10.42.10.21")
    assert normalize_identity("ip", "127.0.0.1") is None
    assert normalize_identity("mac", "00-50-56-AA-BB-CC") == ("mac", "00:50:56:aa:bb:cc")
    assert normalize_identity("bios-uuid", "422e1234 5678 90ab cdef 1234567890ab") == (
        "bios-uuid",
        "422e1234-5678-90ab-cdef-1234567890ab",
    )
    assert normalize_identity("fqdn", "ESXi-01.Lab.Local.") == ("fqdn", "esxi-01.lab.local")

    hint = NodeHint(
        kind="vm",
        name="nested-esxi-01 (vm-101)",
        properties={
            "guest_ips": ["10.42.10.21", "127.0.0.1"],
            "mac_addresses": ["00:50:56:AA:BB:CC"],
            "bios_uuid": "422E1234-5678-90AB-CDEF-1234567890AB",
            "fqdn": "esxi-01.lab.local",
            "moid": "vm-101",
        },
    )
    extracted = extract_node_identities(hint)
    assert ("ip", "10.42.10.21") in extracted
    assert ("mac", "00:50:56:aa:bb:cc") in extracted
    assert ("bios-uuid", "422e1234-5678-90ab-cdef-1234567890ab") in extracted
    assert ("fqdn", "esxi-01.lab.local") in extracted
    assert ("moid", "vm-101") in extracted


@pytest.mark.asyncio
async def test_nested_vcf_auto_stitching_sensor_health_and_explore() -> None:
    """Full nested VCF scenario: outer vCenter -> nested ESXi VM -> inner vCenter Host
    -> NSX HostNode + live critical datastore sensor propagating blast radius.
    """
    tenant_id = uuid.uuid4()
    outer_vc_id = uuid.uuid4()
    inner_vc_id = uuid.uuid4()
    inner_nsx_id = uuid.uuid4()
    now = datetime.now(UTC)

    bios_uuid = "422e1234-5678-90ab-cdef-1234567890ab"

    maker = get_sessionmaker()
    async with maker() as session, session.begin():
        session.add(Tenant(id=tenant_id, slug=f"vcf-{tenant_id.hex[:8]}", name="VCF Lab"))
        outer_vc = Target(
            id=outer_vc_id,
            tenant_id=tenant_id,
            name="vc-outer-lab",
            product="vmware",
            host="vc-outer.lab.local",
            port=443,
            secret_ref="vault:secret/data/vc-outer",
            auth_model="shared_service_account",
        )
        inner_vc = Target(
            id=inner_vc_id,
            tenant_id=tenant_id,
            name="vc-nested-vcf01",
            product="vmware",
            host="vc-nested-01.lab.local",
            port=443,
            secret_ref="vault:secret/data/vc-nested",
            auth_model="shared_service_account",
        )
        inner_nsx = Target(
            id=inner_nsx_id,
            tenant_id=tenant_id,
            name="nsx-nested-vcf01",
            product="nsx",
            host="nsx-nested-01.lab.local",
            port=443,
            secret_ref="vault:secret/data/nsx-nested",
            auth_model="shared_service_account",
        )
        session.add_all([outer_vc, inner_vc, inner_nsx])
        await session.flush()

        # 1. Outer physical vCenter observes datastore + nested ESXi VM + nested vCenter VM
        outer_hints = TopologyHints(
            nodes=(
                NodeHint(kind="target", name="vc-outer-lab"),
                NodeHint(
                    kind="datastore",
                    name="ds-nvme-01 (datastore-10)",
                    properties={"datastore_type": "VMFS", "capacity_gb": 4096, "free_gb": 180},
                ),
                NodeHint(
                    kind="vm",
                    name="nested-esxi-01 (vm-101)",
                    properties={
                        "power_state": "POWERED_ON",
                        "bios_uuid": bios_uuid,
                        "guest_ips": ["10.42.10.21"],
                        "fqdn": "esxi-01.vcf01.local",
                        "cpu_count": 16,
                        "memory_mb": 65536,
                    },
                ),
                NodeHint(
                    kind="vm",
                    name="vc-nested-01-vm (vm-102)",
                    properties={
                        "power_state": "POWERED_ON",
                        "guest_ips": ["10.42.10.10"],
                        "fqdn": "vc-nested-01.lab.local",
                    },
                ),
            ),
            edges=(
                EdgeHint(
                    from_kind="vm",
                    from_name="nested-esxi-01 (vm-101)",
                    to_kind="datastore",
                    to_name="ds-nvme-01 (datastore-10)",
                    kind="mounts",
                ),
                EdgeHint(
                    from_kind="vm",
                    from_name="vc-nested-01-vm (vm-102)",
                    to_kind="datastore",
                    to_name="ds-nvme-01 (datastore-10)",
                    kind="mounts",
                ),
            ),
            discovered_at=now,
        )
        await upsert_observed_topology(
            session,
            tenant_id=tenant_id,
            target_id=outer_vc_id,
            discovered_by="vmware",
            hints=outer_hints,
            audit_id=uuid.uuid4(),
            target_host="vc-outer.lab.local",
        )

        # 2. Inner nested VCF vCenter observes ESXi HostSystem + workload VM
        inner_hints = TopologyHints(
            nodes=(
                NodeHint(kind="target", name="vc-nested-vcf01"),
                NodeHint(
                    kind="host",
                    name="esxi-01.vcf01.local (host-10)",
                    properties={
                        "hardware_uuid": bios_uuid,
                        "management_ip": "10.42.10.21",
                        "fqdn": "esxi-01.vcf01.local",
                        "version": "9.0.0",
                    },
                ),
                NodeHint(
                    kind="vm",
                    name="payments-db-01 (vm-501)",
                    properties={"power_state": "POWERED_ON", "guest_ips": ["172.20.1.50"]},
                ),
            ),
            edges=(
                EdgeHint(
                    from_kind="vm",
                    from_name="payments-db-01 (vm-501)",
                    to_kind="host",
                    to_name="esxi-01.vcf01.local (host-10)",
                    kind="runs-on",
                ),
            ),
            discovered_at=now,
        )
        inner_res = await upsert_observed_topology(
            session,
            tenant_id=tenant_id,
            target_id=inner_vc_id,
            discovered_by="vmware",
            hints=inner_hints,
            audit_id=uuid.uuid4(),
            target_host="vc-nested-01.lab.local",
        )
        # Should stitch: inner host -> outer nested ESXi VM AND inner target -> vc-nested-01-vm
        assert inner_res.stitched_edges >= 2

        # 3. Inner NSX Manager observes the same ESXi host as a transport node
        nsx_hints = TopologyHints(
            nodes=(
                NodeHint(kind="target", name="nsx-nested-vcf01"),
                NodeHint(
                    kind="host",
                    name="esxi-01 (tn-01)",
                    properties={
                        "nsx_type": "transport_node",
                        "fqdn": "esxi-01.vcf01.local",
                        "ip_addresses": ["10.42.10.21"],
                    },
                ),
            ),
            edges=(),
            discovered_at=now,
        )
        nsx_res = await upsert_observed_topology(
            session,
            tenant_id=tenant_id,
            target_id=inner_nsx_id,
            discovered_by="nsx",
            hints=nsx_hints,
            audit_id=uuid.uuid4(),
            target_host="nsx-nested-01.lab.local",
        )
        assert nsx_res.stitched_edges >= 1

        # 4. Attach a critical sensor directly onto the outer datastore ds-nvme-01
        ds_node = (
            await session.execute(
                select(GraphNode).where(
                    GraphNode.tenant_id == tenant_id,
                    GraphNode.name == "ds-nvme-01 (datastore-10)",
                )
            )
        ).scalar_one()
        session.add(
            Sensor(
                id=uuid.uuid4(),
                tenant_id=tenant_id,
                name="ds-nvme-01-free-space",
                connector_id="vmware-rest-9.x",
                op_id="vmware.datastore.get",
                target={"id": str(outer_vc_id), "name": "vc-outer-lab"},
                graph_node_id=ds_node.id,
                params={},
                assertion={"path": "$.free_pct", "op": "gt", "value": 10},
                status="active",
                cadence_kind="interval",
                interval_seconds=60,
                severity="critical",
                last_state="critical",
                last_value=4.4,
                last_evaluated_at=now,
                state_since=now,
                created_by_sub="topology-test-operator",
            )
        )

    # Verify stitched edges exist in DB
    async with maker() as session:
        stitched_edges = (
            (
                await session.execute(
                    select(GraphEdge).where(
                        GraphEdge.tenant_id == tenant_id,
                        GraphEdge.discovered_by == "stitcher",
                    )
                )
            )
            .scalars()
            .all()
        )
        stitched_kinds = {e.kind for e in stitched_edges}
        assert "runs-on" in stitched_kinds
        assert "same-as" in stitched_kinds

        # Search by IP across stitched estate
        ip_search = await search_nodes(session, tenant_id, q="10.42.10.21")
        assert ip_search["total_matched"] == 3  # outer VM + inner host + NSX host

        # Search unhealthy nodes (datastore critical + propagated dependents!)
        unhealthy = await search_nodes(session, tenant_id, health="unhealthy")
        unhealthy_names = {n["name"] for n in unhealthy["nodes"]}
        assert "ds-nvme-01 (datastore-10)" in unhealthy_names
        assert "nested-esxi-01 (vm-101)" in unhealthy_names
        assert "payments-db-01 (vm-501)" in unhealthy_names

        # Verify health propagation explicitly
        all_nodes = list(
            (await session.execute(select(GraphNode).where(GraphNode.tenant_id == tenant_id)))
            .scalars()
            .all()
        )
        all_edges = list(
            (await session.execute(select(GraphEdge).where(GraphEdge.tenant_id == tenant_id)))
            .scalars()
            .all()
        )
        hmap = await load_tenant_node_health(session, tenant_id, nodes=all_nodes)
        compute_propagated_health(hmap, all_edges, {n.id: n.name for n in all_nodes})
        pay_node = next(n for n in all_nodes if n.name == "payments-db-01 (vm-501)")
        assert hmap[pay_node.id].propagated_state == "critical"
        assert "ds-nvme-01 (datastore-10)" in hmap[pay_node.id].propagated_from

    op = _op(tenant_id)
    # Inspect by name: default hides sensor rows; include_sensor_details=True exposes them
    inspected_summary = await inspect_node(op, "ds-nvme-01 (datastore-10)")
    assert inspected_summary["health"]["state"] == "critical"
    assert inspected_summary["health"]["sensor_count"] == 1
    assert inspected_summary["health"]["failing_count"] == 1
    assert "sensors" not in inspected_summary["health"]
    assert len(inspected_summary["dependents"]) == 2

    inspected = await inspect_node(
        op,
        "ds-nvme-01 (datastore-10)",
        include_sensor_details=True,
    )
    assert inspected["health"]["state"] == "critical"
    assert inspected["health"]["sensors"][0]["name"] == "ds-nvme-01-free-space"
    assert len(inspected["dependents"]) == 2

    # Impact / blast radius walks ALL the way from outer datastore -> nested ESXi VM
    # -> inner ESXi host -> inner payments-db-01 VM!
    impact = await analyze_impact(op, "ds-nvme-01 (datastore-10)")
    impacted_names = {d["name"] for d in impact["dependents"]}
    assert "nested-esxi-01 (vm-101)" in impacted_names
    assert "esxi-01.vcf01.local (host-10)" in impacted_names
    assert "payments-db-01 (vm-501)" in impacted_names
    assert impact["blast_radius_count"] >= 4

    # Upstream root-cause triage from inner workload VM points straight to outer critical datastore!
    vm_impact = await analyze_impact(op, "payments-db-01 (vm-501)")
    cause_names = {c["name"] for c in vm_impact["unhealthy_upstream_causes"]}
    assert "ds-nvme-01 (datastore-10)" in cause_names


@pytest.mark.asyncio
async def test_passive_read_harvester_merges_without_deleting() -> None:
    """``harvest_read_operation`` merges observed nodes non-destructively."""
    clear_read_projectors_for_testing()
    tenant_id = uuid.uuid4()
    target_id = uuid.uuid4()
    now = datetime.now(UTC)

    maker = get_sessionmaker()
    async with maker() as session, session.begin():
        session.add(Tenant(id=tenant_id, slug=f"harv-{tenant_id.hex[:8]}", name="Harvest"))
        target = Target(
            id=target_id,
            tenant_id=tenant_id,
            name="vc-lab-1",
            product="vmware",
            host="vc-lab-1.example.test",
            port=443,
            secret_ref="vault:secret/data/vc-lab-1",
            auth_model="shared_service_account",
        )
        session.add(target)
        session.add(
            GraphNode(
                id=uuid.uuid4(),
                tenant_id=tenant_id,
                kind="vm",
                name="existing-sibling (vm-99)",
                target_id=target_id,
                source="auto",
                properties={"power_state": "POWERED_ON"},
                discovered_by="vmware",
                first_seen=now,
                last_seen=now,
            )
        )

    def _project_vm_list(_target: object, _op_id: str, payload: object) -> TopologyHints | None:
        if not isinstance(payload, dict):
            return None
        vms = payload.get("vms") or []
        return TopologyHints(
            nodes=tuple(
                NodeHint(
                    kind="vm",
                    name=vm["name"],
                    properties={"power_state": vm["power_state"], "guest_ip": vm["ip"]},
                    identities=(IdentityHint(key_type="ip", key_value=vm["ip"]),),
                )
                for vm in vms
            ),
            discovered_at=datetime.now(UTC),
        )

    register_read_projector("vmware", "vmware.vm.list", _project_vm_list)
    try:
        res = await harvest_read_operation(
            operator=_op(tenant_id),
            target=target,
            op_id="vmware.vm.list",
            payload={
                "vms": [{"name": "app-01 (vm-1)", "power_state": "POWERED_ON", "ip": "10.0.0.5"}]
            },
            audit_id=uuid.uuid4(),
        )
        assert res is not None
        assert res.added_nodes == 1

        async with maker() as session:
            live_names = {
                n.name
                for n in (
                    await session.execute(
                        select(GraphNode).where(
                            GraphNode.tenant_id == tenant_id,
                            GraphNode.last_seen.is_not(None),
                        )
                    )
                )
                .scalars()
                .all()
            }
            # Existing sibling was NOT soft-deleted!
            assert "existing-sibling (vm-99)" in live_names
            assert "app-01 (vm-1)" in live_names

            idents = (
                (
                    await session.execute(
                        select(GraphNodeIdentity).where(
                            GraphNodeIdentity.tenant_id == tenant_id,
                            GraphNodeIdentity.key_type == "ip",
                            GraphNodeIdentity.key_value == "10.0.0.5",
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert len(idents) == 1
    finally:
        clear_read_projectors_for_testing()


@pytest.mark.asyncio
async def test_stitch_preserves_superseded_by_and_conflict_markers() -> None:
    """Re-stitching must never overwrite operator ``superseded_by`` / conflict markers."""
    from meho_backplane.topology.stitch import stitch_tenant_identities

    tenant_id = uuid.uuid4()
    t1_id = uuid.uuid4()
    t2_id = uuid.uuid4()
    now = datetime.now(UTC)
    fqdn = "esxi-sup.lab.test"
    bios_uuid = "422e9999-1111-2222-3333-444455556666"

    maker = get_sessionmaker()
    async with maker() as session, session.begin():
        session.add(Tenant(id=tenant_id, slug=f"sup-{tenant_id.hex[:8]}", name="Sup"))
        session.add_all(
            [
                Target(
                    id=t1_id,
                    tenant_id=tenant_id,
                    name="vc-outer-sup",
                    product="vmware",
                    host="vc-outer-sup.example.test",
                    port=443,
                    secret_ref="vault:secret/data/vc-outer-sup",
                    auth_model="shared_service_account",
                ),
                Target(
                    id=t2_id,
                    tenant_id=tenant_id,
                    name="vc-inner-sup",
                    product="vmware",
                    host="vc-inner-sup.example.test",
                    port=443,
                    secret_ref="vault:secret/data/vc-inner-sup",
                    auth_model="shared_service_account",
                ),
            ]
        )
        await session.flush()

        await upsert_observed_topology(
            session,
            tenant_id=tenant_id,
            target_id=t1_id,
            discovered_by="vmware",
            target_host="vc-outer-sup.example.test",
            audit_id=uuid.uuid4(),
            hints=TopologyHints(
                nodes=(
                    NodeHint(
                        kind="vm",
                        name="outer-esxi-vm",
                        properties={"fqdn": fqdn, "bios_uuid": bios_uuid},
                    ),
                ),
                edges=(),
                discovered_at=now,
            ),
        )
        await upsert_observed_topology(
            session,
            tenant_id=tenant_id,
            target_id=t2_id,
            discovered_by="vmware",
            target_host="vc-inner-sup.example.test",
            audit_id=uuid.uuid4(),
            hints=TopologyHints(
                nodes=(
                    NodeHint(
                        kind="host",
                        name="inner-esxi-host",
                        properties={"fqdn": fqdn},
                    ),
                ),
                edges=(),
                discovered_at=now,
            ),
        )

        # Operator marks the stitched edge superseded with conflict metadata
        edge = (
            await session.execute(
                select(GraphEdge).where(
                    GraphEdge.tenant_id == tenant_id,
                    GraphEdge.discovered_by == "stitcher",
                )
            )
        ).scalar_one()
        curated_id = str(uuid.uuid4())
        edge.properties = {
            **dict(edge.properties or {}),
            "superseded_by": curated_id,
            "superseded_at": now.isoformat(),
            "conflicts_with": [curated_id],
        }
        host_node = (
            await session.execute(
                select(GraphNode).where(
                    GraphNode.tenant_id == tenant_id,
                    GraphNode.name == "inner-esxi-host",
                )
            )
        ).scalar_one()
        # Add stronger bios-uuid identity on inner host to force a stitch property diff
        session.add(
            GraphNodeIdentity(
                id=uuid.uuid4(),
                tenant_id=tenant_id,
                node_id=host_node.id,
                key_type="bios-uuid",
                key_value=bios_uuid,
                last_seen=now,
            )
        )
        await session.flush()

        # Re-stitch: must NOT clear superseded_by or overwrite operator properties
        added, updated, removed = await stitch_tenant_identities(
            session,
            tenant_id=tenant_id,
            updated_node_ids={host_node.id},
            now=now,
            audit_id=uuid.uuid4(),
        )
        assert (added, updated, removed) == (0, 0, 0)
        assert edge.properties["superseded_by"] == curated_id
        assert edge.properties["superseded_at"] == now.isoformat()
        assert edge.properties["conflicts_with"] == [curated_id]
        assert edge.properties["stitched_by"] == "fqdn"

        # Soft-deleted superseded edge must NOT be revived either
        edge.last_seen = None
        await session.flush()
        await stitch_tenant_identities(
            session,
            tenant_id=tenant_id,
            updated_node_ids={host_node.id},
            now=now,
            audit_id=uuid.uuid4(),
        )
        assert edge.last_seen is None
        assert edge.properties["superseded_by"] == curated_id


@pytest.mark.asyncio
async def test_stitch_hetzner_robot_physical_host_produces_runs_on() -> None:
    """Real Hetzner Robot ``build_topology_hints`` host + ESXi host stitches as ``runs-on``."""
    from meho_backplane.connectors.hetzner_robot._topology import (
        build_topology_hints as build_robot_topology_hints,
    )

    tenant_id = uuid.uuid4()
    hetzner_id = uuid.uuid4()
    vc_id = uuid.uuid4()
    now = datetime.now(UTC)

    robot_hints = build_robot_topology_hints(
        "hetzner-prod",
        servers=[
            {
                "server_number": 123456,
                "server_name": "esxi-bm-01.example.test",
                "server_ip": "198.51.100.10",
                "product": "AX102",
                "dc": "FSN1-DC14",
                "status": "ready",
                "cancelled": False,
            }
        ],
        subnets=[],
        vswitches=[],
        now=now,
    )

    maker = get_sessionmaker()
    async with maker() as session, session.begin():
        session.add(Tenant(id=tenant_id, slug=f"hetz-{tenant_id.hex[:8]}", name="Hetzner"))
        session.add_all(
            [
                Target(
                    id=hetzner_id,
                    tenant_id=tenant_id,
                    name="hetzner-prod",
                    product="hetzner",
                    host="robot-ws.your-server.de",
                    port=443,
                    secret_ref="vault:secret/data/hetzner-prod",
                    auth_model="shared_service_account",
                ),
                Target(
                    id=vc_id,
                    tenant_id=tenant_id,
                    name="vc-bm-01",
                    product="vmware",
                    host="vc-bm-01.example.test",
                    port=443,
                    secret_ref="vault:secret/data/vc-bm-01",
                    auth_model="shared_service_account",
                ),
            ]
        )
        await session.flush()

        await upsert_observed_topology(
            session,
            tenant_id=tenant_id,
            target_id=hetzner_id,
            discovered_by="hetzner",
            target_host="robot-ws.your-server.de",
            audit_id=uuid.uuid4(),
            hints=robot_hints,
        )
        res = await upsert_observed_topology(
            session,
            tenant_id=tenant_id,
            target_id=vc_id,
            discovered_by="vmware",
            target_host="vc-bm-01.example.test",
            audit_id=uuid.uuid4(),
            hints=TopologyHints(
                nodes=(
                    NodeHint(
                        kind="host",
                        name="esxi-bm-01.example.test (host-1)",
                        properties={"fqdn": "esxi-bm-01.example.test"},
                    ),
                ),
                edges=(),
                discovered_at=now,
            ),
        )
        assert res.stitched_edges == 1

        stitched = (
            await session.execute(
                select(GraphEdge).where(
                    GraphEdge.tenant_id == tenant_id,
                    GraphEdge.discovered_by == "stitcher",
                )
            )
        ).scalar_one()
        nodes = {
            n.id: n
            for n in (
                await session.execute(select(GraphNode).where(GraphNode.tenant_id == tenant_id))
            )
            .scalars()
            .all()
        }
        assert stitched.kind == "runs-on"
        assert nodes[stitched.from_node_id].discovered_by == "vmware"
        assert nodes[stitched.to_node_id].discovered_by == "hetzner"


@pytest.mark.asyncio
async def test_reconcile_links_custom_kind_idempotent_and_soft_deletes() -> None:
    """``reconcile_links`` reconciles non-``resolves-to`` kinds (e.g. ``depends-on``) cleanly."""
    from meho_backplane.connectors.schemas import LinkHint
    from meho_backplane.topology.refresh_links import reconcile_links

    tenant_id = uuid.uuid4()
    t1_id = uuid.uuid4()
    t2_id = uuid.uuid4()
    now = datetime.now(UTC)

    maker = get_sessionmaker()
    async with maker() as session, session.begin():
        session.add(Tenant(id=tenant_id, slug=f"lnk-{tenant_id.hex[:8]}", name="Links"))
        session.add_all(
            [
                Target(
                    id=t1_id,
                    tenant_id=tenant_id,
                    name="app-target",
                    product="kubernetes",
                    host="k8s.example.test",
                    port=6443,
                    secret_ref="vault:secret/data/k8s",
                    auth_model="shared_service_account",
                ),
                Target(
                    id=t2_id,
                    tenant_id=tenant_id,
                    name="db-target",
                    product="postgres",
                    host="db.example.test",
                    port=5432,
                    secret_ref="vault:secret/data/db",
                    auth_model="shared_service_account",
                ),
            ]
        )
        await session.flush()

        app_node = GraphNode(
            id=uuid.uuid4(),
            tenant_id=tenant_id,
            target_id=t1_id,
            kind="service",
            name="billing-api",
            source="auto",
            properties={},
            discovered_by="kubernetes",
            first_seen=now,
            last_seen=now,
        )
        db_node = GraphNode(
            id=uuid.uuid4(),
            tenant_id=tenant_id,
            target_id=t2_id,
            kind="database",
            name="billing-db",
            source="auto",
            properties={},
            discovered_by="postgres",
            first_seen=now,
            last_seen=now,
        )
        session.add_all([app_node, db_node])
        # Also place an unrelated stitched edge from app_node to prove reconcile_links
        # never deletes stitcher-owned edges.
        stitched_edge = GraphEdge(
            id=uuid.uuid4(),
            tenant_id=tenant_id,
            from_node_id=app_node.id,
            to_node_id=db_node.id,
            kind="routes-through",
            source="auto",
            properties={"stitched": True, "stitched_by": "fqdn"},
            discovered_by="stitcher",
            first_seen=now,
            last_seen=now,
        )
        session.add(stitched_edge)
        await session.flush()

        key_map = {("service", "billing-api"): app_node.id}
        hint = LinkHint(
            from_kind="service",
            from_name="billing-api",
            to_kinds=("database",),
            match_names=("billing-db",),
            kind="depends-on",
            properties={"via": "dsn"},
        )

        # Run 1: inserts depends-on edge
        a1, u1, r1 = await reconcile_links(
            session,
            tenant_id=tenant_id,
            discovered_by="kubernetes",
            links=(hint,),
            live_node_key_to_id=key_map,
            all_node_key_to_id=key_map,
            now=now,
            audit_id=uuid.uuid4(),
        )
        await session.flush()
        assert (a1, u1, r1) == (1, 0, 0)

        # Run 2: idempotent re-run must NOT hit a unique constraint error
        a2, u2, r2 = await reconcile_links(
            session,
            tenant_id=tenant_id,
            discovered_by="kubernetes",
            links=(hint,),
            live_node_key_to_id=key_map,
            all_node_key_to_id=key_map,
            now=now,
            audit_id=uuid.uuid4(),
        )
        await session.flush()
        assert (a2, u2, r2) == (0, 0, 0)

        # Run 3: hint removed -> soft-deletes the depends-on edge, keeps stitched edge live
        a3, u3, r3 = await reconcile_links(
            session,
            tenant_id=tenant_id,
            discovered_by="kubernetes",
            links=(),
            live_node_key_to_id=key_map,
            all_node_key_to_id=key_map,
            now=now,
            audit_id=uuid.uuid4(),
        )
        await session.flush()
        assert (a3, u3, r3) == (0, 0, 1)

        dep_edge = (
            await session.execute(
                select(GraphEdge).where(
                    GraphEdge.tenant_id == tenant_id,
                    GraphEdge.kind == "depends-on",
                )
            )
        ).scalar_one()
        assert dep_edge.last_seen is None
        assert stitched_edge.last_seen is not None

        # Run 4: re-adding the hint revives the soft-deleted row without unique collision
        a4, u4, r4 = await reconcile_links(
            session,
            tenant_id=tenant_id,
            discovered_by="kubernetes",
            links=(hint,),
            live_node_key_to_id=key_map,
            all_node_key_to_id=key_map,
            now=now,
            audit_id=uuid.uuid4(),
        )
        await session.flush()
        assert (a4, u4, r4) == (0, 1, 0)
        assert dep_edge.last_seen is not None


@pytest.mark.asyncio
async def test_query_topology_edges_hides_stitched_edges_when_switch_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Turning ``TOPOLOGY_ESTATE_GRAPH`` from on back to off hides stitched edges immediately."""
    from meho_backplane.mcp.tools.topology import _query_topology_handler
    from meho_backplane.topology import query as query_mod

    tenant_id = uuid.uuid4()
    now = datetime.now(UTC)
    op = _op(tenant_id)

    maker = get_sessionmaker()
    async with maker() as session, session.begin():
        session.add(Tenant(id=tenant_id, slug=f"sw-{tenant_id.hex[:8]}", name="Switch"))
        vm = GraphNode(
            id=uuid.uuid4(),
            tenant_id=tenant_id,
            kind="vm",
            name="vm-sw-1",
            source="auto",
            properties={},
            discovered_by="vmware",
            first_seen=now,
            last_seen=now,
        )
        host = GraphNode(
            id=uuid.uuid4(),
            tenant_id=tenant_id,
            kind="host",
            name="host-sw-1",
            source="auto",
            properties={},
            discovered_by="vmware",
            first_seen=now,
            last_seen=now,
        )
        nsx_host = GraphNode(
            id=uuid.uuid4(),
            tenant_id=tenant_id,
            kind="host",
            name="nsx-host-sw-1",
            source="auto",
            properties={},
            discovered_by="nsx",
            first_seen=now,
            last_seen=now,
        )
        session.add_all([vm, host, nsx_host])
        await session.flush()
        session.add_all(
            [
                # Regular intra-target auto edge (always visible)
                GraphEdge(
                    id=uuid.uuid4(),
                    tenant_id=tenant_id,
                    from_node_id=vm.id,
                    to_node_id=host.id,
                    kind="runs-on",
                    source="auto",
                    properties={},
                    discovered_by="vmware",
                    first_seen=now,
                    last_seen=now,
                ),
                # Stitched auto edge with stitched=True
                GraphEdge(
                    id=uuid.uuid4(),
                    tenant_id=tenant_id,
                    from_node_id=host.id,
                    to_node_id=nsx_host.id,
                    kind="same-as",
                    source="auto",
                    properties={"stitched": True, "stitched_by": "fqdn"},
                    discovered_by="stitcher",
                    first_seen=now,
                    last_seen=now,
                ),
                # Curated edge (must stay visible even when switch is off)
                GraphEdge(
                    id=uuid.uuid4(),
                    tenant_id=tenant_id,
                    from_node_id=vm.id,
                    to_node_id=nsx_host.id,
                    kind="depends-on",
                    source="curated",
                    properties={"note": "operator asserted"},
                    discovered_by="operator",
                    first_seen=now,
                    last_seen=now,
                ),
            ]
        )

    # Switch ON: stitched edge is returned
    monkeypatch.setenv("TOPOLOGY_ESTATE_GRAPH", "true")
    get_settings.cache_clear()
    on_res = await _query_topology_handler(op, {"kind": "edges"})
    on_kinds = {
        (e["from_endpoint"]["name"], e["kind"], e["to_endpoint"]["name"]) for e in on_res["edges"]
    }
    assert ("host-sw-1", "same-as", "nsx-host-sw-1") in on_kinds
    assert ("vm-sw-1", "runs-on", "host-sw-1") in on_kinds
    assert ("vm-sw-1", "depends-on", "nsx-host-sw-1") in on_kinds

    # Switch OFF: stitched edge disappears immediately; normal auto & curated edges stay
    monkeypatch.setenv("TOPOLOGY_ESTATE_GRAPH", "false")
    get_settings.cache_clear()
    off_res = await _query_topology_handler(op, {"kind": "edges"})
    off_kinds = {
        (e["from_endpoint"]["name"], e["kind"], e["to_endpoint"]["name"]) for e in off_res["edges"]
    }
    assert ("host-sw-1", "same-as", "nsx-host-sw-1") not in off_kinds
    assert ("vm-sw-1", "runs-on", "host-sw-1") in off_kinds
    assert ("vm-sw-1", "depends-on", "nsx-host-sw-1") in off_kinds

    # Verify PG SQL default statements also filter stitched edges
    for sql_stmt in (
        query_mod._LIST_EDGES_SQL,
        query_mod._TRAVERSAL_SQL_REVERSE,
        query_mod._TRAVERSAL_SQL_FORWARD,
        query_mod._CLOSURE_STEP_SQL_REVERSE,
        query_mod._CLOSURE_STEP_SQL_FORWARD,
        query_mod._PATH_SQL,
    ):
        assert "same-as" in sql_stmt.text
        assert "stitch_key" in sql_stmt.text


@pytest.mark.asyncio
async def test_sensor_details_gated_and_four_hop_health_consistent_and_advisory_target_id() -> None:
    """Verify:
    * 3-node VM -> Host -> critical Datastore chain reports identical 4-hop
      propagated ``critical`` health across ``search_nodes``, ``inspect_node``,
      and ``analyze_impact``;
    * ``include_sensor_details=False`` omits per-sensor rows across ``inspect_node``,
      ``analyze_impact``, and ``build_operation_topology_advisory``, while ``True``
      exposes them;
    * ``build_operation_topology_advisory`` resolves via ``target_id`` when
      ``target_name`` is absent (and fails closed cross-tenant).
    """
    from meho_backplane.topology.advisory import build_operation_topology_advisory

    tenant_id = uuid.uuid4()
    other_tenant_id = uuid.uuid4()
    vc_id = uuid.uuid4()
    now = datetime.now(UTC)

    maker = get_sessionmaker()
    async with maker() as session, session.begin():
        session.add_all(
            [
                Tenant(id=tenant_id, slug=f"h4-{tenant_id.hex[:8]}", name="Health4"),
                Tenant(id=other_tenant_id, slug=f"h4o-{other_tenant_id.hex[:8]}", name="Other"),
            ]
        )
        session.add(
            Target(
                id=vc_id,
                tenant_id=tenant_id,
                name="vc-health-01",
                product="vmware",
                host="vc-health-01.example.test",
                port=443,
                secret_ref="vault:secret/data/vc-health-01",
                auth_model="shared_service_account",
            )
        )
        await session.flush()

        await upsert_observed_topology(
            session,
            tenant_id=tenant_id,
            target_id=vc_id,
            discovered_by="vmware",
            target_host="vc-health-01.example.test",
            audit_id=uuid.uuid4(),
            hints=TopologyHints(
                nodes=(
                    NodeHint(kind="target", name="vc-health-01"),
                    NodeHint(kind="datastore", name="ds-crit-01"),
                    NodeHint(kind="host", name="esxi-mid-01"),
                    NodeHint(kind="vm", name="app-leaf-01"),
                ),
                edges=(
                    EdgeHint(
                        from_kind="host",
                        from_name="esxi-mid-01",
                        to_kind="datastore",
                        to_name="ds-crit-01",
                        kind="mounts",
                    ),
                    EdgeHint(
                        from_kind="vm",
                        from_name="app-leaf-01",
                        to_kind="host",
                        to_name="esxi-mid-01",
                        kind="runs-on",
                    ),
                    EdgeHint(
                        from_kind="vm",
                        from_name="app-leaf-01",
                        to_kind="target",
                        to_name="vc-health-01",
                        kind="belongs-to",
                    ),
                ),
                discovered_at=now,
            ),
        )

        ds_node = (
            await session.execute(
                select(GraphNode).where(
                    GraphNode.tenant_id == tenant_id,
                    GraphNode.name == "ds-crit-01",
                )
            )
        ).scalar_one()
        session.add(
            Sensor(
                id=uuid.uuid4(),
                tenant_id=tenant_id,
                name="ds-crit-free-space",
                connector_id="vmware-rest-9.x",
                op_id="vmware.datastore.get",
                target={"id": str(vc_id), "name": "vc-health-01"},
                graph_node_id=ds_node.id,
                params={},
                assertion={"path": "$.free_pct", "op": "gt", "value": 10},
                status="active",
                cadence_kind="interval",
                interval_seconds=60,
                severity="critical",
                last_state="critical",
                last_value=3.1,
                last_evaluated_at=now,
                state_since=now,
                created_by_sub="topology-test-operator",
            )
        )

    op = _op(tenant_id)
    async with maker() as session:
        search_res = await search_nodes(session, tenant_id, q="app-leaf-01")
    assert len(search_res["nodes"]) == 1
    search_health = search_res["nodes"][0]["health"]

    inspect_res = await inspect_node(op, "app-leaf-01")
    impact_res = await analyze_impact(op, "app-leaf-01")

    # 1. Exact 4-hop propagated health consistency across search, inspect, impact
    assert search_health == inspect_res["health"] == impact_res["root"]["health"]
    assert search_health["state"] == "none"
    assert search_health["effective_state"] == "critical"
    assert search_health["propagated_state"] == "critical"
    assert search_health["propagated_from"] == ["ds-crit-01"]

    # 2. Sensor details omitted by default (include_sensor_details=False)
    assert "sensors" not in inspect_res["health"]
    assert "sensors" not in impact_res["root"]["health"]
    assert len(impact_res["unhealthy_upstream_causes"]) == 1
    assert "sensors" not in impact_res["unhealthy_upstream_causes"][0]["health"]

    ds_inspect_default = await inspect_node(op, "ds-crit-01")
    assert "sensors" not in ds_inspect_default["health"]
    assert ds_inspect_default["health"]["sensor_count"] == 1
    assert ds_inspect_default["health"]["failing_count"] == 1

    # 3. Sensor details exposed when include_sensor_details=True
    ds_inspect_admin = await inspect_node(op, "ds-crit-01", include_sensor_details=True)
    assert ds_inspect_admin["health"]["sensors"][0]["name"] == "ds-crit-free-space"
    assert ds_inspect_admin["health"]["sensors"][0]["op_id"] == "vmware.datastore.get"
    assert ds_inspect_admin["health"]["sensors"][0]["last_value"] == 3.1

    impact_admin = await analyze_impact(op, "app-leaf-01", include_sensor_details=True)
    assert (
        impact_admin["unhealthy_upstream_causes"][0]["health"]["sensors"][0]["name"]
        == "ds-crit-free-space"
    )

    # 4. Advisory resolves via target_id when target_name is None, and gates sensor rows
    adv_default = await build_operation_topology_advisory(
        tenant_id,
        target_id=vc_id,
        params={"vm": "app-leaf-01"},
        allow_param_anchor=True,
    )
    assert adv_default is not None
    assert adv_default["anchor"]["name"] == "app-leaf-01"
    assert adv_default["anchor"]["target_name"] == "vc-health-01"
    assert adv_default["anchor"]["health"] == "critical"
    assert len(adv_default["upstream_unhealthy_root_causes"]) == 1
    assert "sensors" not in adv_default["upstream_unhealthy_root_causes"][0]["health"]

    adv_admin = await build_operation_topology_advisory(
        tenant_id,
        target_id=vc_id,
        params={"vm": "app-leaf-01"},
        allow_param_anchor=True,
        include_sensor_details=True,
    )
    assert adv_admin is not None
    assert (
        adv_admin["upstream_unhealthy_root_causes"][0]["health"]["sensors"][0]["name"]
        == "ds-crit-free-space"
    )

    # Cross-tenant target_id fails closed
    cross_adv = await build_operation_topology_advisory(other_tenant_id, target_id=vc_id)
    assert cross_adv is None


@pytest.mark.asyncio
async def test_ambiguous_namespaces_resolved_by_node_uuid() -> None:
    """Two ``default`` namespaces returned by ``search_nodes`` open unambiguously via ``id``."""
    from sqlalchemy import text

    from meho_backplane.topology.resolvers import AmbiguousNodeError, NodeNotFoundError

    tenant_id = uuid.uuid4()
    other_tenant_id = uuid.uuid4()
    k8s_a_id = uuid.uuid4()
    k8s_b_id = uuid.uuid4()
    now = datetime.now(UTC)

    maker = get_sessionmaker()
    # Mirror post-cutover PG scoped uniqueness on the SQLite unit-test DB so two
    # K8s targets can each hold a ``default`` namespace in distinct source_scopes.
    async with maker() as session, session.begin():
        await session.execute(text("DROP INDEX IF EXISTS graph_node_tenant_kind_name_idx"))
        await session.execute(text("DROP INDEX IF EXISTS graph_node_tenant_scope_kind_name_idx"))
        await session.execute(
            text(
                "CREATE UNIQUE INDEX graph_node_tenant_scope_kind_name_idx "
                "ON graph_node (tenant_id, source_scope, kind, name)"
            )
        )
    try:
        async with maker() as session, session.begin():
            session.add_all(
                [
                    Tenant(id=tenant_id, slug=f"amb-{tenant_id.hex[:8]}", name="Amb"),
                    Tenant(
                        id=other_tenant_id, slug=f"ambo-{other_tenant_id.hex[:8]}", name="Other"
                    ),
                ]
            )
            session.add_all(
                [
                    Target(
                        id=k8s_a_id,
                        tenant_id=tenant_id,
                        name="k8s-cluster-a",
                        product="kubernetes",
                        host="k8s-a.example.test",
                        port=6443,
                        secret_ref="vault:secret/data/k8s-a",
                        auth_model="shared_service_account",
                    ),
                    Target(
                        id=k8s_b_id,
                        tenant_id=tenant_id,
                        name="k8s-cluster-b",
                        product="kubernetes",
                        host="k8s-b.example.test",
                        port=6443,
                        secret_ref="vault:secret/data/k8s-b",
                        auth_model="shared_service_account",
                    ),
                ]
            )
            await session.flush()

            ns_a = GraphNode(
                id=uuid.uuid4(),
                tenant_id=tenant_id,
                target_id=k8s_a_id,
                source_scope=f"target:{k8s_a_id}",
                kind="namespace",
                name="default",
                source="auto",
                properties={"cluster": "a"},
                discovered_by="kubernetes",
                first_seen=now,
                last_seen=now,
            )
            ns_b = GraphNode(
                id=uuid.uuid4(),
                tenant_id=tenant_id,
                target_id=k8s_b_id,
                source_scope=f"target:{k8s_b_id}",
                kind="namespace",
                name="default",
                source="auto",
                properties={"cluster": "b"},
                discovered_by="kubernetes",
                first_seen=now,
                last_seen=now,
            )
            session.add_all([ns_a, ns_b])

        async with maker() as session:
            found = await search_nodes(session, tenant_id, q="default", kind="namespace")
        assert found["total_matched"] == 2
        ids_by_cluster = {row["properties"]["cluster"]: row["id"] for row in found["nodes"]}
        assert set(ids_by_cluster) == {"a", "b"}

        op = _op(tenant_id)
        # Bare name is ambiguous across the two clusters
        with pytest.raises(AmbiguousNodeError):
            await inspect_node(op, "default", kind="namespace")

        # Opening via returned UUID resolves each namespace unambiguously
        insp_a = await inspect_node(op, ids_by_cluster["a"])
        assert insp_a["node"]["id"] == ids_by_cluster["a"]
        assert insp_a["node"]["properties"]["cluster"] == "a"

        imp_b = await analyze_impact(op, ids_by_cluster["b"])
        assert imp_b["root"]["id"] == ids_by_cluster["b"]
        assert imp_b["root"]["properties"]["cluster"] == "b"

        # Cross-tenant UUID lookup fails closed
        other_op = _op(other_tenant_id)
        with pytest.raises(NodeNotFoundError):
            await inspect_node(other_op, ids_by_cluster["a"])
    finally:
        async with maker() as session, session.begin():
            await session.execute(
                text("DELETE FROM graph_node WHERE tenant_id = :tid"), {"tid": tenant_id.hex}
            )
            await session.execute(
                text("DROP INDEX IF EXISTS graph_node_tenant_scope_kind_name_idx")
            )
            await session.execute(
                text(
                    "CREATE UNIQUE INDEX IF NOT EXISTS graph_node_tenant_kind_name_idx "
                    "ON graph_node (tenant_id, kind, name)"
                )
            )


@pytest.mark.asyncio
async def test_search_nodes_identity_index_lookup_and_chunking() -> None:
    """``search_nodes`` queries ``graph_node_identity`` directly and chunks ``IN`` queries."""
    from meho_backplane.topology.explore import _SQL_IN_CHUNK_SIZE, _chunked_ids

    # Verify chunking helper respects <= 500 chunk size
    many_ids = [uuid.uuid4() for _ in range(1250)]
    chunks = _chunked_ids(many_ids)
    assert all(len(c) <= _SQL_IN_CHUNK_SIZE for c in chunks)
    assert sum(len(c) for c in chunks) == 1250

    tenant_id = uuid.uuid4()
    now = datetime.now(UTC)
    maker = get_sessionmaker()
    async with maker() as session, session.begin():
        session.add(Tenant(id=tenant_id, slug=f"chk-{tenant_id.hex[:8]}", name="Chunk"))
        nodes = [
            GraphNode(
                id=uuid.uuid4(),
                tenant_id=tenant_id,
                kind="vm",
                name=f"bulk-vm-{idx:04d}",
                source="auto",
                properties={},
                discovered_by="vmware",
                first_seen=now,
                last_seen=now,
            )
            for idx in range(520)
        ]
        session.add_all(nodes)
        await session.flush()
        target_node = nodes[515]
        session.add(
            GraphNodeIdentity(
                id=uuid.uuid4(),
                tenant_id=tenant_id,
                node_id=target_node.id,
                key_type="mac",
                key_value="00:50:56:aa:bb:cc",
                last_seen=now,
            )
        )

    async with maker() as session:
        # Search using unnormalized MAC format across > 500 nodes
        res = await search_nodes(session, tenant_id, q="00-50-56-AA-BB-CC")
    assert res["total_matched"] == 1
    assert res["nodes"][0]["id"] == str(target_node.id)
    assert res["nodes"][0]["name"] == "bulk-vm-0515"
    assert res["nodes"][0]["identities"] == [{"key_type": "mac", "key_value": "00:50:56:aa:bb:cc"}]
