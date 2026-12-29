# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The Automation workspace in a real browser: health, the schedule builder, the tabs.

* The schedule builder: a person picks days and a time and sees the next runs. No
  cron is typed. What the preview says is what MEHO stores.
* "Once": the person types a time of their own, and MEHO stores the same moment in UTC.
* The health page: a filter changes the list and the address, and a refresh keeps
  what the person types.
* A person of another tenant finds none of it, also not in a search field.

The app is the production app with two made-up tenants. The look of the pages is
checked in ``visual_hygiene_browser.py``.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import pytest
import respx
from cryptography.fernet import Fernet
from playwright.sync_api import Browser, Locator, Page, expect, sync_playwright
from sqlalchemy import select

from meho_backplane.auth.jwt import clear_jwks_cache
from meho_backplane.auth.operator import TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import ScheduledTrigger, Tenant
from meho_backplane.main import app
from meho_backplane.settings import get_settings
from meho_backplane.ui.auth.flow import clear_discovery_cache
from meho_backplane.ui.auth.session_store import create_session, reset_fernet_cache_for_testing
from tests._oidc_jwt_helpers import (
    AUDIENCE,
    ISSUER,
    make_rsa_keypair,
    mint_token,
    mock_discovery_and_jwks,
    public_jwks,
)
from tests.browser._automation_rows import first_rows, other_rows, row_id
from tests.browser._console import Console, open_console, serve_console

_A = uuid.UUID("11111111-1111-1111-1111-111111111111")
_B = uuid.UUID("22222222-2222-2222-2222-222222222222")
_WORD = {_A: "amber", _B: "cobalt"}
#: Everybody who signs in here, with their tenant and role.
_PEOPLE = {
    "admin": (_A, TenantRole.TENANT_ADMIN),
    "operator": (_A, TenantRole.OPERATOR),
    "other": (_B, TenantRole.TENANT_ADMIN),
}

type Site = tuple[Browser, str, dict[str, uuid.UUID]]


async def _seed(tokens: dict[str, str]) -> dict[str, uuid.UUID]:
    now, sessions = datetime.now(UTC), dict[str, uuid.UUID]()
    async with get_sessionmaker()() as session, session.begin():
        for tenant, word in _WORD.items():
            session.add(Tenant(id=tenant, slug=word, name=f"Tenant {word}"))
            await session.flush()
        # The second tenant has the agent and one dashboard, and nothing else.
        rows = first_rows(_B, _WORD[_B], now)
        session.add_all([rows[0], rows[-1]])
        session.add_all(first_rows(_A, _WORD[_A], now))
        await session.flush()
        session.add_all(other_rows(_A, _WORD[_A], now))
        for person, (tenant, role) in _PEOPLE.items():
            made = await create_session(
                session,
                operator_sub=f"made-up-{person}",
                tenant_id=tenant,
                access_token=tokens[person],
                refresh_token="made-up-refresh-token",
                lifetime=timedelta(hours=1),
                tenant_admin=role is TenantRole.TENANT_ADMIN,
            )
            sessions[person] = made.id
    return sessions


@pytest.fixture
def site(monkeypatch: pytest.MonkeyPatch) -> Iterator[Site]:
    def reset() -> None:
        get_settings.cache_clear()
        reset_fernet_cache_for_testing()
        clear_discovery_cache()
        clear_jwks_cache()

    for name, value in {
        "KEYCLOAK_ISSUER_URL": ISSUER,
        "KEYCLOAK_AUDIENCE": AUDIENCE,
        "VAULT_ADDR": "https://vault.test",
        "UI_SESSION_ENCRYPTION_KEY": Fernet.generate_key().decode(),
        "UI_KEYCLOAK_CLIENT_ID": "meho-web",
        "UI_KEYCLOAK_CLIENT_SECRET": "made-up-client-key",
    }.items():
        monkeypatch.setenv(name, value)
    reset()
    key = make_rsa_keypair("browser-automation")
    tokens = {
        person: mint_token(
            key, sub=f"made-up-{person}", tenant_id=str(tenant), tenant_role=role.value
        )
        for person, (tenant, role) in _PEOPLE.items()
    }
    sessions = asyncio.run(_seed(tokens))
    with respx.mock(assert_all_called=False) as router, serve_console(app) as url:
        mock_discovery_and_jwks(router, public_jwks(key))
        monkeypatch.setenv("BACKPLANE_URL", url)
        get_settings.cache_clear()
        with sync_playwright() as playwright:
            chromium = playwright.chromium.launch()
            yield chromium, url, sessions
            chromium.close()
    reset()


@contextmanager
def _console(site: Site, person: str = "admin", *, time_zone: str = "UTC") -> Iterator[Console]:
    """The console of one of :data:`_PEOPLE`, on a laptop in *time_zone*."""
    browser, url, sessions = site
    with open_console(browser, url, sessions[person], time_zone=time_zone) as console:
        console.page.set_viewport_size({"width": 1280, "height": 800})
        yield console


def _new_form(console: Console) -> Locator:
    console.open("/ui/scheduler")
    console.page.get_by_role("button", name="New schedule or trigger").click()
    form = console.page.locator("#scheduler-create-modal")
    expect(form).to_be_visible()
    return form


def _pick(page: Page, form: Locator, field: str, text: str) -> None:
    box = form.get_by_role("combobox", name=field, exact=True)
    box.fill(text)
    option = page.get_by_role("listbox").get_by_role("option")
    expect(option).to_have_count(1)
    option.click()


def _created(page: Page, form: Locator) -> None:
    with page.expect_navigation():
        form.get_by_role("button", name="Create", exact=True).click()


def _newest(site: Site) -> ScheduledTrigger:
    """The trigger that a test has made: the only one with a prompt of its own."""

    async def read() -> ScheduledTrigger:
        async with get_sessionmaker()() as session:
            rows = await session.scalars(select(ScheduledTrigger))
            (row,) = [r for r in rows if (r.inputs or {}).get("prompt") == "Test this."]
            return row

    # Playwright has a loop of its own in this thread.
    with ThreadPoolExecutor(1) as pool:
        return pool.submit(lambda: asyncio.run(read())).result()


def test_a_weekly_schedule_without_cron(site: Site) -> None:
    with _console(site) as console:
        page = console.page
        form = _new_form(console)
        preview = form.locator("#scheduler-cron-preview")
        # The first picture is a schedule already, so nobody starts at an empty form.
        expect(preview.locator("[data-cron-valid=true]")).to_be_visible()
        expect(form.get_by_label("Cron expression")).to_be_hidden()

        form.get_by_text("Weekly", exact=True).click()
        expect(form.get_by_label("Day of the month")).to_be_hidden()
        for day in ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday"):
            form.get_by_role("checkbox", name=day).set_checked(
                day in ("Tuesday", "Friday"), force=True
            )
        form.get_by_label("At", exact=True).fill("07:45")
        _pick(page, form, "Time zone", "tokyo")
        expect(preview).to_contain_text("Every Tuesday and Friday at 07:45")
        runs = preview.get_by_role("listitem")
        expect(runs).to_have_count(3)
        for number in range(3):
            expect(runs.nth(number)).to_have_text(
                re.compile(r"(Tue|Fri) \S+ 07:45 Asia/Tokyo\s+\S+ 22:45 UTC")
            )

        _pick(page, form, "Agent", "amber-morning")
        form.get_by_label("Prompt").fill("Test this.")
        _created(page, form)
        expect(page.locator("#scheduler-list")).to_contain_text("Every Tuesday and Friday at 07:45")
        made = _newest(site)
        assert (made.cron_expr, made.timezone) == ("45 7 * * 2,5", "Asia/Tokyo")
        assert made.agent_definition_id == row_id(_A, "agent")
        console.assert_clean()


def test_a_mistake_keeps_the_form_and_says_what_is_wrong(site: Site) -> None:
    with _console(site) as console:
        page = console.page
        form = _new_form(console)
        form.get_by_text("Weekly", exact=True).click()
        form.get_by_role("checkbox", name="Monday").set_checked(False, force=True)
        preview = form.locator("#scheduler-cron-preview")
        expect(preview).to_contain_text("Pick at least one day of the week.")
        _pick(page, form, "Agent", "amber-morning")
        form.get_by_label("Prompt").fill("Test this.")
        form.get_by_role("button", name="Create", exact=True).click()
        expect(form.get_by_role("alert")).to_contain_text("Pick at least one day of the week.")
        expect(form.get_by_label("Prompt")).to_have_value("Test this.")
        form.get_by_role("checkbox", name="Sunday").set_checked(True, force=True)
        expect(preview).to_contain_text("Every Sunday at")
        # The agent is still picked, so the second try works.
        _created(page, form)
        assert _newest(site).cron_expr.endswith("* * 0")
        console.assert_clean()


def test_the_keyboard_alone_picks_how_often(site: Site) -> None:
    with _console(site) as console:
        form = _new_form(console)
        form.get_by_role("radio", name="Daily").focus()
        console.page.keyboard.press("ArrowRight")
        expect(form.get_by_role("radio", name="Weekly")).to_be_checked()
        expect(form.get_by_role("group", name="Days of the week")).to_be_visible()
        console.assert_clean()


def test_once_is_the_time_of_the_person_and_is_stored_in_utc(site: Site) -> None:
    with _console(site, time_zone="Asia/Tokyo") as console:
        page = console.page
        form = _new_form(console)
        form.get_by_text("Once", exact=True).click()
        expect(form.locator("#scheduler-cadence")).to_be_hidden()
        year = datetime.now(UTC).year + 1
        form.get_by_label("Date and time").fill(f"{year}-07-01T08:30")
        expect(form.locator("[data-fire-at-hint]")).to_have_text(
            f"Runs at {year}-06-30 23:30 UTC. Your time zone is Asia/Tokyo."
        )
        _pick(page, form, "Agent", "amber-morning")
        form.get_by_label("Prompt").fill("Test this.")
        _created(page, form)
        fire_at = _newest(site).fire_at
        assert fire_at is not None
        assert fire_at.replace(tzinfo=UTC) == datetime(year, 6, 30, 23, 30, tzinfo=UTC)
        console.assert_clean()


def test_a_trigger_starts_when_one_sensor_gets_worse(site: Site) -> None:
    with _console(site) as console:
        page = console.page
        form = _new_form(console)
        form.get_by_text("When something happens", exact=True).click()
        form.get_by_text("A sensor changes", exact=True).click()
        _pick(page, form, "Sensor", "backup store zurich")
        form.get_by_label("Only when it gets worse").check()
        _pick(page, form, "Agent", "amber-morning")
        form.get_by_label("Prompt").fill("Test this.")
        _created(page, form)
        made = _newest(site)
        assert made.kind == "event"
        assert made.event_filter == {
            "source": {"kind": "sensor", "id": str(row_id(_A, "sensor-18"))},
            "worsening": True,
        }
        console.assert_clean()


def test_the_health_page_filters_without_a_reload(site: Site) -> None:
    with _console(site, "operator") as console:
        page = console.page
        console.open("/ui/checks")
        rows = page.locator("[data-sensor-name]")
        expect(rows).to_have_count(50)
        expect(rows.first).to_contain_text("critical")

        # The worst is one click away.
        tile = page.locator("[data-state-tile=critical]")
        count = int(tile.locator("span").first.inner_text())
        tile.click()
        page.wait_for_url("**/ui/checks?state=critical#sensors")
        expect(rows).to_have_count(count)

        search = page.get_by_role("searchbox", name="Search")
        search.press_sequentially("vienna", delay=20)
        expect(rows).to_have_count(1)
        expect(search).to_be_focused()
        expect(page).to_have_url(re.compile(r"q=vienna.*state=critical"))
        page.locator("select[name=state]").select_option("")
        expect(rows).to_have_count(6)

        # A refresh brings new data and takes nothing from the person.
        search.fill("vien")
        with page.expect_response(re.compile(r"/ui/checks")):
            page.evaluate(
                "htmx.ajax('GET', document.getElementById('health-sensors')"
                ".getAttribute('hx-get'), {target: '#health-sensors', swap: 'outerHTML'})"
            )
        expect(search).to_have_value("vien")
        expect(page.locator("#health-overview")).to_have_count(1)
        expect(page.locator("#health-sensors")).to_have_count(1)

        page.go_back()
        page.go_back()
        expect(page.get_by_role("heading", level=1)).to_contain_text("Health & Sensors")
        console.assert_clean()


def test_the_three_tabs_and_the_old_address(site: Site) -> None:
    with _console(site, "operator") as console:
        page = console.page
        console.open("/ui/sensors?status=paused")
        expect(page).to_have_url(re.compile(r"/ui/checks\?status=paused#sensors$"))
        tabs = page.locator("nav.meho-tabs a")
        expect(tabs).to_have_text(["Health & Sensors", "Runbooks", "Schedules & Triggers"])
        tabs.nth(2).click()
        views = page.locator("nav.meho-views a")
        expect(views).to_have_text(["Schedules", "Event sources", "Automation add-on"])
        views.nth(1).click()
        expect(page.locator("main")).to_contain_text("Alerts of the monitoring")
        expect(tabs.nth(2)).to_have_attribute("aria-current", "page")
        # An Operator reads. Only an Admin makes a schedule.
        console.open("/ui/scheduler")
        expect(page.get_by_role("button", name="New schedule or trigger")).to_have_count(0)
        console.assert_clean()


def test_another_tenant_finds_none_of_it(site: Site) -> None:
    with _console(site, "other") as console:
        page = console.page
        console.open("/ui/checks?dashboards=all")
        expect(page.locator("main")).to_contain_text("No sensor yet")
        expect(page.locator("[data-dashboard-id]")).to_have_count(1)
        for path in ("/ui/checks", "/ui/scheduler", "/ui/event-sources", "/ui/runbooks"):
            console.open(path)
            assert "amber" not in page.content(), path
        form = _new_form(console)
        form.get_by_text("When something happens", exact=True).click()
        form.get_by_text("A sensor changes", exact=True).click()
        form.get_by_role("combobox", name="Sensor", exact=True).fill("backup")
        expect(page.locator(".picker-popup__status")).to_contain_text("Nothing matches")
        console.assert_clean()
