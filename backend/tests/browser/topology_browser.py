# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``/ui/topology`` in a real browser, on the made-up 10,000-node estate.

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
from collections import Counter
from collections.abc import Iterator
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
import respx
from cryptography.fernet import Fernet
from playwright.sync_api import Browser, expect, sync_playwright

from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.settings import get_settings
from meho_backplane.ui.auth.session_store import create_session, reset_fernet_cache_for_testing
from meho_backplane.ui.routes.topology.graph import GRAPH_NODE_CAP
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
from tests.browser._contrast import graph_text, page_text, too_low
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

    # Seeding takes seconds. The first test keeps a copy for the next ones.
    own, kept = tmp_path / "default.db", tmp_path_factory.getbasetemp() / "estates.db"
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
def sessions(base_url: str) -> Iterator[dict[uuid.UUID, uuid.UUID]]:
    """A console session of an operator in each tenant, with a real signed token."""
    key = make_rsa_keypair("browser-tests")

    async def sign_in(tenant_id: uuid.UUID) -> uuid.UUID:
        async with get_sessionmaker()() as session, session.begin():
            made = await create_session(
                session,
                operator_sub="test-person",
                tenant_id=tenant_id,
                access_token=mint_token(key, sub="test-person", tenant_id=str(tenant_id)),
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


@pytest.mark.parametrize("theme", THEMES)
def test_text_is_readable_in_every_theme(
    browser: Browser, base_url: str, sessions: dict[uuid.UUID, uuid.UUID], theme: str
) -> None:
    """All text of the page and of the graph has a contrast of 4.5:1 or more."""
    with open_console(browser, base_url, sessions[_TENANT], theme) as console:
        low: dict[str, list[str]] = {}
        for view, query in (
            ("whole estate", ""),
            ("no collapse", "&q=curated-00"),
            ("drift", "&drift=24h"),
        ):
            console.open_graph(query)
            root = console.page.locator("html")
            assert root.get_attribute("data-theme") == THEMES[theme][1]
            dark = console.page.evaluate("getComputedStyle(document.documentElement).colorScheme")
            assert dark == ("dark" if theme.endswith("dark") else "light")
            texts, labels = page_text(console.page), graph_text(console.page)
            assert len(texts) > 40 and labels, "the check found almost no text"
            if found := too_low(texts + labels):
                low[view] = found
        console.assert_clean()
    assert not low, "\n".join(f"{view}: {line}" for view, lines in low.items() for line in lines)


def _drawn_ids(drawn: dict[str, Any]) -> list[str]:
    """Ids on the canvas, after the check that every node has its own place."""
    places = {(node["x"], node["y"]) for node in drawn["nodes"]}
    assert len(places) == len(drawn["nodes"]), "two nodes lie on top of each other"
    assert all(isinstance(value, (int, float)) for place in places for value in place)
    return sorted(node["id"] for node in drawn["nodes"])


def _ids(rows: list[fixture.Row]) -> list[str]:
    return sorted(str(row["id"]) for row in rows)


def test_whole_estate_is_capped_collapsed_and_says_so(
    console: Console, estates: dict[uuid.UUID, fixture.Estate]
) -> None:
    drawn = console.open_graph()
    live = [node for node in estates[_TENANT].nodes if node["last_seen"]]
    first = sorted(live, key=lambda node: (node["name"], node["id"].hex))[:GRAPH_NODE_CAP]
    sent = [data for data in drawn["sent"] if "source" not in data]
    assert sorted(data["id"] for data in sent) == _ids(first)

    health = Counter(data["effective_health"] for data in sent)
    assert set(health) == {"critical", "warning", "ok", "unknown", "none"}
    expect(console.page.get_by_text(f"Capped at {GRAPH_NODE_CAP}")).to_be_visible()
    expect(console.page.locator("#topology-health-critical")).to_have_text(
        f"{health['critical']} critical"
    )

    # Every target is one card, so far fewer nodes are drawn than were sent.
    expect(console.page.locator("#topology-lod-banner")).to_be_visible()
    cards = [node for node in drawn["nodes"] if node["id"].startswith("collapsed:")]
    assert len(cards) == fixture.TARGET_COUNT
    assert drawn["inView"]
    _drawn_ids(drawn)


def test_dense_cluster_draws_every_link(
    console: Console, estates: dict[uuid.UUID, fixture.Estate]
) -> None:
    drawn = console.open_graph("&q=dense-01-")
    assert _drawn_ids(drawn) == _ids(estates[_TENANT].named("dense-01-"))
    assert len(drawn["edges"]) == fixture.DENSE_SIZE * (fixture.DENSE_SIZE - 1) // 2
    assert drawn["inView"]


def test_same_name_on_every_target_stays_apart(
    console: Console, estates: dict[uuid.UUID, fixture.Estate]
) -> None:
    """Twelve nodes are called ``default``; a click opens the one clicked."""
    drawn = console.open_graph("&q=default")
    wanted = estates[_TENANT].named("default")
    assert _drawn_ids(drawn) == _ids(wanted)
    sites = {node["group_label"] for node in drawn["nodes"]}
    assert sites == {target["name"] for target in estates[_TENANT].targets}

    for number, node in enumerate(wanted[:2], start=1):
        spot = console.page.evaluate(
            """id => {
              const at = window.__mehoCy.getElementById(id).renderedPosition();
              const box = document.getElementById("cy").getBoundingClientRect();
              return [box.x + at.x, box.y + at.y];
            }""",
            str(node["id"]),
        )
        with console.page.expect_response(f"**/ui/topology/node/{node['id']}") as answer:
            console.page.mouse.click(*spot)
        assert answer.value.ok
        expect(console.page.locator("#node-drawer")).to_contain_text(f"cluster-{number:02}")


def test_nodes_without_a_parent_are_still_drawn(
    console: Console, estates: dict[uuid.UUID, fixture.Estate]
) -> None:
    estate = estates[_TENANT]
    # The target was removed: no group, and nothing made up in its place.
    drawn = console.open_graph("&q=orphan-")
    assert _drawn_ids(drawn) == _ids(estate.named("orphan-"))
    assert not any(node.get("group_label") for node in drawn["nodes"])
    # The host is gone: its machines stay, without a link into nothing.
    drawn = console.open_graph("&q=stranded-01-")
    assert _drawn_ids(drawn) == _ids(estate.named("stranded-01-"))
    assert drawn["edges"] == []
    # The target has no node of its own: the group still has its name.
    drawn = console.open_graph("&q=cluster-12")
    assert [node["group_label"] for node in drawn["nodes"]] == ["site-12"]
    # Added by a person, on no target, some with a kind MEHO does not know.
    drawn = console.open_graph("&q=curated-00")
    assert _drawn_ids(drawn) == _ids(estate.named("curated-00"))
    assert "power-feed" in {node["kind"] for node in drawn["nodes"]}


def test_cycles_in_every_layout(console: Console, estates: dict[uuid.UUID, fixture.Estate]) -> None:
    drawn = console.open_graph("&q=cycle-")
    assert _drawn_ids(drawn) == _ids(estates[_TENANT].named("cycle-"))
    assert len(drawn["edges"]) == len(drawn["nodes"])
    assert sum(edge["source"] == edge["target"] for edge in drawn["edges"]) == 1
    layout = console.page.locator("#topology-graph-layout")
    for name in ("dagre", "circle", "cose-bilkent"):
        layout.select_option(name)
        places = console.page.evaluate(
            "window.__mehoCy.nodes().map(n => [n.position('x'), n.position('y')].join())"
        )
        assert len(set(places)) == len(drawn["nodes"]), name


@pytest.mark.parametrize("query", ["no-such-name", "%3Cscript%3E", "retired-host-"])
def test_a_search_without_a_match_draws_nothing(console: Console, query: str) -> None:
    drawn = console.open_graph(f"&q={query}")
    assert (drawn["sent"], drawn["nodes"], drawn["edges"]) == ([], [], [])


def test_another_tenant_sees_only_its_own_nodes(
    browser: Browser,
    base_url: str,
    sessions: dict[uuid.UUID, uuid.UUID],
    estates: dict[uuid.UUID, fixture.Estate],
) -> None:
    """The same search in the other tenant: the same names, none of the ids."""
    with open_console(browser, base_url, sessions[_OTHER]) as console:
        drawn = console.open_graph("&q=default")
        assert _drawn_ids(drawn) == _ids(estates[_OTHER].named("default"))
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
        console.open_graph("&q=cycle-self")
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
          window.__mehoCy.style().selector("node").style("color", "#eee").update();
        }""")
        low = "\n".join(too_low(page_text(console.page) + graph_text(console.page)))
        for planted in ("planted grey", "planted faded", "planted gradient", "cycle-self-0"):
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
        stranger.open_graph()
