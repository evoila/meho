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
    # Inspect by IP or name
    inspected = await inspect_node(op, "ds-nvme-01 (datastore-10)")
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
