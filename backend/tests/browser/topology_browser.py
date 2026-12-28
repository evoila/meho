# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The table of ``/ui/topology`` in a real browser, on the made-up 10,000-node estate.

Also what the old addresses of this page open. The map has its own tests in
``estate_browser.py``, which takes the fixtures from here.

The estate and its awkward parts are in
:mod:`tests.fixtures.topology_estate_10k`. Two tenants have it, with the
same names and different ids. Every test signs in to the first tenant
unless it says otherwise.
"""

from __future__ import annotations

import asyncio
import shutil
import sqlite3
import uuid
from collections.abc import Iterator
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
import respx
from cryptography.fernet import Fernet
from playwright.sync_api import Browser, expect, sync_playwright

from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.settings import get_settings
from meho_backplane.ui.auth.session_store import create_session, reset_fernet_cache_for_testing
from tests._console_app import build_console_app
from tests._oidc_jwt_helpers import (
    AUDIENCE,
    ISSUER,
    make_rsa_keypair,
    mint_token,
    mock_discovery_and_jwks,
    public_jwks,
)
from tests.browser._console import THEMES, Console, open_console, serve_console
from tests.browser._contrast import page_text, too_low
from tests.fixtures import topology_estate_10k as fixture

_TENANT = uuid.UUID("11111111-1111-1111-1111-111111111111")
_OTHER = uuid.UUID("22222222-2222-2222-2222-222222222222")


@pytest.fixture(scope="module")
def estates() -> dict[uuid.UUID, fixture.Estate]:
    return {tenant: fixture.build_estate(tenant) for tenant in (_TENANT, _OTHER)}


@pytest.fixture
def base_url(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    estates: dict[uuid.UUID, fixture.Estate],
) -> Iterator[str]:
    """The console app, on this test's own database with both estates in it."""
    for name, value in {
        "KEYCLOAK_ISSUER_URL": ISSUER,
        "KEYCLOAK_AUDIENCE": AUDIENCE,
        "VAULT_ADDR": "https://vault.test",
        "UI_SESSION_ENCRYPTION_KEY": Fernet.generate_key().decode(),
        "UI_KEYCLOAK_CLIENT_ID": "meho-web",
        "UI_KEYCLOAK_CLIENT_SECRET": "test-client-secret",
    }.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    reset_fernet_cache_for_testing()

    async def seed() -> None:
        async with get_sessionmaker()() as session, session.begin():
            await fixture.use_scoped_identity(session)
            for estate in estates.values():
                await fixture.seed_estate(session, estate)

    # Seeding takes seconds. The first test keeps a copy for the next ones. Another
    # test file can have other ``estates``, so the name of the copy says which.
    size = "-".join(str(len(estate.nodes)) for estate in estates.values())
    own, kept = tmp_path / "default.db", tmp_path_factory.getbasetemp() / f"estates-{size}.db"
    if kept.exists():
        shutil.copyfile(kept, own)
    else:
        asyncio.run(seed())
        with closing(sqlite3.connect(own)) as source, closing(sqlite3.connect(kept)) as copy:
            # PostgreSQL does this by itself. Without it SQLite needs half a
            # minute to open one group of this estate, with it no time at all.
            source.execute("ANALYZE")
            source.backup(copy)
    with serve_console(build_console_app()) as url:
        yield url
    get_settings.cache_clear()
    reset_fernet_cache_for_testing()


@pytest.fixture
def sessions(base_url: str, request: pytest.FixtureRequest) -> Iterator[dict[uuid.UUID, uuid.UUID]]:
    """A console session in each tenant, with a real signed token.

    The person is an operator, or what ``SIGN_IN_ROLE`` of the test file says.
    """
    key = make_rsa_keypair("browser-tests")
    role = getattr(request.module, "SIGN_IN_ROLE", "operator")

    async def sign_in(tenant_id: uuid.UUID) -> uuid.UUID:
        async with get_sessionmaker()() as session, session.begin():
            made = await create_session(
                session,
                operator_sub="test-person",
                tenant_id=tenant_id,
                access_token=mint_token(
                    key, sub="test-person", tenant_id=str(tenant_id), tenant_role=role
                ),
                refresh_token="made-up-refresh-token",
                lifetime=timedelta(hours=1),
            )
            return made.id

    made = {tenant: asyncio.run(sign_in(tenant)) for tenant in (_TENANT, _OTHER)}
    with respx.mock(assert_all_called=False) as router:
        mock_discovery_and_jwks(router, public_jwks(key))
        yield made


@pytest.fixture
def browser(sessions: dict[uuid.UUID, uuid.UUID]) -> Iterator[Browser]:
    # After ``sessions``: Playwright keeps an event loop running in this
    # thread, and ``asyncio.run`` refuses to start next to it.
    with sync_playwright() as playwright:
        chromium = playwright.chromium.launch()
        yield chromium
        chromium.close()


@pytest.fixture
def console(
    browser: Browser, base_url: str, sessions: dict[uuid.UUID, uuid.UUID]
) -> Iterator[Console]:
    with open_console(browser, base_url, sessions[_TENANT]) as opened:
        yield opened
        opened.assert_clean()


def _id(estates: dict[uuid.UUID, fixture.Estate], name: str) -> str:
    (node,) = (row for row in estates[_TENANT].nodes if row["name"] == name and row["last_seen"])
    return str(node["id"])


def _rows(console: Console) -> set[str]:
    return set(
        console.page.locator("tr[data-node-id]").evaluate_all(
            "all => all.map(r => r.dataset.nodeId)"
        )
    )


@pytest.mark.parametrize("theme", THEMES)
def test_text_is_readable_in_every_theme(
    browser: Browser, base_url: str, sessions: dict[uuid.UUID, uuid.UUID], theme: str
) -> None:
    """All text of the page has a contrast of 4.5:1 or more."""
    with open_console(browser, base_url, sessions[_TENANT], theme) as console:
        low: dict[str, list[str]] = {}
        # Curated nodes have many kinds, and a kind has its own colour.
        for view, query in (("all", "limit=60"), ("curated", "q=curated-00&limit=60")):
            console.open(f"/ui/topology?view=table&{query}")
            page = console.page
            assert page.locator("html").get_attribute("data-theme") == THEMES[theme][1]
            dark = page.evaluate("getComputedStyle(document.documentElement).colorScheme")
            assert dark == ("dark" if theme.endswith("dark") else "light")
            page.locator("[data-select-node]").first.click()
            expect(page.locator("#node-drawer")).to_contain_text("Node detail")
            texts = page_text(page)
            assert len(texts) > 100, "the check found almost no text"
            if found := too_low(texts):
                low[view] = found
        console.assert_clean()
    assert not low, "\n".join(f"{view}: {line}" for view, lines in low.items() for line in lines)


def test_a_row_opens_its_node_on_the_map(
    console: Console, estates: dict[uuid.UUID, fixture.Estate]
) -> None:
    host = _id(estates, "host-01-3")
    console.open("/ui/topology?q=host-01-3")
    page = console.page
    page.locator(f'tr[data-node-id="{host}"]').get_by_role("link", name="on the estate map").click()
    page.wait_for_url("**/ui/topology/estate?**")
    picked = page.locator("#estate-canvas li[data-picked] .estate-node__name").first
    expect(picked).to_have_text("host-01-3")
    expect(page.locator("#node-drawer")).to_contain_text("host-01-3")


def test_old_addresses_open_the_same_thing_on_the_map(
    console: Console, estates: dict[uuid.UUID, fixture.Estate]
) -> None:
    """The old graph is gone, but its addresses are in bookmarks and messages."""
    page = console.page
    host, site = _id(estates, "host-01-3"), _id(estates, "site-01")

    console.open("/ui/topology?view=graph&kind=host&q=host-01")
    assert urlsplit(page.url).path == "/ui/topology/estate"
    assert parse_qs(urlsplit(page.url).query) == {"kind": ["host"], "q": ["host-01"]}
    expect(page.locator(".estate-card").first).to_be_visible()

    console.open(f"/ui/topology?view=graph&selected={host}")
    expect(page.locator("#node-drawer")).to_contain_text("host-01-3")

    drawn = page.locator("#estate-focus-canvas .estate-node__name")
    around = "/ui/topology?view=graph&from=host-01-3&from_kind=host"
    for more, mode in (("", "impact"), ("&direction=dependencies&depth=9", "root-cause")):
        console.open(around + more)
        query = parse_qs(urlsplit(page.url).query)
        assert (query["mode"], query["focus"]) == ([mode], [host])
        expect(drawn.filter(has_text="host-01-3").first).to_be_visible()

    console.open("/ui/topology?view=graph&from=host-01-3&to=site-01&to_kind=target&max_hops=3")
    query = parse_qs(urlsplit(page.url).query)
    assert (query["mode"], query["focus"], query["to"]) == (["path"], [host], [site])
    for name in ("host-01-3", "site-01"):
        expect(drawn.filter(has_text=name).first).to_be_visible()


def test_an_old_address_with_a_name_of_many_nodes_lists_them(
    console: Console, estates: dict[uuid.UUID, fixture.Estate]
) -> None:
    """Twelve nodes are called ``default``. The person picks one of them."""
    console.open("/ui/topology?view=graph&from=default")
    assert parse_qs(urlsplit(console.page.url).query) == {"view": ["table"], "q": ["default"]}
    wanted = {str(row["id"]) for row in estates[_TENANT].named("default")}
    assert len(wanted) == fixture.TARGET_COUNT and _rows(console) == wanted


def test_another_tenant_sees_only_its_own_nodes(
    browser: Browser,
    base_url: str,
    sessions: dict[uuid.UUID, uuid.UUID],
    estates: dict[uuid.UUID, fixture.Estate],
) -> None:
    """The same search in the other tenant: the same names, none of the ids."""
    with open_console(browser, base_url, sessions[_OTHER]) as console:
        console.open("/ui/topology?q=default")
        assert _rows(console) == {str(row["id"]) for row in estates[_OTHER].named("default")}
        console.assert_clean()
        read = "path => fetch(path).then(async r => [r.status, await r.text()])"
        node = estates[_TENANT].named("default")[0]
        status, body = console.page.evaluate(read, f"/ui/topology/node/{node['id']}")
        assert status == 404 and "default" not in body


def test_the_checks_can_fail(
    browser: Browser, base_url: str, sessions: dict[uuid.UUID, uuid.UUID]
) -> None:
    """Plant one fault of each kind; the harness must report each of them."""
    with open_console(browser, base_url, sessions[_TENANT]) as console:
        console.open("/ui/topology?q=cycle-self")
        console.page.evaluate("""() => {
          const add = (text, css) => {
            const p = document.createElement("p");
            p.textContent = text;
            p.style.cssText = "width: 200px;" + css;
            document.querySelector("h1").after(p);
          };
          add("planted grey", "color: #999; background: #fff");
          add("planted faded", "color: #000; background: #fff; opacity: 0.4");
          add("planted gradient", "color: #fff; background: linear-gradient(90deg, #000, #fff)");
          add("planted good", "color: #000; background: #fff");
        }""")
        low = "\n".join(too_low(page_text(console.page)))
        for planted in ("planted grey", "planted faded", "planted gradient"):
            assert planted in low
        assert "planted good" not in low

        console.page.evaluate("""async () => {
          setTimeout(() => { throw new Error("planted error"); });
          await fetch("/ui/planted-missing-page");
          await fetch("https://elsewhere.example.test/").catch(() => null);
        }""")
        problems = "\n".join(console.problems)
        for planted in ("planted error", "planted-missing-page", "elsewhere.example.test"):
            assert planted in problems
        with pytest.raises(AssertionError):
            console.assert_clean()

    # Without a session the console sends the browser to the sign-in page.
    with (
        open_console(browser, base_url, uuid.uuid4()) as stranger,
        pytest.raises(AssertionError, match="not signed in"),
    ):
        stranger.open("/ui/topology")
