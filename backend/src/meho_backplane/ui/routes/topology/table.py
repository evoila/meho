# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``GET /ui/topology`` -- the tenant topology as a table.

One handler gives two answers:

* **Full page** -- a normal browser navigation returns the full
  ``topology/table.html`` page (extends ``base.html``; top bar, sidebar,
  filter bar, sort headers, table body, and the empty ``#node-drawer``
  slot the per-node drawer swaps into).

* **HTMX fragment** (``HX-Request: true``) -- a sort / filter swap
  returns the ``topology/_table_rows.html`` partial swapped into the
  existing table without a full-page reload.

The map of the same nodes is the estate page
(:mod:`~meho_backplane.ui.routes.topology.estate`). ``?view=graph`` is the
address of an older map that is gone. It leads to the estate page, see
:mod:`~meho_backplane.ui.routes.topology.old_graph`. Only that address reads
``from``, ``to`` and the parameters that go with them, and there
``direction`` can be ``dependents`` or ``dependencies``.

Tenant scoping is non-overrideable. :func:`meho_backplane.topology.query.list_nodes`
gets ``operator.tenant_id`` from the session-bound :class:`UISessionContext`;
no query parameter or body field carries a tenant id. Another tenant's node
never renders -- the acceptance criterion is enforced at the substrate layer
(the listing SQL's first ``WHERE`` clause), not the template.

Inside the tenant a caller sees only the nodes of the targets it may
see: the bound target view and the read scope of a service login both
count (:mod:`meho_backplane.topology.visibility`). A hidden node is not
in a row, not in a "Children" count and not found by ``q``. When the view,
the scope or the nodes cannot be read, the answer is 503, never an empty
table.

The default order is ``last_seen``, newest first. ``name`` and ``kind`` start
with A, the two times with the newest. ``?selected=<id>`` marks one node: its
row scrolls into view and its details open.
"""

from __future__ import annotations

import uuid
from enum import StrEnum
from typing import Annotated, Final

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse
from pydantic import StringConstraints
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.db.engine import get_raw_session
from meho_backplane.db.models import WELL_KNOWN_NODE_KINDS
from meho_backplane.no_store import set_no_store
from meho_backplane.topology.focus_path import MAX_PATH_HOPS
from meho_backplane.topology.query import TopologyNodeListEntry, list_nodes
from meho_backplane.ui.auth.middleware import UISessionContext, require_ui_operator
from meho_backplane.ui.csrf import mint_csrf_token, set_csrf_cookie
from meho_backplane.ui.query_filters import EMPTY_STR_TO_NONE
from meho_backplane.ui.routes.connectors.operator import resolve_role_probe
from meho_backplane.ui.routes.topology.old_graph import OldGraphAddress, leave_old_graph
from meho_backplane.ui.routes.topology.read_access import UNREADABLE, nodes_seen_by, unavailable
from meho_backplane.ui.templating import get_templates

__all__ = ["build_table_router"]


class _ViewMode(StrEnum):
    """What ``GET /ui/topology`` can be asked for.

    ``table`` is the page. ``graph`` is the address of the old graph, which
    leads to the estate map. Any other value is refused with 422.
    """

    TABLE = "table"
    GRAPH = "graph"


class _SortColumn(StrEnum):
    """Closed enum of sort columns exposed in the URL.

    Mirrors :data:`meho_backplane.topology.query._NODE_SORT_COLUMNS`
    -- redeclared at the route boundary so an out-of-range value
    fails Pydantic validation (422 with the candidate list in the
    error context) before the substrate's defensive
    :class:`ValueError` guard runs. The enum's ``str`` mixin keeps
    the template's ``{{ sort }}`` rendering / ``href`` building
    stable -- ``str(SortColumn.NAME)`` is ``"name"`` (not
    ``"_SortColumn.NAME"``).
    """

    NAME = "name"
    KIND = "kind"
    LAST_SEEN = "last_seen"
    FIRST_SEEN = "first_seen"


class _SortDirection(StrEnum):
    """Sort direction enum -- ``asc`` or ``desc``."""

    ASC = "asc"
    DESC = "desc"


#: The first order of each column: names from A, times from the newest.
_FIRST_DIRECTION: Final[dict[_SortColumn, _SortDirection]] = {
    _SortColumn.NAME: _SortDirection.ASC,
    _SortColumn.KIND: _SortDirection.ASC,
    _SortColumn.LAST_SEEN: _SortDirection.DESC,
    _SortColumn.FIRST_SEEN: _SortDirection.DESC,
}

#: Page-size cap surfaced at the HTTP boundary. Tighter than the
#: substrate's ``_MAX_NODE_LIMIT`` (1000); the UI table renders the
#: full page in one HTMX swap, so showing more than a couple of
#: hundred rows at once is past the operator's working memory.
_LIMIT_DEFAULT: Final[int] = 50
_LIMIT_MAX: Final[int] = 500

#: The largest ``depth`` that an address of the old graph can have.
_OLD_DEPTH_MAX: Final[int] = 16


def _is_htmx_request(request: Request) -> bool:
    """Return ``True`` when the request was issued by HTMX.

    HTMX 2 sets ``HX-Request: true`` on every fetch its directives
    drive (see https://htmx.org/reference/#request_headers). The
    handler branches on this header to decide between rendering the
    full page (a normal navigation) and the table-body fragment (a
    sort / filter swap). The check is case-insensitive because the
    HTTP header tabulation is case-insensitive by spec.
    """
    return request.headers.get("hx-request", "").lower() == "true"


def _next_direction(current_sort: _SortColumn, target_sort: str, direction: _SortDirection) -> str:
    """Compute the next sort direction for a column header link.

    A click on the currently-active sort column toggles asc/desc; a
    click on a different column starts with that column's first order
    (:data:`_FIRST_DIRECTION`). Pure helper so the
    template's ``href`` builder stays a one-liner and the
    asc/desc-toggle behaviour is unit-testable via the substrate
    helpers alone.
    """
    if current_sort.value == target_sort:
        return (
            _SortDirection.DESC.value
            if direction == _SortDirection.ASC
            else _SortDirection.ASC.value
        )
    return _FIRST_DIRECTION[_SortColumn(target_sort)].value


async def _render_table(
    request: Request,
    *,
    sort: _SortColumn,
    direction: _SortDirection,
    kind: str | None = None,
    name_contains: str | None = None,
    limit: int = _LIMIT_DEFAULT,
    selected_id: uuid.UUID | None = None,
    session_ctx: UISessionContext = Depends(require_ui_operator),
    db_session: AsyncSession = Depends(get_raw_session),
) -> HTMLResponse:
    """Render the table.

    Pulls the nodes the caller may see via :func:`list_nodes` and renders
    either the full page (browser nav) or the table-body fragment
    (HTMX swap) per the ``HX-Request`` header.

    Filter + sort inputs are echoed back into the template context
    so the rendered HTML preserves the operator's selection (the
    ``<select>`` keeps its value, the column header keeps the
    active-direction arrow, the filter input keeps its text). Both
    the page and the fragment receive the same context shape so the
    template fragments stay interchangeable.

    ``selected_id`` is the node that was selected on the estate map: when
    present, the matching row is marked with
    ``data-selected="true"`` so a small script can scroll it into view
    and open its details. A selected node that the filter or the limit
    leaves out comes first, in a row that says so: a person who comes from
    the map keeps the selection. An id of another tenant and one that never
    existed look the same: the table says that the node was not found. So
    does an id of a node the caller may not see.
    """
    is_fragment = _is_htmx_request(request)
    pinned: list[TopologyNodeListEntry] = []
    try:
        visibility = await nodes_seen_by(session_ctx)
        nodes = await list_nodes(
            db_session,
            session_ctx.tenant_id,
            visibility=visibility,
            kind=kind,
            name_contains=name_contains,
            sort=sort.value,
            direction=direction.value,
            limit=limit,
        )
        left_out = selected_id is not None and all(node.id != selected_id for node in nodes)
        if left_out:
            pinned = await list_nodes(
                db_session,
                session_ctx.tenant_id,
                visibility=visibility,
                node_id=selected_id,
                limit=1,
            )
    except UNREADABLE as exc:
        return unavailable(request, session_ctx, exc, page=not is_fragment)
    # The page header carries the tenant_admin-only "Bulk import" button
    # (Task #1954). Resolve the role probe only for the full-page render —
    # the table-body fragment swap (sort / filter) does not re-render the
    # header chrome, so the JWT round-trip would be wasted there. Fail-soft:
    # a JWKS hiccup projects to "no privileges" (the button hides) rather
    # than 5xx-ing the table; the server-side ``tenant_admin`` gate on the
    # bulk routes is the authority, not this hint.
    is_tenant_admin = False
    if not is_fragment:
        is_tenant_admin = (await resolve_role_probe(request, session_ctx)).is_tenant_admin
    csrf_token = mint_csrf_token(str(session_ctx.session_id))
    context = {
        "page_title": "Topology",
        "active_surface": "topology",
        "nodes": nodes,
        "pinned": pinned,
        "selected_missing": left_out and not pinned,
        # ``is_fragment`` drives the sortable head's out-of-band re-render:
        # on an HTMX sort / filter swap the ``_table_rows.html`` fragment
        # emits ``_table_head.html`` with ``hx-swap-oob`` so the head's
        # ``next_dir`` links + active-column arrow track the new sort state
        # (issue #140). On the full page the head renders in-place via
        # ``table.html`` and ``is_fragment`` is false so it is not
        # double-emitted. ``oob`` is a Jinja ``StrictUndefined``-safe
        # default so ``_table_head.html``'s ``{% if oob %}`` guard never
        # reads an undefined name when the head is included in-place.
        "is_fragment": is_fragment,
        "oob": False,
        "sort": sort,
        "direction": direction,
        "kind_filter": kind or "",
        "name_filter": name_contains or "",
        "csrf_token": csrf_token,
        "is_tenant_admin": is_tenant_admin,
        "bulk_import_href": "/ui/topology/edges/bulk",
        "next_direction_for": _next_direction_factory(sort, direction),
        "node_kind_options": _node_kind_options(),
        # ``selected_id`` is the node selected on the estate map. The empty
        # string represents "no selection" so Jinja's ``StrictUndefined``
        # env does not raise on a missing-key read in the template.
        "selected_id": str(selected_id) if selected_id is not None else "",
    }
    template_name = "topology/_table_rows.html" if is_fragment else "topology/table.html"
    response = get_templates().TemplateResponse(request, template_name, context)
    # Mirror the dashboard's CSRF posture so a future state-changing
    # action button on the table (bulk-delete, bulk-annotate, ...) has
    # the double-submit chain in place from request one. The cookie
    # is intentionally not ``HttpOnly`` -- HTMX needs to read it to
    # populate ``X-CSRF-Token`` on the outbound request.
    set_csrf_cookie(response, csrf_token)
    return set_no_store(response)


def _next_direction_factory(
    current_sort: _SortColumn,
    current_direction: _SortDirection,
) -> object:
    """Build a closure the template can call to compute the next direction.

    Returned as an opaque ``object`` (typed loosely so Jinja's
    ``StrictUndefined`` doesn't complain when the template calls
    ``next_direction_for('kind')``); the implementation is a small
    one-arg callable that wraps :func:`_next_direction` with the
    current state pre-bound. Keeping it as a closure (rather than a
    module-level function the template imports) means the template
    doesn't need to learn about ``_SortColumn`` / ``_SortDirection``
    -- it just calls ``next_direction_for(col_name)``.
    """

    def _call(target: str) -> str:
        return _next_direction(current_sort, target, current_direction)

    return _call


def _node_kind_options() -> list[str]:
    """Return the well-known list of kinds for the filter dropdown.

    Sourced from :data:`meho_backplane.db.models.WELL_KNOWN_NODE_KINDS`,
    the documented core set (the vocabulary itself is open per T1
    #2534; surfacing novel kinds in the filter is future console work).
    Deriving the dropdown from the *current page's* rows was wrong
    for two reasons:

    * the table is paged (default 50, hard cap 500) so kinds beyond
      page 1 silently vanish from the filter UI, and
    * once a filter is applied the dropdown collapses to that one
      kind, blocking the operator from clearing back to a different
      kind without manually editing the URL.

    Using the well-known set gives the operator the documented core
    vocabulary regardless of paging or active filter, at zero substrate cost
    (no extra ``SELECT DISTINCT`` round trip). Sorted alphabetically
    for stable rendering across page loads.
    """
    return sorted(WELL_KNOWN_NODE_KINDS)


#: Module-level :class:`fastapi.Depends` closures -- required to satisfy
#: ruff B008 (a function call in a default argument position is
#: disallowed in this codebase except for the FastAPI-blessed call sites
#: enumerated in ``flake8-bugbear.extend-immutable-calls``).
_require_ui_operator_dep = Depends(require_ui_operator)
_get_raw_session_dep = Depends(get_raw_session)


def _validate_sort_direction(direction: str) -> _SortDirection:
    """Parse ``direction`` as the sort direction of the table.

    Out-of-range -> :class:`HTTPException` 422 with a structured
    diagnostic.
    """
    try:
        return _SortDirection(direction)
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail=(
                f"direction must be one of {[d.value for d in _SortDirection]}; got {direction!r}"
            ),
        ) from exc


def build_table_router() -> APIRouter:
    """Construct the topology-table :class:`APIRouter`.

    Registers the single ``GET /ui/topology`` route: the full page, the
    HTMX table fragment, and the redirect of the old graph address
    (``?view=graph``).
    """
    router = APIRouter(tags=["ui-topology"])

    async def _handler(
        request: Request,
        sort: _SortColumn = Query(default=_SortColumn.LAST_SEEN),
        # The table takes ``asc`` / ``desc`` (checked again by
        # ``_validate_sort_direction``). The other two values are in
        # addresses of the old graph only.
        direction: str | None = Query(
            default=None,
            max_length=32,
            pattern=r"^(asc|desc|dependents|dependencies)$",
            description=(
                "``asc`` / ``desc`` sort the table. Without it, ``name`` and ``kind`` start "
                "with A, and the times with the newest. ``dependents`` / ``dependencies`` "
                "are for old links with ``view=graph&from=<name>`` only."
            ),
        ),
        # ``kind`` / ``q`` coerce ``"" -> None`` so the filter bar's
        # "All kinds" option (``<option value="">``) and a cleared
        # search box mean "no filter". The form co-submits ``kind`` on
        # every search keystroke (``hx-include="closest form"``), so
        # without the coercion an empty ``kind`` reaches
        # :func:`list_nodes` as an exact match on ``''`` and wipes the
        # grid. ``max_length`` rides on the inner ``str`` branch via
        # ``StringConstraints`` -- a bare ``Query(max_length=...)`` on
        # the nullable field would apply the guard to the ``None`` the
        # BeforeValidator produces and raise ``TypeError``.
        kind: Annotated[
            Annotated[str, StringConstraints(max_length=64)] | None,
            EMPTY_STR_TO_NONE,
            Query(),
        ] = None,
        q: Annotated[
            Annotated[str, StringConstraints(max_length=256)] | None,
            EMPTY_STR_TO_NONE,
            Query(),
        ] = None,
        limit: int = Query(default=_LIMIT_DEFAULT, ge=1, le=_LIMIT_MAX),
        view: _ViewMode = Query(
            default=_ViewMode.TABLE,
            description="``graph`` is an old address. It leads to ``/ui/topology/estate``.",
        ),
        selected: uuid.UUID | None = Query(default=None),
        # From here on only for addresses of the old graph. ``from`` is a
        # Python keyword, so it needs an ``alias=``.
        from_: str | None = Query(default=None, alias="from", max_length=256),
        from_kind: str | None = Query(default=None, max_length=64),
        from_id: uuid.UUID | None = Query(
            default=None,
            description="Id of the ``from`` node, when several have its name and kind.",
        ),
        to: str | None = Query(default=None, max_length=256),
        to_kind: str | None = Query(default=None, max_length=64),
        depth: int | None = Query(default=None, ge=1, le=_OLD_DEPTH_MAX),
        max_hops: int | None = Query(default=None, ge=1, le=MAX_PATH_HOPS),
        drift: str | None = Query(default=None, max_length=64),
        session_ctx: UISessionContext = _require_ui_operator_dep,
        db_session: AsyncSession = _get_raw_session_dep,
    ) -> Response:
        """The nodes of the tenant as a table. An old ``view=graph`` link opens the estate map."""
        if view == _ViewMode.GRAPH:
            old = OldGraphAddress(
                kind=kind,
                q=q,
                drift=drift,
                selected=selected,
                from_name=from_,
                from_kind=from_kind,
                from_id=from_id,
                to_name=to,
                to_kind=to_kind,
                dependencies=direction == "dependencies",
                depth=depth,
                max_hops=max_hops,
            )
            return await leave_old_graph(request, db_session, session_ctx, old)
        return await _render_table(
            request,
            sort=sort,
            direction=(
                _FIRST_DIRECTION[sort] if direction is None else _validate_sort_direction(direction)
            ),
            kind=kind,
            name_contains=q,
            limit=limit,
            selected_id=selected,
            session_ctx=session_ctx,
            db_session=db_session,
        )

    router.add_api_route(
        "/ui/topology",
        _handler,
        methods=["GET"],
        name="ui_topology_table",
        response_class=HTMLResponse,
        responses={
            303: {
                "description": (
                    "``view=graph``, the address of the old graph: leads to the same "
                    "thing on ``/ui/topology/estate``, or to the table when a name in "
                    "``from`` or ``to`` is not the name of exactly one node that the "
                    "caller may see."
                ),
            },
            503: {
                "description": (
                    "The nodes, or what the caller may see, cannot be read. No node is "
                    "shown, and a name in ``from`` or ``to`` leads nowhere."
                ),
                "content": {"text/html": {}},
            },
        },
    )
    return router
