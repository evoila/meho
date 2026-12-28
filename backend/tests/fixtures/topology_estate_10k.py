# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A made-up estate of 10,000 topology nodes and 30,000 edges.

:mod:`tests.fixtures.topology_10k_nodes` builds regular shapes for timing.
This module builds one that looks like a real estate, with the awkward
parts a topology page must survive. Each part has its own name prefix, so
a test can open it alone with ``?q=<prefix>``:

* ``dense-`` -- one cluster per target where every node links to every
  other node.
* ``default``, ``web-01``, ... -- the same kind and name on every target.
* ``orphan-`` -- the target that reported the node was removed.
* ``stranded-`` -- the host the node runs on is gone (soft-deleted).
* the last two targets have assets but no ``target`` node.
* ``curated-`` -- added by a person, on no target. Some have a kind that
  MEHO does not know.
* ``cycle-`` -- a node that links to itself, a pair and a ring of eight.

Sensors in all five states sit on every 25th node; the rest have none.

:func:`build_estate` is a pure function: the same tenant id always gives
the same rows, ids included. Two tenants get the same names with
different ids, so a test can prove that a page shows only its own tenant.
"""

from __future__ import annotations

import itertools
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import insert, text
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.db.models import GraphEdge, GraphNode, Sensor, Target, Tenant

__all__ = [
    "DENSE_SIZE",
    "EDGE_COUNT",
    "NODE_COUNT",
    "SAME_NAME_ASSETS",
    "SENSOR_STATES",
    "TARGET_COUNT",
    "Estate",
    "build_estate",
    "seed_estate",
    "use_scoped_identity",
]

NODE_COUNT = 10_000
EDGE_COUNT = 30_000
TARGET_COUNT = 12
#: Targets that report assets but have no ``target`` node of their own.
TARGETS_WITHOUT_NODE = 2
#: Nodes in each target's dense cluster.
DENSE_SIZE = 20
#: ``(kind, name)`` of the assets that every target has.
SAME_NAME_ASSETS = (
    ("namespace", "default"),
    ("namespace", "kube-system"),
    ("pod", "coredns-0"),
    ("pod", "coredns-1"),
    ("service", "ingress"),
    ("vm", "web-01"),
    ("vm", "web-02"),
)
SENSOR_STATES = ("critical", "degraded", "ok", "unknown", "skip")

_HOSTS = 8
_STORES = 4
_SENSOR_EVERY = 25
_SEEN = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)

Row = dict[str, Any]


@dataclass
class Estate:
    """The rows of one tenant's estate, ready for a bulk insert."""

    tenant_id: uuid.UUID
    targets: list[Row] = field(default_factory=list)
    nodes: list[Row] = field(default_factory=list)
    edges: list[Row] = field(default_factory=list)
    sensors: list[Row] = field(default_factory=list)
    _edge_keys: set[tuple[uuid.UUID, uuid.UUID, str]] = field(default_factory=set)

    def make_id(self, *parts: object) -> uuid.UUID:
        """The fixed id for *parts*; another tenant gets another id."""
        return uuid.uuid5(self.tenant_id, "/".join(map(str, parts)))

    def named(self, prefix: str) -> list[Row]:
        """The nodes whose name starts with *prefix*."""
        return [node for node in self.nodes if node["name"].startswith(prefix)]

    def add_node(
        self,
        kind: str,
        name: str,
        *,
        target: uuid.UUID | None = None,
        scope: str | None = None,
        source: str = "auto",
        live: bool = True,
    ) -> uuid.UUID:
        scope = scope or (f"target:{target}" if target else "global")
        node_id = self.make_id("node", scope, kind, name)
        self.nodes.append(
            {
                "id": node_id,
                "tenant_id": self.tenant_id,
                "kind": kind,
                "name": name,
                "target_id": target,
                "source": source,
                "source_scope": scope,
                "properties": {},
                "discovered_by": "test" if source == "auto" else "test-person",
                "first_seen": _SEEN,
                "last_seen": _SEEN if live else None,
            }
        )
        return node_id

    def add_edge(
        self, start: uuid.UUID, end: uuid.UUID, kind: str, *, discovered_by: str = "test"
    ) -> None:
        if (start, end, kind) in self._edge_keys:
            return
        self._edge_keys.add((start, end, kind))
        self.edges.append(
            {
                "id": self.make_id("edge", start, end, kind),
                "tenant_id": self.tenant_id,
                "from_node_id": start,
                "to_node_id": end,
                "kind": kind,
                "source": "auto",
                "properties": {},
                "discovered_by": discovered_by,
                "first_seen": _SEEN,
                "last_seen": _SEEN,
            }
        )


@dataclass
class _Site:
    """One target and the shared assets its virtual machines hang on."""

    number: int
    target_id: uuid.UUID
    hosts: list[uuid.UUID]
    stores: list[uuid.UUID]
    networks: list[uuid.UUID]
    vms: list[uuid.UUID] = field(default_factory=list)


def _add_site(estate: Estate, number: int) -> _Site:
    name = f"site-{number:02}"
    target = estate.make_id("target", name)
    estate.targets.append(
        {
            "id": target,
            "tenant_id": estate.tenant_id,
            "name": name,
            "product": "vmware",
            "host": f"{name}.example.test",
        }
    )
    cluster = estate.add_node("cluster", f"cluster-{number:02}", target=target)
    if number <= TARGET_COUNT - TARGETS_WITHOUT_NODE:
        node = estate.add_node("target", name, target=target, scope="global")
        estate.add_edge(cluster, node, "belongs-to")

    def shared(kind: str, count: int) -> list[uuid.UUID]:
        ids = [
            estate.add_node(kind, f"{kind}-{number:02}-{i}", target=target) for i in range(count)
        ]
        for node_id in ids:
            estate.add_edge(node_id, cluster, "belongs-to")
        return ids

    site = _Site(
        number, target, shared("host", _HOSTS), shared("datastore", _STORES), shared("network", 4)
    )
    for kind, asset in SAME_NAME_ASSETS:
        node_id = estate.add_node(kind, asset, target=target)
        estate.add_edge(node_id, cluster, "belongs-to")

    dense = [
        estate.add_node("pod", f"dense-{number:02}-{i:02}", target=target)
        for i in range(DENSE_SIZE)
    ]
    for start, end in itertools.combinations(dense, 2):
        estate.add_edge(start, end, "routes-via")

    gone = estate.add_node("host", f"retired-host-{number:02}", target=target, live=False)
    for i in range(5):
        vm = estate.add_node("vm", f"stranded-{number:02}-{i}", target=target)
        estate.add_edge(vm, gone, "runs-on")
    return site


def _add_unassigned(estate: Estate, sites: list[_Site]) -> None:
    for i in range(200):
        kind = ("service", "principal", "power-feed")[i % 3]
        node_id = estate.add_node(kind, f"curated-{i:03}", source="curated")
        estate.add_edge(node_id, sites[i % len(sites)].hosts[0], "depends-on")
    for i in range(60):
        removed = estate.make_id("removed-target", i % 4)
        estate.add_node("vm", f"orphan-{i:03}", scope=f"target:{removed}")


def _add_cycles(estate: Estate, site: _Site) -> None:
    for label, size in (("self", 1), ("pair", 2), ("ring", 8)):
        ids = [
            estate.add_node("service", f"cycle-{label}-{i}", target=site.target_id)
            for i in range(size)
        ]
        for i, node_id in enumerate(ids):
            estate.add_edge(node_id, ids[(i + 1) % size], "depends-on")


def _add_vms(estate: Estate, sites: list[_Site]) -> None:
    for i in range(NODE_COUNT - len(estate.nodes)):
        site = sites[i % len(sites)]
        n = len(site.vms)
        vm = estate.add_node("vm", f"vm-{site.number:02}-{n:04}", target=site.target_id)
        site.vms.append(vm)
        estate.add_edge(vm, site.hosts[n % _HOSTS], "runs-on")
        estate.add_edge(vm, site.stores[n % _STORES], "mounts")
        if n % 2 == 0:
            estate.add_edge(vm, site.networks[n % 4], "belongs-to")
    # A nested host: the machine on one target is a host on the next one.
    for site, after in itertools.pairwise(sites):
        for vm, host in zip(site.vms, after.hosts, strict=False):
            estate.add_edge(vm, host, "same-as", discovered_by="stitcher")
    # Links between machines of one target, until the edge count is reached.
    for step in itertools.count(1):
        for site in sites:
            for n, vm in enumerate(site.vms):
                if len(estate.edges) == EDGE_COUNT:
                    return
                estate.add_edge(vm, site.vms[(n + step * 7) % len(site.vms)], "replicates-to")


def _add_sensors(estate: Estate) -> None:
    for i, node in enumerate(estate.nodes[::_SENSOR_EVERY]):
        state = SENSOR_STATES[i % len(SENSOR_STATES)]
        estate.sensors.append(
            {
                "id": estate.make_id("sensor", node["id"]),
                "tenant_id": estate.tenant_id,
                "name": f"sensor-{i:03}",
                "connector_id": "vmware-rest-9.x",
                "op_id": "vmware.host.get",
                "target": {},
                "graph_node_id": node["id"],
                "params": {},
                "assertion": {"path": "$.status", "op": "eq", "value": "green"},
                "status": "active",
                "cadence_kind": "interval",
                "interval_seconds": 60,
                "severity": "critical",
                "last_state": state,
                "last_value": state,
                "last_evaluated_at": _SEEN,
                "state_since": _SEEN,
                "created_by_sub": "test-person",
            }
        )


def build_estate(tenant_id: uuid.UUID) -> Estate:
    """Build the estate of *tenant_id* in memory."""
    estate = Estate(tenant_id)
    sites = [_add_site(estate, number) for number in range(1, TARGET_COUNT + 1)]
    _add_unassigned(estate, sites)
    _add_cycles(estate, sites[0])
    _add_vms(estate, sites)
    _add_sensors(estate)
    return estate


async def use_scoped_identity(session: AsyncSession) -> None:
    """Put the test database in the state after the topology scope cut-over.

    Only then may two targets each have a node with the same kind and name.
    The old unique key does not come back: use this on a test's own database.
    """
    await session.execute(text("DROP INDEX graph_node_tenant_kind_name_idx"))
    await session.execute(text("DROP INDEX graph_node_tenant_scope_kind_name_idx"))
    await session.execute(
        text(
            "CREATE UNIQUE INDEX graph_node_tenant_scope_kind_name_idx "
            "ON graph_node (tenant_id, source_scope, kind, name)"
        )
    )
    await session.execute(text("UPDATE topology_identity_state SET mode = 'scoped' WHERE id = 1"))


async def seed_estate(session: AsyncSession, estate: Estate) -> None:
    """Insert *estate* and its tenant row. Call :func:`use_scoped_identity` first."""
    slug = f"estate-{estate.tenant_id.hex[:8]}"
    session.add(Tenant(id=estate.tenant_id, slug=slug, name=slug))
    await session.flush()
    for model, rows in (
        (Target, estate.targets),
        (GraphNode, estate.nodes),
        (GraphEdge, estate.edges),
        (Sensor, estate.sensors),
    ):
        if rows:
            await session.execute(insert(model), rows)
