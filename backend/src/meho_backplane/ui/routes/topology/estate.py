# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``GET /ui/topology/estate`` -- the whole estate as cards, one per target.

The server puts every card and every link into the page as plain, escaped
HTML, so the page is complete without a script. ``topology-estate.js`` then
places the cards with the elkjs worker and draws the lines as SVG.

The page only puts together what three services say:

* :mod:`~meho_backplane.topology.overview` -- the targets the caller may see,
  the exact counts and the links between targets;
* :mod:`~meho_backplane.topology.estate_status` -- health and last discovery;
* :mod:`~meho_backplane.topology.drift` -- what changed in the last day.

``?drift=`` in the address marks what changed since another time. The page itself
does not read it: ``topology-estate-drift.js`` gets the marks from
:mod:`~meho_backplane.ui.routes.topology.estate_drift`.

The page also holds the structure mark of what it shows
(:mod:`~meho_backplane.topology.structure`). ``topology-estate-live.js`` asks
``/ui/topology/api/status`` for the health again and again, and compares the mark.

Only the overview knows what the caller may see. So the other two are asked
about, or read for, the targets on the page only, and no total of theirs is
shown.

When the database cannot answer, the page says so with status 503. It never
shows zero counts.
"""

from __future__ import annotations

import uuid
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Annotated, Final

import sqlalchemy as sa
import structlog
from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import GraphNode
from meho_backplane.no_store import set_no_store
from meho_backplane.targets.caller_view import NoTargetViewError
from meho_backplane.topology.drift import DriftReport, compute_drift
from meho_backplane.topology.estate_status import (
    DiscoveryStatus,
    GroupStatus,
    HealthCounts,
    read_topology_status,
)
from meho_backplane.topology.expand import GroupId
from meho_backplane.topology.focus import DEFAULT_FOCUS_HOPS, MAX_FOCUS_HOPS
from meho_backplane.topology.focus_path import DEFAULT_PATH_HOPS, MAX_PATH_HOPS
from meho_backplane.topology.grouping import live_node_conditions
from meho_backplane.topology.overview import (
    GROUPS_CURSOR_PATTERN,
    UNASSIGNED,
    OverviewGroup,
    OverviewLink,
)
from meho_backplane.topology.structure import Estate, read_estate
from meho_backplane.topology.visibility import read_node_visibility
from meho_backplane.ui.auth.middleware import UISessionContext, require_ui_operator
from meho_backplane.ui.csrf import mint_csrf_token, set_csrf_cookie
from meho_backplane.ui.references import humanize_relative
from meho_backplane.ui.roles import lift_ui_operator
from meho_backplane.ui.routes.topology.drift import DRIFT_PRESET_LABELS
from meho_backplane.ui.templating import get_templates

__all__ = ["build_estate_router"]

_log = structlog.get_logger(__name__)

#: The cards count the changes of this time.
_DRIFT_WINDOW: Final = timedelta(hours=24)

#: The page asks for the health of what it shows this often.
_CHECK_SECONDS: Final = 30

#: The lists of steps on the page: id, words, choices and the normal choice. The
#: focus route refuses more steps than these.
_FOCUS_STEPS: Final = (
    ("hops", "Steps away", tuple(range(1, MAX_FOCUS_HOPS + 1)), DEFAULT_FOCUS_HOPS),
    ("path", "Longest path", tuple(range(4, MAX_PATH_HOPS + 1, 4)), DEFAULT_PATH_HOPS),
)

#: Icon per product. Any other product gets the plug. The product name is
#: always on the card too, so the icon carries no meaning of its own.
_PRODUCT_ICONS: Final[Mapping[str, str]] = {
    **dict.fromkeys(("vmware", "vsphere", "vcenter", "proxmox", "hyperv"), "server"),
    **dict.fromkeys(("linux", "winsrv", "wsfc", "hetzner"), "server"),
    **dict.fromkeys(("k8s", "rke2", "harbor", "argocd"), "package"),
    **dict.fromkeys(("azure", "gcloud"), "cloud"),
    **dict.fromkeys(("postgres", "mongodb", "mssql", "rabbitmq"), "database"),
    **dict.fromkeys(("bind9", "windns", "pfsense", "phpipam"), "network"),
    **dict.fromkeys(("keycloak", "vault", "freeipa", "entra", "msad"), "key-round"),
    **dict.fromkeys(("prometheus", "loki", "tempo"), "activity"),
}

#: Words for the relation classes of a link.
_RELATION_WORDS: Final[Mapping[str, str]] = {
    "containment": "part of",
    "placement": "runs on",
    "dependency": "depends on",
    "unknown": "other",
}

#: Module-level :class:`fastapi.Depends` closure -- ruff B008 guard.
_require_ui_operator_dep = Depends(require_ui_operator)


@dataclass(frozen=True, slots=True)
class _Pill:
    """A few words on a card. ``state`` picks the colour, never the meaning."""

    state: str
    text: str


@dataclass(frozen=True, slots=True)
class _Card:
    id: str
    #: The target's own node, for its details. ``None``: it has no node.
    node_id: str | None
    name: str
    product: str
    icon: str
    removed: bool
    node_count: int
    asset_count: int
    #: The worst thing the nodes' own sensors say: colours the edge of the card.
    worst: str
    #: What the nodes' own sensors say.
    direct: list[_Pill]
    #: Failures that only reach a node from something it depends on.
    propagated: list[_Pill]
    freshness: _Pill
    freshness_at: datetime | None
    drift: _Pill


@dataclass(frozen=True, slots=True)
class _LinkPill:
    a: str
    b: str
    a_name: str
    b_name: str
    count: int
    detail: str


@dataclass(frozen=True, slots=True)
class _Page:
    """Everything the template shows."""

    as_of: datetime
    targets: int
    nodes: int
    assets: int
    cards: list[_Card]
    links: list[_LinkPill]
    #: More links exist between the cards than the page holds.
    links_cut: bool
    #: Some targets are on another page, and links to them are not drawn.
    paged: bool
    total_groups: int
    next_cursor: str | None
    #: Another mark later means that this page is out of date.
    structure: str


@dataclass(slots=True)
class _Drift:
    """Changed nodes per card."""

    complete: bool
    by_group: dict[str, Counter[str]] = field(default_factory=lambda: defaultdict(Counter))


def _worst(health: HealthCounts | None) -> str:
    if health is None:
        return "unknown"
    for state in ("critical", "warning", "unknown", "healthy"):
        if getattr(health, state):
            return state
    return "unmonitored"


def _direct_pills(health: HealthCounts | None) -> list[_Pill]:
    if health is None:
        return [_Pill("unknown", "Health not known")]
    words = {
        "critical": f"{health.critical:,} critical",
        "warning": f"{health.warning:,} warning",
        "unknown": f"{health.unknown:,} unknown",
        "healthy": f"{health.healthy:,} healthy",
        "unmonitored": f"{health.unmonitored:,} without a sensor",
    }
    return [_Pill(state, text) for state, text in words.items() if getattr(health, state)]


def _propagated_pills(health: HealthCounts | None) -> list[_Pill]:
    if health is None:
        return []
    return [
        _Pill(state, f"{count:,} affected by a {word}")
        for state, count, word in (
            ("critical", health.impacted_critical, "critical node"),
            ("warning", health.impacted_warning, "warning"),
        )
        if count
    ]


def _freshness_pill(
    discovery: DiscoveryStatus | None, health: HealthCounts | None, now: datetime
) -> _Pill:
    if discovery is None:
        return _Pill("unknown", "Last read not known")
    at = discovery.last_success_at
    ago = humanize_relative(at, now=now) if at is not None else ""
    pill = {
        "fresh": _Pill("healthy", f"Read {ago}"),
        "stale": _Pill("warning", f"Stale: last read {ago}"),
        "never": _Pill("warning", "Never read"),
        "skipped": _Pill("unmonitored", "Not read for the map"),
        "removed": _Pill("unmonitored", "Not read any more"),
        "not_applicable": _Pill("unmonitored", "No target to read"),
    }[discovery.state]
    if health is not None and health.old_observations:
        return _Pill("warning", f"{pill.text}, {health.old_observations:,} nodes not seen lately")
    return pill


def _drift_pill(changes: Counter[str], *, complete: bool) -> _Pill:
    total = changes.total()
    if not total:
        if complete:
            return _Pill("unmonitored", "No change in 24 h")
        return _Pill("unknown", "Changes in 24 h not known")
    parts = ", ".join(
        f"{changes[kind]:,} {word}"
        for kind, word in (("created", "new"), ("updated", "changed"), ("removed", "gone"))
        if changes[kind]
    )
    at_least = "" if complete else "At least "
    return _Pill("drift", f"{at_least}{parts} in 24 h")


def _count_drift(report: DriftReport, groups: Sequence[OverviewGroup]) -> _Drift:
    """Changed nodes per group on the page. A change elsewhere is not counted."""
    shown = {str(group.id) for group in groups}
    drift = _Drift(complete=report.window_state == "complete")
    for node in report.nodes:
        group = UNASSIGNED if node.target_id is None else str(node.target_id)
        if group in shown:
            drift.by_group[group][node.change_kind] += 1
    return drift


def _card(
    group: OverviewGroup,
    status: GroupStatus | None,
    drift: _Drift,
    node_id: uuid.UUID | None,
    now: datetime,
) -> _Card:
    health = status.health if status is not None else None
    discovery = status.discovery if status is not None else None
    key = str(group.id)
    return _Card(
        id=key,
        node_id=str(node_id) if node_id is not None else None,
        name=group.name,
        product=group.product or "No target",
        icon=_PRODUCT_ICONS.get(group.product or "", "plug"),
        removed=group.removed,
        node_count=group.node_count,
        asset_count=group.asset_count,
        worst=_worst(health),
        direct=_direct_pills(health),
        propagated=_propagated_pills(health),
        freshness=_freshness_pill(discovery, health, now),
        freshness_at=discovery.last_success_at if discovery is not None else None,
        drift=_drift_pill(drift.by_group[key], complete=drift.complete),
    )


def _link_pill(link: OverviewLink, names: Mapping[str, str]) -> _LinkPill:
    parts = [
        f"{relation.a_to_b + relation.b_to_a:,} {_RELATION_WORDS[relation.relation_class]}"
        for relation in link.relations
    ]
    if link.same_asset_count:
        parts.append(f"{link.same_asset_count:,} same asset")
    a, b = str(link.a), str(link.b)
    return _LinkPill(
        a=a, b=b, a_name=names[a], b_name=names[b], count=link.link_count, detail=", ".join(parts)
    )


def _page(
    estate: Estate,
    statuses: Sequence[GroupStatus],
    report: DriftReport,
    own_nodes: Mapping[GroupId, uuid.UUID],
    *,
    cursor: str | None,
) -> _Page:
    overview = estate.overview
    groups = overview.groups.items
    by_id = {status.id: status for status in statuses}
    drift = _count_drift(report, groups)
    cards = [
        _card(group, by_id.get(group.id), drift, own_nodes.get(group.id), overview.as_of)
        for group in groups
    ]
    names = {card.id: card.name for card in cards}
    return _Page(
        as_of=overview.as_of,
        targets=overview.totals.targets,
        nodes=overview.totals.nodes,
        assets=overview.totals.assets,
        cards=sorted(cards, key=lambda card: (card.name.casefold(), card.id)),
        links=[
            _link_pill(link, names)
            for link in overview.links.items
            if str(link.a) in names and str(link.b) in names
        ],
        links_cut=not overview.links.complete,
        paged=cursor is not None or not overview.groups.complete,
        total_groups=overview.groups.total_count,
        next_cursor=overview.groups.next_cursor,
        structure=estate.structure,
    )


async def _read_page(session_ctx: UISessionContext, cursor: str | None) -> _Page:
    # The full login: a service login may have a read scope.
    operator = await lift_ui_operator(session_ctx)
    estate = await read_estate(operator, cursor=cursor)
    overview = estate.overview
    status = await read_topology_status(
        session_ctx.tenant_id,
        visibility=await read_node_visibility(operator),
        group_ids=[group.id for group in overview.groups.items],
        now=overview.as_of,
    )
    async with get_sessionmaker()() as session:
        report = await compute_drift(
            session,
            tenant_id=session_ctx.tenant_id,
            since=overview.as_of - _DRIFT_WINDOW,
            now=overview.as_of,
        )
        own_nodes = await _load_own_nodes(session, session_ctx.tenant_id, overview.groups.items)
    return _page(estate, status.groups, report, own_nodes, cursor=cursor)


async def _load_own_nodes(
    session: AsyncSession, tenant_id: uuid.UUID, groups: Sequence[OverviewGroup]
) -> dict[GroupId, uuid.UUID]:
    """The node that stands for each target, where the graph has one.

    A target that got a new name can have an old node too. The one with the
    name it has now counts, else the one seen last.
    """
    names = {group.id: group.name for group in groups if isinstance(group.id, uuid.UUID)}
    rows = await session.execute(
        sa.select(GraphNode.id, GraphNode.name, GraphNode.target_id)
        .where(
            *live_node_conditions(tenant_id),
            GraphNode.kind == "target",
            GraphNode.target_id.in_(names),
        )
        .order_by(GraphNode.last_seen, GraphNode.id)
    )
    found: dict[GroupId, uuid.UUID] = {}
    for node_id, _, target_id in sorted(rows, key=lambda row: names[row.target_id] == row.name):
        found[target_id] = node_id
    return found


def build_estate_router() -> APIRouter:
    """Construct the router with the one estate page."""
    router = APIRouter(tags=["ui-topology"])

    async def _handler(
        request: Request,
        cursor: Annotated[
            str | None,
            Query(pattern=GROUPS_CURSOR_PATTERN, description="The last target of the page before."),
        ] = None,
        session_ctx: UISessionContext = _require_ui_operator_dep,
    ) -> HTMLResponse:
        """Every target as a card, with its counts, health, last read and links."""
        page: _Page | None = None
        try:
            page = await _read_page(session_ctx, cursor)
        except (NoTargetViewError, SQLAlchemyError, OSError) as exc:
            _log.warning(
                "ui_topology_estate_unavailable",
                tenant_id=str(session_ctx.tenant_id),
                error_class=type(exc).__name__,
            )
        csrf_token = mint_csrf_token(str(session_ctx.session_id))
        response = get_templates().TemplateResponse(
            request,
            "topology/estate.html",
            {
                "page_title": "Topology",
                "active_surface": "topology",
                "csrf_token": csrf_token,
                "page": page,
                "check_seconds": _CHECK_SECONDS,
                "focus_steps": _FOCUS_STEPS,
                "drift_presets": DRIFT_PRESET_LABELS,
            },
            status_code=200 if page is not None else 503,
        )
        set_csrf_cookie(response, csrf_token)
        set_no_store(response)
        return response

    router.add_api_route(
        "/ui/topology/estate",
        _handler,
        methods=["GET"],
        name="ui_topology_estate",
        response_class=HTMLResponse,
        responses={
            503: {
                "description": "The database cannot answer. The page says so and shows no count.",
                "content": {"text/html": {}},
            }
        },
    )
    return router
