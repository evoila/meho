# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Stage the scope repair: ask every target again, write only a manifest (#3749).

:func:`stage_scope_repair` calls ``discover_topology`` on every live
target of every tenant, the same call a refresh makes, but it never
reconciles the answer into ``graph_node`` / ``graph_edge``. It then reads
the graph, builds the plan with
:func:`~meho_backplane.topology.scope_repair.plan.build_plan` and saves
it as one ``topology_scope_manifest`` row with the graph's
``snapshot_version``. Nothing in the graph changes.

The whole run is one transaction that holds the identity-mode row
(``FOR UPDATE``) and an exclusive lock on the graph tables. Graph
writes pause until the manifest is saved: a refresh that starts while
a target is being asked cannot add a row the plan would then set aside
as unreported. The snapshot the plan is built on is the graph the
targets were asked against.

A target that fails to answer is recorded with the exception class name
only (never the message, which may carry connection details). Such a
manifest is ``incomplete`` and the cut-over refuses it.

With ``TOPOLOGY_ESTATE_GRAPH`` off, a target whose discovery needs the
switch (Keycloak, Proxmox) is not asked. Its live stored nodes and edges
stand in for its answer, so the plan keeps them in the target's scope:
they are not set aside as not found again, and the target does not make
the cut-over refuse.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import sqlalchemy as sa
import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.connectors.resolver import resolve_connector
from meho_backplane.connectors.schemas import EdgeHint, NodeHint, TopologyHints
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import GraphEdge, GraphNode, Target
from meho_backplane.operations._handler_resolve import (
    forget_target_if_changed,
    get_or_create_connector_instance,
)
from meho_backplane.topology.identity_mode import lock_identity_mode
from meho_backplane.topology.refresh import _invoke_discover_topology, _switch_holds_discovery
from meho_backplane.topology.scope_repair.plan import (
    TargetDiscovery,
    build_plan,
    snapshot_version,
)
from meho_backplane.topology.scope_repair.store import (
    StoredManifest,
    load_graph,
    lock_graph_tables,
    save_manifest,
)

__all__ = ["SCOPE_REPAIR_SUB", "AlreadyScopedError", "stage_scope_repair"]

_log = structlog.get_logger(__name__)

#: ``operator.sub`` the repair discovers and writes audit rows as.
SCOPE_REPAIR_SUB = "system:topology-scope-repair"


class AlreadyScopedError(RuntimeError):
    """The cut-over has already run; there is nothing to stage."""


def system_operator(tenant_id: uuid.UUID) -> Operator:
    """The per-tenant identity the repair runs discovery as.

    Same shape as the topology scheduler's operator: no token is
    forwarded; the connector uses the target's own stored credentials.
    """
    return Operator(
        sub=SCOPE_REPAIR_SUB,
        name=None,
        email=None,
        raw_jwt="",
        tenant_id=tenant_id,
        tenant_role=TenantRole.OPERATOR,
        in_code_kind="system",
    )


async def _stored_hints(session: AsyncSession, target: Any) -> TopologyHints:
    """The live probe-made nodes of *target* and the edges between them, as hints.

    A shared node counts for a target when the target's own node links to
    it; a node further away counts only for the target that reported it
    last. A node two targets of one product shared carries the id of the
    last one; an edge of the product between it and this target's own
    ``target`` node proves that this target reported it too, because only
    this target writes that edge. The node ids stay in the database
    (subqueries), so a large target stays under the limit of bind
    parameters.
    """
    product = getattr(target, "product", None)
    own = sa.select(GraphNode.id).where(
        GraphNode.tenant_id == target.tenant_id,
        GraphNode.target_id == target.id,
        GraphNode.source == "auto",
        GraphNode.last_seen.is_not(None),
    )
    product_edge = (
        GraphEdge.tenant_id == target.tenant_id,
        GraphEdge.source == "auto",
        GraphEdge.last_seen.is_not(None),
        GraphEdge.discovered_by == product,
    )
    edge_filter = (
        *product_edge,
        sa.or_(GraphEdge.from_node_id.in_(own), GraphEdge.to_node_id.in_(own)),
    )
    own_target_node = own.where(GraphNode.kind == "target")
    linked_to_own_target_node = (
        *product_edge,
        sa.or_(
            GraphEdge.from_node_id.in_(own_target_node),
            GraphEdge.to_node_id.in_(own_target_node),
        ),
    )
    ends = sa.union(
        sa.select(GraphEdge.from_node_id).where(*linked_to_own_target_node),
        sa.select(GraphEdge.to_node_id).where(*linked_to_own_target_node),
    )
    nodes = (
        (
            await session.execute(
                sa.select(GraphNode).where(
                    GraphNode.tenant_id == target.tenant_id,
                    GraphNode.source == "auto",
                    GraphNode.last_seen.is_not(None),
                    sa.or_(
                        GraphNode.id.in_(own),
                        sa.and_(
                            GraphNode.id.in_(ends),
                            GraphNode.discovered_by == product,
                            GraphNode.kind != "target",
                        ),
                    ),
                )
            )
        )
        .scalars()
        .all()
    )
    by_id = {n.id: n for n in nodes}
    edges = (await session.execute(sa.select(GraphEdge).where(*edge_filter))).scalars().all()
    return TopologyHints(
        nodes=tuple(NodeHint(kind=n.kind, name=n.name) for n in nodes),
        edges=tuple(
            EdgeHint(
                from_kind=by_id[e.from_node_id].kind,
                from_name=by_id[e.from_node_id].name,
                to_kind=by_id[e.to_node_id].kind,
                to_name=by_id[e.to_node_id].name,
                kind=e.kind,
            )
            for e in edges
            if e.from_node_id in by_id and e.to_node_id in by_id
        ),
        discovered_at=datetime.now(UTC),
    )


async def _discover_one(target: Any, session: AsyncSession | None = None) -> TargetDiscovery:
    """Ask one target for its topology; record a failure instead of raising.

    With *session*, a target whose discovery the switch turns off answers
    with its stored nodes (see the module docstring).
    """
    observed_at = datetime.now(UTC)
    base = {
        "tenant_id": target.tenant_id,
        "target_id": target.id,
        "discovered_by": getattr(target, "product", "unknown"),
        "observed_at": observed_at,
    }
    try:
        connector = get_or_create_connector_instance(resolve_connector(target))
        await forget_target_if_changed(target)
        if session is not None and _switch_holds_discovery(type(connector)):
            return TargetDiscovery(**base, hints=await _stored_hints(session, target), stored=True)
        hints = await _invoke_discover_topology(
            connector, target, system_operator(target.tenant_id)
        )
    except Exception as exc:
        _log.warning(
            "topology_scope_repair_target_unavailable",
            target_id=str(target.id),
            tenant_id=str(target.tenant_id),
            error_class=type(exc).__name__,
        )
        return TargetDiscovery(**base, hints=None, failure=type(exc).__name__)
    return TargetDiscovery(**base, hints=hints)


async def stage_scope_repair(*, created_by: str = SCOPE_REPAIR_SUB) -> StoredManifest:
    """Discover every live target, plan the cut-over, save the manifest.

    Graph writes wait while this runs (see the module docstring).

    Raises:
        AlreadyScopedError: the graph is already in ``scoped`` mode.
    """
    sessionmaker = get_sessionmaker()
    async with sessionmaker() as session, session.begin():
        if await lock_identity_mode(session) == "scoped":
            raise AlreadyScopedError("the topology scope cut-over has already run")
        await lock_graph_tables(session)
        targets = list(
            (
                await session.execute(
                    sa.select(Target)
                    .where(Target.deleted_at.is_(None))
                    .order_by(Target.tenant_id, Target.id)
                )
            )
            .scalars()
            .all()
        )
        discoveries = [await _discover_one(t, session) for t in targets]
        nodes, edges = await load_graph(session)
        plan = build_plan(nodes, edges, discoveries)
        stored = await save_manifest(
            session,
            plan=plan,
            snapshot=snapshot_version(nodes, edges),
            created_by=created_by,
        )
    _log.info(
        "topology_scope_repair_staged",
        manifest_id=str(stored.id),
        status=stored.status,
        targets=len(plan.targets),
        nodes=len(plan.nodes),
        edges=len(plan.edges),
        problems=len(plan.problems),
    )
    return stored
