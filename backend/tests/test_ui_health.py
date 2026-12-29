# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The "Health & Sensors" page: ``GET /ui/checks``, and the old ``/ui/sensors``.

* It shows every Sensor of the tenant, also one on no dashboard, with its last
  answer, and the check dashboards above them. The worst comes first.
* The state is the one of now: a Sensor that is late, or never ran, has no
  current answer, also when its last answer was good.
* Filters, pages and the refresh every 30 seconds work on the server.
* Another tenant sees none of it, and the page changes nothing.

A small app with the session and CSRF middlewares, and a ``web_session`` row with a
real signed token. Sensors are stored as rows: the page only reads.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import respx
from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.testclient import TestClient

from meho_backplane.auth.jwt import clear_jwks_cache
from meho_backplane.auth.operator import TenantRole
from meho_backplane.checks import health
from meho_backplane.db.engine import get_sessionmaker, reset_engine_for_testing
from meho_backplane.db.models import CheckDashboard, CheckDashboardSensor, Sensor, Tenant
from meho_backplane.settings import get_settings
from meho_backplane.ui.auth import SESSION_COOKIE_NAME, UISessionMiddleware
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
from meho_backplane.ui.templating import reset_templating_for_testing
from tests._oidc_jwt_helpers import AUDIENCE as _DEFAULT_AUDIENCE
from tests._oidc_jwt_helpers import ISSUER as _DEFAULT_ISSUER
from tests._oidc_jwt_helpers import make_rsa_keypair as _make_rsa_keypair
from tests._oidc_jwt_helpers import mint_token as _mint_token
from tests._oidc_jwt_helpers import mock_discovery_and_jwks as _mock_discovery_and_jwks
from tests._oidc_jwt_helpers import public_jwks as _public_jwks

_BACKPLANE_URL = "https://meho.test"

_TENANT_A = uuid.UUID("11111111-1111-1111-1111-111111111111")
_TENANT_B = uuid.UUID("22222222-2222-2222-2222-222222222222")

_OP_OPERATOR = "op-operator"

#: One key for all requests of a test: MEHO keeps the public key that it read once.
_KEY = _make_rsa_keypair("ui-health")

_ASSERTION: dict[str, Any] = {
    "select": {"path": "$.count"},
    "compare": {"type": "threshold", "op": "lt", "critical": 10},
}


@pytest.fixture(autouse=True)
def _bff_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Pin chassis + BFF env vars for every test (mirrors the checks suite)."""
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", _DEFAULT_ISSUER)
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", _DEFAULT_AUDIENCE)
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


def _seed_tenant(tenant_id: uuid.UUID, slug: str) -> None:
    async def _do() -> None:
        sessionmaker = get_sessionmaker()
        async with sessionmaker() as session, session.begin():
            session.add(Tenant(id=tenant_id, slug=slug, name=f"Tenant {slug}"))

    asyncio.run(_do())


def _seed_sensor(
    *,
    tenant_id: uuid.UUID,
    name: str,
    status: str = "active",
    cadence_kind: str = "interval",
    last_state: str = "ok",
    last_value: Any = 3,
    op_id: str = "vmware.vm.list",
    evaluated: bool = True,
    last_evidence: dict[str, Any] | None = None,
    late: timedelta = timedelta(0),
) -> uuid.UUID:
    """Insert a Sensor ORM row directly (no connector / descriptor round-trip)."""
    now = datetime.now(UTC)
    sensor_id = uuid.uuid4()
    interval_seconds = 60 if cadence_kind == "interval" else None
    cron_expr = None if cadence_kind == "interval" else "0 * * * *"

    async def _do() -> None:
        sessionmaker = get_sessionmaker()
        async with sessionmaker() as session, session.begin():
            session.add(
                Sensor(
                    id=sensor_id,
                    tenant_id=tenant_id,
                    name=name,
                    connector_id="vmware-rest-9.0",
                    op_id=op_id,
                    target=None,
                    params={},
                    assertion=_ASSERTION,
                    status=status,
                    cadence_kind=cadence_kind,
                    interval_seconds=interval_seconds,
                    cron_expr=cron_expr,
                    timezone="UTC",
                    next_fire_at=now + timedelta(seconds=60) - late,
                    severity="critical",
                    for_seconds=0,
                    last_state=last_state,
                    last_value=last_value if evaluated else None,
                    last_evidence=(
                        (last_evidence or {"observed": last_value}) if evaluated else None
                    ),
                    last_evaluated_at=(now - timedelta(seconds=30) - late) if evaluated else None,
                    state_since=(now - timedelta(hours=1)) if evaluated else None,
                    identity_sub="__sensor__",
                    created_by_sub="op-admin",
                )
            )

    asyncio.run(_do())
    return sensor_id


def _seed_session_sync(*, tenant_id: uuid.UUID, access_token: str, operator_sub: str) -> uuid.UUID:
    async def _do() -> uuid.UUID:
        sessionmaker = get_sessionmaker()
        async with sessionmaker() as session, session.begin():
            decrypted = await create_session(
                session,
                operator_sub=operator_sub,
                tenant_id=tenant_id,
                access_token=access_token,
                refresh_token="refresh-token-plaintext",
                lifetime=timedelta(hours=1),
            )
            return decrypted.id

    return asyncio.run(_do())


def _client_with_role(
    *,
    tenant_id: uuid.UUID,
    operator_sub: str = _OP_OPERATOR,
    role: TenantRole = TenantRole.OPERATOR,
) -> tuple[TestClient, respx.MockRouter]:
    jwks = _public_jwks(_KEY)
    access_token = _mint_token(
        _KEY, sub=operator_sub, tenant_id=str(tenant_id), tenant_role=role.value
    )
    session_id = _seed_session_sync(
        tenant_id=tenant_id, access_token=access_token, operator_sub=operator_sub
    )
    mock = respx.mock(assert_all_called=False)
    mock.start()
    _mock_discovery_and_jwks(mock, jwks)
    client = TestClient(_build_app(), follow_redirects=False)
    client.cookies.set(SESSION_COOKIE_NAME, str(session_id))
    return client, mock


def _seed_dashboard(
    tenant_id: uuid.UUID, name: str, *sensor_ids: uuid.UUID, description: str | None = None
) -> uuid.UUID:
    dashboard_id = uuid.uuid4()

    async def _do() -> None:
        async with get_sessionmaker()() as session, session.begin():
            session.add(
                CheckDashboard(
                    id=dashboard_id,
                    tenant_id=tenant_id,
                    name=name,
                    description=description,
                    notify_min_state="critical",
                    created_by_sub="op-admin",
                )
            )
            await session.flush()
            session.add_all(
                CheckDashboardSensor(dashboard_id=dashboard_id, sensor_id=i) for i in sensor_ids
            )

    asyncio.run(_do())
    return dashboard_id


def _get(url: str, *, tenant_id: uuid.UUID = _TENANT_A, **more: Any) -> httpx.Response:
    client, mock = _client_with_role(tenant_id=tenant_id, role=more.pop("role", _OPERATOR))
    try:
        return client.get(url, **more)
    finally:
        mock.stop()


def _page(url: str = "/ui/checks", **more: Any) -> str:
    response = _get(url, **more)
    assert response.status_code == 200, response.text
    return response.text


def _names(html: str) -> list[str]:
    return re.findall(r'data-sensor-name="([^"]*)"', html)


def _tiles(html: str) -> dict[str, int]:
    found = re.findall(r'data-state-tile="(\w+)".*?tabular-nums">(\d+)<', html, re.S)
    return {state: int(count) for state, count in found}


_OPERATOR = TenantRole.OPERATOR
_HTMX = {"HX-Request": "true"}


@pytest.fixture
def tenants(_bff_env: None) -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_tenant(_TENANT_B, "tenant-b")


# --- who may open it ---------------------------------------------------------


@pytest.mark.parametrize("url", ["/ui/checks", "/ui/sensors"])
def test_without_a_session_the_answer_is_the_sign_in(url: str) -> None:
    with respx.mock(assert_all_called=False):
        response = TestClient(_build_app(), follow_redirects=False).get(url)
    assert response.status_code == 302
    assert response.headers["location"].startswith("/ui/auth/login?return_to=")


@pytest.mark.parametrize("url", ["/ui/checks", "/ui/sensors"])
def test_a_reader_is_refused(tenants: None, url: str) -> None:
    assert _get(url, role=TenantRole.READ_ONLY).status_code == 403


def test_another_tenant_sees_no_sensor_no_dashboard_and_no_count(tenants: None) -> None:
    ours = _seed_sensor(tenant_id=_TENANT_A, name="amber-disk", last_state="critical")
    theirs = _seed_sensor(tenant_id=_TENANT_B, name="cobalt-disk", last_state="critical")
    _seed_dashboard(_TENANT_A, "amber-board", ours)
    _seed_dashboard(_TENANT_B, "cobalt-board", theirs)
    for tenant, own, other in ((_TENANT_A, "amber", "cobalt"), (_TENANT_B, "cobalt", "amber")):
        for headers in ({}, _HTMX):
            html = _page("/ui/checks?dashboards=all", tenant_id=tenant, headers=headers)
            assert _names(html) == [f"{own}-disk"]
            assert f"{own}-board" in html
            assert other not in html
            assert _tiles(html)["critical"] == 1
        assert _names(_page(f"/ui/checks?q={other}", tenant_id=tenant)) == []


# --- the state of now --------------------------------------------------------


def test_a_row_shows_the_last_answer(tenants: None) -> None:
    _seed_sensor(tenant_id=_TENANT_A, name="vm-count", last_value=42)
    html = _page()
    assert _names(html) == ["vm-count"]  # on no dashboard, and still there
    assert "vmware.vm.list" in html
    assert ">42<" in html
    assert "Every minute" in html
    assert "badge-success" in html
    assert "On none" in html


def test_an_old_good_answer_is_not_shown_as_ok(tenants: None) -> None:
    _seed_sensor(tenant_id=_TENANT_A, name="late", last_state="ok", late=timedelta(days=2))
    _seed_sensor(tenant_id=_TENANT_A, name="fresh", last_state="ok", evaluated=False)
    html = _page()
    assert _tiles(html) == {"critical": 0, "degraded": 0, "unknown": 2, "skip": 0, "ok": 0}
    assert "badge-success" not in html
    assert "never ran" in html


def test_the_worst_comes_first(tenants: None) -> None:
    ids = {
        state: _seed_sensor(tenant_id=_TENANT_A, name=f"a-{state}", last_state=state)
        for state in ("ok", "degraded", "critical", "unknown")
    }
    _seed_sensor(tenant_id=_TENANT_A, name="a-paused", last_state="critical", status="paused")
    _seed_dashboard(_TENANT_A, "aaa-fine", ids["ok"])
    _seed_dashboard(_TENANT_A, "zzz-broken", ids["ok"], ids["critical"])
    html = _page()
    assert _names(html) == ["a-critical", "a-degraded", "a-unknown", "a-paused", "a-ok"]
    assert html.index("zzz-broken") < html.index("aaa-fine")
    assert "2 sensors: 1 critical, 1 ok" in html
    assert _tiles(html) == {"critical": 1, "degraded": 1, "unknown": 1, "skip": 1, "ok": 1}


def test_a_failed_call_shows_its_http_status(tenants: None) -> None:
    _seed_sensor(
        tenant_id=_TENANT_A,
        name="vm-count",
        last_state="unknown",
        last_value=None,
        last_evidence={
            "reason": "dispatch_not_ok",
            "dispatch_status": "error",
            "http_status": 404,
        },
    )
    assert 'data-testid="sensor-failed-call">Call failed: HTTP 404</div>' in _page()


def test_names_are_text_and_not_markup(tenants: None) -> None:
    bad = "<script>alert(1)</script>"
    sensor = _seed_sensor(tenant_id=_TENANT_A, name=bad, last_value={"a": "<b>x</b>"})
    _seed_dashboard(_TENANT_A, bad, sensor, description="<img src=x>")
    html = _page()
    assert bad not in html
    assert "<b>x</b>" not in html
    assert "<img src=x>" not in html


def test_an_empty_tenant_says_what_to_do(tenants: None) -> None:
    html = _page()
    assert "No sensor yet" in html
    assert "No dashboard yet" in html
    assert set(_tiles(html).values()) == {0}


# --- filters and pages -------------------------------------------------------


@pytest.mark.parametrize(
    ("query", "names"),
    [
        ("status=paused", ["disk-paused"]),
        ("status=active", ["cpu-bad", "disk-cron"]),
        ("cadence_kind=cron", ["disk-cron"]),
        ("state=critical", ["cpu-bad"]),
        ("state=skip", ["disk-paused"]),
        ("composed=yes", ["cpu-bad"]),
        ("composed=no", ["disk-paused", "disk-cron"]),
        ("q=DISK", ["disk-paused", "disk-cron"]),
        ("q=cron+disk", ["disk-cron"]),
        ("q=vmware.vm", ["cpu-bad", "disk-paused", "disk-cron"]),
        ("q=%25", []),
        ("q=disk&cadence_kind=cron&status=paused", []),
        ("status=bogus&cadence_kind=nope&state=%3Cb%3E&composed=1", None),
        ("status=&cadence_kind=&state=&composed=&q=+", None),
        ("page=999", None),
    ],
)
def test_a_filter_narrows_the_list(tenants: None, query: str, names: list[str] | None) -> None:
    bad = _seed_sensor(tenant_id=_TENANT_A, name="cpu-bad", last_state="critical")
    _seed_sensor(tenant_id=_TENANT_A, name="disk-paused", status="paused")
    _seed_sensor(tenant_id=_TENANT_A, name="disk-cron", cadence_kind="cron")
    _seed_dashboard(_TENANT_A, "board", bad)
    html = _page(f"/ui/checks?{query}")
    everything = ["cpu-bad", "disk-paused", "disk-cron"]
    assert _names(html) == (everything if names is None else names)
    if names == []:
        assert "No sensor matches" in html
    # The counts are of all Sensors, so a filter hides no trouble.
    assert _tiles(html)["critical"] == 1


@pytest.mark.parametrize("query", ["page=0", "page=x", "page=-1", f"q={'x' * 201}"])
def test_a_page_or_a_text_that_makes_no_sense_is_422(tenants: None, query: str) -> None:
    assert _get(f"/ui/checks?{query}").status_code == 422


def test_every_sensor_is_on_one_of_the_pages(tenants: None) -> None:
    for number in range(103):
        _seed_sensor(tenant_id=_TENANT_A, name=f"s-{number:03}")
    pages = [_page(f"/ui/checks?q=s-&page={n}") for n in (1, 2, 3)]
    assert [len(_names(p)) for p in pages] == [50, 50, 3]
    assert [n for p in pages for n in _names(p)] == [f"s-{n:03}" for n in range(103)]
    assert "of 103</span>" in pages[2]
    assert "/ui/checks?q=s-&amp;page=2#sensors" in pages[0]
    # A page that is gone shows the last one, so a refresh never shows an empty list.
    assert _names(_page("/ui/checks?q=s-&page=9")) == _names(pages[2])


def test_the_page_says_when_there_are_more_dashboards(tenants: None) -> None:
    for number in range(11):
        _seed_dashboard(_TENANT_A, f"board-{number:02}")
    some, everything = _page(), _page("/ui/checks?dashboards=all")
    assert some.count("data-dashboard-id") == 6
    assert "Show all 11" in some
    assert everything.count("data-dashboard-id") == 11
    assert "Show all" not in everything


# --- more than one answer can hold --------------------------------------------


def test_too_many_sensors_give_a_warning_and_the_worst_ones(
    tenants: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(health, "_MAX_SENSORS", 3)
    first = _seed_sensor(tenant_id=_TENANT_A, name="a-ok")
    _seed_sensor(tenant_id=_TENANT_A, name="b-ok")
    _seed_sensor(tenant_id=_TENANT_A, name="y-bad", last_state="critical")
    _seed_sensor(tenant_id=_TENANT_B, name="cobalt-disk", last_state="critical")
    exact = _page()
    assert "more sensors than this page reads" not in exact  # the cap itself is fine
    assert _names(exact) == ["y-bad", "a-ok", "b-ok"]

    _seed_sensor(tenant_id=_TENANT_A, name="a-paused", last_state="critical", status="paused")
    _seed_sensor(tenant_id=_TENANT_A, name="z-warm", last_state="degraded")
    for headers in ({}, _HTMX):
        html = _page(headers=headers)
        assert "more sensors than this page reads" in html
        assert "are for 3 of them" in html
        assert _names(html) == ["y-bad", "z-warm", "a-ok"]
        assert "of 3, 3 read</span>" in html
    # A part of the states of a dashboard would look like all of them.
    _seed_dashboard(_TENANT_A, "board", first)
    html = _page()
    assert "1 sensor</span>" in re.sub(r"\s+</span>", "</span>", html)
    assert "1 sensor:" not in html
    # "No match" is not the whole truth when a Sensor was not read.
    assert "one of the others can still match" in _page("/ui/checks?q=b-ok")
    assert "more sensors than" not in _page(tenant_id=_TENANT_B)


def test_too_many_dashboards_give_a_warning_and_the_newest_ones(
    tenants: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(health, "_MAX_DASHBOARDS", 7)
    sensor = _seed_sensor(tenant_id=_TENANT_A, name="vm-count")
    for number in range(7):
        _seed_dashboard(_TENANT_A, f"board-{number}", sensor)
    _seed_dashboard(_TENANT_B, "cobalt-board")
    exact = _page("/ui/checks?dashboards=all")
    assert "more dashboards than this page reads" not in exact
    assert "Show all 7" in _page()

    _seed_dashboard(_TENANT_A, "board-7", sensor)
    monkeypatch.setattr(health, "_MAX_PLACES", 7)
    html = _page("/ui/checks?dashboards=all")
    assert "It has the newest 7." in html
    assert html.count("data-dashboard-id") == 7
    assert "board-0" not in html
    assert html.count("1 sensor: 1 ok") == 7  # no dashboard on the page lost its Sensor
    some = _page()
    assert "Show 7</a>" in some
    assert "Show all" not in some
    assert "more dashboards than" not in _page(tenant_id=_TENANT_B)


# --- refresh, history and the old address -------------------------------------


def test_the_refresh_keeps_the_filters_and_brings_no_form(tenants: None) -> None:
    _seed_sensor(tenant_id=_TENANT_A, name="vm-count")
    page = _page("/ui/checks?q=vm&state=ok")
    assert 'hx-trigger="every 30s"' in page
    assert 'hx-get="/ui/checks?q=vm&amp;state=ok"' in page
    assert "hx-swap-oob" not in page
    part = _page("/ui/checks?q=vm&state=ok", headers=_HTMX)
    assert "<!doctype html>" not in part.lower()
    assert "<form" not in part
    assert part.count('id="health-sensors"') == 1
    assert re.search(r'id="health-overview"[^>]*hx-swap-oob="true"', part)
    # htmx asks for a page of the browser history: it needs the whole page.
    back = _page("/ui/checks", headers=_HTMX | {"HX-History-Restore-Request": "true"})
    assert "<!doctype html>" in back.lower()


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("/ui/sensors", "/ui/checks#sensors"),
        (
            "/ui/sensors?status=paused&cadence_kind=cron",
            "/ui/checks?status=paused&cadence_kind=cron#sensors",
        ),
        ("/ui/sensors?status=bogus&next=//evil.example", "/ui/checks#sensors"),
    ],
)
def test_the_old_address_leads_to_the_page(tenants: None, old: str, new: str) -> None:
    response = _get(old)
    assert response.status_code == 307
    assert response.headers["location"] == new


def test_the_page_changes_nothing(tenants: None) -> None:
    _seed_dashboard(_TENANT_A, "board", _seed_sensor(tenant_id=_TENANT_A, name="vm-count"))
    html = _page()
    for verb in ("hx-post", "hx-delete", "hx-put", "hx-patch", 'method="post"'):
        assert verb not in html
