# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Topology UI routes: tabular view + Cytoscape graph + node detail drawer.

Initiative #342 (G10.5 Topology UI). Task #880 (G10.5-T1) shipped the
tabular surface + drawer; Task #881 (G10.5-T2) layered the Cytoscape.js
graph view on the same ``/ui/topology`` path via the ``?view=graph``
branch. T3 (#882) adds dependents / path query overlays on top of the
graph.

Module layout:

* :mod:`~meho_backplane.ui.routes.topology.table` -- the
  ``GET /ui/topology`` route. One handler serves three response
  shapes: the full tabular page (browser nav, ``view=table``), the
  ``_table_rows.html`` HTMX fragment (sort / filter swap), and the
  Cytoscape graph full page (``view=graph``). The graph branch
  delegates to ``graph.render_graph``.
* :mod:`~meho_backplane.ui.routes.topology.graph` -- the
  ``?view=graph`` render. Pulls nodes via the substrate
  :func:`list_nodes` (capped at 500 per Initiative #342 work item
  #6) and edges via a local SQLite-portable ORM query, then emits
  the Cytoscape elements as a ``<script type="application/json">``
  data island the ``topology-graph.js`` Alpine controller reads on
  init.
* :mod:`~meho_backplane.ui.routes.topology.detail` -- the
  ``GET /ui/topology/node/{node_id}`` route. Renders the side-drawer
  fragment shared by both the table view (HTMX row "View" button)
  and the graph view (HTMX node-tap handler) with node properties,
  incoming/outgoing edges, recent audit operations on the node's
  target (when one is attached), and a "show dependents" link.
* :mod:`~meho_backplane.ui.routes.topology.edges` -- the curated-edge
  **write** routes (``GET /ui/topology/edges/annotate`` modal,
  ``POST /ui/topology/edges`` annotate, ``DELETE
  /ui/topology/edges/{edge_id}`` unannotate). ``require_ui_session`` +
  CSRF-gated + ``tenant_admin`` (Initiative #1941 Task #1953); calls the
  :mod:`~meho_backplane.topology.annotate` service in-process. The literal
  ``edges`` / ``annotate`` segments are registered **before** the detail
  router's ``node/{node_id}`` param route so the first-match-wins lookup
  never binds them as a node id.
* :mod:`~meho_backplane.ui.routes.topology.estate` -- the
  ``GET /ui/topology/estate`` page the side menu opens: every target as a
  card, and the links between targets. Plain HTML and SVG.
* :mod:`~meho_backplane.ui.routes.topology.expand` -- the
  ``GET /ui/topology/api/expand`` JSON route that lists what is inside
  a group or a node, a page at a time.
* :mod:`~meho_backplane.ui.routes.topology.focus` -- the
  ``GET /ui/topology/api/focus`` JSON route: what one node depends on and
  what depends on it, how two nodes are connected, or only what fails.
* :mod:`~meho_backplane.ui.routes.topology.links` -- the
  ``GET /ui/topology/links`` drawer fragment: the evidence behind one line
  of the estate map. Read only.
* :mod:`~meho_backplane.ui.routes.topology.overview` -- the
  ``GET /ui/topology/api/overview`` JSON route: exact totals of the whole
  estate and the links between targets.
* :mod:`~meho_backplane.ui.routes.topology.search` -- the JSON routes
  ``GET /ui/topology/api/search`` (find a node in the whole estate) and
  ``GET /ui/topology/api/branch`` (the branch down to one node).
* :mod:`~meho_backplane.ui.routes.topology.estate_drift` -- the
  ``GET /ui/topology/api/drift`` JSON route with what changed on the estate
  map, and ``GET /ui/topology/removed/{node_id}``, the read-only drawer of a
  removed node.
* :mod:`~meho_backplane.ui.routes.topology.status` -- the
  ``GET /ui/topology/api/status`` JSON route a view polls for the health
  and freshness of the nodes and groups it shows.

The umbrella :func:`build_router` aggregates all of them. It is mounted
**before** :func:`meho_backplane.ui.routes.stubs.build_stubs_router`
in :func:`meho_backplane.ui.routes.build_router` so the real
``/ui/topology`` handler wins the first-match-wins lookup -- a later
``include_router`` for the stub does **not** override an earlier
registration (verified at construction time with a FastAPI test
client). The remaining three stub surfaces stay placeholder routes
until their own G10.x Initiatives land.
"""

from __future__ import annotations

from fastapi import APIRouter

from meho_backplane.ui.routes.topology.batch import build_batch_router
from meho_backplane.ui.routes.topology.detail import build_detail_router
from meho_backplane.ui.routes.topology.edges import build_edges_router
from meho_backplane.ui.routes.topology.estate import build_estate_router
from meho_backplane.ui.routes.topology.estate_drift import build_estate_drift_router
from meho_backplane.ui.routes.topology.expand import build_expand_router
from meho_backplane.ui.routes.topology.focus import build_focus_router
from meho_backplane.ui.routes.topology.links import build_links_router
from meho_backplane.ui.routes.topology.overview import build_overview_router
from meho_backplane.ui.routes.topology.search import build_search_router
from meho_backplane.ui.routes.topology.status import build_status_router
from meho_backplane.ui.routes.topology.table import build_table_router
from meho_backplane.ui.routes.topology.temporal import build_temporal_router

__all__ = ["build_router"]


def build_router() -> APIRouter:
    """Aggregate the topology UI routes into a single ``/ui/topology*`` router.

    Factory function (not a module-level constant) so a test app can
    construct multiple parallel routers without sharing route state --
    mirrors the chassis convention in
    :mod:`meho_backplane.ui.routes.dashboard` and
    :mod:`meho_backplane.ui.routes.stubs`.
    """
    router = APIRouter()
    router.include_router(build_table_router())
    router.include_router(build_estate_router())
    router.include_router(build_estate_drift_router())
    router.include_router(build_expand_router())
    router.include_router(build_focus_router())
    router.include_router(build_links_router())
    router.include_router(build_overview_router())
    router.include_router(build_search_router())
    router.include_router(build_status_router())
    # Edge-write routes BEFORE the detail router: the literal
    # ``/ui/topology/edges/annotate`` must win the first-match-wins lookup
    # against ``detail.py``'s ``/ui/topology/node/{node_id}`` param route.
    # (The two literal segments ``edges`` / ``annotate`` cannot bind as a
    # ``{node_id}`` UUID anyway, but registering ahead keeps the ordering
    # discipline explicit and robust against a future bare ``{param}``
    # route landing in this aggregator.)
    router.include_router(build_edges_router())
    # Batch routes BEFORE the detail router: the literal
    # ``/ui/topology/edges/bulk`` AND the ``{target_name}`` route
    # ``/ui/topology/refresh/{target_name}`` must win the first-match-wins
    # lookup against ``detail.py``'s ``/ui/topology/node/{node_id}`` param
    # route. ``refresh/{target_name}`` is itself a ``{param}`` route, so
    # registering it ahead keeps it from being shadowed by (or shadowing)
    # any bare ``{param}`` route in this aggregator (Task #1954).
    router.include_router(build_batch_router())
    # Temporal read routes BEFORE the detail router: the literal-prefixed
    # ``/ui/topology/history/{name}`` (plus ``timeline`` / ``diff``) must win
    # the first-match-wins lookup against ``detail.py``'s
    # ``/ui/topology/node/{node_id}`` param route. The ``history`` /
    # ``timeline`` / ``diff`` literals cannot bind as a ``{node_id}`` UUID, but
    # registering ahead keeps the ordering discipline explicit (Task #1955).
    router.include_router(build_temporal_router())
    router.include_router(build_detail_router())
    return router
