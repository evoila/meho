# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Behavioural tests for the Topology UI tabular surface + drawer.

Initiative #342 (G10.5 Topology UI), Task #880 (G10.5-T1). The
acceptance criteria on issue #880 are:

* ``/ui/topology?view=table`` lists tenant nodes with sort + HTMX
  filter + multi-row checkbox select.
* ``/ui/topology/node/<id>`` drawer shows properties + incoming /
  outgoing edges + recent ops + links to the focused views.
* Cross-tenant isolation: another tenant's node never renders.
* ``ruff`` + ``mypy`` clean; ``pytest -n auto`` passes.

Suite shape:

* :func:`_build_app` constructs a minimal FastAPI app wired the
  same way :mod:`backend.tests.test_ui_chassis_smoke._build_app`
  does (UI session + CSRF middlewares, BFF auth router, UI router).
* :func:`_seed_tenant_and_nodes` populates two tenants with disjoint
  graph nodes + edges + audit rows so the cross-tenant assertion
  has concrete state to lean on.
* Test cases cover full-page render, HTMX fragment render,
  per-column sort, per-kind filter, name-substring filter, drawer
  happy path, drawer 404, and cross-tenant drawer isolation.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from html import unescape
from urllib.parse import parse_qsl, urlsplit

import pytest
import respx
from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.testclient import TestClient

from meho_backplane.auth.jwt import clear_jwks_cache
from meho_backplane.db.engine import get_sessionmaker, reset_engine_for_testing
from meho_backplane.db.models import AuditLog, GraphEdge, GraphNode, Tenant
from meho_backplane.settings import get_settings
from meho_backplane.ui.auth import (
    SESSION_COOKIE_NAME,
    UISessionMiddleware,
)
from meho_backplane.ui.auth import build_router as build_ui_auth_router
from meho_backplane.ui.auth.flow import (
    clear_discovery_cache,
    reset_verifier_store_for_testing,
)
from meho_backplane.ui.auth.session_store import (
    create_session,
    reset_fernet_cache_for_testing,
)
from meho_backplane.ui.csrf import CSRF_COOKIE_NAME, CSRFMiddleware
from meho_backplane.ui.paths import static_root_dir
from meho_backplane.ui.routes import build_router as build_ui_router
from meho_backplane.ui.routes.topology.detail import _build_drawer_context
from meho_backplane.ui.templating import get_templates, reset_templating_for_testing
from tests._ui_role_helpers import allow_ui_operator_role
from tests.conftest import DEFAULT_AUDIENCE, DEFAULT_ISSUER


@pytest.fixture(autouse=True)
def _ui_operator_role(monkeypatch: pytest.MonkeyPatch) -> None:
    """The console pages under test sit behind the ``operator`` role check."""
    allow_ui_operator_role(monkeypatch)


# ---------------------------------------------------------------------------
# Fixtures + helpers
# ---------------------------------------------------------------------------


_BACKPLANE_URL = "https://meho.test"

# Two stable tenant ids -- the same shape ``DEFAULT_TENANT_ID`` from
# :mod:`tests.conftest` uses, but distinct values so the cross-tenant
# isolation assertion has concrete state.
_TENANT_A = uuid.UUID("11111111-1111-1111-1111-111111111111")
_TENANT_B = uuid.UUID("22222222-2222-2222-2222-222222222222")


@pytest.fixture(autouse=True)
def _bff_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Pin chassis + BFF env vars for every test.

    Mirrors :func:`backend.tests.test_ui_chassis_smoke._bff_env` so the
    same chassis Keycloak / Vault / DB / encryption-key baseline holds
    here. Cache + global-state resets happen on both setup + teardown
    so a failing test cannot leak ``_TEMPLATES`` / session-engine state
    into the next case.
    """
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", DEFAULT_ISSUER)
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", DEFAULT_AUDIENCE)
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    monkeypatch.setenv("BACKPLANE_URL", _BACKPLANE_URL)
    monkeypatch.setenv("UI_SESSION_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("UI_KEYCLOAK_CLIENT_ID", "meho-web")
    monkeypatch.setenv("UI_KEYCLOAK_CLIENT_SECRET", "test-client-secret")
    get_settings.cache_clear()
    reset_fernet_cache_for_testing()
    reset_verifier_store_for_testing()
    reset_templating_for_testing()
    clear_discovery_cache()
    clear_jwks_cache()
    reset_engine_for_testing()
    yield
    get_settings.cache_clear()
    reset_fernet_cache_for_testing()
    reset_verifier_store_for_testing()
    reset_templating_for_testing()
    clear_discovery_cache()
    clear_jwks_cache()
    reset_engine_for_testing()


def _build_app() -> FastAPI:
    """Construct a minimal FastAPI app wired for the topology UI tests.

    Mirrors the production wiring + the chassis smoke test:
    StaticFiles at ``/ui/static``, BFF auth router + UI surface
    router (which now includes the topology routes ahead of the
    stubs), ``UISessionMiddleware`` outermost + ``CSRFMiddleware``
    next. Audit / RequestContext middlewares are skipped -- the
    topology table is read-only so the audit row plumbing is out of
    scope here (covered by the chassis smoke suite for ``/ui/`` and
    by :mod:`backend.tests.test_audit_middleware` for ``/api/*``).
    """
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


def _seed_tenant_row(tenant_id: uuid.UUID, slug: str) -> None:
    """Insert one ``tenant`` row so the graph FKs resolve."""

    async def _do() -> None:
        sessionmaker = get_sessionmaker()
        async with sessionmaker() as session, session.begin():
            session.add(Tenant(id=tenant_id, slug=slug, name=f"Tenant {slug}"))

    asyncio.run(_do())


def _seed_node(
    *,
    tenant_id: uuid.UUID,
    kind: str,
    name: str,
    target_id: uuid.UUID | None = None,
    discovered_by: str = "test",
    first_seen: datetime | None = None,
    last_seen: datetime | None = None,
    properties: dict[str, object] | None = None,
    source: str = "auto",
    source_scope: str | None = None,
) -> uuid.UUID:
    """Insert one ``graph_node`` row and return its id."""
    node_id = uuid.uuid4()

    async def _do() -> None:
        sessionmaker = get_sessionmaker()
        async with sessionmaker() as session, session.begin():
            session.add(
                GraphNode(
                    id=node_id,
                    tenant_id=tenant_id,
                    kind=kind,
                    name=name,
                    target_id=target_id,
                    source=source,
                    properties=properties or {},
                    discovered_by=discovered_by,
                    first_seen=first_seen or datetime.now(UTC),
                    last_seen=last_seen if last_seen is not None else datetime.now(UTC),
                    source_scope=source_scope,
                ),
            )

    asyncio.run(_do())
    return node_id


def _seed_edge(
    *,
    tenant_id: uuid.UUID,
    from_node_id: uuid.UUID,
    to_node_id: uuid.UUID,
    kind: str = "runs-on",
    source: str = "auto",
    discovered_by: str = "test",
) -> uuid.UUID:
    """Insert one ``graph_edge`` row and return its id."""
    edge_id = uuid.uuid4()

    async def _do() -> None:
        sessionmaker = get_sessionmaker()
        async with sessionmaker() as session, session.begin():
            session.add(
                GraphEdge(
                    id=edge_id,
                    tenant_id=tenant_id,
                    from_node_id=from_node_id,
                    to_node_id=to_node_id,
                    kind=kind,
                    source=source,
                    properties={},
                    discovered_by=discovered_by,
                    first_seen=datetime.now(UTC),
                    last_seen=datetime.now(UTC),
                ),
            )

    asyncio.run(_do())
    return edge_id


def _seed_audit_row(
    *,
    tenant_id: uuid.UUID,
    target_id: uuid.UUID,
    method: str = "GET",
    path: str = "/api/v1/example",
    status_code: int = 200,
    occurred_at: datetime | None = None,
) -> None:
    """Insert one ``audit_log`` row associated with *target_id*."""

    async def _do() -> None:
        sessionmaker = get_sessionmaker()
        async with sessionmaker() as session, session.begin():
            session.add(
                AuditLog(
                    id=uuid.uuid4(),
                    occurred_at=occurred_at or datetime.now(UTC),
                    operator_sub="op-1",
                    method=method,
                    path=path,
                    status_code=status_code,
                    request_id=uuid.uuid4(),
                    duration_ms=Decimal("12.50"),
                    payload={},
                    tenant_id=tenant_id,
                    target_id=target_id,
                ),
            )

    asyncio.run(_do())


def _seed_session_sync(
    *,
    tenant_id: uuid.UUID,
    operator_sub: str = "op-42",
    lifetime: timedelta = timedelta(hours=1),
) -> uuid.UUID:
    """Create a ``web_session`` row directly and return its UUID.

    Bypasses the BFF callback round-trip; the route only needs the
    session row to be loadable + decryptable, which
    :func:`create_session` provides synchronously.
    """

    async def _do() -> uuid.UUID:
        sessionmaker = get_sessionmaker()
        async with sessionmaker() as session, session.begin():
            decrypted = await create_session(
                session,
                operator_sub=operator_sub,
                tenant_id=tenant_id,
                access_token="access-token-plaintext",
                refresh_token="refresh-token-plaintext",
                lifetime=lifetime,
            )
            return decrypted.id

    return asyncio.run(_do())


def _authenticated_client(session_id: uuid.UUID) -> TestClient:
    """Return a TestClient with the session cookie pre-set."""
    client = TestClient(_build_app(), follow_redirects=False)
    client.cookies.set(SESSION_COOKIE_NAME, str(session_id))
    return client


# ---------------------------------------------------------------------------
# Authentication boundary
# ---------------------------------------------------------------------------


def test_table_unauthenticated_redirects_to_login() -> None:
    """``GET /ui/topology`` without a session 302s to the BFF login."""
    with respx.mock(assert_all_called=False):
        client = TestClient(_build_app(), follow_redirects=False)
        response = client.get("/ui/topology")
    assert response.status_code == 302
    assert response.headers["location"].startswith("/ui/auth/login?return_to=")


def test_drawer_unauthenticated_redirects_to_login() -> None:
    """``GET /ui/topology/node/<id>`` without a session 302s to login."""
    with respx.mock(assert_all_called=False):
        client = TestClient(_build_app(), follow_redirects=False)
        response = client.get(f"/ui/topology/node/{uuid.uuid4()}")
    assert response.status_code == 302
    assert response.headers["location"].startswith("/ui/auth/login?return_to=")


# ---------------------------------------------------------------------------
# Full-page render -- 200 + chrome + table + multi-select markup
# ---------------------------------------------------------------------------


def test_table_full_page_renders_seeded_nodes() -> None:
    """``GET /ui/topology`` with a session returns the full page + seeded rows."""
    _seed_tenant_row(_TENANT_A, "tenant-a")
    target_id = uuid.uuid4()
    _seed_node(tenant_id=_TENANT_A, kind="target", name="vmware-prod", target_id=target_id)
    _seed_node(tenant_id=_TENANT_A, kind="vm", name="vm-app-01")
    _seed_node(tenant_id=_TENANT_A, kind="vm", name="vm-app-02")

    session_id = _seed_session_sync(tenant_id=_TENANT_A)
    with respx.mock(assert_all_called=False):
        client = _authenticated_client(session_id)
        response = client.get("/ui/topology?view=table")
    assert response.status_code == 200, response.text
    body = response.text
    # Full-page chrome.
    assert "<title>Topology" in body
    assert 'href="/ui/topology/estate"' in body  # sidebar link
    # All three seeded names render.
    assert "vmware-prod" in body
    assert "vm-app-01" in body
    assert "vm-app-02" in body
    # Per-row "View" button drives the drawer HTMX swap.
    assert 'hx-target="#node-drawer"' in body
    # The slot for the details is there, empty and not visible.
    assert '<aside id="node-drawer" class="hidden"' in body
    # The table gives up room only while details are open (styles.css).
    assert '<div class="estate-split">' in body
    # Issue #165: the last_seen / first_seen cells no longer dump the raw
    # ISO string into the visible text — they render the console-standard
    # ``%Y-%m-%d`` date stacked over a ``%H:%M UTC`` time. The ISO value
    # survives only in the machine-readable ``<time datetime=...>`` attr.
    assert "UTC</span>" in body  # stacked time line
    assert '<time datetime="' in body  # ISO retained for semantics
    # CSRF cookie set by the route.
    assert CSRF_COOKIE_NAME in response.cookies


def test_table_full_page_handles_empty_inventory() -> None:
    """An empty tenant inventory renders the "no nodes" empty-state row."""
    _seed_tenant_row(_TENANT_A, "tenant-a")
    session_id = _seed_session_sync(tenant_id=_TENANT_A)
    with respx.mock(assert_all_called=False):
        client = _authenticated_client(session_id)
        response = client.get("/ui/topology")
    assert response.status_code == 200, response.text
    assert "No nodes match the current filter." in response.text


# ---------------------------------------------------------------------------
# HTMX fragment render -- the partial swaps just the <tbody>
# ---------------------------------------------------------------------------


def test_table_htmx_request_returns_fragment_only() -> None:
    """``HX-Request: true`` returns the ``_table_rows.html`` partial only."""
    _seed_tenant_row(_TENANT_A, "tenant-a")
    _seed_node(tenant_id=_TENANT_A, kind="vm", name="vm-fragment")

    session_id = _seed_session_sync(tenant_id=_TENANT_A)
    with respx.mock(assert_all_called=False):
        client = _authenticated_client(session_id)
        response = client.get("/ui/topology", headers={"HX-Request": "true"})
    assert response.status_code == 200, response.text
    body = response.text
    # Fragment starts with the <tbody> and has no <html>/<body> chrome.
    assert "<tbody" in body
    assert "<html" not in body.lower()
    assert "<title>" not in body.lower()
    # The seeded row is rendered inside the fragment.
    assert "vm-fragment" in body


# ---------------------------------------------------------------------------
# Sort
# ---------------------------------------------------------------------------


def _names(body: str) -> list[str]:
    """The names in the table, from the top."""
    return re.findall(r'<span class="font-mono text-sm">(.*?)</span>', body)


def test_every_column_has_something_to_show() -> None:
    """No column of dashes, no checkbox without a use, and full-width rows fit the head."""
    _seed_tenant_row(_TENANT_A, "tenant-a")
    _seed_node(tenant_id=_TENANT_A, kind="vm", name="vm-1")
    client = _authenticated_client(_seed_session_sync(tenant_id=_TENANT_A))
    body = client.get("/ui/topology").text
    head = body.split('id="topology-table-head"')[1].split("</thead>")[0]
    row = body.split('id="topology-table-body"')[1].split("</tr>")[0]
    assert head.count("<th ") == head.count("</th>") == row.count("</td>") == 7
    assert "Parents" not in head and 'type="checkbox"' not in head + row
    empty = client.get("/ui/topology?kind=pod").text
    assert '<td colspan="7"' in empty and "No nodes match the current filter." in empty


def test_the_node_seen_last_comes_first() -> None:
    """The default order, for the page and for a swap. Another tenant's newer node is not there."""
    _seed_tenant_row(_TENANT_A, "tenant-a")
    _seed_tenant_row(_TENANT_B, "tenant-b")
    day = datetime(2026, 12, 1, tzinfo=UTC)
    # The order by name, by kind and by first_seen is a different one each.
    for name, kind, first, last in (("b", "vm", 3, 5), ("a", "pod", 1, 4), ("c", "host", 2, 6)):
        _seed_node(
            tenant_id=_TENANT_A,
            kind=kind,
            name=name,
            first_seen=day + timedelta(days=first),
            last_seen=day + timedelta(days=last),
        )
    _seed_node(tenant_id=_TENANT_B, kind="vm", name="foreign", last_seen=day + timedelta(days=9))
    client = _authenticated_client(_seed_session_sync(tenant_id=_TENANT_A))

    for headers in ({}, {"HX-Request": "true"}):
        body = client.get("/ui/topology", headers=headers).text
        assert _names(body) == ["c", "b", "a"] and "foreign" not in body
        # The arrow says so, and the next click turns the order round.
        assert body.count("&darr;") == 1 and "sort=last_seen&direction=asc" in body
        # The first click on another column: names from A, times from the newest.
        for first_click in (
            "name&direction=asc",
            "kind&direction=asc",
            "first_seen&direction=desc",
        ):
            assert f"sort={first_click}" in body

    # An address with a column only has the same first order. Both at once win.
    for query, expected in (
        ("sort=name", ["a", "b", "c"]),
        ("sort=kind", ["c", "a", "b"]),
        ("sort=first_seen", ["b", "c", "a"]),
        ("direction=asc", ["a", "b", "c"]),
        ("sort=last_seen&direction=asc", ["a", "b", "c"]),
        ("sort=name&direction=desc", ["c", "b", "a"]),
    ):
        assert _names(client.get(f"/ui/topology?{query}").text) == expected, query


@pytest.mark.parametrize("direction", ["", "DESC", "dependents", "desc;drop"])
def test_an_order_that_the_table_does_not_know_is_refused(direction: str) -> None:
    _seed_tenant_row(_TENANT_A, "tenant-a")
    client = _authenticated_client(_seed_session_sync(tenant_id=_TENANT_A))
    assert client.get("/ui/topology", params={"direction": direction}).status_code == 422


def test_table_sort_by_name_descending_inverts_order() -> None:
    """``direction=desc`` flips the order -- ``banana`` before ``apple``."""
    _seed_tenant_row(_TENANT_A, "tenant-a")
    _seed_node(tenant_id=_TENANT_A, kind="vm", name="apple")
    _seed_node(tenant_id=_TENANT_A, kind="vm", name="banana")

    session_id = _seed_session_sync(tenant_id=_TENANT_A)
    with respx.mock(assert_all_called=False):
        client = _authenticated_client(session_id)
        response = client.get("/ui/topology?sort=name&direction=desc")
    # Only the page body: the head names "apple-touch-icon".
    body = response.text.split("</head>", 1)[1]
    assert body.index("banana") < body.index("apple")


def test_table_sort_by_unknown_column_returns_422() -> None:
    """An out-of-enum ``sort`` value is rejected by Pydantic with 422."""
    _seed_tenant_row(_TENANT_A, "tenant-a")
    session_id = _seed_session_sync(tenant_id=_TENANT_A)
    with respx.mock(assert_all_called=False):
        client = _authenticated_client(session_id)
        response = client.get("/ui/topology?sort=bogus")
    assert response.status_code == 422


# ---------------------------------------------------------------------------
# Sort head OOB re-render -- the swap must refresh the <thead> so the
# direction can toggle back (issue #140)
# ---------------------------------------------------------------------------


def test_full_page_head_is_rendered_in_place_not_oob() -> None:
    """The full-page head renders in-place -- no ``hx-swap-oob`` / ``<template>``.

    The OOB variant is fragment-only. On a browser navigation the head
    sits directly inside the ``<table>``, so it must not carry the
    ``hx-swap-oob`` attribute or the ``<template>`` wrapper (which htmx
    only unwraps on a swap; served in-place it would hide the head).
    """
    _seed_tenant_row(_TENANT_A, "tenant-a")
    _seed_node(tenant_id=_TENANT_A, kind="vm", name="vm-head")

    session_id = _seed_session_sync(tenant_id=_TENANT_A)
    with respx.mock(assert_all_called=False):
        client = _authenticated_client(session_id)
        response = client.get("/ui/topology")
    assert response.status_code == 200, response.text
    body = response.text
    # The head has a stable id (the OOB swap target) but is NOT itself OOB
    # on the full page, and is NOT wrapped in a <template>.
    assert 'id="topology-table-head"' in body
    assert "hx-swap-oob" not in body
    assert "<template>" not in body


def test_htmx_swap_reemits_thead_out_of_band() -> None:
    """An HTMX sort swap re-emits the ``<thead>`` as a template-wrapped OOB swap.

    Issue #140: the swap targets only ``#topology-table-body``; without an
    out-of-band head re-render the header keeps the pre-click ``next_dir``
    links + arrow, so the direction can never toggle back. htmx cannot
    OOB-swap a bare ``<thead>`` (it can't stand alone in the DOM per the
    HTML spec), so the fragment wraps it in a ``<template>``
    (https://htmx.org/attributes/hx-swap-oob/).
    """
    _seed_tenant_row(_TENANT_A, "tenant-a")
    _seed_node(tenant_id=_TENANT_A, kind="vm", name="vm-oob")

    session_id = _seed_session_sync(tenant_id=_TENANT_A)
    with respx.mock(assert_all_called=False):
        client = _authenticated_client(session_id)
        response = client.get(
            "/ui/topology?sort=name&direction=asc", headers={"HX-Request": "true"}
        )
    assert response.status_code == 200, response.text
    body = response.text
    # Fragment carries both the tbody (primary swap) and the OOB head.
    assert '<tbody id="topology-table-body">' in body
    assert "<template>" in body
    assert 'id="topology-table-head"' in body
    assert 'hx-swap-oob="true"' in body


def test_htmx_swap_head_reflects_next_direction_for_active_column() -> None:
    """The OOB head's active-column link flips ``next_dir`` after each swap.

    AC #1 (toggle) is server-driven: the ``next_dir`` baked into the
    active column's ``hx-get`` is what the *next* click requests. When the
    current sort is ``name asc`` the head must offer ``direction=desc`` for
    ``name``; when it is ``name desc`` it must offer ``direction=asc``.
    Because the head is now re-emitted on every swap, that toggle is no
    longer frozen at the first-render value.
    """
    _seed_tenant_row(_TENANT_A, "tenant-a")
    _seed_node(tenant_id=_TENANT_A, kind="vm", name="vm-toggle")

    session_id = _seed_session_sync(tenant_id=_TENANT_A)
    with respx.mock(assert_all_called=False):
        client = _authenticated_client(session_id)
        asc_swap = client.get(
            "/ui/topology?sort=name&direction=asc", headers={"HX-Request": "true"}
        )
        desc_swap = client.get(
            "/ui/topology?sort=name&direction=desc", headers={"HX-Request": "true"}
        )
    assert asc_swap.status_code == 200, asc_swap.text
    assert desc_swap.status_code == 200, desc_swap.text
    # Currently asc -> the name column's next click requests desc.
    assert "sort=name&direction=desc" in asc_swap.text
    # Currently desc -> the name column's next click requests asc (toggle back).
    assert "sort=name&direction=asc" in desc_swap.text


def test_htmx_swap_head_arrow_tracks_direction() -> None:
    """The active column's arrow shows ↑ for asc and ↓ for desc (AC #2).

    The arrow lives in the ``<thead>``. Before the fix it was frozen at
    the first render; now the OOB head re-render tracks the live
    direction on every swap.
    """
    _seed_tenant_row(_TENANT_A, "tenant-a")
    _seed_node(tenant_id=_TENANT_A, kind="vm", name="vm-arrow")

    session_id = _seed_session_sync(tenant_id=_TENANT_A)
    with respx.mock(assert_all_called=False):
        client = _authenticated_client(session_id)
        asc_swap = client.get(
            "/ui/topology?sort=name&direction=asc", headers={"HX-Request": "true"}
        )
        desc_swap = client.get(
            "/ui/topology?sort=name&direction=desc", headers={"HX-Request": "true"}
        )
    # The arrows are literal HTML entities in the template text (``&uarr;``
    # / ``&darr;``), so they ride into the response verbatim -- Jinja only
    # autoescapes ``{{ }}`` expressions, not literal template markup.
    assert "&uarr;" in asc_swap.text, "expected up-arrow for ascending sort"
    assert "&uarr;" not in desc_swap.text, "descending sort must not show up-arrow"
    assert "&darr;" in desc_swap.text, "expected down-arrow for descending sort"


def test_htmx_swap_different_column_resets_to_asc() -> None:
    """Clicking a different column resets that column to asc (AC #3).

    ``_next_direction`` resets any non-active column to ``asc``. When the
    current sort is ``name`` the ``kind`` column's link must request
    ``direction=asc`` (a fresh sort), regardless of ``name``'s current
    direction. The OOB head re-render carries this reset on every swap.
    """
    _seed_tenant_row(_TENANT_A, "tenant-a")
    _seed_node(tenant_id=_TENANT_A, kind="vm", name="vm-reset")

    session_id = _seed_session_sync(tenant_id=_TENANT_A)
    with respx.mock(assert_all_called=False):
        client = _authenticated_client(session_id)
        # Sort by name descending; the kind column must still reset to asc.
        swap = client.get("/ui/topology?sort=name&direction=desc", headers={"HX-Request": "true"})
    assert swap.status_code == 200, swap.text
    assert "sort=kind&direction=asc" in swap.text, "a different column must reset to ascending"
    # And the active-column arrow is on ``name`` (desc), not ``kind``:
    # the down-arrow appears exactly once (the single active column).
    assert swap.text.count("&darr;") == 1


def test_full_reload_matches_last_swap_head() -> None:
    """A full-page reload reflects the same direction/arrow as the last swap (AC #4).

    The full-page head and the OOB fragment head are the same partial
    (``_table_head.html``) rendered from the same context, so a browser
    reload of the swap's URL produces the identical active-column link +
    arrow the OOB swap left in place.
    """
    _seed_tenant_row(_TENANT_A, "tenant-a")
    _seed_node(tenant_id=_TENANT_A, kind="vm", name="vm-reload")

    session_id = _seed_session_sync(tenant_id=_TENANT_A)
    with respx.mock(assert_all_called=False):
        client = _authenticated_client(session_id)
        swap = client.get("/ui/topology?sort=name&direction=desc", headers={"HX-Request": "true"})
        full = client.get("/ui/topology?sort=name&direction=desc")
    assert swap.status_code == 200, swap.text
    assert full.status_code == 200, full.text
    # Both agree on the active column's next-direction link (toggle back to asc)...
    assert "sort=name&direction=asc" in swap.text
    assert "sort=name&direction=asc" in full.text
    # ...and on the active-direction arrow (down for descending).
    assert "&darr;" in swap.text
    assert "&darr;" in full.text


# ---------------------------------------------------------------------------
# Filter
# ---------------------------------------------------------------------------


def test_table_filter_by_kind_narrows_results() -> None:
    """``?kind=vm`` returns only ``vm`` rows."""
    _seed_tenant_row(_TENANT_A, "tenant-a")
    _seed_node(tenant_id=_TENANT_A, kind="vm", name="vm-keep")
    _seed_node(tenant_id=_TENANT_A, kind="target", name="target-hide")

    session_id = _seed_session_sync(tenant_id=_TENANT_A)
    with respx.mock(assert_all_called=False):
        client = _authenticated_client(session_id)
        response = client.get("/ui/topology?kind=vm")
    body = response.text
    assert "vm-keep" in body
    assert "target-hide" not in body


def test_table_filter_by_name_substring_narrows_results() -> None:
    """``?q=prod`` returns only rows whose name contains ``prod``."""
    _seed_tenant_row(_TENANT_A, "tenant-a")
    _seed_node(tenant_id=_TENANT_A, kind="vm", name="vm-prod-01")
    _seed_node(tenant_id=_TENANT_A, kind="vm", name="vm-staging-01")

    session_id = _seed_session_sync(tenant_id=_TENANT_A)
    with respx.mock(assert_all_called=False):
        client = _authenticated_client(session_id)
        response = client.get("/ui/topology?q=prod")
    body = response.text
    assert "vm-prod-01" in body
    assert "vm-staging-01" not in body


def test_table_empty_kind_filter_returns_all_rows() -> None:
    """An empty ``?kind=`` ("All kinds") returns the full grid, not zero rows.

    The filter bar's default option is ``<option value="">``, so picking
    "All kinds" submits ``?kind=``. Without the empty-string coercion the
    exact-match filter applied ``WHERE kind = ''`` and wiped the grid.
    """
    _seed_tenant_row(_TENANT_A, "tenant-a")
    _seed_node(tenant_id=_TENANT_A, kind="vm", name="vm-keep")
    _seed_node(tenant_id=_TENANT_A, kind="target", name="target-keep")

    session_id = _seed_session_sync(tenant_id=_TENANT_A)
    with respx.mock(assert_all_called=False):
        client = _authenticated_client(session_id)
        response = client.get("/ui/topology?kind=", headers={"HX-Request": "true"})
    assert response.status_code == 200, response.text
    body = response.text
    assert "vm-keep" in body
    assert "target-keep" in body


def test_table_empty_kind_with_name_search_still_narrows() -> None:
    """``?q=prod&kind=`` applies the name filter only.

    The filter ``<form>`` co-submits ``kind`` on every search keystroke
    (``hx-include="closest form"``), so a name search always rides with
    the (usually empty) ``kind``. The empty ``kind`` must be a no-op --
    previously it zeroed every search result.
    """
    _seed_tenant_row(_TENANT_A, "tenant-a")
    _seed_node(tenant_id=_TENANT_A, kind="vm", name="vm-prod-01")
    _seed_node(tenant_id=_TENANT_A, kind="vm", name="vm-staging-01")

    session_id = _seed_session_sync(tenant_id=_TENANT_A)
    with respx.mock(assert_all_called=False):
        client = _authenticated_client(session_id)
        response = client.get(
            "/ui/topology", params={"q": "prod", "kind": ""}, headers={"HX-Request": "true"}
        )
    assert response.status_code == 200, response.text
    body = response.text
    assert "vm-prod-01" in body
    assert "vm-staging-01" not in body


def test_table_bogus_kind_filter_still_returns_no_rows() -> None:
    """Empty != invalid: a non-existent ``?kind=`` value still filters to zero rows."""
    _seed_tenant_row(_TENANT_A, "tenant-a")
    _seed_node(tenant_id=_TENANT_A, kind="vm", name="vm-keep")

    session_id = _seed_session_sync(tenant_id=_TENANT_A)
    with respx.mock(assert_all_called=False):
        client = _authenticated_client(session_id)
        response = client.get("/ui/topology?kind=not-a-kind", headers={"HX-Request": "true"})
    assert response.status_code == 200, response.text
    assert "vm-keep" not in response.text


def test_table_overlong_kind_and_q_still_422() -> None:
    """``max_length`` still fires after moving onto the inner ``str`` branch.

    The empty-string coercion relocated the guard from ``Query(max_length=...)``
    to ``StringConstraints`` on the nullable params' ``str`` branch; an
    over-limit value must still be rejected at the HTTP boundary.
    """
    _seed_tenant_row(_TENANT_A, "tenant-a")
    session_id = _seed_session_sync(tenant_id=_TENANT_A)
    with respx.mock(assert_all_called=False):
        client = _authenticated_client(session_id)
        kind_response = client.get(
            "/ui/topology", params={"kind": "x" * 65}, headers={"HX-Request": "true"}
        )
        q_response = client.get(
            "/ui/topology", params={"q": "x" * 257}, headers={"HX-Request": "true"}
        )
    assert kind_response.status_code == 422, kind_response.text
    assert q_response.status_code == 422, q_response.text


# ---------------------------------------------------------------------------
# Cross-tenant isolation -- the table
# ---------------------------------------------------------------------------


def test_table_isolates_other_tenants_nodes() -> None:
    """Tenant A's session never sees tenant B's nodes in the table."""
    _seed_tenant_row(_TENANT_A, "tenant-a")
    _seed_tenant_row(_TENANT_B, "tenant-b")
    _seed_node(tenant_id=_TENANT_A, kind="vm", name="vm-tenant-a-only")
    _seed_node(tenant_id=_TENANT_B, kind="vm", name="vm-tenant-b-only")

    session_id = _seed_session_sync(tenant_id=_TENANT_A)
    with respx.mock(assert_all_called=False):
        client = _authenticated_client(session_id)
        response = client.get("/ui/topology")
    body = response.text
    assert "vm-tenant-a-only" in body
    assert "vm-tenant-b-only" not in body


# ---------------------------------------------------------------------------
# Drawer -- happy path + edges + recent ops + show-dependents link
# ---------------------------------------------------------------------------


def test_drawer_renders_node_properties_and_edges() -> None:
    """The drawer surfaces node properties + outgoing/incoming edges."""
    _seed_tenant_row(_TENANT_A, "tenant-a")
    parent_id = _seed_node(tenant_id=_TENANT_A, kind="host", name="host-1")
    child_id = _seed_node(tenant_id=_TENANT_A, kind="vm", name="vm-on-host-1")
    _seed_edge(tenant_id=_TENANT_A, from_node_id=child_id, to_node_id=parent_id, kind="runs-on")

    session_id = _seed_session_sync(tenant_id=_TENANT_A)
    with respx.mock(assert_all_called=False):
        client = _authenticated_client(session_id)
        response = client.get(f"/ui/topology/node/{child_id}")
    assert response.status_code == 200, response.text
    body = response.text
    # Issue #141: the swapped-in fragment root -- not just the
    # placeholder in table.html -- must carry ``self-start``. The
    # ``hx-swap="outerHTML"`` swap replaces the placeholder with this
    # fragment's ``<aside id="node-drawer">``, so if ``self-start`` lived
    # only on the placeholder the post-swap drawer would revert to
    # stretching the full grid-column height. Pin it on the fragment.
    assert 'id="node-drawer"' in body
    assert "self-start" in body
    # Node identity surfaces by name.
    assert "vm-on-host-1" in body
    # Task #166: the raw node UUID is no longer surfaced in the drawer
    # (the ``ID`` Properties row was removed as operator-facing noise). It is
    # only in the addresses of the links.
    assert str(child_id) not in re.sub(r'href="[^"]*"', "", body)
    # Outgoing edge surfaces (vm -> host-1).
    assert "host-1" in body
    assert "runs-on" in body
    # Task #166 drawer polish: Properties labels are capitalized (not the
    # raw ``first_seen`` / ``discovered_by`` field names).
    assert "First seen" in body
    assert "Last seen" in body
    assert "Discovered by" in body
    # first_seen / last_seen render the console-standard ``%H:%M UTC``
    # display (raw ISO only survives in the ``<time datetime=...>`` attr).
    assert "UTC</time>" in body
    # The empty HTMX mount slots are ``empty:hidden`` so they don't inject
    # phantom gaps into the ``space-y-3`` drawer rhythm while unfilled.
    assert "empty:hidden" in body


def test_drawer_hides_edges_with_a_legacy_scoped_end() -> None:
    """The drawer skips a curated edge to a row the scope cut-over set aside.

    The row itself still opens (repair access), but the edge is not a
    live relationship on either end (#3749).
    """
    _seed_tenant_row(_TENANT_A, "tenant-a")
    host_id = _seed_node(tenant_id=_TENANT_A, kind="host", name="host-1")
    vm_id = _seed_node(tenant_id=_TENANT_A, kind="vm", name="vm-on-host-1")
    set_aside_id = _seed_node(
        tenant_id=_TENANT_A,
        kind="vault-role",
        name="legacy-vault-role",
        source="curated",
        source_scope=f"legacy:{uuid.uuid4()}",
    )
    _seed_edge(tenant_id=_TENANT_A, from_node_id=vm_id, to_node_id=host_id, kind="runs-on")
    _seed_edge(
        tenant_id=_TENANT_A,
        from_node_id=set_aside_id,
        to_node_id=host_id,
        kind="authenticates-via",
        source="curated",
    )

    session_id = _seed_session_sync(tenant_id=_TENANT_A)
    with respx.mock(assert_all_called=False):
        client = _authenticated_client(session_id)
        on_host = client.get(f"/ui/topology/node/{host_id}")
        on_set_aside = client.get(f"/ui/topology/node/{set_aside_id}")
    assert on_host.status_code == 200, on_host.text
    assert "vm-on-host-1" in on_host.text and "runs-on" in on_host.text
    assert "legacy-vault-role" not in on_host.text
    assert "authenticates-via" not in on_host.text
    assert on_set_aside.status_code == 200, on_set_aside.text
    assert "authenticates-via" not in on_set_aside.text


def test_drawer_renders_recent_ops_for_target_backed_node() -> None:
    """A node with ``target_id`` surfaces its recent audit_log rows."""
    _seed_tenant_row(_TENANT_A, "tenant-a")
    target_id = uuid.uuid4()
    node_id = _seed_node(
        tenant_id=_TENANT_A,
        kind="target",
        name="vmware-prod",
        target_id=target_id,
    )
    _seed_audit_row(
        tenant_id=_TENANT_A,
        target_id=target_id,
        method="POST",
        path="/api/v1/targets/vmware-prod/probe",
        status_code=200,
    )

    session_id = _seed_session_sync(tenant_id=_TENANT_A)
    with respx.mock(assert_all_called=False):
        client = _authenticated_client(session_id)
        response = client.get(f"/ui/topology/node/{node_id}")
    assert response.status_code == 200, response.text
    body = response.text
    assert "Recent operations" in body
    assert "POST" in body
    assert "/api/v1/targets/vmware-prod/probe" in body
    # Task #166: the ``Target ID`` Properties row was removed, so the raw
    # target UUID is no longer surfaced in the drawer.
    assert str(target_id) not in body


def test_drawer_shows_each_time_in_utc_without_microseconds() -> None:
    """No time of the node or of an operation is printed as the database has it.

    An operation of another tenant on the same target id stays out.
    """
    _seed_tenant_row(_TENANT_A, "tenant-a")
    _seed_tenant_row(_TENANT_B, "tenant-b")
    target_id = uuid.uuid4()
    at = datetime(2026, 12, 28, 9, 15, 2, 123456, tzinfo=UTC)
    node_id = _seed_node(
        tenant_id=_TENANT_A,
        kind="target",
        name="vmware-prod",
        target_id=target_id,
        first_seen=at,
        last_seen=at,
    )
    call = "/mcp/tools/call/call_operation"
    # Midnight without microseconds, and the last moment of a year.
    edges = (datetime(2027, 1, 1, tzinfo=UTC), datetime(2026, 12, 31, 23, 59, 59, 999999, UTC))
    for moment in (at, *edges):
        _seed_audit_row(tenant_id=_TENANT_A, target_id=target_id, path=call, occurred_at=moment)
    _seed_audit_row(tenant_id=_TENANT_B, target_id=target_id, path="/other-tenant", occurred_at=at)

    session_id = _seed_session_sync(tenant_id=_TENANT_A)
    with respx.mock(assert_all_called=False):
        response = _authenticated_client(session_id).get(f"/ui/topology/node/{node_id}")
    assert response.status_code == 200, response.text
    shown = re.findall(r"<time [^>]*>([^<]*)</time>", response.text)
    assert shown == [
        "2026-12-28 09:15 UTC",
        "2026-12-28 09:15 UTC",
        "2027-01-01 00:00:00 UTC",
        "2026-12-31 23:59:59 UTC",
        "2026-12-28 09:15:02 UTC",
    ]
    assert not re.search(r"\d\d:\d\d:\d\d\.\d+", response.text)
    # The database of this test returns times without an offset.
    machine_times = re.findall(r'<time datetime="([^"]*)"', response.text)
    assert len(machine_times) == 5
    assert all(value.endswith("+00:00") for value in machine_times), machine_times
    assert "/other-tenant" not in response.text


@pytest.mark.parametrize(
    "at",
    [
        pytest.param(datetime(2026, 12, 31, 23, 15, 2, 123456), id="no-offset"),
        pytest.param(datetime(2026, 12, 31, 23, 15, 2, 123456, tzinfo=UTC), id="utc"),
        pytest.param(
            datetime(2027, 1, 1, 1, 15, 2, 123456, tzinfo=timezone(timedelta(hours=2))),
            id="two-hours-ahead",
        ),
        pytest.param(
            datetime(2026, 12, 31, 17, 45, 2, 123456, tzinfo=timezone(-timedelta(hours=5.5))),
            id="behind-utc",
        ),
    ],
)
@pytest.mark.parametrize("seen", [True, False])
def test_drawer_converts_each_time_to_utc(at: datetime, seen: bool) -> None:
    """The same moment is shown the same way, whatever offset it comes with.

    SQLite drops the offset when it saves, so the values go to the template
    without a database. A node that is gone has no "last seen" time.
    """
    node = GraphNode(
        id=uuid.uuid4(),
        tenant_id=_TENANT_A,
        kind="target",
        name="vmware-prod",
        properties={},
        discovered_by="test",
        first_seen=at,
        last_seen=at if seen else None,
    )
    operation = AuditLog(occurred_at=at, method="GET", path="/api/v1/example", status_code=200)
    context = _build_drawer_context(
        node=node,
        outgoing=[],
        incoming=[],
        recent_ops=[operation],
        is_tenant_admin=False,
        csrf_token="",
    )
    html = get_templates().get_template("topology/_drawer.html").render(context)

    node_time = ("2026-12-31T23:15:02+00:00", "2026-12-31 23:15 UTC")
    assert re.findall(r'<time datetime="([^"]*)">([^<]*)</time>', html) == [
        *[node_time] * (2 if seen else 1),
        ("2026-12-31T23:15:02+00:00", "2026-12-31 23:15:02 UTC"),
    ]


def test_drawer_shows_inner_node_has_no_audit_trail() -> None:
    """A node with no ``target_id`` shows the explanatory empty message."""
    _seed_tenant_row(_TENANT_A, "tenant-a")
    inner_id = _seed_node(tenant_id=_TENANT_A, kind="vm", name="vm-inner")

    session_id = _seed_session_sync(tenant_id=_TENANT_A)
    with respx.mock(assert_all_called=False):
        client = _authenticated_client(session_id)
        response = client.get(f"/ui/topology/node/{inner_id}")
    assert response.status_code == 200, response.text
    assert "Inner graph node" in response.text


# ---------------------------------------------------------------------------
# Drawer -- 404 + cross-tenant isolation
# ---------------------------------------------------------------------------


def test_drawer_returns_404_for_unknown_node() -> None:
    """A node id with no matching row in the tenant returns the 404 fragment."""
    _seed_tenant_row(_TENANT_A, "tenant-a")
    session_id = _seed_session_sync(tenant_id=_TENANT_A)
    with respx.mock(assert_all_called=False):
        client = _authenticated_client(session_id)
        response = client.get(f"/ui/topology/node/{uuid.uuid4()}")
    assert response.status_code == 404, response.text
    body = response.text
    assert "Node not found" in body
    # Issue #141: the not-found fragment swaps into ``#node-drawer`` via
    # the same ``outerHTML`` swap as the happy path, so its root must also
    # carry ``self-start`` to render as a top-aligned card rather than a
    # full-column-height error panel.
    assert 'id="node-drawer"' in body
    assert "self-start" in body


def test_drawer_isolates_other_tenants_node_id() -> None:
    """A node id that belongs to tenant B is invisible to tenant A's session."""
    _seed_tenant_row(_TENANT_A, "tenant-a")
    _seed_tenant_row(_TENANT_B, "tenant-b")
    other_tenant_node = _seed_node(tenant_id=_TENANT_B, kind="vm", name="secret-vm")

    session_id = _seed_session_sync(tenant_id=_TENANT_A)
    with respx.mock(assert_all_called=False):
        client = _authenticated_client(session_id)
        response = client.get(f"/ui/topology/node/{other_tenant_node}")
    # Cross-tenant ids surface as 404, never as a successful render
    # of the other tenant's data.
    assert response.status_code == 404
    assert "secret-vm" not in response.text


# ---------------------------------------------------------------------------
# URL encoding -- node names with reserved characters round-trip safely
# ---------------------------------------------------------------------------


def test_drawer_history_href_percent_encodes_node_name_with_reserved_chars() -> None:
    """A node name containing ``&`` and a space renders a percent-encoded href.

    A connector-populated ``graph_node.name`` can contain reserved URL
    characters (``&`` ``?`` ``#`` ``+`` ``%`` space). Unencoded they would
    silently corrupt the address of the history page.
    """
    _seed_tenant_row(_TENANT_A, "tenant-a")
    tricky_node = _seed_node(
        tenant_id=_TENANT_A,
        kind="vm",
        name="vm prod & staging",
    )

    session_id = _seed_session_sync(tenant_id=_TENANT_A)
    with respx.mock(assert_all_called=False):
        client = _authenticated_client(session_id)
        response = client.get(f"/ui/topology/node/{tricky_node}")
    assert response.status_code == 200, response.text
    assert 'href="/ui/topology/history/vm%20prod%20%26%20staging?kind=vm&amp;' in response.text


def test_table_filter_href_percent_encodes_filters_with_reserved_chars() -> None:
    """Sort-column hrefs URL-encode active ``kind`` / ``q`` filters.

    Regression test for ``table.html``: the previous template
    interpolated ``kind_filter`` and ``name_filter`` raw into the
    sort-column ``href`` / ``hx-get`` attributes, so a search string
    like ``prod & dev`` (or a kind containing reserved chars on a
    future vocabulary extension) would silently corrupt the URL.
    The template now pipes both through Jinja2's ``urlencode`` filter.
    """
    _seed_tenant_row(_TENANT_A, "tenant-a")
    _seed_node(tenant_id=_TENANT_A, kind="vm", name="vm-prod-and-dev")

    session_id = _seed_session_sync(tenant_id=_TENANT_A)
    with respx.mock(assert_all_called=False):
        client = _authenticated_client(session_id)
        # ``q`` contains an ``&`` and a space -- if interpolated raw
        # into the sort-column href, the resulting URL would parse
        # back as ``q=prod`` plus a stray ``dev`` segment.
        response = client.get("/ui/topology?q=prod%20%26%20dev")
    assert response.status_code == 200, response.text
    body = response.text
    # The sort-column hrefs carry the active filter back into the URL.
    # Both forms (literal+ and percent) are acceptable urlencode outputs;
    # Jinja2's filter uses ``%20`` for space rather than ``+``.
    assert "q=prod%20%26%20dev" in body
    # The raw form (with a bare ``&``) must NOT appear -- that would
    # mean the regression slipped back in.
    assert "q=prod & dev" not in body


# ---------------------------------------------------------------------------
# Filter form preserves the cross-link selection (?selected=) across keystrokes
# ---------------------------------------------------------------------------


def test_filter_form_preserves_selected_id_across_filter_keystrokes() -> None:
    """The filter form carries ``selected`` as a hidden input.

    Cross-link AC (issue #881): a graph -> table click sets
    ``?selected=<id>``; the table page highlights + scrolls the
    matching row. The filter form is HTMX-wired with
    ``hx-include="closest form"`` + ``hx-push-url="true"``, so on
    the first filter keystroke HTMX collects only the inputs that
    live inside the form. Without an explicit ``selected`` hidden
    input the cross-link payload is dropped from the rebuilt URL
    and the row highlight is lost on the very first keystroke,
    directly subverting the cross-link AC.

    This test seeds a node, requests the table with the matching
    ``?selected=`` payload, and asserts the rendered filter form
    carries the id as a hidden input alongside ``sort`` / ``direction``
    so HTMX picks it up on every swap.
    """
    _seed_tenant_row(_TENANT_A, "tenant-a")
    target_id = _seed_node(tenant_id=_TENANT_A, kind="vm", name="vm-keep-selected")

    session_id = _seed_session_sync(tenant_id=_TENANT_A)
    with respx.mock(assert_all_called=False):
        client = _authenticated_client(session_id)
        response = client.get(f"/ui/topology?selected={target_id}")
    assert response.status_code == 200, response.text
    body = response.text
    # The selected hidden input rides inside the filter form. The
    # exact tag shape mirrors the existing sort/direction hidden
    # inputs so HTMX collects it on every swap.
    expected = f'<input type="hidden" name="selected" value="{target_id}" />'
    assert expected in body, (
        "filter form is missing the selected hidden input -- "
        "cross-link will be dropped on first keystroke"
    )


def test_a_selected_node_outside_the_list_comes_first_and_says_so() -> None:
    """From the map a person can select a node that the filter or the limit hides."""
    _seed_tenant_row(_TENANT_A, "tenant-a")
    for name in ("vm-1", "vm-2"):
        _seed_node(tenant_id=_TENANT_A, kind="vm", name=name)
    chosen = _seed_node(tenant_id=_TENANT_A, kind="host", name="z-host")
    session_id = _seed_session_sync(tenant_id=_TENANT_A)
    client = _authenticated_client(session_id)

    def names(query: str, **headers: str) -> tuple[list[str], str]:
        body = client.get(f"/ui/topology?{query}&selected={chosen}", headers=headers).text
        return _names(body), body

    for query in ("sort=name&kind=vm", "sort=name&limit=2"):
        for headers in ({}, {"HX-Request": "true"}):
            shown, body = names(query, **headers)
            assert shown == ["z-host", "vm-1", "vm-2"], (query, headers)
            assert body.count('data-test="selected-pinned"') == 1
            assert body.count('data-selected="true"') == 1
    shown, body = names("kind=pod")
    assert shown == ["z-host"] and "No nodes match the current filter." in body
    # A node that the list has is not shown twice.
    shown, body = names("kind=host")
    assert shown == ["z-host"] and "selected-pinned" not in body


def test_a_selected_node_of_another_tenant_looks_like_one_that_never_existed() -> None:
    _seed_tenant_row(_TENANT_A, "tenant-a")
    _seed_tenant_row(_TENANT_B, "tenant-b")
    _seed_node(tenant_id=_TENANT_A, kind="vm", name="vm-1")
    foreign = _seed_node(tenant_id=_TENANT_B, kind="vm", name="secret-vm")
    client = _authenticated_client(_seed_session_sync(tenant_id=_TENANT_A))
    answers = []
    for node_id in (foreign, uuid.uuid4()):
        response = client.get(f"/ui/topology?selected={node_id}", headers={"HX-Request": "true"})
        assert response.status_code == 200
        assert "The selected node was not found." in response.text
        assert "secret-vm" not in response.text and "data-selected" not in response.text
        answers.append(response.text.replace(str(node_id), "id"))
    assert answers[0] == answers[1]


def _drawer_links(body: str) -> dict[str, dict[str, str]]:
    """Path -> parameters of the links in a drawer."""
    links = [urlsplit(unescape(href)) for href in re.findall(r'href="([^"]*)"', body)]
    return {link.path: dict(parse_qsl(link.query)) for link in links}


def test_drawer_links_keep_the_filters_of_the_page() -> None:
    _seed_tenant_row(_TENANT_A, "tenant-a")
    node = _seed_node(tenant_id=_TENANT_A, kind="vm", name="vm-1")
    client = _authenticated_client(_seed_session_sync(tenant_id=_TENANT_A))

    def links(page: str) -> dict[str, dict[str, str]]:
        response = client.get(f"/ui/topology/node/{node}", headers={"HX-Current-URL": page})
        assert response.status_code == 200, response.text
        return _drawer_links(response.text)

    # The last of the focused views: "Path to here".
    own_view = {"mode": "path", "to": str(node), "selected": str(node)}
    own_history = {"kind": "vm", "node_id": str(node)}
    for path in ("/ui/topology", "/ui/topology/estate"):
        page = f"https://meho.test{path}?kind=pod&q=a%26b%22%3E&drift=24h&selected=x&evil=1"
        found = links(page)
        filters = {"q": 'a&b">', "drift": "24h"}
        assert found["/ui/topology/estate"] == own_view | filters | {"kind": "pod"}
        assert found["/ui/topology/history/vm-1"] == own_history | filters | {"filter_kind": "pod"}
    # Another page, a filter that is too long, and nonsense give plain links.
    for page in (
        "https://meho.test/ui/sensors?kind=pod",
        f"https://meho.test/ui/topology?kind={'x' * 65}",
        "https://[broken/ui/topology?kind=pod",
        "https://meho.test/ui/topology?" + "&".join(["kind=pod"] * 60),
    ):
        found = links(page)
        assert found["/ui/topology/estate"] == own_view, page
        assert found["/ui/topology/history/vm-1"] == own_history, page


def test_drawer_links_to_the_focused_views_by_node_id() -> None:
    """Every link names the node by its id: two targets can have the same names."""
    _seed_tenant_row(_TENANT_A, "tenant-a")
    node_id = _seed_node(tenant_id=_TENANT_A, kind="vm", name="vm-drawer-test")
    client = _authenticated_client(_seed_session_sync(tenant_id=_TENANT_A))
    body = client.get(f"/ui/topology/node/{node_id}").text
    links = body.split('data-test="focus-links"')[1].split("</nav>")[0]
    for mode, end in (
        ("impact", "focus"),
        ("root-cause", "focus"),
        ("path", "focus"),
        ("path", "to"),
    ):
        assert f"/ui/topology/estate?mode={mode}&amp;{end}={node_id}" in links


# ---------------------------------------------------------------------------
# The two views: estate map and table
# ---------------------------------------------------------------------------


def test_the_table_links_to_the_estate_map_as_its_only_other_view() -> None:
    _seed_tenant_row(_TENANT_A, "tenant-a")
    client = _authenticated_client(_seed_session_sync(tenant_id=_TENANT_A))
    page = client.get("/ui/topology").text
    assert re.findall(r'data-topology-view="(.*?)"', page) == ["estate"]


def test_a_row_opens_its_node_on_the_estate_map() -> None:
    _seed_tenant_row(_TENANT_A, "tenant-a")
    node_id = _seed_node(tenant_id=_TENANT_A, kind="vm", name="a&b")
    client = _authenticated_client(_seed_session_sync(tenant_id=_TENANT_A))
    body = client.get("/ui/topology").text
    assert f'href="/ui/topology/estate?selected={node_id}"' in body
    body = client.get("/ui/topology", params={"kind": "vm", "q": "a&"}).text
    assert f'href="/ui/topology/estate?selected={node_id}&kind=vm&q=a%26"' in body


def test_table_marks_selected_row() -> None:
    """``?selected=<id>`` marks the matching row, and only that one."""
    _seed_tenant_row(_TENANT_A, "tenant-a")
    _seed_node(tenant_id=_TENANT_A, kind="vm", name="vm-not-selected")
    selected = _seed_node(tenant_id=_TENANT_A, kind="vm", name="vm-target")
    client = _authenticated_client(_seed_session_sync(tenant_id=_TENANT_A))
    body = client.get(f"/ui/topology?view=table&selected={selected}").text
    assert body.count('data-selected="true"') == 1
    assert "/ui/static/src/app/topology-table.js" in body


# ---------------------------------------------------------------------------
# Kind-filter dropdown -- sourced from the closed enum, not the current page
# ---------------------------------------------------------------------------


def test_kind_dropdown_lists_all_kinds_regardless_of_active_filter() -> None:
    """The kind dropdown surfaces the closed enum even when a filter narrows rows.

    Before the fix the dropdown was derived from the current page's
    rows (``sorted({node.kind for node in nodes})``); applying
    ``?kind=vm`` left the dropdown with only ``vm`` as an option,
    blocking the operator from switching kinds without manually
    editing the URL. The dropdown is now sourced from
    ``WELL_KNOWN_NODE_KINDS`` so the documented core set stays available.

    The acceptance shape also covers the "paged out" sibling failure:
    51 ``vm`` rows + 1 ``target`` row at the default limit=50 would
    show only ``vm`` in the dropdown under the old derivation.
    """
    _seed_tenant_row(_TENANT_A, "tenant-a")
    # Seed enough vm rows to push past the default page limit (50)
    # plus one target row that would otherwise be paged off.
    for index in range(51):
        _seed_node(tenant_id=_TENANT_A, kind="vm", name=f"vm-{index:03d}")
    _seed_node(tenant_id=_TENANT_A, kind="target", name="target-paged-off")

    session_id = _seed_session_sync(tenant_id=_TENANT_A)
    with respx.mock(assert_all_called=False):
        client = _authenticated_client(session_id)
        # Apply ``?kind=vm`` -- under the old derivation this would
        # collapse the dropdown to ``vm`` alone.
        response = client.get("/ui/topology?kind=vm")
    assert response.status_code == 200, response.text
    body = response.text
    # Both kinds plus several others from the closed enum render as
    # ``<option>`` rows.
    assert '<option value="vm"' in body
    assert '<option value="target"' in body
    # Sanity: a few more members from db.models.WELL_KNOWN_NODE_KINDS.
    assert '<option value="host"' in body
    assert '<option value="datastore"' in body


# ---------------------------------------------------------------------------
# Route mounting -- the real router wins the path lookup
# ---------------------------------------------------------------------------


def test_real_topology_route_wins_over_stub() -> None:
    """The G10.5-T1 route is registered before the chassis stub.

    Without the explicit ``include_router`` ordering in
    :func:`meho_backplane.ui.routes.build_router`, FastAPI's
    first-match-wins lookup would route ``/ui/topology`` to the
    chassis "Coming soon" stub instead of the real table view. This
    test pins the ordering invariant.
    """
    _seed_tenant_row(_TENANT_A, "tenant-a")
    _seed_node(tenant_id=_TENANT_A, kind="vm", name="vm-route-pinner")

    session_id = _seed_session_sync(tenant_id=_TENANT_A)
    with respx.mock(assert_all_called=False):
        client = _authenticated_client(session_id)
        response = client.get("/ui/topology")
    assert response.status_code == 200
    # The real view renders the seeded row + the H1; the stub
    # renders "Coming soon". Either marker would do; checking the
    # H1 marker is the cheapest discriminator.
    assert "vm-route-pinner" in response.text
    assert "Coming soon" not in response.text


def test_topology_route_not_shadowed_in_openapi_schema() -> None:
    """Regression: the real /ui/topology route must own the OpenAPI schema.

    Runtime first-match-wins serves the real table route (pinned by
    :func:`test_real_topology_route_wins_over_stub`), but FastAPI's
    ``get_openapi()`` lets a later-registered route at the same path
    *overwrite* an earlier one in the schema. The chassis ``topology``
    stub used to register ``GET /ui/topology`` and shadowed the real
    route in the generated ``cli/api/openapi.json`` (the CLI front-end
    of the feature). The stub entry was removed; this asserts the
    generated schema documents the real table route's query params and
    that the node-detail route declares its 404.
    """
    app = _build_app()
    schema = app.openapi()

    topology_op = schema["paths"]["/ui/topology"]["get"]
    param_names = {p["name"] for p in topology_op.get("parameters", [])}
    assert {"sort", "direction", "kind", "q", "limit", "view"} <= param_names, (
        f"GET /ui/topology OpenAPI op is missing the real table query params; "
        f"got {sorted(param_names)!r} — the chassis stub is shadowing the real "
        "route in the schema again."
    )

    node_op = schema["paths"]["/ui/topology/node/{node_id}"]["get"]
    assert "404" in node_op["responses"], (
        "GET /ui/topology/node/{node_id} must declare a 404 response in the "
        "OpenAPI schema (the handler returns 404 for missing/cross-tenant ids)."
    )
