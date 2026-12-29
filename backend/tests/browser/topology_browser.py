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
import ssl
import uuid
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlsplit

import pytest
import respx
from cryptography.fernet import Fernet
from playwright.sync_api import Browser, expect, sync_playwright

from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import GraphNode
from meho_backplane.settings import get_settings
from meho_backplane.topology.refresh_errors import DISCOVERY_FAILED_NOTE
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

#: Nodes seen after the whole estate, the last one last: ``(kind, name, discovered_by)``.
_WIDE = (
    ("vm", "one two three " * 14, "somebody-with-a-long-name@example.test"),
    ("persistent-volume-claim-of-a-namespace", "x" * 240, "a-connector-with-a-long-name-9.x"),
    ("virtual-machine", "gateway-0017.workers.cluster-01.example.test", "test"),
)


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


@pytest.fixture
def wide_nodes(base_url: str) -> None:
    """Nodes with texts that are far too long for one line of the table."""

    async def seed() -> None:
        async with get_sessionmaker()() as session, session.begin():
            for day, (kind, name, found_by) in enumerate(_WIDE, start=1):
                session.add(
                    GraphNode(
                        id=uuid.uuid4(),
                        tenant_id=_TENANT,
                        kind=kind,
                        name=name.strip(),
                        source="auto",
                        properties={},
                        discovered_by=found_by,
                        first_seen=datetime(2026, 1, 1, tzinfo=UTC),
                        last_seen=datetime(2026, 2, day, tzinfo=UTC),
                    )
                )

    asyncio.run(seed())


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
            # The side menu adds only eight links: seven workspaces and Settings.
            assert len(texts) > 75, "the check found almost no text"
            if found := too_low(texts):
                low[view] = found
        console.assert_clean()
    assert not low, "\n".join(f"{view}: {line}" for view, lines in low.items() for line in lines)


#: What sticks out of the table, or out of the window: cells, links and buttons.
#: Also "nothing to check", so that an empty table cannot pass.
_CUT_OFF = """() => {
  const box = document.querySelector('[data-test="topology-table-box"]');
  const edge = box.getBoundingClientRect();
  const found = [];
  if (box.scrollWidth > box.clientWidth) found.push("the table scrolls sideways");
  if (document.documentElement.scrollWidth > innerWidth) found.push("the page scrolls sideways");
  const parts = [...box.querySelectorAll("th, td, td *")].filter((e) => e.offsetWidth);
  if (parts.length < 100) found.push(`only ${parts.length} parts to check`);
  for (const part of parts) {
    const { left, right } = part.getBoundingClientRect();
    const inside = edge.left <= left && right <= Math.min(edge.right, innerWidth);
    if (!inside || part.scrollWidth > part.offsetWidth)
      found.push(`${part.tagName} ${part.textContent.trim().slice(0, 30)}: ${left} to ${right}`);
  }
  return found;
}"""


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize(("width", "height"), [(1280, 800), (1440, 900)])
def test_the_table_has_the_full_width_and_cuts_nothing_off(
    wide_nodes: None,
    browser: Browser,
    base_url: str,
    sessions: dict[uuid.UUID, uuid.UUID],
    theme: str,
    width: int,
    height: int,
) -> None:
    """At first, with details open next to it, and after they are closed again."""
    with open_console(browser, base_url, sessions[_TENANT], theme) as console:
        page = console.page
        page.set_viewport_size({"width": width, "height": height})
        console.open("/ui/topology")
        table = page.locator('[data-test="topology-table-box"]')
        form, drawer = page.get_by_role("search"), page.locator("#node-drawer")

        def widths() -> tuple[float, float]:
            boxes = table.bounding_box(), form.bounding_box()
            assert boxes[0] and boxes[1]
            return boxes[0]["width"], boxes[1]["width"]

        def buttons_are_whole() -> None:
            row = page.locator("tr[data-node-id]").first
            edge = table.bounding_box()
            assert edge and edge["x"] + edge["width"] <= width
            for button in (row.get_by_role("button"), row.get_by_role("link")):
                button.click(trial=True)
                box = button.bounding_box()
                assert box and box["y"] + box["height"] <= height
                assert edge["x"] <= box["x"]
                assert box["x"] + box["width"] <= edge["x"] + edge["width"]

        # Newest first: the wide nodes are at the top.
        for place, (_kind, name, _by) in enumerate(reversed(_WIDE)):
            expect(page.locator("tr[data-node-id]").nth(place)).to_contain_text(name.strip())
        expect(drawer).to_be_hidden()
        whole, room = widths()
        assert whole == room
        assert page.evaluate(_CUT_OFF) == []
        buttons_are_whole()
        expect(page.get_by_role("columnheader")).to_have_count(7)

        page.locator("tr[data-node-id]").first.click(position={"x": 5, "y": 5})
        expect(drawer).to_contain_text("Node detail")
        assert widths()[0] < room - 400
        assert page.evaluate(_CUT_OFF) == []
        buttons_are_whole()

        drawer.get_by_role("button", name="Close").click()
        expect(drawer).to_be_hidden()
        assert widths() == (whole, room)
        console.assert_clean()


def test_a_click_on_a_row_opens_its_details(console: Console) -> None:
    """The row does what its button does, also far down. The link and marked text do not."""
    page = console.page
    page.set_viewport_size({"width": 1280, "height": 800})
    console.open("/ui/topology")
    drawer = page.locator("#node-drawer")
    rows = page.locator("tr[data-node-id]")

    def selected() -> list[str] | None:
        return parse_qs(urlsplit(page.url).query).get("selected")

    # To mark a name with the mouse, for a copy, opens nothing.
    name = rows.nth(1).locator("td").first.locator("span").bounding_box()
    assert name
    page.mouse.move(name["x"] + 1, name["y"] + name["height"] / 2)
    page.mouse.down()
    page.mouse.move(name["x"] + name["width"] - 1, name["y"] + name["height"] / 2)
    page.mouse.up()
    assert page.evaluate("getSelection().toString().length") > 3
    expect(drawer).to_be_hidden()
    assert selected() is None

    for place in (0, 40):
        row = rows.nth(place)
        name_of_row = row.locator("td").first.inner_text()
        row.locator("td").nth(2).click()
        expect(drawer.locator("h2")).to_contain_text(name_of_row)
        expect(drawer.locator("h2")).to_be_in_viewport()
        assert selected() == [row.get_attribute("data-node-id")]
        expect(page.locator('tr[data-selected="true"]')).to_have_count(1)
        expect(row).to_have_attribute("data-selected", "true")

    # The keyboard uses the button.
    rows.nth(39).get_by_role("button").press("Enter")
    expect(drawer.locator("h2")).to_contain_text(rows.nth(39).locator("td").first.inner_text())

    # Long details have their own scroll bar. The next ones start at the top.
    console.open("/ui/topology?q=host-01-&sort=name")
    for place in (0, 1):
        rows.nth(place).locator("td").nth(2).click()
        expect(drawer.locator("h2")).to_contain_text(f"host-01-{place}")
        expect(drawer.locator("h2")).to_be_in_viewport()
        drawer.get_by_role("link", name="Show history").scroll_into_view_if_needed()
        expect(drawer.locator("h2")).not_to_be_in_viewport()

    # On a phone the details are below the table, and the page goes there.
    page.set_viewport_size({"width": 390, "height": 844})
    console.open("/ui/topology")
    rows.nth(3).locator("td").nth(1).click()
    expect(drawer.locator("h2")).to_contain_text(rows.nth(3).locator("td").first.inner_text())
    expect(drawer.locator("h2")).to_be_in_viewport()


def test_a_row_that_is_gone_says_so(console: Console) -> None:
    """The node went away after the page opened. The details never show another node."""
    page = console.page
    console.open("/ui/topology")
    page.locator("tr[data-node-id]").first.evaluate(
        """row => {
          const button = row.querySelector("[data-select-node]");
          button.setAttribute("hx-get", "/ui/topology/node/00000000-0000-4000-8000-000000000000");
          htmx.process(button);
        }"""
    )
    page.locator("tr[data-node-id]").first.locator("td").nth(2).click()
    expect(page.locator("#node-drawer")).to_contain_text("Node not found")
    assert len(console.problems) == 1 and "HTTP 404" in console.problems.pop()


def test_a_filter_keeps_the_chosen_order(console: Console) -> None:
    page = console.page
    console.open("/ui/topology")
    page.get_by_role("link", name="Sort by Name").click()
    page.wait_for_url("**sort=name&direction=asc**")
    with page.expect_response(lambda r: "q=dense-01" in r.url):
        page.get_by_role("searchbox").fill("dense-01")
    names = page.locator("tr[data-node-id] td:first-child")
    expect(names).to_have_count(fixture.DENSE_SIZE)
    assert names.all_inner_texts() == [f"dense-01-{i:02}" for i in range(fixture.DENSE_SIZE)]
    query = parse_qs(urlsplit(page.url).query)
    assert (query["sort"], query["direction"], query["q"]) == (["name"], ["asc"], ["dense-01"])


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
        console.page.locator("tr[data-node-id]").first.locator("td").nth(2).click()
        expect(console.page.locator("#node-drawer h2")).to_contain_text("default")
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


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize(("width", "height"), [(1280, 800), (1440, 900)])
def test_a_refresh_that_failed_says_what_to_fix(
    browser: Browser,
    base_url: str,
    sessions: dict[uuid.UUID, uuid.UUID],
    theme: str,
    width: int,
    height: int,
) -> None:
    """The 502 of the route is shown in the details, whole and readable."""
    target = SimpleNamespace(
        id=uuid.uuid4(), name="site-01", product="vmware", host="site-01.example.test"
    )
    error = ssl.SSLCertVerificationError(1, "CERTIFICATE_VERIFY_FAILED")
    error.add_note(DISCOVERY_FAILED_NOTE)
    route = "meho_backplane.ui.routes.topology.batch"
    with (
        patch(f"{route}.resolve_target", AsyncMock(return_value=target)),
        patch(f"{route}.refresh_target_topology", AsyncMock(side_effect=error)),
        open_console(browser, base_url, sessions[_TENANT], theme) as console,
    ):
        page = console.page
        page.set_viewport_size({"width": width, "height": height})
        console.open("/ui/topology?view=table&q=site-01")
        page.get_by_text("site-01", exact=True).first.click()
        drawer = page.locator("#node-drawer")
        drawer.locator("[data-test=refresh-target]").click()

        failed = drawer.locator("[data-test=refresh-failed]")
        expect(failed).to_contain_text("Could not refresh site-01")
        expect(failed).to_contain_text("tls_ca_pin")
        expect(drawer.locator("[data-test=refresh-target]")).to_be_enabled()
        inner, outer = failed.bounding_box(), drawer.bounding_box()
        assert inner and outer
        assert outer["x"] <= inner["x"]
        assert inner["x"] + inner["width"] <= min(outer["x"] + outer["width"], width)
        assert failed.evaluate("box => box.scrollWidth <= box.clientWidth")
        # The text has the width of the box, not a narrow column of its own.
        text = failed.locator("[data-test=refresh-failed-message]").bounding_box()
        assert text and text["width"] > inner["width"] * 0.8
        # The Refresh button fades back from "disabled"; measure it after that.
        page.evaluate(
            "Promise.allSettled(document.getAnimations()"
            ".filter(a => a instanceof CSSTransition).map(a => a.finished))"
        )
        assert not too_low(page_text(page))
        # The failed answer itself is the only problem the browser saw.
        assert console.problems == [f"HTTP 502: {base_url}/ui/topology/refresh/site-01"]


@pytest.mark.parametrize("status", [401, 502, 504])
def test_an_error_page_that_is_not_the_answer_of_the_refresh_is_not_shown(
    browser: Browser, base_url: str, sessions: dict[uuid.UUID, uuid.UUID], status: int
) -> None:
    """A proxy in front of MEHO, or a session that ended, answers with a whole page."""
    page_of_a_proxy = "<!doctype html><html><body><h1>Made-up proxy page</h1></body></html>"
    with open_console(browser, base_url, sessions[_TENANT]) as console:
        page = console.page
        page.route(
            "**/ui/topology/refresh/*",
            lambda route: route.fulfill(
                status=status, content_type="text/html", body=page_of_a_proxy
            ),
        )
        console.open("/ui/topology?view=table&q=site-01")
        page.get_by_text("site-01", exact=True).first.click()
        drawer = page.locator("#node-drawer")
        with page.expect_response("**/ui/topology/refresh/*"):
            drawer.locator("[data-test=refresh-target]").click()

        expect(drawer.locator("[data-test=refresh-target]")).to_be_enabled()
        expect(page.locator("#topology-refresh-result")).to_be_empty()
        expect(page.get_by_text("Made-up proxy page")).to_have_count(0)
