# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Fail-open topology blast-radius advisories for operation previews and approvals.

Given a ``(tenant_id, target_name, params)`` triple from ``preview_operation``
or an Approval Review modal, resolves the most specific tracked topology node
(first checking common resource parameter keys like ``vm``, ``host``,
``datastore``, ``node``, ``cluster``, ``gateway``, ``ip``, ``fqdn``; then
falling back to the target root node) and runs :func:`analyze_impact`.

Strictly fail-open: any DB or lookup error logs at debug level and returns
``None`` so a topology issue never blocks an operation preview or approval.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable, Mapping
from typing import Any
from urllib.parse import quote

import structlog
from sqlalchemy import select

from meho_backplane.connectors._shared.system_operator import synthesise_system_operator
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import Target
from meho_backplane.topology.explore import analyze_impact
from meho_backplane.topology.resolvers import AmbiguousNodeError, NodeNotFoundError

__all__ = ["build_operation_topology_advisory"]

_log = structlog.get_logger(__name__)

#: Ordered parameter keys inspected to find a specific resource anchor before
#: falling back to the target's root topology node.
_PARAM_ANCHOR_KEYS: tuple[str, ...] = (
    "vm",
    "vm_name",
    "vm_id",
    "host",
    "host_name",
    "datastore",
    "datastore_name",
    "cluster",
    "cluster_name",
    "node",
    "node_name",
    "gateway",
    "segment",
    "pool",
    "virtual_service",
    "virtualservice",
    "domain",
    "server",
    "hostname",
    "fqdn",
    "ip",
    "name",
)


def _candidate_anchors(
    target_name: str | None,
    params: Mapping[str, Any] | None,
) -> list[tuple[str, str | None]]:
    """Return ordered ``(anchor_query, optional_node_kind)`` candidates."""
    candidates: list[tuple[str, str | None]] = []
    seen: set[tuple[str, str | None]] = set()
    if isinstance(params, Mapping):
        for key in _PARAM_ANCHOR_KEYS:
            val = params.get(key)
            if isinstance(val, str) and val.strip():
                cand = (val.strip(), None)
                if cand not in seen:
                    seen.add(cand)
                    candidates.append(cand)
    if isinstance(target_name, str) and target_name.strip():
        t_cand = (target_name.strip(), "target")
        if t_cand not in seen:
            seen.add(t_cand)
            candidates.append(t_cand)
    return candidates


def _count(n: int, noun: str) -> str:
    """``n`` and *noun*, with the plural ``s`` when *n* is not one."""
    return f"{n} {noun}" if n == 1 else f"{n} {noun}s"


def _format_summary(
    *,
    anchor_name: str,
    dependent_count: int,
    by_kind: Mapping[str, int],
    high_risk: list[str],
    high_risk_count: int,
    unhealthy_upstream_count: int,
    depth: int,
    depth_limit_reached: bool,
) -> str:
    if dependent_count == 0 and not depth_limit_reached:
        base = f"{anchor_name} has no tracked downstream dependents"
    else:
        breakdown = ", ".join(
            f"{cnt} {kind}" for kind, cnt in sorted(by_kind.items(), key=lambda kv: (-kv[1], kv[0]))
        )
        base = f"Affects {dependent_count} downstream asset(s) ({breakdown})"
        if depth_limit_reached:
            base = (
                f"Affects {dependent_count} downstream asset(s) up to {depth} hops "
                f"({breakdown}); more lie past {depth} hops"
            )
    notes: list[str] = []
    if high_risk_count:
        examples = ", ".join(high_risk[:3])
        notes.append(f"{_count(high_risk_count, 'high-risk dependent')} ({examples})")
    if unhealthy_upstream_count:
        notes.append(_count(unhealthy_upstream_count, "unhealthy upstream node"))
    if notes:
        return f"{base}; {'; '.join(notes)}."
    return f"{base}."


def _advisory_from_impact(
    result: Mapping[str, Any], query: str, target_name: str
) -> dict[str, Any]:
    """The compact advisory of one :func:`analyze_impact` *result*."""
    root = result.get("root") or {}
    anchor_name = str(root.get("name") or query)
    anchor_kind = root.get("kind")
    dep_count = int(result.get("blast_radius_count") or 0)
    by_kind = dict(result.get("by_kind") or {})
    high_risk = [str(item) for item in (result.get("high_risk_impacted") or [])]
    unhealthy_up = list(result.get("unhealthy_upstream_causes") or [])
    # The lists are cut to examples; the totals come from the walk itself.
    high_risk_count = int(result.get("high_risk_impacted_count") or len(high_risk))
    unhealthy_up_count = int(result.get("unhealthy_upstream_count") or len(unhealthy_up))
    depth = int(result.get("depth") or 0)
    depth_limit_reached = bool(result.get("depth_limit_reached"))
    topo_url = f"/ui/topology?view=graph&from={quote(anchor_name, safe='')}"
    if isinstance(anchor_kind, str) and anchor_kind:
        topo_url += f"&from_kind={quote(anchor_kind, safe='')}"
    return {
        "anchor": {
            "name": anchor_name,
            "kind": anchor_kind,
            "target_name": target_name,
            "health": (root.get("health") or {}).get("effective_state", "none"),
        },
        "dependent_count": dep_count,
        "dependent_count_complete": not depth_limit_reached,
        "depth": depth,
        "dependents_by_kind": by_kind,
        "high_risk_dependents": high_risk[:10],
        "upstream_unhealthy_root_causes": unhealthy_up[:5],
        "summary": _format_summary(
            anchor_name=anchor_name,
            dependent_count=dep_count,
            by_kind=by_kind,
            high_risk=high_risk,
            high_risk_count=high_risk_count,
            unhealthy_upstream_count=unhealthy_up_count,
            depth=depth,
            depth_limit_reached=depth_limit_reached,
        ),
        "topology_url": topo_url,
    }


async def build_operation_topology_advisory(
    tenant_id: uuid.UUID,
    *,
    target_id: uuid.UUID | None = None,
    target_name: str | None = None,
    params: Mapping[str, Any] | None = None,
    allow_param_anchor: bool = False,
    may_read_targets: Callable[[set[uuid.UUID | None]], Awaitable[bool]] | None = None,
) -> dict[str, Any] | None:
    """Compute a compact, target-scoped topology blast-radius advisory, or ``None``.

    Every lookup is strictly scoped to the resolved :class:`Target` row (by
    *target_id* when provided, otherwise by *target_name*) so a same-named asset
    on another target or tenant can never be shown.
    When *allow_param_anchor* is ``False`` (the default, used by the Approval
    Review modal), operation *params* are never inspected so an agent cannot
    steer the approver's blast-radius banner by choosing parameter values.
    Health carries counts and states only, never sensor rows. When another
    dependent lies past the walk's depth, ``dependent_count_complete`` is
    ``False`` and the summary says the count is up to that depth.
    With *may_read_targets*, there is no advisory when the walk reads a node
    the caller may not read: a node of such a target, or a node with no
    target (``None``) that the caller may not read.
    """
    clean_target_name = (
        target_name.strip() if isinstance(target_name, str) and target_name.strip() else None
    )
    if target_id is None and clean_target_name is None:
        return None
    try:
        async with get_sessionmaker()() as session:
            if target_id is not None:
                target_stmt = select(Target.id, Target.name).where(
                    Target.tenant_id == tenant_id,
                    Target.id == target_id,
                    Target.deleted_at.is_(None),
                )
            else:
                target_stmt = select(Target.id, Target.name).where(
                    Target.tenant_id == tenant_id,
                    Target.name == clean_target_name,
                    Target.deleted_at.is_(None),
                )
            target_row = (await session.execute(target_stmt)).one_or_none()
        if target_row is None:
            return None
        resolved_target_id, resolved_target_name = target_row

        candidates = (
            _candidate_anchors(resolved_target_name, params)
            if allow_param_anchor
            else [(resolved_target_name, "target")]
        )
        if not candidates:
            return None

        advisory_op = synthesise_system_operator().model_copy(update={"tenant_id": tenant_id})
        for query, kind in candidates:
            try:
                result = await analyze_impact(
                    advisory_op,
                    query,
                    kind=kind,
                    target_id=resolved_target_id,
                    include_walk_targets=may_read_targets is not None,
                )
            except (NodeNotFoundError, AmbiguousNodeError):
                continue
            if may_read_targets is not None and not await may_read_targets(
                result.pop("walk_target_ids")
            ):
                return None
            return _advisory_from_impact(result, query, resolved_target_name)
    except Exception as exc:  # pragma: no cover - fail-open safety net
        _log.debug(
            "topology_advisory_skipped",
            tenant_id=str(tenant_id),
            target=target_name,
            target_id=str(target_id) if target_id is not None else None,
            error=str(exc),
        )
    return None
