# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The details panel (``#node-drawer``) of the topology pages in a real browser.

It stays inside the window and scrolls inside, whatever it shows: a busy node
with many links and operations, and names, kinds and paths with no place to
break a line. The estate and the sign-in come from ``topology_browser.py``.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from playwright.sync_api import Browser, Page, expect
from sqlalchemy import insert

from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AuditLog, GraphEdge, GraphNode, GraphNodeIdentity
from tests.browser import topology_browser as shared
from tests.browser._console import THEMES, open_console
from tests.browser._contrast import page_text, too_low
from tests.fixtures import topology_estate_10k as fixture

estates = shared.estates
base_url = shared.base_url
sessions = shared.sessions
browser = shared.browser

#: An Admin sees the most buttons in the panel.
SIGN_IN_ROLE = "tenant_admin"

_TENANT = shared._TENANT
_BUSY = "vcenter-production-01.example.test"
_LONG = "x" * 250
_WINDOWS = ((1280, 800), (1440, 900))
_PAGES = {
    "table": f"/ui/topology?view=table&q={_BUSY}",
    "estate": "/ui/topology/estate",
}
#: A time as the database prints it: 2026-12-28T09:15:02.123456+00:00
_RAW_TIME = re.compile(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d\.\d+")

_GEOMETRY = """() => {
  const drawer = document.getElementById("node-drawer");
  const edge = drawer.getBoundingClientRect();
  const parts = [...drawer.querySelectorAll("*")].filter(e => e.getClientRects().length);
  return {
    parts: parts.length,
    outside: parts.filter(e => {
      const box = e.getBoundingClientRect();
      return box.right > edge.right + 0.5 || box.left < edge.left - 0.5;
    }).map(e => `${e.tagName} ${e.textContent.trim().slice(0, 40)}`),
    scrollWidth: drawer.scrollWidth, clientWidth: drawer.clientWidth,
    scrollHeight: drawer.scrollHeight, clientHeight: drawer.clientHeight,
    top: edge.top, bottom: edge.bottom,
    bar: document.querySelector(".meho-console-topbar").getBoundingClientRect().bottom,
    window: window.innerHeight, page: document.documentElement.scrollHeight,
    pageOverflow: document.documentElement.scrollWidth - document.documentElement.clientWidth,
  };
}"""


@pytest.fixture(autouse=True)
def nodes(base_url: str, estates: dict[uuid.UUID, fixture.Estate]) -> dict[str, uuid.UUID]:
    """Add a busy node, and one with names that have no place to break a line."""
    extra = fixture.Estate(_TENANT)
    first, second = (row["id"] for row in estates[_TENANT].targets[:2])
    busy = extra.add_node("target", _BUSY, target=first)
    long = extra.add_node("k" * 63, f"long-{_LONG}", target=second)
    for number in range(15):
        guest = extra.add_node("vm", f"app-server-{number:02}.production.example.test")
        extra.add_edge(guest, busy, "belongs-to")
    for number, name in enumerate((_LONG, "short")):
        other = extra.add_node("vm", f"other-{name}")
        extra.add_edge(other, long, f"in-{number}")
        extra.add_edge(long, other, f"out-{number}-{'e' * 50}")
    for row in extra.edges[::3]:
        row["source"] = "curated"
    for row in extra.nodes:
        if row["id"] == long:
            row["properties"] = {"p" * 90: _LONG, "note": _LONG, "tags": [_LONG, "b"]}

    now = datetime(2026, 12, 28, 9, 15, 2, 123456, tzinfo=UTC)
    paths = {
        first: ["/mcp/tools/call/call_operation"] * 10,
        second: [f"/api/v1/{_LONG}", "/mcp/tools/call/call_operation"],
    }
    operations = [
        {
            "id": uuid.uuid4(),
            "occurred_at": now - timedelta(seconds=number),
            "operator_sub": "test-person",
            "method": "POST",
            "path": path,
            "status_code": 200,
            "request_id": uuid.uuid4(),
            "duration_ms": Decimal("12.50"),
            "payload": {},
            "tenant_id": _TENANT,
            "target_id": target,
        }
        for target, all_paths in paths.items()
        for number, path in enumerate(all_paths)
    ]
    identity = {
        "id": uuid.uuid4(),
        "tenant_id": _TENANT,
        "node_id": long,
        "key_type": "fqdn",
        "key_value": _LONG,
        "last_seen": now,
    }

    async def seed() -> None:
        async with get_sessionmaker()() as session, session.begin():
            await session.execute(insert(GraphNode), extra.nodes)
            await session.execute(insert(GraphEdge), extra.edges)
            await session.execute(insert(GraphNodeIdentity), [identity])
            await session.execute(insert(AuditLog), operations)

    asyncio.run(seed())
    links = [row["id"] for row in extra.edges if long in (row["from_node_id"], row["to_node_id"])]
    return {"busy": busy, "long": long, "link": links[0]}


def _show(page: Page, path: str) -> dict[str, Any]:
    """Put the answer of *path* in the panel, as a click does; measure it."""
    with page.expect_response(lambda answer: path in answer.url):
        page.evaluate(
            """path => htmx.ajax("GET", path, {target: "#node-drawer", swap: "outerHTML"})""", path
        )
    expect(page.locator("#node-drawer [data-drawer-close]")).to_have_count(1)
    page.locator("#node-drawer").evaluate("e => e.scrollIntoView({block: 'nearest'})")
    measured: dict[str, Any] = page.evaluate(_GEOMETRY)
    return measured


def _hard_to_read(page: Page) -> list[str]:
    """The texts in the panel without enough contrast.

    The panel can cover a part of a card of the map, so the rest of the page is hidden.
    The check makes the window as high as the page; the real size comes back after it.
    """
    size = page.viewport_size
    assert size is not None
    hide = page.add_style_tag(
        content="body { visibility: hidden; } #node-drawer { visibility: visible; }"
    )
    texts = page_text(page)
    hide.evaluate("e => e.remove()")
    page.set_viewport_size(size)
    page.locator("#node-drawer").evaluate("e => e.scrollIntoView({block: 'nearest'})")
    assert len(texts) > 15, "the check found almost no text"
    return too_low(texts)


def _assert_fits(measured: dict[str, Any], where: str) -> None:
    assert measured["parts"] > 3, where
    assert not measured["outside"], where
    assert measured["scrollWidth"] <= measured["clientWidth"], where
    assert measured["top"] >= measured["bar"] - 1, where
    assert measured["bottom"] <= measured["window"] + 1, where


@pytest.mark.parametrize("view", _PAGES)
@pytest.mark.parametrize("theme", ("light", "dark"))
def test_a_busy_node_stays_in_the_window(
    browser: Browser,
    base_url: str,
    sessions: dict[uuid.UUID, uuid.UUID],
    nodes: dict[str, uuid.UUID],
    tmp_path: Path,
    theme: str,
    view: str,
) -> None:
    with open_console(browser, base_url, sessions[_TENANT], theme) as console:
        page, drawer = console.page, console.page.locator("#node-drawer")
        for width, height in _WINDOWS:
            where = f"{view}, {theme}, {width}x{height}"
            page.set_viewport_size({"width": width, "height": height})
            console.open(_PAGES[view])
            assert page.locator("html").get_attribute("data-theme") == THEMES[theme][1]
            if view == "table":
                before = page.evaluate(_GEOMETRY)["page"]
                page.locator(f'tr[data-node-id="{nodes["busy"]}"] [data-select-node]').click()
            else:
                page.wait_for_selector("#estate-canvas[data-layout=done]")
                before = page.evaluate(_GEOMETRY)["page"]
                console.open(f"{_PAGES[view]}?selected={nodes['busy']}")
            expect(drawer).to_contain_text("Recent operations (10)")
            expect(drawer).to_contain_text("Incoming edges (15)")
            # The page itself brings the panel into view.
            page.wait_for_function(
                """() => {
                  const box = document.getElementById("node-drawer").getBoundingClientRect();
                  return box.bottom <= window.innerHeight + 1;
                }"""
            )
            measured = page.evaluate(_GEOMETRY)
            _assert_fits(measured, where)
            assert measured["scrollHeight"] > measured["clientHeight"], where
            assert measured["page"] <= before + height, where
            assert measured["pageOverflow"] <= 0, where

            # Two rows: the name and Close, then the buttons that act on the node.
            title, close, annotate, refresh = (
                drawer.locator(part).bounding_box()
                for part in (
                    "h2",
                    "[data-drawer-close]",
                    "[data-test=annotate-edge-open]",
                    "[data-test=refresh-target]",
                )
            )
            assert title and close and annotate and refresh
            assert title["x"] + title["width"] <= close["x"], where
            assert abs(title["y"] - close["y"]) < 8, where
            assert annotate["y"] == refresh["y"] >= title["y"] + title["height"], where

            assert not _RAW_TIME.search(drawer.inner_html()), where
            times = drawer.get_by_label("Recent operations").locator("time")
            assert times.count() == 10
            assert times.first.inner_text() == "2026-12-28 09:15:02 UTC"

            page.screenshot(path=tmp_path / f"{view}-{theme}-{width}-top.png")
            assert not _hard_to_read(page), where
            # The end of the panel can be reached without moving the page.
            scrolled = page.evaluate("window.scrollY")
            drawer.evaluate("e => e.scrollTo(0, e.scrollHeight)")
            expect(drawer.locator("[data-test=node-history-link]")).to_be_in_viewport()
            assert page.evaluate("window.scrollY") == scrolled, where
            _assert_fits(page.evaluate(_GEOMETRY), f"{where}, end")
            page.screenshot(path=tmp_path / f"{view}-{theme}-{width}-end.png")
            assert not _hard_to_read(page), where
        console.assert_clean()


def test_names_with_no_place_to_break_stay_inside(
    browser: Browser,
    base_url: str,
    sessions: dict[uuid.UUID, uuid.UUID],
    nodes: dict[str, uuid.UUID],
    tmp_path: Path,
) -> None:
    """Also on a phone, in the form to add an edge, and in the details of a link."""
    with open_console(browser, base_url, sessions[_TENANT]) as console:
        page = console.page
        for width, height in (*_WINDOWS, (390, 844)):
            where = f"{width}x{height}"
            page.set_viewport_size({"width": width, "height": height})
            console.open(_PAGES["table"])
            _assert_fits(_show(page, f"/ui/topology/node/{nodes['long']}"), where)
            # The kind does not press the name into a column of single letters.
            name = page.locator("#node-drawer h2 .font-mono").bounding_box()
            assert name and name["width"] > 100, where
            page.screenshot(path=tmp_path / f"long-{width}.png")
            page.locator("[data-test=annotate-edge-open]").click()
            expect(page.locator("#topology-edge-modal form")).to_be_visible()
            _assert_fits(page.evaluate(_GEOMETRY), f"{where}, form")
            _assert_fits(_show(page, f"/ui/topology/links?edge={nodes['link']}"), f"{where}, link")
        console.assert_clean()


def test_the_check_of_the_panel_can_fail(
    browser: Browser,
    base_url: str,
    sessions: dict[uuid.UUID, uuid.UUID],
    nodes: dict[str, uuid.UUID],
) -> None:
    """Plant a part that is too wide, then take the height limit away."""
    with open_console(browser, base_url, sessions[_TENANT]) as console:
        page = console.page
        page.set_viewport_size({"width": 1280, "height": 800})
        console.open(_PAGES["table"])
        _assert_fits(_show(page, f"/ui/topology/node/{nodes['busy']}"), "before")
        for css in ("#node-drawer h2 { min-width: 900px; }", "#node-drawer { max-height: none; }"):
            planted = page.add_style_tag(content=css)
            with pytest.raises(AssertionError):
                _assert_fits(page.evaluate(_GEOMETRY), css)
            planted.evaluate("e => e.remove()")
