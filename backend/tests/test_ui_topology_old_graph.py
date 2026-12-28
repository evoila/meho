# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``/ui/topology?view=graph``, the address of the graph that the estate map replaced.

Bookmarks and old messages of agents still have it. It must lead to the same
thing on the estate page, and never to an error page or another tenant's node.
That the page then shows it is tested in ``browser/topology_browser.py``.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import pytest
import respx
from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError
from structlog.testing import capture_logs

from meho_backplane.auth.jwt import clear_jwks_cache
from meho_backplane.db.engine import get_sessionmaker, reset_engine_for_testing
from meho_backplane.db.models import (
    GraphEdge,
    GraphNode,
    Sensor,
    ServicePrincipalReadScope,
    Target,
    Tenant,
)
from meho_backplane.operations import _target_connector_limit
from meho_backplane.operations._target_connector_limit import connector_limit
from meho_backplane.settings import get_settings
from meho_backplane.targets.caller_view import NoTargetViewError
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
from meho_backplane.ui.csrf import CSRFMiddleware
from meho_backplane.ui.paths import static_root_dir
from meho_backplane.ui.routes import build_router as build_ui_router
from meho_backplane.ui.routes.topology import old_graph as old_graph_route
from meho_backplane.ui.routes.topology.estate import _FOCUS_STEPS
from meho_backplane.ui.templating import reset_templating_for_testing
from tests._oidc_jwt_helpers import (
    make_rsa_keypair,
    mint_token,
    mock_discovery_and_jwks,
    public_jwks,
)
from tests._ui_role_helpers import allow_ui_operator_role
from tests.conftest import DEFAULT_AUDIENCE, DEFAULT_ISSUER
from tests.fixtures.topology_estate_10k import use_scoped_identity


@pytest.fixture(autouse=True)
def _ui_operator_role(monkeypatch: pytest.MonkeyPatch) -> None:
    """The console pages under test sit behind the ``operator`` role check."""
    allow_ui_operator_role(monkeypatch)


# ---------------------------------------------------------------------------
# Fixtures + helpers
# ---------------------------------------------------------------------------


_BACKPLANE_URL = "https://meho.test"

# Two stable tenant ids -- same shape as the T1 suite. Cross-tenant
# isolation assertion uses them directly.
_TENANT_A = uuid.UUID("11111111-1111-1111-1111-111111111111")
_TENANT_B = uuid.UUID("22222222-2222-2222-2222-222222222222")


@pytest.fixture(autouse=True)
def _bff_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Pin chassis + BFF env vars for every test.

    Mirrors :func:`backend.tests.test_ui_topology_table._bff_env` so
    cache + global-state resets happen on both setup + teardown.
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
    """Construct a minimal FastAPI app wired for the topology page tests."""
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
    source: str = "auto",
    source_scope: str | None = None,
    removed: bool = False,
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
                    properties={},
                    discovered_by=discovered_by,
                    first_seen=datetime.now(UTC),
                    last_seen=None if removed else datetime.now(UTC),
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
    properties: dict[str, object] | None = None,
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
                    properties=dict(properties) if properties else {},
                    discovered_by=discovered_by,
                    first_seen=datetime.now(UTC),
                    last_seen=datetime.now(UTC),
                ),
            )

    asyncio.run(_do())
    return edge_id


def _seed_sensor(
    *,
    tenant_id: uuid.UUID,
    graph_node_id: uuid.UUID,
    name: str = "host-health",
    last_state: str = "ok",
    severity: str = "critical",
) -> uuid.UUID:
    """Insert one active ``sensor`` row bound directly to *graph_node_id*."""
    sensor_id = uuid.uuid4()
    now = datetime.now(UTC)

    async def _do() -> None:
        sessionmaker = get_sessionmaker()
        async with sessionmaker() as session, session.begin():
            session.add(
                Sensor(
                    id=sensor_id,
                    tenant_id=tenant_id,
                    name=name,
                    connector_id="vmware-rest-9.x",
                    op_id="vmware.host.get",
                    target={},
                    graph_node_id=graph_node_id,
                    params={},
                    assertion={"path": "$.status", "op": "eq", "value": "green"},
                    status="active",
                    cadence_kind="interval",
                    interval_seconds=60,
                    severity=severity,
                    last_state=last_state,
                    last_value="green" if last_state == "ok" else "red",
                    last_evaluated_at=now,
                    state_since=now,
                    created_by_sub="topology-test-operator",
                )
            )

    asyncio.run(_do())
    return sensor_id


def _seed_session_sync(
    *,
    tenant_id: uuid.UUID,
    operator_sub: str = "op-42",
    access_token: str = "access-token-plaintext",
    lifetime: timedelta = timedelta(hours=1),
) -> uuid.UUID:
    """Create a ``web_session`` row directly and return its UUID."""

    async def _do() -> uuid.UUID:
        sessionmaker = get_sessionmaker()
        async with sessionmaker() as session, session.begin():
            decrypted = await create_session(
                session,
                operator_sub=operator_sub,
                tenant_id=tenant_id,
                access_token=access_token,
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


_ESTATE = "/ui/topology/estate"
_TABLE = "/ui/topology"


_KEY = make_rsa_keypair("kid-old-graph")
_SERVICE_SUB = "login-of-a-service"
_SECRET = "made-up-password-4791"


def _signed_in(
    tenant_id: uuid.UUID, *, sub: str = "op-42", principal_kind: str | None = None
) -> TestClient:
    """A client whose session holds a real signed token. The caller mocks the key server."""
    token = mint_token(
        _KEY,
        sub=sub,
        tenant_id=str(tenant_id),
        principal_kind=principal_kind,
        extra_claims={"azp": f"{sub}-client"} if principal_kind else None,
    )
    return _authenticated_client(
        _seed_session_sync(tenant_id=tenant_id, operator_sub=sub, access_token=token)
    )


@pytest.fixture
def client(_bff_env: None) -> Iterator[TestClient]:
    """A person of tenant A. Tenant B has a node with a name that A does not have."""
    _seed_tenant_row(_TENANT_A, "tenant-a")
    _seed_tenant_row(_TENANT_B, "tenant-b")
    _seed_node(tenant_id=_TENANT_B, kind="vm", name="only-in-b")
    with respx.mock(assert_all_called=False) as mock:
        mock_discovery_and_jwks(mock, public_jwks(_KEY))
        yield _signed_in(_TENANT_A)


def _leads_to(client: TestClient, **query: object) -> tuple[str, dict[str, str]]:
    """The path and the parameters that an old address with *query* leads to."""
    response = client.get(_TABLE, params={"view": "graph", **query})  # type: ignore[arg-type]
    assert response.status_code == 303, response.text
    assert response.headers["cache-control"] == "no-store"
    address = urlsplit(response.headers["location"])
    assert (address.scheme, address.netloc) == ("", "")
    return address.path, dict(parse_qsl(address.query, strict_parsing=bool(address.query)))


def test_without_a_session_the_person_signs_in_first() -> None:
    response = TestClient(_build_app(), follow_redirects=False).get(f"{_TABLE}?view=graph")
    assert response.status_code == 302
    assert response.headers["location"].startswith("/ui/auth/login?return_to=")


def test_the_whole_graph_leads_to_the_whole_estate(client: TestClient) -> None:
    assert _leads_to(client) == (_ESTATE, {})


def test_the_filters_and_the_selected_node_go_along(client: TestClient) -> None:
    kept = {"kind": "vm", "q": 'a&b=c #"><', "drift": "2026-12-01T10:00:00+00:00"}
    kept["selected"] = str(uuid.uuid4())
    # The order of the table and names nobody knows stay behind.
    more = {"sort": "kind", "limit": 7, "next": "https://elsewhere.example.test/"}
    assert _leads_to(client, **kept, **more) == (_ESTATE, kept)


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ({}, {"mode": "impact"}),
        ({"direction": "dependents", "depth": 1}, {"mode": "impact", "hops": "1"}),
        ({"direction": "asc", "to": ""}, {"mode": "impact"}),
        # The estate page looks at most three steps far.
        ({"direction": "dependencies", "depth": 16}, {"mode": "root-cause", "hops": "3"}),
        ({"kind": "vm", "drift": "24h"}, {"mode": "impact", "kind": "vm", "drift": "24h"}),
    ],
)
def test_the_view_around_a_named_node_leads_to_the_same_node(
    client: TestClient, query: dict[str, object], expected: dict[str, str]
) -> None:
    node = _seed_node(tenant_id=_TENANT_A, kind="host", name="host & 1")
    assert _leads_to(client, **{"from": "host & 1", **query}) == (
        _ESTATE,
        {"focus": str(node), **expected},
    )


@pytest.mark.parametrize(
    ("max_hops", "steps"), [(None, None), (1, "4"), (4, "4"), (5, "8"), (16, "16")]
)
def test_a_path_leads_to_the_same_path(
    client: TestClient, max_hops: int | None, steps: str | None
) -> None:
    start = _seed_node(tenant_id=_TENANT_A, kind="vm", name="app")
    end = _seed_node(tenant_id=_TENANT_A, kind="host", name="esxi")
    limit = {} if max_hops is None else {"max_hops": max_hops}
    path, query = _leads_to(client, **{"from": "app", "to": "esxi", **limit})
    assert path == _ESTATE
    assert query.pop("hops", None) == steps
    assert query == {"mode": "path", "focus": str(start), "to": str(end)}
    # The page takes only the steps that it offers.
    (offered,) = [choices for name, _, choices, _ in _FOCUS_STEPS if name == "path"]
    assert steps is None or int(steps) in offered


def test_a_name_that_two_nodes_have(client: TestClient) -> None:
    """The kind or the id says which one. Without them the table lists both."""

    async def _scoped() -> None:
        async with get_sessionmaker()() as session, session.begin():
            await use_scoped_identity(session)

    asyncio.run(_scoped())
    one, two = (
        _seed_node(
            tenant_id=_TENANT_A,
            kind="namespace",
            name="default",
            source_scope=f"target:{uuid.uuid4()}",
        )
        for _ in range(2)
    )
    pool = _seed_node(tenant_id=_TENANT_A, kind="pool", name="default")
    named = {"from": "default", "from_kind": "namespace"}
    assert _leads_to(client, **named, from_id=two)[1]["focus"] == str(two)
    assert _leads_to(client, **{"from": "default", "from_kind": "pool"})[1]["focus"] == str(pool)
    table = (_TABLE, {"view": "table", "q": "default", "kind": "namespace"})
    assert _leads_to(client, **named) == table
    answer = client.get(f"{_TABLE}?view=graph&from=default&from_kind=namespace")
    page = client.get(answer.headers["location"]).text
    assert str(one) in page and str(two) in page and str(pool) not in page
    # Also when it is the other end of a path.
    ends = {"from": "default", "from_id": one, "to": "default", "to_kind": "namespace"}
    assert _leads_to(client, **ends) == table


def test_a_name_that_no_live_node_has_leads_to_the_table(client: TestClient) -> None:
    """A node of another tenant looks like one that never existed."""
    _seed_node(tenant_id=_TENANT_A, kind="vm", name="gone", removed=True)
    _seed_node(
        tenant_id=_TENANT_A, kind="vm", name="set-aside", source_scope=f"legacy:{uuid.uuid4()}"
    )
    for name in ("never-there", "gone", "set-aside", "only-in-b"):
        assert _leads_to(client, **{"from": name}) == (_TABLE, {"view": "table", "q": name})
    page = client.get(f"{_TABLE}?view=table&q=only-in-b").text
    assert "No nodes match the current filter." in page


def test_an_old_page_that_is_still_open_goes_to_the_estate_page(client: TestClient) -> None:
    """It asks again and again with htmx, which would put the new page into the old one."""
    response = client.get(f"{_TABLE}?view=graph&q=web", headers={"HX-Request": "true"})
    assert (response.status_code, response.content) == (204, b"")
    assert response.headers["HX-Redirect"] == f"{_ESTATE}?q=web"
    assert "location" not in response.headers


@pytest.mark.parametrize(
    "query",
    [
        "view=hologram",
        "view=graph&selected=not-a-uuid",
        "view=graph&from=app&depth=0",
        "view=graph&from=app&to=esxi&max_hops=17",
        f"view=graph&drift={'x' * 65}",
        # These two are for the old address only.
        "view=table&direction=dependencies",
    ],
)
def test_a_value_that_is_not_allowed_is_refused(client: TestClient, query: str) -> None:
    assert client.get(f"{_TABLE}?{query}").status_code == 422


def test_no_page_links_to_the_old_address(client: TestClient) -> None:
    node = _seed_node(tenant_id=_TENANT_A, kind="vm", name="vm-1")
    for path in (_TABLE, f"/ui/topology/node/{node}"):
        page = client.get(path)
        assert page.status_code == 200, path
        assert "view=graph" not in page.text, path


# --- Text from outside in the address -----------------------------------------


@pytest.mark.parametrize("htmx", [False, True])
@pytest.mark.parametrize(
    "text",
    [
        "//evil.example",
        "https://evil.example",
        "\\\\evil.example",
        "a\r\nSet-Cookie: stolen=1",
        "\r\nLocation: https://evil.example",
    ],
)
def test_text_in_the_address_stays_a_value(client: TestClient, text: str, htmx: bool) -> None:
    """It never becomes the host, a second header or a parameter of its own."""
    headers = {"HX-Request": "true"} if htmx else {}
    for query, path, expected in (
        ({"from": text}, _TABLE, {"view": "table", "q": text}),
        ({"q": text}, _ESTATE, {"q": text}),
    ):
        response = client.get(_TABLE, params={"view": "graph", **query}, headers=headers)
        assert response.status_code == (204 if htmx else 303)
        raw = response.headers["hx-redirect" if htmx else "location"]
        assert raw.startswith(f"{path}?") and "\r" not in raw and "\n" not in raw
        address = urlsplit(raw)
        assert (address.scheme, address.netloc, address.path) == ("", "", path)
        assert dict(parse_qsl(address.query)) == expected
        assert "set-cookie" not in response.headers


def test_an_id_of_another_tenant_tells_nothing(client: TestClient) -> None:
    """The id goes along as it came, whether it is a node or not. The estate page checks it."""
    theirs = _seed_node(tenant_id=_TENANT_B, kind="vm", name="secret-in-b")
    for node in (theirs, uuid.uuid4()):
        assert _leads_to(client, **{"from": "any-name"}, from_id=node) == (
            _ESTATE,
            {"mode": "impact", "focus": str(node)},
        )
        # The name of the other end is looked up in the person's own tenant.
        ends = {"from": "any-name", "from_id": node, "to": "secret-in-b"}
        assert _leads_to(client, **ends) == (_TABLE, {"view": "table", "q": "secret-in-b"})


# --- What the caller may see ---------------------------------------------------


@pytest.fixture
def scoped(client: TestClient) -> dict[str, uuid.UUID]:
    """Tenant A: a target that the caller may see, one that they may not, and no target.

    ``shared`` is a node of all three, ``pair`` only of the two that are hidden.
    """
    targets = {name: uuid.uuid4() for name in ("vc-visible", "vc-hidden")}

    async def _seed() -> None:
        async with get_sessionmaker()() as session, session.begin():
            await use_scoped_identity(session)
            session.add_all(
                Target(
                    id=target_id,
                    tenant_id=_TENANT_A,
                    name=name,
                    product="vmware",
                    host=f"{name}.example.test",
                    port=443,
                    auth_model="shared_service_account",
                )
                for name, target_id in targets.items()
            )

    asyncio.run(_seed())

    def _node(name: str, target: str | None) -> uuid.UUID:
        target_id = targets[target] if target else None
        return _seed_node(
            tenant_id=_TENANT_A,
            kind="host",
            name=name,
            target_id=target_id,
            source="auto" if target else "curated",
            source_scope=f"target:{target_id}" if target else None,
        )

    return {
        "app": _node("app", "vc-visible"),
        "esxi": _node("esxi", "vc-visible"),
        "shared": _node("shared", "vc-visible"),
        "hidden-shared": _node("shared", "vc-hidden"),
        "unassigned-shared": _node("shared", None),
        "secret-host": _node("secret-host", "vc-hidden"),
        "rack": _node("rack", None),
        "hidden-pair": _node("pair", "vc-hidden"),
        "unassigned-pair": _node("pair", None),
    }


def _check_only_visible_names_are_found(caller: TestClient, nodes: dict[str, uuid.UUID]) -> None:
    app, esxi, shared = (str(nodes[name]) for name in ("app", "esxi", "shared"))
    assert _leads_to(caller, **{"from": "app"}) == (_ESTATE, {"mode": "impact", "focus": app})
    path = {"mode": "path", "focus": app}
    assert _leads_to(caller, **{"from": "app", "to": "esxi"}) == (_ESTATE, {**path, "to": esxi})

    # A hidden node, and a name of several hidden nodes, look like a name of no node.
    for name in ("never-there", "secret-host", "rack", "pair"):
        table = (_TABLE, {"view": "table", "q": name})
        for query in (
            {"from": name},
            {"from": name, "to": "app"},
            {"from": "app", "to": name},
            {"from": "app", "from_id": app, "to": name},
        ):
            assert _leads_to(caller, **query) == table, query
        kind = {"from": name, "from_kind": "host"}
        assert _leads_to(caller, **kind) == (_TABLE, {**table[1], "kind": "host"})
        polled = caller.get(
            _TABLE, params={"view": "graph", "from": name}, headers={"HX-Request": "true"}
        )
        assert polled.headers["hx-redirect"] == f"{_TABLE}?view=table&q={name}"

    # Hidden nodes with the same name do not make a visible one ambiguous.
    assert _leads_to(caller, **{"from": "shared"})[1] == {"mode": "impact", "focus": shared}
    assert _leads_to(caller, **{"from": "app", "to": "shared"})[1] == {**path, "to": shared}


def test_a_service_login_finds_only_names_in_its_read_scope(scoped: dict[str, uuid.UUID]) -> None:
    async def _scope() -> None:
        async with get_sessionmaker()() as session, session.begin():
            session.add(
                ServicePrincipalReadScope(
                    tenant_id=_TENANT_A,
                    principal_sub=_SERVICE_SUB,
                    entries=[{"target_name_pattern": "vc-visible"}],
                    set_by_sub="person-admin",
                    set_at=datetime.now(UTC),
                )
            )

    asyncio.run(_scope())
    service = _signed_in(_TENANT_A, sub=_SERVICE_SUB, principal_kind="service")
    _check_only_visible_names_are_found(service, scoped)


def test_a_restricted_target_view_finds_only_names_in_it(
    client: TestClient, scoped: dict[str, uuid.UUID], monkeypatch: pytest.MonkeyPatch
) -> None:
    class _Allowed:
        impl_id, version, product = "allowed", "1.0", "allowed"

    async def _pick(target: Any, *, ingested: bool) -> Any:
        return _Allowed if target.name == "vc-visible" else None

    # With the whole tenant in view, the same person does find them.
    found = _leads_to(client, **{"from": "secret-host"})[1]
    assert found["focus"] == str(scoped["secret-host"])
    monkeypatch.setattr(_target_connector_limit, "_picked_connector_class", _pick)
    with connector_limit(frozenset({"allowed-1.0"})):
        _check_only_visible_names_are_found(client, scoped)


@pytest.mark.parametrize("query", [{"from": "app"}, {"from": "app", "to": "secret-host"}])
@pytest.mark.parametrize("htmx", [False, True])
@pytest.mark.parametrize(
    ("error", "error_class"),
    [
        (NoTargetViewError(), "NoTargetViewError"),
        (
            OperationalError("SELECT 1", {"password": _SECRET}, Exception(_SECRET)),
            "OperationalError",
        ),
        (ConnectionRefusedError(_SECRET), "ConnectionRefusedError"),
    ],
)
def test_a_failed_look_up_is_503_and_leads_nowhere(
    client: TestClient,
    scoped: dict[str, uuid.UUID],
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    error_class: str,
    htmx: bool,
    query: dict[str, str],
) -> None:
    def _fail(*_args: object) -> None:
        raise error

    monkeypatch.setattr(old_graph_route, "read_node_visibility", _fail)
    with capture_logs() as logs:
        response = client.get(
            _TABLE,
            params={"view": "graph", **query},
            headers={"HX-Request": "true"} if htmx else {},
        )
    assert response.status_code == 503
    assert response.json() == {"detail": "topology_old_graph_unavailable"}
    assert response.headers["cache-control"] == "no-store"
    assert "location" not in response.headers and "hx-redirect" not in response.headers
    (entry,) = [e for e in logs if e["event"] == "ui_topology_old_graph_unavailable"]
    assert entry == {
        "event": "ui_topology_old_graph_unavailable",
        "log_level": "warning",
        "tenant_id": str(_TENANT_A),
        "error_class": error_class,
    }
    assert _SECRET not in str(logs) and _SECRET not in response.text
