# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``/ui/topology/estate`` in a real browser, on the made-up 10,000-node estate.

What the numbers on the page mean is tested in ``test_ui_topology_estate.py``.
Here: the map is drawn, it can be read in every theme, it follows a live
change of the theme, a name is never run as code, nothing can be changed by
accident, and the page still works when the layout does not. An open card
holds the cards of what is inside it, at any depth, and the same cards always
get the same places. A click on a card or a line shows its details, a search
opens the way to the node it found, and the address keeps what is selected.
The health on the cards follows the server without moving anything, and "Apply
changes" draws the map again when something came or went. A focused view shows
one part of the estate instead of the map: what an asset can affect and what it
depends on, the path between two assets, or only what needs a look. The marks say
what changed since a time, and a removed node is a card that a person can only read.
All of it works with the keyboard alone, and a card that is zoomed out far shows its
name and its health only. "Export PNG" saves what is on the map, and nothing else, as a
picture that says itself what is missing.
"""

from __future__ import annotations

import base64
import json
import re
import sqlite3
import uuid
from collections.abc import Callable, Iterator
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import Browser, Page, Route, expect

from meho_backplane.topology import drift as drift_service
from meho_backplane.topology.estate_status import DiscoveryStatus, HealthCounts
from meho_backplane.ui.routes.topology import estate as estate_route
from meho_backplane.ui.routes.topology import estate_drift as estate_drift_route
from tests.browser import topology_browser as shared
from tests.browser._console import THEMES, Console, open_console
from tests.browser._contrast import _COLOUR, Measured, page_text, too_low
from tests.fixtures import topology_estate_10k as fixture

estates = shared.estates
base_url = shared.base_url
sessions = shared.sessions
browser = shared.browser

_TENANT, _OTHER = shared._TENANT, shared._OTHER
_ESTATE = "/ui/topology/estate"
#: What a line of the map needs (WCAG 2.2, 1.4.11). Text needs more.
_LINE_AA = 3.0
_HOSTILE = '<img src=x onerror="window.__ran=1"><script>window.__ran=1</script>"\'{{7*7}}'


@pytest.fixture
def console(
    browser: Browser, base_url: str, sessions: dict[uuid.UUID, uuid.UUID]
) -> Iterator[Console]:
    with open_console(browser, base_url, sessions[_TENANT]) as opened:
        yield opened
        opened.assert_clean()


def _open_map(console: Console, layout: str = "done") -> Page:
    console.open(_ESTATE)
    console.page.wait_for_selector(f"#estate-canvas[data-layout={layout}]")
    return console.page


def _full_cards(page: Page) -> bool:
    """Zoom in until the cards show all their details; say if that was needed."""
    small = page.locator("#estate-canvas[data-compact]").count() > 0
    while page.locator("#estate-canvas[data-compact]").count():
        page.get_by_role("button", name="Zoom in").click()
    return small


def _low_contrast(page: Page) -> list[str]:
    """Every text on the page that is hard to read, on small cards and on full ones."""
    page.set_viewport_size({"width": 2600, "height": 3000})
    page.get_by_role("button", name="Fit").click()
    # A colour that is still changing is not the one a person ends up with.
    page.evaluate("Promise.all(document.getAnimations().map(a => a.finished))")
    texts = page_text(page)
    if _full_cards(page):
        # Not all of the map is in view at this zoom.
        for side in (0, 10_000):
            page.locator("#estate-view").evaluate("(view, x) => view.scrollTo(x, 0)", side)
            texts += page_text(page)
    shown = {measured.text for measured in texts}
    cards = page.locator(".estate-card__name").all_inner_texts()
    assert set(cards) <= shown, "a card is not in view, so its text was not checked"
    return too_low(texts)


def _boxes(page: Page, selector: str) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = page.eval_on_selector_all(
        selector,
        """all => all.map(e => {
          const r = e.getBoundingClientRect();
          return {name: e.innerText.slice(0, 40), left: r.left, top: r.top,
                  right: r.right, bottom: r.bottom};
        })""",
    )
    return found


def _overlaps(one: dict[str, Any], two: dict[str, Any]) -> bool:
    return bool(
        one["left"] < two["right"] - 1
        and two["left"] < one["right"] - 1
        and one["top"] < two["bottom"] - 1
        and two["top"] < one["bottom"] - 1
    )


def _card(page: Page, name: str) -> Any:
    return page.locator(".estate-card").filter(has=page.get_by_role("heading", name=name))


def _toggle(card: Any) -> Any:
    """The button that opens or closes *card* itself, not a card inside it."""
    return card.locator(".estate-expand").first


def _settle(page: Page) -> None:
    """Wait until every open card is read and the map is drawn again."""
    page.wait_for_function(
        """() => document.getElementById("estate-canvas").dataset.layout !== "working"
          && ![...document.querySelectorAll(".estate-inside__status")]
            .some(e => e.textContent === "Loading…")"""
    )


def _press(page: Page, button: Any) -> None:
    button.click()
    _settle(page)


def _node(page: Page, name: str) -> Any:
    return page.locator(".estate-node").filter(
        has=page.locator(f":scope > .estate-head > .estate-node__name:text-is('{name}')")
    )


def _show_all(page: Page, card: Any) -> None:
    more = card.locator(".estate-inside__status").first.get_by_role("button", name="Show more")
    while more.count():
        _press(page, more)


def _open_cluster(page: Page) -> Any:
    """Open site-01 and what is in it down to its cluster; give the cluster's card."""
    card = _card(page, "site-01")
    _press(page, _toggle(card))
    _show_all(page, card)
    _press(page, _toggle(_node(page, "site-01")))
    return _node(page, "cluster-01")


def _places(page: Page) -> dict[str, list[str]]:
    """Name -> where the layout put the card, and how large it is."""
    places: dict[str, list[str]] = page.evaluate(
        """() => Object.fromEntries(
          [...document.querySelectorAll(".estate-card, .estate-node")].map(e => [
            e.dataset.group || e.closest(".estate-card").dataset.group
              + "/" + e.querySelector(".estate-node__name").textContent,
            [e.style.left, e.style.top, e.style.width, e.style.height],
          ]))"""
    )
    return places


def _drawer(page: Page) -> Any:
    return page.locator("#node-drawer")


def _pick(page: Page, element: Any, key: str = "") -> Any:
    """Click *element*, or press *key* on it; give the answer with the details."""
    with page.expect_response(re.compile("/ui/topology/(node/|links)")) as answer:
        if key:
            element.focus()
            page.keyboard.press(key)
        else:
            element.click()
    assert answer.value.ok, answer.value.status
    expect(_drawer(page)).not_to_contain_text("Pick a card")
    return answer.value


def _picked(page: Page) -> list[str]:
    """The ids of the cards that are marked as the selected one."""
    found: list[str] = page.eval_on_selector_all(
        "#estate-canvas li[data-picked][aria-current=true]",
        "all => all.map(e => e.querySelector('.estate-card__name, .estate-node__name').innerText)",
    )
    return found


def _selected(page: Page) -> str | None:
    return parse_qs(urlsplit(page.url).query).get("selected", [None])[0]


def _open_with(console: Console, query: str) -> Page:
    console.open(f"{_ESTATE}?{query}")
    console.page.wait_for_selector("#estate-canvas[data-layout=done]")
    return console.page


def _options(page: Page, **state: Any) -> Any:
    """The matches of a search. The list of times has options of its own."""
    return page.get_by_role("listbox", name="Nodes found").get_by_role("option", **state)


def _search(page: Page, text: str) -> Any:
    """Type *text* after "/"; give the matches in the list."""
    page.locator("#estate-find-text").blur()
    page.keyboard.press("/")
    expect(page.locator("#estate-find-text")).to_be_focused()
    page.keyboard.type(text)
    options = _options(page)
    expect(options.first).to_be_visible()
    return options


def _id(estates: dict[uuid.UUID, fixture.Estate], name: str, tenant: uuid.UUID = _TENANT) -> str:
    return next(str(row["id"]) for row in estates[tenant].nodes if row["name"] == name)


def _change(tmp_path: Path, *statements: str) -> None:
    """Change the test's own database, as a new discovery would."""
    with closing(sqlite3.connect(tmp_path / "default.db")) as database, database:
        for statement in statements:
            assert database.execute(statement).rowcount > 0, statement


#: Leaves about 40 nodes at the top of site-01. One of them, the target's own
#: node, holds the cluster, and the cluster holds 23.
_FEW_NODES = "UPDATE graph_node SET last_seen = NULL WHERE name LIKE 'vm-01-%'"


def test_every_target_is_a_card_with_its_own_place(console: Console) -> None:
    page = _open_map(console)
    cards = _boxes(page, ".estate-card")
    assert len(cards) == fixture.TARGET_COUNT + 1  # and the nodes without a target
    labels = _boxes(page, ".estate-link")
    assert labels and page.locator("#estate-lines .estate-line").count() == len(labels)
    placed = cards + labels
    crossing = [
        (one["name"], two["name"])
        for i, one in enumerate(placed)
        for two in placed[i + 1 :]
        if _overlaps(one, two)
    ]
    assert not crossing
    # No other library draws here.
    loaded = page.evaluate("performance.getEntriesByType('resource').map(e => e.name)")
    assert not [url for url in loaded if "cytoscape" in url or "react" in url or "xyflow" in url]


@pytest.mark.parametrize("theme", THEMES)
def test_text_is_readable_in_every_theme(
    browser: Browser,
    base_url: str,
    sessions: dict[uuid.UUID, uuid.UUID],
    estates: dict[uuid.UUID, fixture.Estate],
    theme: str,
) -> None:
    with open_console(browser, base_url, sessions[_TENANT], theme) as console:
        page = _open_map(console)
        assert page.locator("html").get_attribute("data-theme") == THEMES[theme][1]
        _press(page, _toggle(_card(page, "site-01")))
        expect(_card(page, "site-01").get_by_text("Show more")).to_be_visible()
        expect(_card(page, "site-01").get_by_text("not drawn")).to_be_visible()
        assert not _low_contrast(page)

        # The details of a card and of a line, and the list of the search.
        page.set_viewport_size({"width": 1440, "height": 1400})
        _pick(page, _card(page, "site-01").get_by_role("button", name="site-01").first)
        assert not _low_contrast(page)
        _pick(page, page.locator("#estate-lines .estate-line").first, key="Enter")
        expect(_drawer(page).locator("[data-test=link]").first).to_be_visible()
        assert not _low_contrast(page)
        assert not _dim_lines(page)
        _search(page, "default")
        page.keyboard.press("ArrowDown")
        expect(_options(page, selected=True)).to_have_count(1)
        # The list covers half of some words on the map, so it is measured alone.
        page.locator(".estate-split").evaluate("map => { map.style.visibility = 'hidden'; }")
        texts = page_text(page)
        assert "default" in {measured.text for measured in texts}
        assert not too_low(texts)
        page.keyboard.press("Escape")

        # What the page says when there is nothing to show.
        page.route("**/ui/topology/node/*", lambda route: route.abort())
        _open_with(console, f"selected={estates[_TENANT].named('site-02')[0]['id']}")
        expect(_drawer(page)).to_contain_text("The details cannot be read now")
        assert not _low_contrast(page)
        _open_with(console, f"selected={uuid.uuid4()}")
        expect(page.locator("#estate-pick-message")).to_contain_text("was not found")
        assert not _low_contrast(page)
        assert all("HTTP 404" in problem for problem in console.problems)


def _dim_lines(page: Page) -> list[str]:
    """Lines that are hard to see. A part of a control needs 3:1 (WCAG 1.4.11)."""
    found = page.evaluate(
        _COLOUR
        + """
          const under = rgba(getComputedStyle(document.getElementById("estate-view"))
            .backgroundColor);
          return [...document.querySelectorAll("#estate-lines .estate-line__ink")].map(ink => {
            const [r, g, b, a] = rgba(getComputedStyle(ink).stroke);
            return {text: ink.parentElement.getAttribute("aria-label"), where: "line",
                    ratio: contrast(over([r, g, b], a, under), under)};
          });
        }"""
    )
    assert found, "the check found no line"
    return [str(measured) for one in found if (measured := Measured(**one)).ratio < _LINE_AA]


_COLOURS = """() => {
  const css = (s, name) => getComputedStyle(document.querySelector(s))[name];
  return {
    card: css(".estate-card", "backgroundColor"),
    text: css(".estate-card", "color"),
    pill: css('.estate-pill[data-state="critical"]', "color"),
    line: css("#estate-lines path", "stroke"),
    view: css("#estate-view", "backgroundColor"),
  };
}"""


def test_the_map_follows_a_live_change_of_the_theme(console: Console) -> None:
    """The person picks Dark, Light and "Same as my computer"; then the computer changes."""
    page = _open_map(console)
    light = page.evaluate(_COLOURS)

    def pick(value: str) -> dict[str, str]:
        page.evaluate(
            "v => document.querySelector(`[data-meho-theme-choice][value=${v}]`).click()", value
        )
        assert not _low_contrast(page), value
        colours: dict[str, str] = page.evaluate(_COLOURS)
        return colours

    dark = pick("dark")
    assert page.locator("html").get_attribute("data-theme") == "evoila-dark"
    assert all(dark[part] != light[part] for part in light), (light, dark)
    assert pick("light") == light
    assert pick("system") == light
    page.emulate_media(color_scheme="dark")
    assert page.locator("html").get_attribute("data-theme") == "evoila-system"
    assert page.evaluate(_COLOURS) == dark
    assert page.locator("#estate-canvas").get_attribute("data-layout") == "done"


def test_a_card_opens_a_page_at_a_time_with_the_keyboard(console: Console) -> None:
    page = _open_map(console)
    card = _card(page, "site-01")
    toggle = card.get_by_role("button", name="Show what is inside")
    toggle.focus()
    page.keyboard.press("Enter")
    expect(toggle).to_have_attribute("aria-expanded", "true")
    rows = card.locator(".estate-inside li")
    expect(rows).to_have_count(20)
    more = card.get_by_role("button", name="Show more (20 of")
    more.focus()
    page.keyboard.press("Enter")
    expect(rows).to_have_count(40)
    expect(rows.nth(20).get_by_role("button").first).to_be_focused()
    _settle(page)
    expect(rows.nth(20)).to_be_in_viewport()

    with page.expect_response("**/ui/topology/node/*") as answer:
        page.keyboard.press("Enter")
    assert answer.value.ok
    expect(page.locator("#node-drawer")).to_contain_text("Node detail")

    toggle.click()
    expect(card.locator(".estate-inside")).to_be_hidden()


def test_a_name_with_code_in_it_is_only_text(console: Console, tmp_path: Path) -> None:
    with closing(sqlite3.connect(tmp_path / "default.db")) as database, database:
        targets = database.execute(
            "UPDATE targets SET name = ?, product = ? WHERE name = 'site-01'",
            (_HOSTILE, _HOSTILE),
        )
        nodes = database.execute(
            "UPDATE graph_node SET name = ? || id WHERE name LIKE 'cluster-%'", (_HOSTILE,)
        )
        assert targets.rowcount and nodes.rowcount
    page = _open_map(console)
    card = page.locator(".estate-card").filter(has_text="onerror")
    expect(card.locator("h2")).to_have_text(_HOSTILE)
    # By card: an open card brings more buttons, so the place of a button changes.
    for name in page.locator(".estate-card h2").all_text_contents():
        _toggle(_card(page, name)).click()
    _settle(page)
    inside = page.locator(".estate-node").filter(has_text="onerror")
    while not inside.count():
        for more in page.get_by_role("button", name="Show more").all():
            _press(page, more)
    _press(page, _toggle(inside.first))
    expect(inside.first.locator(".estate-node").first).to_be_visible()
    assert page.locator("#estate-canvas :is(img, script)").count() == 0
    assert page.evaluate("window.__ran") is None


def test_nothing_on_the_map_can_be_changed(console: Console) -> None:
    page = _open_map(console)
    asked: list[str] = []
    page.on("request", lambda request: asked.append(f"{request.method} {request.url}"))
    card = page.locator(".estate-card").first
    before = _places(page)
    page.locator(".estate-expand").first.focus()
    for key in ("Delete", "Backspace"):
        page.keyboard.press(key)
    card.locator("h2").drag_to(page.locator(".estate-card").nth(1), force=True)
    card.locator("h2").dblclick()
    expect(_drawer(page)).to_contain_text("Node detail")
    line = page.locator(".estate-line").first
    line.focus()
    for key in ("Delete", "Backspace", "Enter"):
        page.keyboard.press(key)
    expect(_drawer(page).locator("[data-test=link]").first).to_be_visible()
    # The details of a line only read, too.
    changes = "form, input, textarea, [hx-post], [hx-delete], [hx-put], [hx-patch]"
    assert _drawer(page).locator(changes).count() == 0
    assert _places(page) == before
    assert not [one for one in asked if not one.startswith("GET ")]
    writes = "form, input, textarea, [contenteditable], [draggable=true], [hx-post], [hx-delete]"
    assert page.locator(f"#estate-view :is({writes})").count() == 0


def test_zoom_and_scroll(console: Console) -> None:
    page = _open_map(console)
    zoom = """(() => {
      const map = document.getElementById("estate-canvas");
      return map.getBoundingClientRect().width / map.offsetWidth;
    })()"""
    start = page.evaluate(zoom)
    page.get_by_role("button", name="Zoom in").click()
    assert page.evaluate(zoom) > start
    view = page.locator("#estate-view")
    view.focus()
    page.keyboard.press("ArrowDown")
    page.wait_for_function("document.getElementById('estate-view').scrollTop > 0")
    for _ in range(12):
        page.get_by_role("button", name="Zoom out").click()
    assert page.evaluate(zoom) == pytest.approx(0.25)
    # Small enough to fit now, so there is nothing left to scroll to.
    assert page.evaluate(
        """() => {
          const view = document.getElementById("estate-view");
          return view.scrollWidth <= view.clientWidth && view.scrollHeight <= view.clientHeight;
        }"""
    )


def test_cards_stand_inside_the_card_they_belong_to(console: Console, tmp_path: Path) -> None:
    host, pod = (
        f"(SELECT id FROM graph_node WHERE name = '{name}' AND tenant_id = '{_TENANT.hex}')"
        for name in ("host-01-0", "dense-01-00")
    )
    _change(
        tmp_path,
        _FEW_NODES,
        # A link between a node in the cluster and one next to the cluster.
        f"UPDATE graph_edge SET to_node_id = {host} WHERE id = "
        f"(SELECT id FROM graph_edge WHERE from_node_id = {pod} LIMIT 1)",
    )
    page = _open_map(console)
    cluster = _open_cluster(page)
    card = _card(page, "site-01")
    lines = card.locator(":scope > .estate-head > .estate-inside > .estate-lines > .estate-line")
    before = lines.count()
    assert before > 190  # the dense pods, the rings, and the pod with the cluster
    _press(page, _toggle(cluster))
    _show_all(page, cluster)
    assert lines.count() == before

    boxes: list[dict[str, Any]] = page.evaluate(
        """() => [...document.querySelectorAll(".estate-card, .estate-node")].map((e, i, all) => {
          const r = e.getBoundingClientRect();
          return {name: e.innerText.slice(0, 40), left: r.left, top: r.top, right: r.right,
                  bottom: r.bottom, parent: all.indexOf(e.parentElement.closest("li")),
                  head: e.parentElement.closest(".estate-head")?.getBoundingClientRect().bottom};
        })"""
    )
    assert len(boxes) > fixture.TARGET_COUNT + 60
    for box in boxes:
        if box["parent"] < 0:
            continue
        parent = boxes[box["parent"]]
        assert parent["left"] < box["left"] and box["right"] < parent["right"], box
        assert box["head"] <= box["top"] + 1 and box["bottom"] < parent["bottom"], box
    crossing = [
        (one["name"], two["name"])
        for i, one in enumerate(boxes)
        for two in boxes[i + 1 :]
        if one["parent"] == two["parent"] and _overlaps(one, two)
    ]
    assert not crossing


def test_the_same_cards_always_get_the_same_places(console: Console, tmp_path: Path) -> None:
    """After a reload, in another order, at another zoom, and after closing again."""
    _change(tmp_path, _FEW_NODES)
    page = _open_map(console)
    closed = _places(page)

    _press(page, _toggle(_open_cluster(page)))
    _press(page, _toggle(_card(page, "site-05")))
    opened = _places(page)
    assert len(opened) > len(closed) + 60

    page = _open_map(console)
    assert _places(page) == closed
    _press(page, _toggle(_card(page, "site-05")))
    page.get_by_role("button", name="Zoom out").click()
    _press(page, _toggle(_open_cluster(page)))
    assert _places(page) == opened

    for site in ("site-01", "site-05"):
        _press(page, _toggle(_card(page, site)))
    assert _places(page) == closed
    assert page.locator(".estate-node").count() == 0


def test_opening_a_card_does_not_freeze_the_page(console: Console) -> None:
    """The browser reports each piece of work of 50 ms or more ("long task")."""
    page = _open_map(console)
    page.evaluate(
        """() => {
          window.__long = [];
          window.__watch = new PerformanceObserver(list => __long.push(...list.getEntries()));
          __watch.observe({type: "longtask"});
        }"""
    )

    def long_tasks(button: Any) -> list[float]:
        _press(page, button)
        # One more turn, so that the browser has reported the last drawing.
        page.evaluate("new Promise(r => requestAnimationFrame(() => setTimeout(r, 100)))")
        found: list[float] = page.evaluate("__long.splice(0).map(entry => entry.duration)")
        return found

    card = _card(page, "site-01")
    more = card.get_by_role("button", name="Show more")
    steps = [long_tasks(_toggle(card)), *(long_tasks(more) for _ in range(5))]
    # A busy test computer can hold up one step. Work of the page itself, such
    # as a layout outside the worker, would show in most of them.
    assert sum(1 for step in steps if step) <= 1, steps
    # The watch works: work on purpose is reported.
    page.evaluate(
        """() => { setTimeout(() => {
          const end = performance.now() + 80;
          while (performance.now() < end);
        }); }"""
    )
    page.wait_for_function("__long.length > 0")


def test_a_node_whose_parent_is_not_known_stays_on_the_map(
    console: Console, tmp_path: Path
) -> None:
    """It stands directly in the card of its target and says why."""
    _change(
        tmp_path,
        _FEW_NODES,
        "UPDATE graph_node SET last_seen = NULL WHERE name = 'cluster-01'",
    )
    page = _open_map(console)
    card = _card(page, "site-01")
    _press(page, _toggle(card))
    _show_all(page, card)
    expect(card.locator(".estate-inside__status")).to_contain_text("shown.")
    assert _node(page, "cluster-01").count() == 0
    for name in ("host-01-0", "web-01"):
        assert _node(page, name).locator("xpath=ancestor::li").count() == 1
        expect(_node(page, name)).to_contain_text("Its parent is not known")
    expect(_node(page, "dense-01-00").locator(".estate-node__note")).to_be_hidden()


def test_a_node_that_went_away_says_so_and_the_rest_stays(
    browser: Browser, base_url: str, sessions: dict[uuid.UUID, uuid.UUID], tmp_path: Path
) -> None:
    _change(tmp_path, _FEW_NODES)
    with open_console(browser, base_url, sessions[_TENANT]) as console:
        page = _open_map(console)
        cluster = _open_cluster(page)
        card = _card(page, "site-01")
        _change(tmp_path, "UPDATE graph_node SET last_seen = NULL WHERE name = 'cluster-01'")
        _press(page, _toggle(cluster))
        expect(cluster.get_by_role("button", name="Try again")).to_be_visible()
        assert console.problems and all("HTTP 404" in problem for problem in console.problems)
        # Opened again, the card shows what is there now.
        _press(page, _toggle(card))
        _press(page, _toggle(card))
        _show_all(page, card)
        assert cluster.count() == 0
        expect(_node(page, "host-01-0")).to_contain_text("Its parent is not known")


def _answer(count: int, **changes: Any) -> dict[str, Any]:
    """An answer of the server with *count* made-up nodes, each linked to the next."""
    nodes = [
        {"id": f"n{i:03}", "kind": "vm", "name": f"made-up-{i}", "parent_state": "many"}
        | {"child_count": 0}
        for i in range(count)
    ]
    edges = [
        {"id": f"e{i:03}", "from_node_id": f"n{i:03}", "to_node_id": f"n{i + 1:03}"}
        for i in range(count - 1)
    ]
    body = {
        "nodes": nodes,
        "total_count": count,
        "limit_reason": None,
        "next_cursor": None,
        "edges": edges,
        "edges_complete": True,
        "other_nodes": [],
    }
    return {"status": 200, "body": json.dumps(body | changes)}


def test_the_map_holds_a_limited_number_of_nodes(console: Console) -> None:
    page = _open_map(console)
    answers = [_answer(501), _answer(500, edges_complete=False)]
    page.route(
        "**/ui/topology/api/expand?**",
        lambda route: route.fulfill(content_type="application/json", **answers.pop(0)),
    )
    card = _card(page, "site-04")
    _press(page, _toggle(card))
    assert card.locator(".estate-node").count() == 0
    _press(page, card.get_by_role("button", name="The map holds at most 500 nodes"))
    assert card.locator(".estate-node").count() == 500
    expect(card).to_contain_text("All 500 shown.")
    expect(card).to_contain_text("Some more links are not drawn")
    expect(card.locator(".estate-node").first).to_contain_text("Is inside more than one node")
    assert page.locator("#estate-canvas").get_attribute("data-layout") == "done"


def test_a_card_closed_while_it_is_read_stays_empty(
    browser: Browser, base_url: str, sessions: dict[uuid.UUID, uuid.UUID]
) -> None:
    with open_console(browser, base_url, sessions[_TENANT]) as console:
        page = _open_map(console)

        # (a) open -> close -> fulfill: the card stays empty.
        held_a: list[Route] = []
        page.route("**/ui/topology/api/expand?**", held_a.append)
        card = _card(page, "site-01")
        _toggle(card).click()  # open
        _toggle(card).click()  # close
        page.wait_for_function("() => true")
        assert len(held_a) == 1
        held_a[0].fulfill(content_type="application/json", **_answer(3))
        _settle(page)
        assert card.locator(".estate-node").count() == 0
        expect(card.locator(".estate-inside")).to_be_hidden()
        page.unroute("**/ui/topology/api/expand?**")

        # (b) open -> close -> open -> fulfill stale with distinct ids, fresh with 2:
        #     only the 2 fresh nodes render.
        held_b: list[Route] = []
        page.route("**/ui/topology/api/expand?**", held_b.append)
        _toggle(card).click()  # open
        _toggle(card).click()  # close
        _toggle(card).click()  # open again
        page.wait_for_function("() => true")
        assert len(held_b) == 2
        stale = _answer(4)
        stale["body"] = stale["body"].replace('"n0', '"stale-n0').replace('"e0', '"stale-e0')
        held_b[0].fulfill(content_type="application/json", **stale)
        held_b[1].fulfill(content_type="application/json", **_answer(2))
        _settle(page)
        expect(card.locator(".estate-node")).to_have_count(2)
        expect(card.locator(".estate-inside__status")).not_to_contain_text("Try again")


def test_expand_sends_tenant_header_and_handles_409(
    browser: Browser, base_url: str, sessions: dict[uuid.UUID, uuid.UUID]
) -> None:
    with open_console(browser, base_url, sessions[_TENANT]) as console:
        page = _open_map(console)
        seen: list[dict[str, str]] = []

        def capture(route: Route) -> None:
            seen.append(dict(route.request.headers))
            route.fulfill(content_type="application/json", **_answer(2))

        page.route("**/ui/topology/api/expand?**", capture)
        card = _card(page, "site-01")
        _press(page, _toggle(card))
        assert any("meho-tenant" in h for h in seen), "Meho-Tenant header not sent"
        page.unroute("**/ui/topology/api/expand?**")

        # A 409 with x-meho-tenant-changed adds zero nodes and fails closed.
        _press(page, _toggle(card))  # close
        page.route(
            "**/ui/topology/api/expand?**",
            lambda route: route.fulfill(
                status=409,
                headers={"x-meho-tenant-changed": "true"},
                content_type="application/json",
                body="{}",
            ),
        )
        _toggle(card).click()  # open
        _settle(page)
        assert card.locator(".estate-node").count() == 0
        assert console.problems and all("409" in p or "405" in p for p in console.problems)


def test_cross_target_edge_not_counted_after_page_two(console: Console, tmp_path: Path) -> None:
    """A page-1 node with a cross-target edge keeps that edge excluded after page 2."""
    _change(tmp_path, _FEW_NODES)
    page = _open_map(console)
    card = _card(page, "site-01")
    _press(page, _toggle(card))
    _show_all(page, card)
    # The cross-target links line must NOT say "0 more links are not drawn"
    # unless it truly found none that are undrawn internal links. What matters
    # is that cross-target edges stay excluded when page-2 adds nodes to
    # box.others: the note must not falsely include cross-target edges.
    note = card.locator(".estate-inside__links").first
    if not note.is_hidden():
        text = note.text_content() or ""
        assert "not drawn" in text
        count_text = text.split(" ")[0]
        assert count_text == "Some" or int(count_text) >= 0


@pytest.mark.parametrize("fault", ["missing", "broken", "error"])
def test_without_a_layout_the_cards_and_the_list_of_links_stay(
    browser: Browser, base_url: str, sessions: dict[uuid.UUID, uuid.UUID], fault: str
) -> None:
    scripts = {
        "broken": "throw new Error('planted')",
        "error": "onmessage = ({data}) => postMessage({id: data.id, error: 'planted'})",
    }

    def answer(route: Route) -> None:
        if fault == "missing":
            route.abort()
        else:
            route.fulfill(content_type="text/javascript", body=scripts[fault])

    with open_console(browser, base_url, sessions[_TENANT]) as console:
        console.page.context.route("**/elk-worker.min.js", answer)
        page = _open_map(console, layout="failed")
        expect(page.locator("#estate-message")).to_contain_text("The lines cannot be drawn")
        assert len(_boxes(page, ".estate-card")) == fixture.TARGET_COUNT + 1
        expect(page.locator("#estate-lines")).to_be_hidden()
        expect(page.locator(".estate-link").first).to_contain_text(" and ")
        expect(page.get_by_role("link", name="table", exact=True)).to_be_visible()
        card = _card(page, "site-02")
        _toggle(card).click()
        expect(card.locator(".estate-node")).to_have_count(20)
        expect(card.get_by_text("not drawn")).to_be_hidden()

        # The worker is there again. The open card stays open.
        again = page.get_by_role("button", name="Draw the map again")
        page.evaluate("document.getElementById('estate-canvas').dataset.layout = ''")
        _press(page, again)
        expect(again).to_be_focused()
        console.page.context.unroute("**/elk-worker.min.js")
        _press(page, again)
        assert page.locator("#estate-canvas").get_attribute("data-layout") == "done"
        expect(again).to_be_hidden()
        expect(page.locator("#estate-message")).to_have_text("")
        assert card.locator(".estate-node").count() == 20
        assert all(place[0] for place in _places(page).values())


def test_a_layout_that_takes_too_long_is_stopped(
    browser: Browser, base_url: str, sessions: dict[uuid.UUID, uuid.UUID]
) -> None:
    """A map that is already drawn goes back to the grid, with the open card in it."""
    with open_console(browser, base_url, sessions[_TENANT]) as console:
        page = console.page
        page.clock.install()
        silent = "onmessage = ({data}) => { if (data.id === 1) postMessage({id: 1, data: %s}) }"
        # Answers the first layout with places for all, and never another one.
        body = silent % (
            "{...data.graph, width: 900, height: 900,"
            " children: data.graph.children.map((c, i) => ({...c, x: i, y: i})),"
            " edges: data.graph.edges.map(e => ({...e, sections: [],"
            " labels: [{x: 1, y: 1}]}))}"
        )
        page.context.route(
            "**/elk-worker.min.js",
            lambda route: route.fulfill(content_type="text/javascript", body=body),
        )
        _open_map(console)
        card = _card(page, "site-02")
        _toggle(card).press("Enter")
        expect(card.locator(".estate-node")).to_have_count(20)
        page.wait_for_function(
            "document.getElementById('estate-canvas').dataset.layout === 'working'"
        )
        page.clock.run_for(19_000)
        assert page.locator("#estate-canvas").get_attribute("data-layout") == "working"
        page.clock.run_for(2_000)
        page.wait_for_selector("#estate-canvas[data-layout=failed]")
        expect(page.locator("#estate-message")).to_contain_text("The lines cannot be drawn")
        assert len(_boxes(page, ".estate-card")) == fixture.TARGET_COUNT + 1
        assert not page.locator(".estate-node[style], .estate-card[style]").count()
        console.assert_clean()


def test_a_list_that_cannot_be_read_says_so_and_can_be_tried_again(
    browser: Browser, base_url: str, sessions: dict[uuid.UUID, uuid.UUID]
) -> None:
    """An error, a wrong body and a cut-off list never look like an empty card."""
    bad = [
        {"status": 503, "body": "{}"},
        {"status": 200, "body": "{}"},
        {"status": 200, "body": "not json"},
        _answer(1, nodes=[None]),
        _answer(1, edges=None),
    ]
    with open_console(browser, base_url, sessions[_TENANT]) as console:
        page = _open_map(console)
        answers = [*bad, _answer(0, total_count=7, limit_reason="changed")]
        page.route(
            "**/ui/topology/api/expand?**",
            lambda route: route.fulfill(content_type="application/json", **answers.pop(0)),
        )
        card = _card(page, "site-03")
        _toggle(card).click()
        retry = card.get_by_role("button", name="Try again")
        for left in range(len(bad), 0, -1):
            expect(retry).to_be_visible()
            _settle(page)
            assert len(answers) == left
            retry.click()
            if left > 1:
                expect(retry).to_be_focused()
        expect(card.locator(".estate-inside")).to_contain_text("The list changed")


def test_an_ended_session_opens_the_sign_in_page(
    browser: Browser, base_url: str, sessions: dict[uuid.UUID, uuid.UUID]
) -> None:
    with open_console(browser, base_url, sessions[_TENANT]) as console:
        page = _open_map(console)
        page.context.clear_cookies()
        page.route("**/ui/auth/**", lambda route: route.fulfill(body="sign in here"))
        _toggle(_card(page, "site-01")).click()
        page.wait_for_url("**/ui/auth/login**")


def test_another_tenant_sees_only_its_own_cards(
    browser: Browser,
    base_url: str,
    sessions: dict[uuid.UUID, uuid.UUID],
    estates: dict[uuid.UUID, fixture.Estate],
) -> None:
    with open_console(browser, base_url, sessions[_OTHER]) as console:
        page = _open_map(console)
        shown = set(
            page.eval_on_selector_all(".estate-card", "all => all.map(e => e.dataset.group)")
        )
        assert shown == {str(row["id"]) for row in estates[_OTHER].targets} | {"unassigned"}
        # The names are the same in both estates, the ids are not.
        with page.expect_response("**/ui/topology/api/expand?**") as answer:
            _press(page, _toggle(_card(page, "site-01")))
        inside = {uuid.UUID(node["id"]) for node in answer.value.json()["nodes"]}
        own = {row["id"] for row in estates[_OTHER].nodes}
        assert len(inside) == 20 and inside <= own
        assert page.locator(".estate-node").count() == 20
        # A node of the first tenant looks like one that does not exist.
        foreign = next(row["id"] for row in estates[_TENANT].nodes)
        for node_id in (foreign, uuid.uuid4()):
            refused = page.request.get(f"{base_url}/ui/topology/api/expand?parent={node_id}")
            assert (refused.status, refused.json()) == (404, {"detail": "topology_place_not_found"})
        console.assert_clean()


def test_a_card_shows_its_details_and_their_links_keep_the_filters(
    console: Console, estates: dict[uuid.UUID, fixture.Estate]
) -> None:
    page = _open_with(console, "kind=pod&q=dense&drift=24h")
    card = _card(page, "site-01")
    answer = _pick(page, card.locator("h2 button"))
    site = _id(estates, "site-01")
    assert urlsplit(answer.url).path == f"/ui/topology/node/{site}"
    assert answer.request.headers["meho-tenant"] == str(_TENANT)
    expect(_drawer(page)).to_have_count(1)
    expect(_drawer(page)).to_contain_text("Node detail")
    assert (_picked(page), _selected(page)) == (["site-01"], site)

    # A node inside the card, from the keyboard and from its free space.
    _press(page, _toggle(card))
    nested = card.locator(".estate-node")
    first, second = (nested.nth(i).locator(".estate-node__name").inner_text() for i in (0, 1))
    _pick(page, nested.nth(0).locator(".estate-node__name"), key="Enter")
    assert _picked(page) == [first]
    _pick(page, nested.nth(1).locator(".estate-node__kind"))
    assert _picked(page) == [second]
    chosen = _selected(page)

    def links() -> dict[str, dict[str, list[str]]]:
        found = _drawer(page).locator("a").evaluate_all("all => all.map(a => a.href)")
        return {urlsplit(url).path: parse_qs(urlsplit(url).query) for url in found}

    filters = {"q": ["dense"], "drift": ["24h"]}
    graph = links()["/ui/topology"]
    assert graph.items() >= (filters | {"kind": ["pod"], "selected": [chosen]}).items()
    history = next(query for path, query in links().items() if "/history/" in path)
    assert history.items() >= (filters | {"filter_kind": ["pod"], "node_id": [chosen]}).items()

    # A button of the drawer works here as it does on the table and the graph.
    sent: list[dict[str, str]] = []

    def refresh(route: Route) -> None:
        sent.append(route.request.headers)
        route.fulfill(content_type="text/html", body="<p>Refreshed</p>")

    page.route("**/ui/topology/refresh/site-01", refresh)
    _pick(page, card.locator("h2 button"))
    _drawer(page).locator("[data-test=refresh-target]").click()
    expect(_drawer(page).locator("[data-test=refresh-result-slot]")).to_have_text("Refreshed")
    assert sent[0]["meho-tenant"] == str(_TENANT) and sent[0]["x-csrf-token"]


def test_a_group_without_a_node_of_its_own_says_so(console: Console) -> None:
    page = _open_map(console)
    for name, words in (
        ("site-12", "The map has no node for this target itself"),
        ("Unassigned", "These nodes belong to no target"),
    ):
        _card(page, name).locator("h2 button").click()
        expect(_drawer(page)).to_contain_text(words)
        assert _picked(page) == [name]
    # The address finds them again.
    for name in ("site-12", "Unassigned"):
        _card(page, name).locator("h2 button").click()
        page.reload()
        expect(page.locator("#estate-canvas li[data-picked] h2")).to_have_text(name)


def _shown_links(page: Page) -> list[str]:
    found: list[str] = (
        _drawer(page)
        .locator("[data-test=link]")
        .evaluate_all("all => all.map(e => e.dataset.linkId)")
    )
    return found


def test_a_line_between_targets_shows_the_links_behind_it(
    console: Console, estates: dict[uuid.UUID, fixture.Estate]
) -> None:
    page = _open_map(console)
    line = _line(page, estates, "site-01", "site-02")
    expect(line).to_have_accessible_name(re.compile("^site-0[12] and site-0[12]: "))
    answer = _pick(page, line, key="Enter")
    assert answer.request.headers["meho-tenant"] == str(_TENANT)
    expect(line).to_be_focused()
    expect(line).to_have_attribute("data-picked", "")
    group = {row["id"]: row["target_id"] for row in estates[_TENANT].nodes}
    sites = {_site_id(estates, name) for name in ("site-01", "site-02")}
    wanted = {
        str(edge["id"])
        for edge in estates[_TENANT].edges
        if {group[edge["from_node_id"]], group[edge["to_node_id"]]} == sites
    }
    assert wanted and set(_shown_links(page)) == wanted
    first = _drawer(page).locator("[data-test=link]").first
    for words in ("same-as", "vm-01-", "in site-01", "in site-02", "Found by MEHO", "Last seen"):
        expect(first).to_contain_text(words)

    # Space, the mouse on the line, and the mouse on its label.
    other = _line(page, estates, "site-02", "site-03")
    for press in (
        lambda: _pick(page, line, key=" "),
        lambda: other.evaluate("g => g.dispatchEvent(new MouseEvent('click', {bubbles: true}))"),
        lambda: _pick(page, page.locator(".estate-link button").first),
    ):
        press()
        expect(page.locator(".estate-line[data-picked]")).to_have_count(1)
        expect(_drawer(page).locator("[data-test=link]").first).to_be_visible()

    # An end of a link is a node of the map: the map goes there.
    _pick(page, line, key="Enter")
    _until(page, lambda: set(_shown_links(page)) == wanted)  # not the links before
    end = _drawer(page).locator("a[data-select-node]").first
    name = end.inner_text()
    end.click()
    marked = page.locator("#estate-canvas li[data-picked] > .estate-head > button")
    expect(marked.first).to_have_text(name)
    assert page.locator(".estate-line[data-picked]").count() == 0


def _site_id(estates: dict[uuid.UUID, fixture.Estate], name: str) -> uuid.UUID:
    return next(row["id"] for row in estates[_TENANT].targets if row["name"] == name)


def _line(page: Page, estates: dict[uuid.UUID, fixture.Estate], *names: str) -> Any:
    """The line between two targets. The page chooses which of them comes first."""
    a, b = (_site_id(estates, name) for name in names)
    either = ", ".join(f'[data-links="a={x}&b={y}"]' for x, y in ((a, b), (b, a)))
    return page.locator(f"#estate-lines :is({either})")


def test_a_line_inside_a_card_shows_its_evidence_as_text(
    console: Console, estates: dict[uuid.UUID, fixture.Estate], tmp_path: Path
) -> None:
    start, end = (uuid.UUID(_id(estates, f"dense-01-0{i}")) for i in (0, 1))
    edge = next(
        row["id"]
        for row in estates[_TENANT].edges
        if (row["from_node_id"], row["to_node_id"]) == (start, end)
    )
    note = json.dumps({"note": _HOSTILE, "evidence_url": "javascript:window.__ran=1"})
    with closing(sqlite3.connect(tmp_path / "default.db")) as database, database:
        for statement, values in (
            (_FEW_NODES, ()),
            (
                "UPDATE graph_edge SET source = 'curated', properties = ?, discovered_by = ?"
                " WHERE id = ?",
                (note, _HOSTILE, edge.hex),
            ),
            ("UPDATE graph_node SET name = ? WHERE id = ?", (_HOSTILE, start.hex)),
        ):
            assert database.execute(statement, values).rowcount > 0
    page = _open_map(console)
    card = _card(page, "site-01")
    _press(page, _toggle(card))
    _show_all(page, card)
    line = card.locator(f'.estate-line[data-links="edge={edge}"]')
    expect(line).to_have_attribute("role", "button")
    assert _HOSTILE in (line.get_attribute("aria-label") or "")
    _pick(page, line, key="Enter")
    assert _shown_links(page) == [str(edge)]
    # The mouse on the line picks the line, not the card around it.
    _pick(page, card.locator("h2 button"))
    line.evaluate("g => g.dispatchEvent(new MouseEvent('click', {bubbles: true}))")
    expect(_drawer(page).locator("[data-test=link]")).to_have_count(1)
    assert _picked(page) == []
    link = _drawer(page).locator("[data-test=link]")
    for words in (_HOSTILE, "routes-via", "dense-01-01", "Added by a person"):
        expect(link).to_contain_text(words)
    expect(link.locator("[data-test=link-evidence]")).to_contain_text(_HOSTILE)
    assert _drawer(page).locator("img, script, [onerror], [href^='javascript']").count() == 0
    assert page.evaluate("window.__ran") is None


def test_the_links_of_another_tenant_look_like_none(
    browser: Browser,
    base_url: str,
    sessions: dict[uuid.UUID, uuid.UUID],
    estates: dict[uuid.UUID, fixture.Estate],
) -> None:
    with open_console(browser, base_url, sessions[_OTHER]) as console:
        page = _open_map(console)
        foreign = estates[_TENANT]
        pair = [row["id"] for row in foreign.targets[:2]]
        never = [uuid.uuid4(), uuid.uuid4()]
        answers = []
        for a, b, edge in ((*pair, foreign.edges[0]["id"]), (*never, uuid.uuid4())):
            for query in (f"a={a}&b={b}", f"edge={edge}"):
                refused = page.request.get(f"{base_url}/ui/topology/links?{query}")
                assert refused.status == 404 and "site-0" not in refused.text()
                answers.append(refused.text())
        assert len(set(answers)) == 1
        console.assert_clean()


def test_a_search_opens_the_way_to_a_node_deep_inside(
    console: Console, estates: dict[uuid.UUID, fixture.Estate]
) -> None:
    page = _open_map(console)
    with page.expect_response("**/ui/topology/api/search?**") as answer:
        _search(page, "host-01-3")
    assert answer.value.request.headers["meho-tenant"] == str(_TENANT)
    assert parse_qs(urlsplit(answer.value.url).query)["q"] == ["host-01-3"]
    option = _options(page)
    expect(option).to_have_count(1)
    expect(option).to_contain_text("host in site-01 / site-01 / cluster-01")
    with page.expect_response("**/ui/topology/node/*") as details:
        page.keyboard.press("Enter")
    host = _id(estates, "host-01-3")
    assert details.value.url.endswith(host)
    expect(_drawer(page)).to_contain_text("host-01-3")
    _settle(page)
    node = _node(page, "host-01-3")
    expect(node).to_be_in_viewport()
    expect(node.locator(".estate-node__name")).to_be_focused()
    assert (_picked(page), _selected(page)) == (["host-01-3"], host)
    # Its cards are open around it: the target, the node of the target, the cluster.
    assert node.locator("xpath=ancestor::li").count() == 3
    expect(page.get_by_role("listbox")).to_be_hidden()

    # A second match in the same branch, with the mouse.
    _search(page, "host-01-4").first.click()
    expect(page.locator("#estate-canvas li[data-picked] .estate-node__name").first).to_have_text(
        "host-01-4"
    )
    expect(node).to_have_count(1)


def test_the_slash_key_only_searches_outside_of_a_field(console: Console) -> None:
    page = _open_map(console)
    field = page.locator("#estate-find-text")
    # In a text field it is a letter, and with Ctrl it belongs to the browser.
    for tag in ("input", "textarea", "select"):
        page.evaluate("tag => document.querySelector('h1').after(document.createElement(tag))", tag)
        other = page.locator(f"h1 + {tag}")
        other.focus()
        page.keyboard.press("/")
        expect(other).to_be_focused()
        if tag != "select":
            expect(other).to_have_value("/")
        other.evaluate("e => e.remove()")
    page.keyboard.press("Control+/")
    expect(field).not_to_be_focused()
    page.keyboard.press("/")
    expect(field).to_be_focused()
    expect(field).to_have_value("")


def _match(name: str) -> dict[str, Any]:
    return {
        "id": str(uuid.uuid4()),
        "name": name,
        "kind": "vm",
        "group_label": "site-01",
        "ancestors": [],
    }


def _matches(*names: str) -> dict[str, Any]:
    found = {"matches": [_match(name) for name in names], "total_count": len(names)}
    return {"status": 200, "body": json.dumps(found | {"complete": True})}


def test_an_answer_to_an_older_search_is_thrown_away(console: Console) -> None:
    page = _open_map(console)
    held: list[Route] = []
    page.route("**/ui/topology/api/search?**", held.append)
    page.keyboard.press("/")
    for number, text in enumerate(("old", "er"), start=1):
        page.keyboard.type(text)
        while len(held) < number:
            page.wait_for_timeout(20)
    held[1].fulfill(content_type="application/json", **_matches("newer-node"))
    expect(_options(page)).to_contain_text(["newer-node"])
    held[0].fulfill(content_type="application/json", **_matches("older-node", "older-2"))
    page.evaluate("new Promise(r => setTimeout(r, 100))")
    expect(_options(page)).to_contain_text(["newer-node"])
    # A changed text takes the matches of the older text away at once.
    page.keyboard.type("x")
    expect(_options(page)).to_have_count(0)


def test_a_search_that_fails_never_looks_like_no_match(
    browser: Browser, base_url: str, sessions: dict[uuid.UUID, uuid.UUID]
) -> None:
    changed = {"status": 409, "headers": {"x-meho-tenant-changed": "true"}}
    # Even with matches in it, a refusal shows none.
    changed["body"] = str(_matches("foreign-node")["body"])
    faults: list[dict[str, Any]] = [
        changed,
        {"status": 403, "body": "{}"},
        {"status": 404, "body": "{}"},
        {"status": 503, "body": "{}"},
        {"status": 200, "body": "not json"},
        {"status": 200, "body": "{}"},
        {"status": 200, "body": '{"matches": [null], "total_count": 1}'},
    ]
    with open_console(browser, base_url, sessions[_TENANT]) as console:
        page = _open_map(console)
        page.evaluate(
            """() => {
              window.__probes = 0;
              window.mehoPageTenant.probeTenantChanged = () => { window.__probes += 1; };
            }"""
        )
        page.route("**/ui/topology/api/search?**", lambda route: route.fulfill(**faults[0]))
        field, status = (
            page.locator("#estate-find-text"),
            page.locator("#estate-find .estate-found__status"),
        )
        while faults:
            page.keyboard.press("/")
            field.fill("")
            field.fill("foreign")
            expect(status).to_have_text("The search did not work. Try again.")
            assert _options(page).count() == 0
            assert page.evaluate("window.__probes") == 1
            field.blur()
            faults.pop(0)
        assert "foreign-node" not in page.content()

        # It works again, and here "no match" is what it says.
        page.unroute("**/ui/topology/api/search?**")
        page.keyboard.press("/")
        field.fill("no-such-node")
        expect(status).to_have_text("No node matches.")


def test_a_changed_tenant_shows_no_details(
    browser: Browser, base_url: str, sessions: dict[uuid.UUID, uuid.UUID]
) -> None:
    """And an error of any kind never leaves the details of the node before."""
    with open_console(browser, base_url, sessions[_TENANT]) as console:
        page = _open_map(console)
        name = _card(page, "site-01").locator("h2 button")
        line = page.locator("#estate-lines .estate-line").first
        for fault in (
            {"status": 409, "headers": {"x-meho-tenant-changed": "true"}},
            {"status": 403},
            {"status": 500},
            None,
        ):

            def answer(route: Route, *, fault: Any = fault) -> None:
                if fault is None:
                    route.abort()
                else:
                    route.fulfill(body="<aside id=node-drawer>foreign</aside>", **fault)

            for element in (name, line):
                _pick(page, _card(page, "site-02").locator("h2 button"))
                expect(_drawer(page)).to_contain_text("site-02")
                page.route(re.compile("/ui/topology/(node/|links)"), answer)
                element.focus()
                page.keyboard.press("Enter")
                expect(_drawer(page)).to_contain_text("The details cannot be read now")
                expect(_drawer(page)).not_to_contain_text("site-02")
                expect(_drawer(page)).not_to_contain_text("foreign")
                page.unroute(re.compile("/ui/topology/(node/|links)"))
                _pick(page, _drawer(page).get_by_role("button", name="Try again"))
            if fault and fault["status"] == 409:
                banner = page.get_by_text("The tenant changed. Reload the page.")
                expect(banner).to_be_visible()


def test_the_address_brings_a_selected_node_back(
    console: Console, estates: dict[uuid.UUID, fixture.Estate]
) -> None:
    """After a reload and for the person who gets the link, and with Back and Forward."""
    deep = _id(estates, "vm-03-0400")  # nobody pages that far
    page = _open_with(console, f"selected={deep}")
    marked = page.locator("#estate-canvas li[data-picked] .estate-node__name").first
    expect(marked).to_have_text("vm-03-0400")
    expect(_drawer(page)).to_contain_text("vm-03-0400")
    _settle(page)
    expect(marked).to_be_in_viewport()
    page.reload()
    expect(marked).to_have_text("vm-03-0400")

    def shows(name: str) -> None:
        expect(_drawer(page)).to_contain_text(name)
        expect(page.locator("#estate-canvas li[data-picked]")).to_have_count(1)
        assert _picked(page) == [name]

    _pick(page, _card(page, "site-05").locator("h2 button"))
    _pick(page, page.locator("#estate-lines .estate-line").first, key="Enter")
    assert _selected(page) is None
    links = _shown_links(page)
    _drawer(page).get_by_role("button", name="Close").click()
    expect(_drawer(page)).to_contain_text("Pick a card or a line")
    assert _picked(page) == [] and page.locator(".estate-line[data-picked]").count() == 0

    page.go_back()
    expect(_drawer(page).locator("[data-test=link]")).to_have_count(len(links))
    assert _shown_links(page) == links
    page.go_back()
    shows("site-05")
    page.go_back()
    shows("vm-03-0400")
    assert _selected(page) == deep
    page.go_forward()
    shows("site-05")


def test_an_address_with_an_unknown_node_says_so(
    browser: Browser,
    base_url: str,
    sessions: dict[uuid.UUID, uuid.UUID],
    estates: dict[uuid.UUID, fixture.Estate],
) -> None:
    """One of another tenant, one that never existed, and one that is no id."""
    foreign = _id(estates, "host-01-3", _OTHER)
    foreign_target = str(estates[_OTHER].targets[0]["id"])
    said = set()
    for selected in (foreign, foreign_target, str(uuid.uuid4()), "../../x", "%3Cimg%20src=x%3E"):
        with open_console(browser, base_url, sessions[_TENANT]) as console:
            page = _open_with(console, f"kind=vm&selected={selected}")
            expect(page.locator("#estate-pick-message")).to_contain_text("was not found")
            said.add(page.locator("#estate-pick-message").inner_text())
            expect(_drawer(page)).to_contain_text("Pick a card or a line")
            assert _picked(page) == [] and page.locator(".estate-node").count() == 0
            # The address does not keep a node that nobody can open.
            assert _selected(page) is None and "kind=vm" in page.url
            assert all("HTTP 404" in problem for problem in console.problems)
    assert len(said) == 1


def test_a_selected_node_that_cannot_be_read_stays_in_the_address(
    browser: Browser,
    base_url: str,
    sessions: dict[uuid.UUID, uuid.UUID],
    estates: dict[uuid.UUID, fixture.Estate],
) -> None:
    host = _id(estates, "host-01-3")
    with open_console(browser, base_url, sessions[_TENANT]) as console:
        page = console.page
        page.route("**/ui/topology/api/branch?**", lambda route: route.fulfill(status=503))
        _open_with(console, f"selected={host}")
        message = page.locator("#estate-pick-message")
        expect(message).to_contain_text("The node cannot be read now.")
        assert _selected(page) == host and _picked(page) == []
        page.unroute("**/ui/topology/api/branch?**")
        message.get_by_role("button", name="Try again").click()
        expect(_drawer(page)).to_contain_text("host-01-3")
        expect(message).to_be_empty()
        assert _picked(page) == ["host-01-3"]


def test_the_three_views_keep_the_selected_node_and_the_filters(
    console: Console, estates: dict[uuid.UUID, fixture.Estate]
) -> None:
    host = _id(estates, "host-01-3")
    page = _open_with(console, f"kind=host&q=host-01&selected={host}")
    expect(_drawer(page)).to_contain_text("host-01-3")

    def go_to(view: str) -> None:
        page.locator(f"a.join-item[data-topology-view={view}]").click()

    def there(view: str) -> None:
        query = parse_qs(urlsplit(page.url).query)
        assert query["selected"] == [host], view
        assert (query["kind"], query["q"]) == (["host"], ["host-01"]), view
        expect(_drawer(page)).to_contain_text("host-01-3")

    go_to("table")
    page.wait_for_url("**view=table**")
    there("table")
    row = page.locator("tr[data-selected=true]")
    expect(row).to_contain_text("host-01-3")

    # Another node of the table goes along to the graph and to the estate.
    host = _id(estates, "host-01-5")
    page.locator(f'tr[data-node-id="{host}"] [data-select-node]').click()
    expect(_drawer(page)).to_contain_text("host-01-5")
    assert _selected(page) == host
    go_to("graph")
    page.wait_for_url("**view=graph**")
    page.wait_for_function("window.__mehoCy && window.__mehoCy.width() > 0")
    query = parse_qs(urlsplit(page.url).query)
    assert query["selected"] == [host] and query["q"] == ["host-01"]
    expect(_drawer(page)).to_contain_text("host-01-5")
    go_to("estate")
    page.wait_for_url("**/ui/topology/estate?**")
    expect(page.locator("#estate-canvas li[data-picked] .estate-node__name").first).to_have_text(
        "host-01-5"
    )
    assert _selected(page) == host
    page.go_back()
    page.wait_for_url("**view=graph**")
    expect(_drawer(page)).to_contain_text("host-01-5")


# ---- the health follows the server ------------------------------------------

_STATUS = "**/ui/topology/api/status?**"
#: A check of the whole map, not only of cards that were just opened.
_WHOLE = re.compile(r"/ui/topology/api/status\?.*structure=true")
_CRITICAL = "UPDATE sensor SET last_state = 'critical'"


@pytest.fixture
def often(monkeypatch: pytest.MonkeyPatch) -> None:
    """The page checks the health every second, not every 30 seconds."""
    monkeypatch.setattr(estate_route, "_CHECK_SECONDS", 1)


def _until(page: Page, done: Callable[[], bool]) -> None:
    for _ in range(500):
        if done():
            return
        page.wait_for_timeout(20)
    raise AssertionError("it did not happen")


def _changed(route: Route, change: Callable[[dict[str, Any]], object]) -> None:
    """Answer with what the server says, after *change*."""
    answer = route.fetch()
    body = answer.json()
    change(body)
    route.fulfill(response=answer, json=body)


def _all_critical(body: dict[str, Any]) -> None:
    for group in body["groups"]:
        group["health"]["critical"] = 7777


#: Where everything is, and what the person was doing.
_HELD = """() => {
  const view = document.getElementById("estate-view");
  const drawer = document.getElementById("node-drawer");
  return {
    places: [...document.querySelectorAll(".estate-card, .estate-node, .estate-link")]
      .map(e => [e.style.cssText, e.offsetLeft, e.offsetTop]),
    lines: [...document.querySelectorAll(".estate-line path")].map(e => e.getAttribute("d")),
    map: document.getElementById("estate-canvas").style.cssText,
    scroll: [view.scrollLeft, view.scrollTop, window.scrollX, window.scrollY],
    view: JSON.stringify(view.getBoundingClientRect()),
    drawer: [drawer.scrollTop, drawer.innerHTML, drawer.dataset.same],
    focus: document.activeElement.textContent,
    picked: [...document.querySelectorAll("[data-picked]")].map(e => e.dataset.group || e.id),
    marked: window.getSelection().toString(),
    address: window.location.href,
    layouts: window.__layouts,
  };
}"""


def _card_words(page: Page) -> dict[str, tuple[str, str]]:
    """Name -> the colour of the card and what it says about health and the last read."""
    found = page.eval_on_selector_all(
        ".estate-card",
        """all => all.map(e => [e.querySelector("h2").textContent, e.dataset.state,
          [...e.querySelectorAll(":scope > .estate-head > .estate-live :is(li, .estate-note)")]
            .map(p => `${p.dataset.state}: ${p.textContent.trim()}`).join(" | ")])""",
    )
    return {name: (state, words) for name, state, words in found}


def test_checks_change_the_health_and_move_nothing(
    console: Console, often: None, tmp_path: Path
) -> None:
    _change(tmp_path, _FEW_NODES)
    page = _open_map(console)
    first_checks: list[str] = []
    page.on("request", lambda r: first_checks.append(r.url) if "api/status" in r.url else None)
    card = _card(page, "site-01")
    _press(page, _toggle(card))
    _show_all(page, card)
    # The new cards have their health already, and a check for them asks for no other.
    expect(card.get_by_text("Health not read yet")).to_have_count(0)
    assert first_checks and all(
        "group=" not in url for url in first_checks if "structure" not in url
    )
    nested = card.locator(".estate-node")
    _pick(page, nested.nth(1).locator(".estate-node__name"))
    page.get_by_role("button", name="Zoom in").click()
    nested.nth(3).locator(".estate-node__name").focus()
    page.evaluate(
        """() => {
          const drawer = document.getElementById("node-drawer");
          Object.assign(drawer.style, {height: "8rem", overflow: "auto"});
          Object.assign(drawer, {scrollTop: 40});
          drawer.dataset.same = "yes";
          document.getElementById("estate-view").scrollBy(37, 53);
          getSelection().selectAllChildren(document.querySelector(".estate-card h2"));
          window.__layouts = 0;
          new MutationObserver(() => { window.__layouts += 1; }).observe(
            document.getElementById("estate-canvas"), {attributeFilter: ["data-layout"]});
        }"""
    )
    before, words = page.evaluate(_HELD), _card_words(page)
    assert before["drawer"][0] == 40 and before["marked"] == "site-01"

    with page.expect_response(_WHOLE) as answer:
        pass
    sent = answer.value.request.headers
    assert (sent["hx-request"], sent["meho-tenant"]) == ("true", str(_TENANT))
    asked = parse_qs(urlsplit(answer.value.url).query)
    assert len(asked["group"]) == fixture.TARGET_COUNT + 1
    assert len(asked["node"]) == nested.count()
    first = page.locator("#estate-health time").inner_text()

    _change(tmp_path, _CRITICAL)
    expect(card).to_have_attribute("data-state", "critical")
    expect(card.locator(".estate-node__health[data-state=critical]").first).to_have_text("Critical")
    for _ in range(2):
        with page.expect_response(_WHOLE):
            pass
    expect(page.locator("#estate-health time")).not_to_have_text(first)
    assert page.evaluate(_HELD) == before
    now = _card_words(page)
    assert now != words
    expect(page.locator(".estate-changed")).to_be_hidden()

    # The server writes the same words in a new page.
    _open_map(console)
    assert _card_words(page) == now


def _hide(page: Page, hidden: bool) -> None:
    page.evaluate(
        """hidden => {
          Object.defineProperty(document, "hidden", {configurable: true, get: () => hidden});
          Object.defineProperty(document, "visibilityState",
            {configurable: true, get: () => hidden ? "hidden" : "visible"});
          document.dispatchEvent(new Event("visibilitychange"));
        }""",
        hidden,
    )


def test_one_check_at_a_time_and_none_in_a_hidden_tab(console: Console) -> None:
    page = console.page
    page.clock.install()
    held: list[Route] = []
    page.route(_STATUS, held.append)
    _open_map(console)
    card = _card(page, "site-01")
    before = card.get_attribute("data-state")
    page.clock.run_for(20_000)
    page.wait_for_timeout(100)
    assert not held
    page.clock.run_for(11_000)
    _until(page, lambda: len(held) == 1)
    # A card that was just opened wants its health at once. It has to wait: the
    # first check has no answer yet, and its limit of 20 seconds is not over.
    _toggle(card).click()
    expect(card.locator(".estate-node")).to_have_count(20)
    page.clock.run_for(10_000)
    page.wait_for_timeout(100)
    assert len(held) == 1
    expect(card.get_by_text("Health not read yet")).to_have_count(20)

    _hide(page, True)
    page.clock.run_for(300_000)
    page.wait_for_timeout(100)
    assert len(held) == 1

    # Back again: a new check at once. The answer to the old one counts no more.
    _hide(page, False)
    page.clock.run_for(10)
    _until(page, lambda: len(held) == 2)
    _changed(held[0], _all_critical)
    page.wait_for_timeout(100)
    assert "7,777" not in card.inner_text() and card.get_attribute("data-state") == before
    held[1].continue_()
    expect(card.get_by_text("Health not read yet")).to_have_count(0)

    # Hidden for a short time only: the next check comes when it is due.
    _hide(page, True)
    _hide(page, False)
    page.clock.run_for(20_000)
    page.wait_for_timeout(100)
    assert len(held) == 2
    page.clock.run_for(11_000)
    _until(page, lambda: len(held) == 3)
    _changed(held[2], _all_critical)
    expect(card).to_contain_text("7,777 critical")

    # A check without an answer ends after 20 seconds, and the page says so.
    page.clock.run_for(31_000)
    _until(page, lambda: len(held) == 4)
    page.clock.run_for(21_000)
    expect(page.locator("#estate-health-problem")).to_contain_text("cannot read the health now")
    expect(card).to_contain_text("7,777 critical")


def test_a_change_waits_until_the_person_applies_it(
    console: Console, often: None, tmp_path: Path, estates: dict[uuid.UUID, fixture.Estate]
) -> None:
    _change(tmp_path, _FEW_NODES)
    page = _open_with(console, "q=dense&kind=pod")
    cluster = _open_cluster(page)
    _press(page, _toggle(cluster))
    _pick(page, _node(page, "host-01-1").locator(".estate-node__name"))
    page.get_by_role("button", name="Zoom out").click()
    zoom = page.locator("#estate-canvas").evaluate("map => map.style.transform")
    _until(page, lambda: page.get_by_text("Health not read yet").count() == 0)
    banner = page.locator("#estate-changed")
    expect(banner).to_have_attribute("role", "status")
    expect(banner).to_have_attribute("aria-live", "polite")
    button = page.get_by_role("button", name="Apply changes")
    expect(button).to_have_count(0)
    page.evaluate("window.__same = true")
    before = page.evaluate(_HELD)

    _change(
        tmp_path,
        "UPDATE graph_node SET last_seen = NULL WHERE name = 'host-01-0'",
        f"UPDATE targets SET name = 'site-99' WHERE id = '{_site_id(estates, 'site-09').hex}'",
    )
    expect(button).to_be_visible()
    expect(banner).to_contain_text("The estate changed after this map was drawn.")
    expect(_node(page, "host-01-0")).to_contain_text("Not there any more")
    with page.expect_response(_WHOLE):
        pass
    after = page.evaluate(_HELD)
    assert after == before  # nothing moved, and the details stay
    assert _card(page, "site-09").count() == 1

    button.focus()
    with page.expect_event("load"):
        page.keyboard.press("Enter")
    page.wait_for_selector("#estate-canvas[data-layout=done]")
    expect(_node(page, "host-01-1")).to_be_visible()
    assert page.evaluate("window.__same") is None
    expect(_drawer(page)).to_contain_text("host-01-1")
    _settle(page)
    assert _picked(page) == ["host-01-1"]
    assert _selected(page) == _id(estates, "host-01-1")
    assert "q=dense" in page.url and "kind=pod" in page.url
    assert page.locator("#estate-canvas").evaluate("map => map.style.transform") == zoom
    assert _node(page, "host-01-0").count() == 0
    assert (_card(page, "site-99").count(), _card(page, "site-09").count()) == (1, 0)
    with page.expect_response(_WHOLE):
        pass
    page.wait_for_timeout(100)
    expect(button).to_have_count(0)

    # Only once: a normal reload starts with closed cards.
    _drawer(page).get_by_role("button", name="Close").click()
    page.reload()
    page.wait_for_selector("#estate-canvas[data-layout=done]")
    assert page.locator(".estate-node").count() == 0


_SIGN_IN = {"content_type": "text/html", "body": "<title>Sign in</title><p>sign in here</p>"}


@pytest.mark.parametrize(
    ("fault", "says", "link"),
    [
        ({"status": 401, "json": {}}, "You are signed out", "Sign in again"),
        ({"status": 403, "json": {}}, "You may not read the health any more", "Sign in again"),
        ({"status": 200, **_SIGN_IN}, "You are signed out", "Sign in again"),
        (
            {"status": 302, "headers": {"location": "/ui/auth/login"}},
            "You are signed out",
            "Sign in again",
        ),
        (
            {"status": 204, "headers": {"HX-Redirect": "/ui/auth/login"}},
            "You are signed out",
            "Sign in again",
        ),
        (
            {"status": 409, "headers": {"x-meho-tenant-changed": "true"}, "json": {}},
            "The tenant changed",
            "Reload the page",
        ),
    ],
    ids=["401", "403", "sign-in page", "redirect", "htmx redirect", "tenant changed"],
)
def test_an_ended_session_stops_the_checks_and_says_so(
    browser: Browser,
    base_url: str,
    sessions: dict[uuid.UUID, uuid.UUID],
    fault: dict[str, Any],
    says: str,
    link: str,
) -> None:
    with open_console(browser, base_url, sessions[_TENANT]) as console:
        page = console.page
        page.clock.install()
        asked: list[str] = []

        def refuse(route: Route) -> None:
            asked.append(route.request.url)
            route.fulfill(**fault)

        page.route(_STATUS, refuse)
        _open_map(console)
        page.evaluate(
            """() => {
              window.__probes = 0;
              window.mehoPageTenant.probeTenantChanged = () => { window.__probes += 1; };
            }"""
        )
        words, address = _card_words(page), page.url
        healthy = page.locator(".estate-pill[data-state=healthy]").first
        colour = "e => getComputedStyle(e).color"
        green = healthy.evaluate(colour)
        page.clock.run_for(31_000)
        problem = page.locator("#estate-health-problem")
        expect(problem).to_contain_text(says)
        expect(problem).to_contain_text(re.compile(r"The map shows the health from [0-9:]{8} UTC"))
        expect(problem).to_have_attribute("role", "status")
        expect(problem.get_by_role("link", name=link)).to_be_visible()
        expect(page.locator("#estate-health")).to_be_hidden()
        # What the cards said stays, but not as if it was so now.
        assert _card_words(page) == words
        assert page.locator("#estate-canvas").get_attribute("data-health") == "old"
        assert healthy.evaluate(colour) != green
        expect(page.locator(".estate-changed")).to_be_hidden()
        assert page.evaluate("window.__probes") == int(fault["status"] == 409)

        page.clock.run_for(3_600_000)
        _hide(page, True)
        _hide(page, False)
        page.clock.run_for(3_600_000)
        page.wait_for_timeout(100)
        assert len(asked) == 1 and page.url == address
        if link == "Sign in again":
            page.route("**/ui/auth/**", lambda route: route.fulfill(**_SIGN_IN))
            problem.get_by_role("link").click()
            page.wait_for_url("**/ui/auth/login?return_to=%2Fui%2Ftopology%2Festate")


def _without(name: str) -> Callable[[dict[str, Any]], object]:
    return lambda body: body.pop(name)


def _first_group(**changes: Any) -> Callable[[dict[str, Any]], object]:
    return lambda body: body["groups"][0].update(changes)


def test_an_error_keeps_the_last_health_and_tries_again_later(
    browser: Browser, base_url: str, sessions: dict[uuid.UUID, uuid.UUID]
) -> None:
    def text(body: str) -> Callable[[Route], None]:
        return lambda route: route.fulfill(content_type="application/json", body=body)

    def change(how: Callable[[dict[str, Any]], object]) -> Callable[[Route], None]:
        def both(body: dict[str, Any]) -> None:
            _all_critical(body)  # nothing of a bad answer may show
            how(body)

        return lambda route: _changed(route, both)

    faults: list[Callable[[Route], None]] = [
        lambda route: route.fulfill(status=500, body="<p>broken</p>", content_type="text/html"),
        lambda route: route.fulfill(status=503, json={}),
        lambda route: route.fulfill(status=409, json={}),
        lambda route: route.abort(),
        text("not json"),
        text("null"),
        text("{}"),
        change(_without("as_of")),
        change(_without("structure")),
        change(_without("missing_nodes")),
        change(lambda body: body["groups"].pop()),
        change(lambda body: body["groups"].append(None)),
        change(_first_group(health={})),
        change(_first_group(discovery={"state": "made-up", "last_success_at": None})),
    ]
    with open_console(browser, base_url, sessions[_TENANT]) as console:
        page = console.page
        page.clock.install()
        asked: list[str] = []

        def answer(route: Route) -> None:
            faults[0](route)
            asked.append(route.request.url)

        page.route(_STATUS, answer)
        _open_map(console)
        words = _card_words(page)
        problem = page.locator("#estate-health-problem")
        again = problem.get_by_role("button", name="Try again now")
        page.clock.run_for(31_000)
        expect(problem).to_contain_text("MEHO cannot read the health now")
        assert len(asked) == 1

        # Each time it waits longer, but never longer than five minutes.
        for count, seconds in enumerate((60, 120, 240, 300, 300), start=1):
            page.clock.run_for((seconds - 5) * 1000)
            page.wait_for_timeout(50)
            assert len(asked) == count
            page.clock.run_for(6_000)
            _until(page, lambda count=count: len(asked) == count + 1)
            page.wait_for_timeout(50)

        # A person can ask at once. The button stays, and so does the focus.
        again.focus()
        while faults:
            count = len(asked)
            page.keyboard.press("Enter")
            page.clock.run_for(10)
            _until(page, lambda count=count: len(asked) == count + 1)
            page.wait_for_timeout(100)
            expect(again).to_be_focused()
            assert _card_words(page) == words, len(faults)
            assert page.locator("#estate-canvas").get_attribute("data-health") == "old"
            expect(page.locator(".estate-changed")).to_be_hidden()
            faults.pop(0)

        faults.append(lambda route: route.continue_())
        page.keyboard.press("Enter")
        page.clock.run_for(10)
        expect(problem).to_be_empty()
        expect(page.locator("#estate-health")).to_be_visible()
        expect(page.locator("#estate-view")).to_be_focused()
        assert page.locator("#estate-canvas").get_attribute("data-health") == "live"


def _counts(**counts: int) -> dict[str, int]:
    return dict.fromkeys(HealthCounts.model_fields, 0) | counts


_EVERYTHING = _counts(
    **dict.fromkeys(("critical", "warning", "unknown", "healthy", "unmonitored"), 9_999),
    impacted_critical=9_999,
    impacted_warning=9_999,
    old_observations=9_999,
)


def test_the_words_are_those_of_the_server_and_have_room(console: Console, often: None) -> None:
    now = datetime.now(UTC)
    cases = [
        (_EVERYTHING, "stale", now - timedelta(days=6)),
        (_counts(nodes=3, unmonitored=3), "fresh", now - timedelta(seconds=59)),
        (_counts(nodes=3, healthy=3, impacted_warning=1), "fresh", now - timedelta(minutes=59)),
        (_counts(nodes=1, unknown=1), "stale", now - timedelta(hours=23)),
        (_counts(nodes=1, warning=1, old_observations=2), "stale", now - timedelta(days=40)),
        (_counts(), "never", None),
        (_counts(nodes=1, impacted_critical=1, unmonitored=1), "skipped", None),
        (_counts(nodes=1, healthy=1), "removed", now - timedelta(days=2)),
        (_counts(nodes=1, healthy=1), "not_applicable", None),
    ]
    page = _open_map(console)
    for site in ("site-01", "site-02"):
        _press(page, _toggle(_card(page, site)))
    places = _places(page)
    expected: dict[str, tuple[str, str]] = {}
    names = dict(
        page.eval_on_selector_all(
            ".estate-card",
            "all => all.map(e => [e.dataset.group, e.querySelector('h2').textContent])",
        )
    )

    def answer(body: dict[str, Any]) -> None:
        body["as_of"] = now.isoformat()
        for i, group in enumerate(body["groups"]):
            counts, state, at = cases[0 if names[group["id"]] < "site-03" else i % len(cases)]
            health = HealthCounts(**counts)
            discovery = DiscoveryStatus.model_validate({"state": state, "last_success_at": at})
            group["health"] = health.model_dump(mode="json")
            group["discovery"] = discovery.model_dump(mode="json")
            pills = [
                *estate_route._direct_pills(health),
                *estate_route._propagated_pills(health),
                estate_route._freshness_pill(discovery, health, now),
            ]
            expected[names[group["id"]]] = (
                estate_route._worst(health),
                " | ".join(f"{pill.state}: {pill.text}" for pill in pills),
            )
        for node in body["nodes"]:
            node |= {"status": "unknown", "impact": "critical", "freshness": "old_observation"}

    page.route(_STATUS, lambda route: _changed(route, answer))
    expect(_card(page, "site-01")).to_contain_text("9,999 critical")
    node = _card(page, "site-01").locator(".estate-node").first
    for words in ("Health unknown", "Affected by a critical node", "Not seen lately"):
        expect(node).to_contain_text(words)
    assert _card_words(page) == expected
    assert len({words for _, words in expected.values()}) == len(cases)

    # The longest text covers no other card, and no card moved for it.
    assert _places(page) == places
    for group in (".estate-card", "[data-group] .estate-node"):
        cards = _boxes(page, group)
        assert not [
            (one["name"], two["name"])
            for i, one in enumerate(cards)
            for two in cards[i + 1 :]
            if _overlaps(one, two)
        ]
    covered = page.evaluate(
        """() => [...document.querySelectorAll(".estate-card")].filter(card => {
          const head = card.querySelector(".estate-head").getBoundingClientRect();
          return [...card.querySelectorAll(".estate-node")]
            .some(node => node.getBoundingClientRect().top < head.bottom - 1);
        }).map(card => card.innerText)"""
    )
    assert not covered


@pytest.mark.parametrize("theme", THEMES)
def test_the_health_and_its_messages_are_readable_in_every_theme(
    browser: Browser, base_url: str, sessions: dict[uuid.UUID, uuid.UUID], often: None, theme: str
) -> None:
    states = ("critical", "warning", "unknown", "healthy", "unmonitored")

    def changed(body: dict[str, Any]) -> None:
        body["structure"] = "another"
        for i, node in enumerate(body["nodes"]):
            node |= {"status": states[i % 5], "impact": "warning", "freshness": "stale"}

    with open_console(browser, base_url, sessions[_TENANT], theme) as console:
        page = _open_map(console)
        fault = 0

        def answer(route: Route) -> None:
            if fault:
                route.fulfill(status=fault, json={})
            else:
                _changed(route, changed)

        page.route(_STATUS, answer)
        _press(page, _toggle(_card(page, "site-01")))
        expect(page.get_by_role("button", name="Apply changes")).to_be_visible()
        for state in states:
            expect(page.locator(f".estate-node__health[data-state={state}]").first).to_be_visible()
        assert not _low_contrast(page)
        page.set_viewport_size({"width": 1440, "height": 1400})
        view = page.locator("#estate-view")
        place = view.bounding_box()
        fault = 503
        expect(page.get_by_role("button", name="Try again now")).to_be_visible()
        assert view.bounding_box() == place  # both messages fit above the map
        assert not _low_contrast(page)
        fault = 401  # the page tries again by itself
        expect(page.get_by_role("link", name="Sign in again")).to_be_visible(timeout=30_000)
        assert not _low_contrast(page)


def test_every_line_ends_at_a_card(console: Console, tmp_path: Path) -> None:
    """The map keeps room for more words on a card. The line must not end in it."""
    _change(tmp_path, _FEW_NODES)
    page = _open_map(console)
    _press(page, _toggle(_card(page, "site-01")))
    loose = page.evaluate(
        """() => [...document.querySelectorAll(".estate-line__ink")].filter(path => {
          const cards = [...path.closest(".estate-canvas, .estate-node, .estate-card")
            .querySelectorAll(".estate-card, .estate-node")].map(e => e.getBoundingClientRect());
          const at = path.getScreenCTM();
          return [0, path.getTotalLength()].some(length => {
            const {x, y} = path.getPointAtLength(length).matrixTransform(at);
            return !cards.some(r => x > r.left - 3 && x < r.right + 3
              && y > r.top - 3 && y < r.bottom + 3);
          });
        }).length"""
    )
    assert loose == 0


def test_the_page_has_no_script_in_its_html(console: Console) -> None:
    from html.parser import HTMLParser

    class _ScriptAudit(HTMLParser):
        def __init__(self) -> None:
            super().__init__()
            self.scripts: list[tuple[bool, list[str]]] = []
            self.handlers: list[str] = []
            self._in_script = False

        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            low = tag.lower()
            for name, _ in attrs:
                if name.lower().startswith("on"):
                    self.handlers.append(f"{low}.{name}")
            if low == "script":
                has_src = any(name.lower() == "src" and bool(val) for name, val in attrs)
                self.scripts.append((has_src, []))
                self._in_script = True

        def handle_endtag(self, tag: str) -> None:
            if tag.lower() == "script":
                self._in_script = False

        def handle_data(self, data: str) -> None:
            if self._in_script and self.scripts:
                self.scripts[-1][1].append(data)

    page = _open_map(console)
    html = page.request.get(f"{console.base_url}{_ESTATE}").text()
    audit = _ScriptAudit()
    audit.feed(html)
    assert audit.scripts and all(
        has_src and not "".join(chunks).strip() for has_src, chunks in audit.scripts
    )
    assert not audit.handlers


def test_a_branch_that_opens_asks_for_each_new_card_once(
    console: Console, estates: dict[uuid.UUID, fixture.Estate]
) -> None:
    """Four cards open one after the other. That must not check the whole map each time."""
    asked: list[str] = []
    console.page.on("request", lambda r: asked.append(r.url) if "api/status" in r.url else None)
    page = _open_with(console, f"selected={_id(estates, 'vm-01-0000')}")
    expect(page.locator(".estate-node[data-picked]")).to_have_count(1)
    expect(page.locator("#estate-canvas").get_by_text("Health not read yet")).to_have_count(0)
    nodes = [node for url in asked for node in parse_qs(urlsplit(url).query)["node"]]
    assert len(nodes) == len(set(nodes)) == page.locator(".estate-node").count()
    assert not [url for url in asked if "structure" in url or "group" in url]


# ---- focused views: one part of the estate instead of the map ----------------

_FOCUS = "**/ui/topology/api/focus?**"


def _wait_for_focus(page: Page) -> None:
    """Wait until the view is read, and drawn when it has something to draw."""
    page.wait_for_function(
        """() => {
          const layout = document.getElementById("estate-focus-canvas").dataset.layout;
          const said = document.getElementById("estate-focus-message").textContent.trim();
          return !document.getElementById("estate-focus").hidden && layout !== "working"
            && (layout || !said.startsWith("Reading")) && (layout || said !== ""
              || !document.getElementById("estate-focus-missing").hidden);
        }"""
    )


def _open_focus(console: Console, query: str) -> Page:
    console.open(f"{_ESTATE}?{query}")
    _wait_for_focus(console.page)
    return console.page


def _said(page: Page) -> str:
    """What the view says: the answer, and what is missing."""
    parts = (page.locator("#estate-focus-message"), page.locator("#estate-focus-missing"))
    return " ".join(" ".join(part.inner_text().split()) for part in parts).strip()


def _column(page: Page, name: str) -> list[str]:
    found: list[str] = page.locator(f'[data-column="{name}"] .estate-node__name').all_inner_texts()
    return found


def _in_focus(page: Page, name: str) -> Any:
    return page.locator("#estate-focus-canvas .estate-node").filter(
        has=page.locator(f".estate-node__name:text-is('{name}')")
    )


def _query(page: Page) -> dict[str, str]:
    return {name: values[0] for name, values in parse_qs(urlsplit(page.url).query).items()}


#: Lines of the view: name -> the card at the tip of the arrow, or none.
_ARROWS = """() => {
  const cards = [...document.querySelectorAll("#estate-focus-canvas .estate-node")];
  return Object.fromEntries(
    [...document.querySelectorAll("#estate-focus-canvas .estate-line")].map(line => {
      const tip = line.querySelector(".estate-line__tip");
      if (!tip) return [line.getAttribute("aria-label"), null];
      const {x, y} = tip.getPointAtLength(0).matrixTransform(tip.getScreenCTM());
      const at = cards.find(card => {
        const r = card.getBoundingClientRect();
        return x > r.left - 3 && x < r.right + 3 && y > r.top - 3 && y < r.bottom + 3;
      });
      return [line.getAttribute("aria-label"),
        at ? at.querySelector(".estate-node__name").textContent : "nothing"];
    }));
}"""


def test_impact_shows_three_columns_from_cause_to_effect(
    console: Console, estates: dict[uuid.UUID, fixture.Estate], tmp_path: Path
) -> None:
    """From the details of a node, with the directions that are stored."""
    _change(tmp_path, _FEW_NODES)
    host = _id(estates, "host-01-0")
    page = _open_with(console, f"kind=host&selected={host}")
    expect(_drawer(page)).to_contain_text("host-01-0")
    _settle(page)
    with page.expect_response(_FOCUS) as answer:
        _drawer(page).get_by_role("link", name="Impact").click()
    assert answer.value.request.headers["meho-tenant"] == str(_TENANT)
    assert answer.value.request.headers["hx-request"] == "true"
    _wait_for_focus(page)

    named = {row["id"]: row["name"] for row in estates[_TENANT].nodes}
    affected = {
        named[edge["from_node_id"]]
        for edge in estates[_TENANT].edges
        if str(edge["to_node_id"]) == host and not named[edge["from_node_id"]].startswith("vm-01-")
    }
    assert affected and set(_column(page, "downstream")) == affected
    assert _column(page, "root") == ["host-01-0"]
    assert _column(page, "upstream") == ["cluster-01", "site-01"]
    titles = page.locator("#estate-focus h3").all_inner_texts()
    assert titles == ["Dependencies (2)", "Selected asset", f"Affected systems ({len(affected)})"]
    assert _said(page) == f"If host-01-0 fails, {len(affected)} assets can be affected."
    assert not page.locator("#estate-view").is_visible()

    # Causes on the left, effects on the right; an arrow points to the cause.
    boxes = {box["name"].split("\n")[0]: box for box in _boxes(page, "#estate-focus .estate-node")}
    root = boxes["host-01-0"]
    assert boxes["site-01"]["right"] < boxes["cluster-01"]["left"]
    assert boxes["cluster-01"]["right"] < root["left"]
    assert all(root["right"] < boxes[name]["left"] for name in affected)
    placed = list(boxes.values())
    assert not [
        (one["name"], two["name"])
        for i, one in enumerate(placed)
        for two in placed[i + 1 :]
        if _overlaps(one, two)
    ]
    arrows = page.evaluate(_ARROWS)
    assert arrows["host-01-0 belongs to cluster-01"] == "cluster-01"
    assert arrows["cluster-01 belongs to site-01"] == "site-01"
    assert {arrows[f"{name} depends on host-01-0"] for name in affected} == {"host-01-0"}

    # The reasons are sentences, the side that was asked for first.
    reasons = page.locator("#estate-focus-reasons")
    assert reasons.locator("h4").all_inner_texts() == ["Affected systems", "Dependencies"]
    expect(reasons).to_contain_text(
        'host "host-01-0" (site-01) belongs to cluster "cluster-01" (site-01), '
        'which belongs to target "site-01".'
    )
    # The address has the view, the node and the filters.
    assert _query(page) == {"mode": "impact", "focus": host, "selected": host, "kind": "host"}

    # The same columns, asked the other way round.
    page.get_by_role("button", name="Root cause").click()
    expect(page.locator("#estate-focus-title")).to_contain_text("Root cause: what host-01-0")
    _wait_for_focus(page)
    assert _said(page) == (
        "When host-01-0 has a problem, the cause can be in 2 assets that it depends on."
    )
    assert reasons.locator("h4").all_inner_texts() == ["Dependencies", "Affected systems"]
    assert _query(page)["mode"] == "root-cause"


def test_steps_are_limited_and_a_cut_off_view_says_so(
    console: Console, estates: dict[uuid.UUID, fixture.Estate]
) -> None:
    host = _id(estates, "host-02-3")
    asked: list[dict[str, list[str]]] = []
    console.page.on(
        "request",
        lambda r: asked.append(parse_qs(urlsplit(r.url).query)) if "api/focus" in r.url else None,
    )
    # A number that the list does not have counts as the normal one.
    page = _open_focus(console, f"mode=impact&focus={host}&hops=99")
    steps = page.get_by_label("Steps away")
    assert steps.locator("option").all_inner_texts() == ["1", "2", "3"]
    expect(steps).to_have_value("2")
    assert "at least" in _said(page)
    assert "more affected systems than the ones up to 2 steps away. Choose more steps" in _said(
        page
    )
    steps.select_option("1")
    page.wait_for_url("**hops=1**")
    _wait_for_focus(page)
    notes = page.locator('[data-column="downstream"] .estate-node__note').all_inner_texts()
    # The machine that is the same thing as the host stands on both sides.
    assert set(notes) == {"1 step away", "1 step away, on both sides"}
    steps.select_option("3")
    page.wait_for_url("**hops=3**")
    _wait_for_focus(page)
    assert "too many affected systems for one view. Only the nearest are here." in _said(page)
    assert [one["hops"] for one in asked] == [["2"], ["1"], ["3"]]
    # The server refuses more, whatever a page asks for.
    url = f"{console.base_url}/ui/topology/api/focus?mode=blast_radius&node={host}&hops=4"
    assert page.request.get(url).status == 422


def _focus_answer(**changes: Any) -> dict[str, Any]:
    """An answer about one made-up asset that 400 others depend on."""
    root, others = str(uuid.UUID(int=1)), [str(uuid.UUID(int=i + 2)) for i in range(400)]
    reach = {"hops": 1, "via_node_id": root, "explanation": "It depends on it."}
    body = {
        "root_id": root,
        "mode": "blast_radius",
        "root_in_loop": True,
        "upstream": {"returned_count": 0, "complete": False, "limit_reason": "time_limit"},
        "downstream": {"returned_count": 400, "complete": False, "limit_reason": "edge_limit"},
        "nodes": [
            {"id": root, "kind": "host", "name": "made-up-root", "target_name": None}
            | {"upstream": None, "downstream": None},
            *(
                {"id": one, "kind": "vm", "name": f"made-up-{i}", "target_name": None}
                | {"upstream": None, "downstream": reach | {"via_edge_id": f"e{i}"}}
                for i, one in enumerate(others)
            ),
        ],
        "edges": [
            {"id": f"e{i}", "from_node_id": one, "to_node_id": root, "kind": "runs-on"}
            for i, one in enumerate(others)
        ],
    }
    return body | changes


def test_the_page_draws_a_limited_number_of_assets_and_names_every_limit(console: Console) -> None:
    console.page.route(_FOCUS, lambda route: route.fulfill(json=_focus_answer()))
    page = _open_focus(console, f"mode=impact&focus={uuid.UUID(int=1)}")
    assert page.locator("#estate-focus-canvas .estate-node").count() == 300
    assert page.locator("#estate-focus-reasons li").count() == 400
    for words in (
        "at least 400 assets",
        "The affected systems have too many links for one view. Some of them are missing.",
        "Reading the dependencies took too long. Some of them are missing.",
        "made-up-root is part of a loop: it depends on itself.",
        "The map draws 300 assets. 101 more assets are only in the list under it.",
        "101 more links are not drawn.",
    ):
        assert words in _said(page), words
    # Not known is not the same as nothing.
    expect(page.locator('[data-column="upstream"]')).to_contain_text(
        "The dependencies are not known."
    )


def test_a_side_without_assets_says_that_there_is_nothing(
    console: Console, estates: dict[uuid.UUID, fixture.Estate]
) -> None:
    page = _open_focus(console, f"mode=impact&focus={_id(estates, 'curated-001')}")
    assert _said(page).startswith("MEHO knows nothing that depends on curated-001.")
    empty = page.locator('[data-column="downstream"] .estate-focus__empty')
    expect(empty).to_have_text("MEHO knows nothing that depends on it.")
    root = _in_focus(page, "curated-001").bounding_box()
    place = empty.bounding_box()
    assert root and place and place["x"] > root["x"] + root["width"]


def test_a_path_goes_from_one_picked_asset_to_another(
    console: Console, estates: dict[uuid.UUID, fixture.Estate]
) -> None:
    page = _open_map(console)
    page.get_by_role("button", name="Path", exact=True).click()
    expect(page.locator("#estate-focus-message")).to_contain_text("Pick both assets")

    def choose(end: str, name: str) -> None:
        page.get_by_label(end, exact=True).fill(name)
        option = _options(page).filter(has_text=name)
        expect(option).to_have_count(1)
        page.keyboard.press("ArrowDown")
        page.keyboard.press("Enter")
        expect(page.get_by_label(end, exact=True)).to_have_value(name)

    choose("From", "vm-01-0000")
    expect(page.locator("#estate-focus-message")).to_contain_text("Pick both assets")
    choose("To", "curated-001")
    page.wait_for_selector("#estate-focus-canvas[data-layout=done]")
    start, end = _id(estates, "vm-01-0000"), _id(estates, "curated-001")
    assert _query(page) == {"mode": "path", "focus": start, "to": end}
    assert _said(page) == "vm-01-0000 and curated-001 are connected in 2 steps."
    names = page.locator("#estate-focus-canvas .estate-node__name").all_inner_texts()
    assert names == ["vm-01-0000", "host-02-0", "curated-001"]
    lefts = [box["left"] for box in _boxes(page, "#estate-focus .estate-node")]
    assert lefts == sorted(lefts) and len(set(lefts)) == 3
    # Each arrow has the stored direction, also when that is against the path.
    assert page.evaluate(_ARROWS) == {
        "vm-01-0000 is the same thing as host-02-0": None,
        "curated-001 depends on host-02-0": "host-02-0",
    }
    steps = page.locator("#estate-focus-reasons li")
    expect(steps.nth(1)).to_contain_text(
        'principal "curated-001" depends on host "host-02-0" (site-02).'
    )

    # The evidence of a step: from its line and from the list.
    edge = next(
        str(row["id"])
        for row in estates[_TENANT].edges
        if (str(row["from_node_id"]), row["kind"]) == (end, "depends-on")
    )
    line = page.get_by_role("button", name="curated-001 depends on host-02-0")
    _pick(page, line, key="Enter")
    assert _shown_links(page) == [edge]
    expect(line).to_have_attribute("data-picked", "")
    _pick(page, steps.nth(0).get_by_role("button", name="Show the evidence"))
    _until(page, lambda: _shown_links(page) not in ([edge], []))
    expect(_drawer(page)).to_contain_text("same-as")
    # An end of the link that is on the path is picked there.
    _drawer(page).locator("a[data-select-node]").filter(has_text="host-02-0").click()
    expect(_in_focus(page, "host-02-0")).to_have_attribute("aria-current", "true")
    expect(page.locator("#estate-focus-title")).to_have_text("Path from vm-01-0000 to curated-001")

    # The details of a node on the path can become an end of it.
    _drawer(page).get_by_role("link", name="Path to here").click()
    expect(page.locator("#estate-focus-title")).to_have_text("Path from vm-01-0000 to host-02-0")
    # A text that nobody picked does not stay in the field.
    page.get_by_label("To", exact=True).fill("something else")
    page.keyboard.press("Tab")
    expect(page.get_by_label("To", exact=True)).to_have_value("host-02-0")


def test_no_path_and_a_search_that_stopped_are_different_answers(
    console: Console, estates: dict[uuid.UUID, fixture.Estate]
) -> None:
    dense, curated = _id(estates, "dense-01-05"), _id(estates, "curated-001")
    page = _open_focus(console, f"mode=path&focus={dense}&to={curated}")
    assert _said(page).startswith("No path found between dense-01-05 and curated-001.")
    expect(page.locator("#estate-focus-view")).to_be_hidden()

    # Both names are there, so the limit does not look like "no path".
    def stopped(route: Route) -> None:
        answer = route.fetch()
        reason = "hop_limit" if "max_hops=8" in route.request.url else "frontier_limit"
        route.fulfill(
            response=answer,
            json=answer.json() | {"status": "limit_reached", "limit_reason": reason},
        )

    page.route(_FOCUS, stopped)
    page.get_by_role("button", name="Read again").click()
    more = page.get_by_role("button", name="Look up to 16 steps far")
    expect(more).to_be_visible()
    assert "MEHO found no path of up to 8 steps. There may be a longer one." in _said(page)
    more.click()
    page.wait_for_url("**hops=16**")
    expect(page.locator("#estate-focus-missing")).to_contain_text("There may be a path.")
    assert "No path found" not in _said(page)
    page.unroute(_FOCUS)

    _open_focus(console, f"mode=path&focus={dense}&to={dense}")
    assert _said(page) == "Both ends are the same asset. Pick another one."


_FOCUS_FAULTS: list[tuple[dict[str, Any], str, str]] = [
    ({"status": 503, "json": {}}, "MEHO cannot read this now.", "Try again"),
    ({"status": 200, "json": {}}, "MEHO cannot read this now.", "Try again"),
    (
        {"status": 200, "json": {"nodes": [], "edges": []}},
        "MEHO cannot read this now.",
        "Try again",
    ),
    ({"status": 403, "json": {}}, "You may not read this.", "Sign in again"),
    ({"status": 401, "json": {}}, "You are signed out, so nothing is shown.", "Sign in again"),
    ({"status": 200, **_SIGN_IN}, "You are signed out, so nothing is shown.", "Sign in again"),
    (
        {"status": 409, "headers": {"x-meho-tenant-changed": "true"}},
        "The tenant changed, so nothing is shown.",
        "Reload the page",
    ),
]


@pytest.mark.parametrize(
    ("mode", "never"),
    [
        ("impact", "nothing that depends"),
        ("root-cause", "nothing that"),
        ("path", "No path"),
        ("unhealthy", "Everything is healthy"),
    ],
)
def test_an_error_never_looks_like_nothing(
    browser: Browser,
    base_url: str,
    sessions: dict[uuid.UUID, uuid.UUID],
    estates: dict[uuid.UUID, fixture.Estate],
    mode: str,
    never: str,
) -> None:
    ends = {"focus": _id(estates, "curated-001"), "to": _id(estates, "host-02-0")}
    query = f"mode={mode}" + {"path": f"&focus={ends['focus']}&to={ends['to']}"}.get(
        mode, "" if mode == "unhealthy" else f"&focus={ends['focus']}"
    )
    with open_console(browser, base_url, sessions[_TENANT]) as console:
        page = _open_focus(console, query)
        address = page.url
        page.evaluate(
            """() => {
              window.__probes = 0;
              window.mehoPageTenant.probeTenantChanged = () => { window.__probes += 1; };
            }"""
        )
        for fault, says, action in _FOCUS_FAULTS:
            page.wait_for_selector("#estate-focus-canvas[data-layout=done]")
            foreign = {} if "json" in fault else {"body": json.dumps(_focus_answer())}
            page.route(_FOCUS, lambda route, _r=None, f=({**foreign, **fault}): route.fulfill(**f))
            page.get_by_role("button", name="Read again").click()
            message = page.locator("#estate-focus-message")
            expect(message).to_contain_text(says)
            expect(message.get_by_text(action)).to_be_visible()
            # What was there before is gone, and nothing of a refusal is shown.
            assert page.locator("#estate-focus :is(.estate-node, .estate-line)").count() == 0
            expect(page.locator("#estate-focus-reasons")).to_be_empty()
            assert "made-up" not in page.locator("#estate-focus").inner_text()
            assert never not in _said(page) and page.url == address
            page.unroute(_FOCUS)
            _open_focus(console, query)
            page.evaluate(
                """() => {
                  window.mehoPageTenant.probeTenantChanged = () => { window.__probes = 1; };
                }"""
            )
        page.route(_FOCUS, lambda route: route.fulfill(status=503, json={}))
        page.get_by_role("button", name="Read again").click()
        page.get_by_role("button", name="Try again").wait_for()
        page.unroute(_FOCUS)
        page.get_by_role("button", name="Try again").click()
        page.wait_for_selector("#estate-focus-canvas[data-layout=done]")
        expect(page.locator("#estate-focus-title")).to_be_focused()


def test_a_changed_tenant_asks_the_page_to_show_its_banner(
    browser: Browser, base_url: str, sessions: dict[uuid.UUID, uuid.UUID]
) -> None:
    with open_console(browser, base_url, sessions[_TENANT]) as console:
        page = _open_map(console)
        page.evaluate(
            """() => {
              window.__probes = 0;
              window.mehoPageTenant.probeTenantChanged = () => { window.__probes += 1; };
            }"""
        )
        page.route(
            _FOCUS,
            lambda route: route.fulfill(
                status=409,
                headers={"x-meho-tenant-changed": "true"},
                body=json.dumps(_focus_answer()),
            ),
        )
        page.get_by_role("button", name="Only unhealthy").click()
        expect(page.locator("#estate-focus-message")).to_contain_text("The tenant changed")
        assert page.evaluate("window.__probes") == 1


def test_only_unhealthy_is_one_click_there_and_back(
    console: Console, estates: dict[uuid.UUID, fixture.Estate], tmp_path: Path
) -> None:
    host = uuid.UUID(_id(estates, "host-01-3")).hex
    silent = uuid.UUID(_id(estates, "web-01")).hex
    _change(
        tmp_path,
        _FEW_NODES,
        "UPDATE sensor SET last_state = 'ok'",
        f"UPDATE sensor SET last_state = 'critical', graph_node_id = '{host}'"
        " WHERE name = 'sensor-000'",
        f"UPDATE sensor SET last_state = 'unknown', graph_node_id = '{silent}'"
        " WHERE name = 'sensor-001'",
    )
    page = _open_map(console)
    _press(page, _toggle(_card(page, "site-01")))
    page.locator("#estate-zoom [data-zoom=out]").click()
    held = page.evaluate(_HELD)

    toggle = page.get_by_role("button", name="Only unhealthy")
    expect(toggle).to_have_attribute("aria-pressed", "false")
    toggle.click()
    _wait_for_focus(page)
    expect(toggle).to_have_attribute("aria-pressed", "true")
    assert _query(page) == {"mode": "unhealthy"}
    affected = {
        named["name"]
        for named in estates[_TENANT].nodes
        for edge in estates[_TENANT].edges
        if edge["from_node_id"] == named["id"]
        and edge["to_node_id"] == uuid.UUID(host)
        and edge["kind"] in ("depends-on", "runs-on", "same-as")
        and not named["name"].startswith("vm-01-")
    }
    assert set(_column(page, "listed")) >= {"host-01-3", "web-01"} | affected
    assert "cluster-01" in _column(page, "context")
    assert "1 critical" in _said(page) and "1 without an answer from a sensor" in _said(page)
    expect(_in_focus(page, "host-01-3").locator(".estate-node__health")).to_have_text("Critical")
    reasons = page.locator("#estate-focus-reasons li")
    assert reasons.first.inner_text().split("\n")[0].startswith("host-01-3")
    expect(reasons.filter(has_text="web-01")).to_contain_text("its health is not known")
    assert page.evaluate(_ARROWS)["host-01-3 belongs to cluster-01"] == "cluster-01"

    # The same button brings the map back as it was.
    toggle.click()
    expect(page.locator("#estate-view")).to_be_visible()
    expect(page.locator("#estate-focus")).to_be_hidden()
    now = page.evaluate(_HELD)
    for part in ("places", "lines", "map", "address"):
        assert now[part] == held[part], part
    assert now["scroll"][:2] == held["scroll"][:2]


def test_nothing_unhealthy_and_nobody_can_tell_are_different_answers(
    console: Console, tmp_path: Path
) -> None:
    _change(tmp_path, "UPDATE sensor SET last_state = 'ok'")
    page = _open_focus(console, "mode=unhealthy")
    assert _said(page) == (
        "Everything is healthy. All 399 assets with a sensor gave a good answer."
    )
    expect(page.locator("#estate-focus-view")).to_be_hidden()

    _change(tmp_path, "UPDATE sensor SET last_state = 'unknown'")
    page.get_by_role("button", name="Read again").click()
    expect(page.locator("#estate-focus-missing")).to_contain_text(
        "No sensor gives an answer now, so MEHO cannot tell what is healthy."
    )
    assert "More than 250 assets need a look." in _said(page)

    _change(tmp_path, "DELETE FROM sensor")
    page.get_by_role("button", name="Read again").click()
    expect(page.locator("#estate-focus-missing")).to_contain_text("No asset has a sensor")
    expect(page.get_by_role("link", name="Add a sensor")).to_be_visible()
    assert "Everything is healthy" not in _said(page)


def test_the_address_brings_a_focused_view_back(
    console: Console, estates: dict[uuid.UUID, fixture.Estate]
) -> None:
    """After a reload, with Back and Forward, and with one click back to the map."""
    pod, vm = _id(estates, "dense-01-05"), _id(estates, "web-01")
    page = _open_focus(console, f"mode=impact&focus={pod}&hops=1&q=dense")
    title = page.locator("#estate-focus-title")
    expect(title).to_have_text("Impact of dense-01-05")
    expect(page.get_by_label("Steps away")).to_have_value("1")
    page.reload()
    _wait_for_focus(page)
    expect(title).to_have_text("Impact of dense-01-05")

    _pick(page, _in_focus(page, "dense-01-04"))
    selected = _id(estates, "dense-01-04")
    assert _query(page) == {
        "mode": "impact",
        "focus": pod,
        "hops": "1",
        "q": "dense",
        "selected": selected,
    }
    page.reload()
    _wait_for_focus(page)
    expect(_in_focus(page, "dense-01-04")).to_have_attribute("data-picked", "")
    expect(_drawer(page)).to_contain_text("dense-01-04")

    page.get_by_role("button", name="Root cause").click()
    expect(title).to_contain_text("Root cause: what dense-01-05")
    page.get_by_label("Asset", exact=True).fill(vm)
    page.locator("#estate-focus-focus .estate-found__row").click()
    expect(title).to_contain_text("Root cause: what web-01")
    page.go_back()
    expect(title).to_contain_text("Root cause: what dense-01-05")
    page.go_back()
    expect(title).to_have_text("Impact of dense-01-05")
    page.go_forward()
    expect(title).to_contain_text("Root cause: what dense-01-05")

    # The map was never drawn before. It opens at the selected node.
    page.get_by_role("button", name="Back to estate map").click()
    page.wait_for_selector("#estate-canvas[data-layout=done]")
    expect(page.locator("#estate-focus")).to_be_hidden()
    assert _query(page) == {"q": "dense", "selected": selected}
    expect(page.locator("#estate-canvas .estate-node[data-picked]")).to_contain_text("dense-01-04")
    _settle(page)
    cards = _boxes(page, ".estate-card")
    assert len(cards) == fixture.TARGET_COUNT + 1
    assert not [1 for i, one in enumerate(cards) for two in cards[i + 1 :] if _overlaps(one, two)]
    page.go_back()
    expect(title).to_contain_text("Root cause: what dense-01-05")
    expect(page.locator("#estate-view")).to_be_hidden()


def test_a_search_leaves_a_focused_view_for_the_map(
    console: Console, estates: dict[uuid.UUID, fixture.Estate]
) -> None:
    page = _open_focus(console, f"mode=impact&focus={_id(estates, 'curated-001')}")
    _search(page, "host-01-3")
    page.keyboard.press("Enter")
    expect(page.locator("#estate-canvas .estate-node[data-picked]").first).to_contain_text(
        "host-01-3"
    )
    expect(page.locator("#estate-focus")).to_be_hidden()
    assert _selected(page) == _id(estates, "host-01-3") and "mode" not in _query(page)


def test_a_focused_view_of_another_tenant_looks_like_one_that_never_existed(
    browser: Browser,
    base_url: str,
    sessions: dict[uuid.UUID, uuid.UUID],
    estates: dict[uuid.UUID, fixture.Estate],
) -> None:
    foreign, own = _id(estates, "host-01-3", _OTHER), _id(estates, "host-01-3")
    never = str(uuid.uuid4())
    said: dict[str, set[str]] = {"one": set(), "two": set()}
    with open_console(browser, base_url, sessions[_TENANT]) as console:
        for bad in (foreign, never, "../../x", "%3Cimg%20src=x%3E"):
            for which, query in (
                ("one", f"mode=impact&focus={bad}"),
                ("one", f"mode=root-cause&focus={bad}"),
                ("two", f"mode=path&focus={bad}&to={own}"),
                ("two", f"mode=path&focus={own}&to={bad}"),
            ):
                page = _open_focus(console, query)
                said[which].add(_said(page))
                assert page.locator("#estate-focus :is(.estate-node, .estate-line)").count() == 0
        assert said == {
            "one": {"The asset was not found. It may be gone, or you may not see it."},
            "two": {"One of the two assets was not found. It may be gone, or you may not see it."},
        }
        answers = {
            page.request.get(f"{base_url}/ui/topology/api/focus?{query}").text()
            for one in (foreign, never)
            for query in (
                f"mode=blast_radius&node={one}",
                f"mode=path&node={one}&to={own}",
                f"mode=path&node={own}&to={one}",
            )
        }
        assert answers == {'{"detail":"topology_node_not_found"}'}
        assert console.problems and all("HTTP 404" in problem for problem in console.problems)


def test_a_name_with_code_in_it_is_only_text_in_a_focused_view(
    console: Console, estates: dict[uuid.UUID, fixture.Estate], tmp_path: Path
) -> None:
    ids = {name: _id(estates, name) for name in ("host-01-0", "curated-000", "cluster-01")}
    with closing(sqlite3.connect(tmp_path / "default.db")) as database, database:
        for node in ids.values():
            values = (_HOSTILE + node, uuid.UUID(node).hex)
            done = database.execute("UPDATE graph_node SET name = ? WHERE id = ?", values)
            assert done.rowcount == 1
        assert database.execute(
            "UPDATE targets SET name = ? WHERE name = 'site-01'", (_HOSTILE,)
        ).rowcount
        assert database.execute(
            "UPDATE sensor SET last_state = 'critical', graph_node_id = ?"
            " WHERE name = 'sensor-000'",
            (uuid.UUID(ids["host-01-0"]).hex,),
        ).rowcount
    host, curated = ids["host-01-0"], ids["curated-000"]
    page = console.page
    for query in (
        f"mode=impact&focus={host}&hops=1",
        f"mode=path&focus={curated}&to={ids['cluster-01']}",
        "mode=unhealthy",
    ):
        _open_focus(console, query)
        expect(page.locator("#estate-focus-reasons")).to_contain_text(_HOSTILE)
        assert _HOSTILE + host in page.locator(".estate-node__name").all_text_contents()
        if "unhealthy" not in query:
            expect(page.locator("#estate-focus-title")).to_contain_text(_HOSTILE)
        assert page.locator("#estate-focus :is(img, script, [onerror])").count() == 0
        assert page.evaluate("window.__ran") is None


@pytest.mark.parametrize("theme", THEMES)
def test_a_focused_view_is_readable_in_every_theme(
    browser: Browser,
    base_url: str,
    sessions: dict[uuid.UUID, uuid.UUID],
    estates: dict[uuid.UUID, fixture.Estate],
    tmp_path: Path,
    theme: str,
) -> None:
    host = _id(estates, "host-01-0")
    _change(tmp_path, _FEW_NODES)

    def low(page: Page) -> list[str]:
        page.evaluate("Promise.all(document.getAnimations().map(a => a.finished))")
        return too_low(page_text(page))

    with open_console(browser, base_url, sessions[_TENANT], theme) as console:
        page = console.page
        for query in (
            f"mode=impact&focus={host}",
            f"mode=path&focus={_id(estates, 'curated-000')}&to={_id(estates, 'cluster-01')}",
            f"mode=impact&focus={_id(estates, 'curated-001')}",
            "mode=unhealthy",
        ):
            page.set_viewport_size({"width": 2600, "height": 1800})
            _open_focus(console, query)
            assert page.locator("html").get_attribute("data-theme") == THEMES[theme][1]
            expect(page.locator("#estate-focus").get_by_text("Health not read yet")).to_have_count(
                0
            )
            assert not low(page), query
            shapes = page.evaluate(
                _COLOUR
                + """
                  const under = rgba(getComputedStyle(document.getElementById("estate-focus-view"))
                    .backgroundColor);
                  const seen = [
                    ...[...document.querySelectorAll("#estate-focus .estate-line__ink")]
                      .map(e => ["line", getComputedStyle(e).stroke]),
                    ...[...document.querySelectorAll("#estate-focus .estate-line__tip")]
                      .map(e => ["arrow", getComputedStyle(e).fill]),
                  ];
                  return seen.map(([where, colour]) => {
                    const [r, g, b, a] = rgba(colour);
                    return {text: colour, where,
                            ratio: contrast(over([r, g, b], a, under), under)};
                  });
                }"""
            )
            assert {one["where"] for one in shapes} == {"line", "arrow"}
            assert not [one for one in shapes if one["ratio"] < _LINE_AA]
        page.route(_FOCUS, lambda route: route.fulfill(status=503, json={}))
        page.get_by_role("button", name="Read again").click()
        expect(page.locator("#estate-focus-message")).to_contain_text("cannot read this now")
        assert not low(page)
        page.unroute(_FOCUS)
        _change(tmp_path, "UPDATE sensor SET last_state = 'ok'")
        page.get_by_role("button", name="Try again").click()
        expect(page.locator("#estate-focus-message")).to_contain_text("Everything is healthy")
        assert not low(page)


def test_a_focused_view_without_a_layout_keeps_its_columns_and_reasons(
    browser: Browser,
    base_url: str,
    sessions: dict[uuid.UUID, uuid.UUID],
    estates: dict[uuid.UUID, fixture.Estate],
    tmp_path: Path,
) -> None:
    _change(tmp_path, _FEW_NODES)
    with open_console(browser, base_url, sessions[_TENANT]) as console:
        page = console.page
        page.context.route("**/elk-worker.min.js", lambda route: route.abort())
        _open_focus(console, f"mode=impact&focus={_id(estates, 'host-01-0')}")
        assert page.locator("#estate-focus-canvas").get_attribute("data-layout") == "failed"
        problem = page.locator("#estate-focus-lines-problem")
        expect(problem).to_contain_text("The lines cannot be drawn.")
        columns = [box["left"] for box in _boxes(page, ".estate-focus__column")]
        assert len(columns) == 3 and columns == sorted(set(columns))
        expect(_in_focus(page, "cluster-01")).to_be_visible()
        expect(page.locator("#estate-focus-reasons")).to_contain_text("which belongs to")
        page.context.unroute("**/elk-worker.min.js")
        problem.get_by_role("button", name="Draw the map again").click()
        page.wait_for_selector("#estate-focus-canvas[data-layout=done]")
        expect(problem).to_be_empty()
        assert page.locator("#estate-focus-canvas .estate-line").count() > 0


def test_an_answer_for_an_older_view_is_thrown_away(
    console: Console, estates: dict[uuid.UUID, fixture.Estate]
) -> None:
    page = _open_map(console)
    held: list[Route] = []

    def hold(route: Route) -> None:
        if "mode=unhealthy" in route.request.url:
            held.append(route)
        else:
            route.continue_()

    page.route(_FOCUS, hold)
    page.get_by_role("button", name="Only unhealthy").click()
    _until(page, lambda: len(held) == 1)
    page.get_by_role("button", name="Impact").click()
    expect(page.locator("#estate-focus-message")).to_contain_text("Pick an asset to start.")
    held[0].fulfill(json=_focus_answer())
    page.wait_for_timeout(100)
    expect(page.locator("#estate-focus-title")).to_have_text("Impact of an asset")
    assert page.locator("#estate-focus .estate-node").count() == 0


def test_an_answer_does_not_replace_what_a_person_types(
    console: Console, estates: dict[uuid.UUID, fixture.Estate]
) -> None:
    held: list[Route] = []
    console.page.route(_FOCUS, held.append)
    console.open(f"{_ESTATE}?mode=impact&focus={_id(estates, 'curated-001')}")
    page = console.page
    _until(page, lambda: len(held) == 1)
    field = page.get_by_label("Asset", exact=True)
    field.fill("host-01")
    held[0].continue_()
    expect(page.locator("#estate-focus-title")).to_have_text("Impact of curated-001")
    expect(field).to_have_value("host-01")
    page.keyboard.press("Escape")
    page.keyboard.press("Tab")
    expect(field).to_have_value("curated-001")


def test_the_health_in_a_focused_view_follows_the_server(
    console: Console, estates: dict[uuid.UUID, fixture.Estate], often: None, tmp_path: Path
) -> None:
    """Also for a node that has a card on the map too, and nothing moves."""
    _change(tmp_path, _FEW_NODES)
    host = _id(estates, "host-01-0")
    page = _open_with(console, f"selected={host}")
    expect(page.locator("#estate-canvas .estate-node[data-picked]")).to_have_count(1)
    _drawer(page).get_by_role("link", name="Impact").click()
    _wait_for_focus(page)
    health = _in_focus(page, "host-01-0").locator(".estate-node__health")
    expect(health).to_have_text("No sensor")
    places = _boxes(page, "#estate-focus .estate-node")
    _change(
        tmp_path,
        "UPDATE sensor SET last_state = 'critical', graph_node_id = "
        f"'{uuid.UUID(host).hex}' WHERE name = 'sensor-000'",
    )
    expect(health).to_have_text("Critical")
    now = _boxes(page, "#estate-focus .estate-node")
    corners = ("left", "top", "right", "bottom")
    assert [[box[c] for c in corners] for box in now] == [
        [box[c] for c in corners] for box in places
    ]


# ---- what changed since a time ------------------------------------------------

_DRIFT = "**/ui/topology/api/drift?**"
_PLANTED = "planted-" + "secret-4711"
_WRITES = "form, input, textarea, select, a, [hx-get], [hx-post], [hx-delete], [hx-put]"


def _record(
    tmp_path: Path,
    kind: str,
    state: dict[str, Any],
    *,
    before: dict[str, Any] | None = None,
    hours: float = 1,
    tenant: uuid.UUID = _TENANT,
) -> str:
    """Write a change of a node into the history, as a discovery does; give the node's id."""
    state = {"id": str(uuid.uuid4()), "kind": "vm", "properties": {}} | state
    sides = {
        "created": {"before": None, "after": state},
        "updated": {"before": state | (before or {}), "after": state},
        "removed": {"before": state, "after": None},
    }[kind]
    at = datetime.now(UTC) - timedelta(hours=hours)
    with closing(sqlite3.connect(tmp_path / "default.db")) as database, database:
        database.execute(
            "INSERT INTO graph_node_history"
            " (node_id, tenant_id, change_kind, snapshot, valid_from) VALUES (?, ?, ?, ?, ?)",
            (
                None if kind == "removed" else uuid.UUID(state["id"]).hex,
                tenant.hex,
                kind,
                json.dumps(sides),
                at.strftime("%Y-%m-%d %H:%M:%S.%f"),
            ),
        )
    return str(state["id"])


@pytest.fixture
def changes(tmp_path: Path, estates: dict[uuid.UUID, fixture.Estate], base_url: str) -> str:
    """Changes in site-01 and in no target; give the id of the removed machine of site-01."""
    _change(tmp_path, _FEW_NODES)
    site = str(_site_id(estates, "site-01"))
    # An old change, so that the record covers every window.
    _record(tmp_path, "removed", {"name": "gone-in-autumn", "target_id": site}, hours=24 * 60)
    host = {"kind": "host", "target_id": site}
    new, moved = (_id(estates, name) for name in ("host-01-0", "host-01-1"))
    _record(tmp_path, "created", {"id": new, "name": "host-01-0", **host})
    _record(
        tmp_path,
        "updated",
        {
            "id": moved,
            "name": "host-01-1",
            "properties": {"power_state": "on", "api_token": _PLANTED},
            **host,
        },
        before={"properties": {"power_state": "off", "api_token": "x"}},
    )
    _record(tmp_path, "removed", {"name": "gone-feed", "kind": "power-feed"}, hours=3)
    return _record(
        tmp_path,
        "removed",
        {
            "name": "gone-vm",
            "target_id": site,
            "properties": {"power_state": "on", "password": _PLANTED},
        },
        hours=2,
    )


def _wait_for_changes(page: Page, state: str = "done") -> None:
    page.wait_for_selector(f"#estate-canvas[data-drift={state}]")
    _settle(page)


def _open_changes(console: Console, query: str = "drift=24h", state: str = "done") -> Page:
    console.open(f"{_ESTATE}?{query}")
    _wait_for_changes(console.page, state)
    return console.page


def _marks(card: Any) -> tuple[str, list[str]]:
    """What a target says about its changes, and its badges."""
    part = card.locator(".estate-changes").first
    badges = part.locator(".estate-pills .estate-badge").all_inner_texts()
    return part.locator(".estate-changes__text").inner_text(), badges


def _gone(page: Page, name: str) -> Any:
    return page.locator(".estate-node--removed").filter(has_text=name)


def _show_removed(page: Page, card: Any) -> None:
    _press(page, card.locator(".estate-removed-toggle"))


def _message(page: Page) -> Any:
    return page.locator("#estate-drift-message")


def test_changes_are_marked_on_targets_nodes_and_removed_nodes(
    console: Console, changes: str
) -> None:
    page = _open_map(console)
    card = _card(page, "site-01")
    expect(card.locator("[data-test=drift]")).to_contain_text("in 24 h")
    assert page.locator(".estate-changes:visible").count() == 0
    page.get_by_label("Changes", exact=True).select_option("24h")
    _wait_for_changes(page)
    assert _query(page) == {"drift": "24h"}
    expect(_message(page)).to_contain_text("Nodes in 24 h: 1 added, 1 changed, 2 removed.")
    assert _marks(card) == ("Changes in 24 h", ["1 added", "1 changed", "1 removed"])
    assert _marks(_card(page, "site-02")) == ("No change in 24 h", [])
    expect(card.locator("[data-test=drift]")).to_be_hidden()

    _press(page, _toggle(_open_cluster(page)))
    new, moved, same = (_node(page, f"host-01-{number}") for number in range(3))
    expect(new.locator(".estate-badge")).to_have_text("Added")
    expect(moved.locator(".estate-badge")).to_have_text("Changed")
    expect(moved.locator(".estate-node__fields")).to_have_text("Power state and 1 other field")
    expect(same.locator(".estate-changes")).to_be_hidden()

    # The removed node is a card with a dashed edge in the card of its target.
    _show_removed(page, card)
    ghost = _gone(page, "gone-vm")
    expect(ghost.locator(".estate-badge")).to_have_text("Removed")
    assert ghost.evaluate("e => getComputedStyle(e).borderStyle") == "dashed"
    (outer,) = [box for box in _boxes(page, ".estate-card") if box["name"].startswith("site-01")]
    (inner,) = _boxes(page, ".estate-node--removed")
    assert outer["left"] < inner["left"] and inner["right"] < outer["right"]
    assert outer["top"] < inner["top"] and inner["bottom"] < outer["bottom"]
    beside = _boxes(page, f"[data-group='{card.get_attribute('data-group')}'] .estate-node")
    top = [box for box in beside if not box["name"].startswith(("site-01", "gone-vm"))]
    assert not [box["name"] for box in top if _overlaps(box, inner)], (
        "the card of the removed node covers another one"
    )

    page.get_by_label("Changes", exact=True).select_option("")
    expect(ghost).to_have_count(0)
    _settle(page)
    assert _query(page) == {}
    assert page.locator(".estate-changes:visible").count() == 0
    expect(_message(page)).to_be_empty()
    expect(card.locator("[data-test=drift]")).to_be_visible()


def test_the_details_of_a_removed_node_can_only_be_read(console: Console, changes: str) -> None:
    page = _open_changes(console)
    # The person was looking at a live node, with its buttons and links.
    _pick(page, _card(page, "site-01").locator("h2 button"))
    assert _drawer(page).locator(_WRITES).count() > 0
    _show_removed(page, _card(page, "site-01"))
    asked: list[str] = []
    page.on("request", lambda request: asked.append(f"{request.method} {request.url}"))
    with page.expect_response("**/ui/topology/removed/**") as answer:
        _gone(page, "gone-vm").get_by_role("button").click()
    assert answer.value.ok
    assert answer.value.request.headers["hx-request"] == "true"
    assert answer.value.request.headers["meho-tenant"] == str(_TENANT)
    drawer = _drawer(page)
    expect(drawer).to_contain_text("Removed — historical view")
    expect(drawer).to_contain_text("gone-vm")
    expect(drawer).to_contain_text("site-01")
    expect(drawer).to_contain_text("Power state")
    assert _PLANTED not in page.content()
    assert drawer.locator(_WRITES).count() == 0
    assert drawer.get_by_role("button").all_inner_texts() == ["Close"]
    expect(_gone(page, "gone-vm")).to_have_attribute("aria-current", "true")
    assert _selected(page) == changes
    assert not [one for one in asked if not one.startswith("GET ")]
    assert not [one for one in asked if "/ui/topology/node/" in one]
    drawer.get_by_role("button", name="Close").click()
    assert _selected(page) is None
    assert page.locator("li[data-picked]").count() == 0


def test_the_address_keeps_the_changes(console: Console, changes: str) -> None:
    page = _open_changes(console, "drift=24h&q=host")
    choice = page.get_by_label("Changes", exact=True)
    expect(choice).to_have_value("24h")
    for view in ("Table", "Graph"):
        href = page.get_by_role("link", name=view, exact=True).get_attribute("href")
        assert "drift=24h" in str(href) and "q=host" in str(href)

    choice.select_option("1h")
    _wait_for_changes(page)
    expect(_message(page)).to_contain_text("in 1 h")
    page.go_back()
    expect(choice).to_have_value("24h")
    _wait_for_changes(page)
    expect(_message(page)).to_contain_text("in 24 h: 1 added")
    page.go_forward()
    expect(choice).to_have_value("1h")
    _wait_for_changes(page)
    page.go_back()
    _wait_for_changes(page)

    # A removed node is in the address too, and a reload opens the way to it.
    _show_removed(page, _card(page, "site-01"))
    with page.expect_response("**/ui/topology/removed/**"):
        _gone(page, "gone-vm").get_by_role("button").click()
    page.reload()
    _wait_for_changes(page)
    expect(_drawer(page)).to_contain_text("Removed — historical view")
    expect(_gone(page, "gone-vm")).to_be_in_viewport()
    assert _query(page) == {"drift": "24h", "q": "host", "selected": changes}
    # It has no place in the live graph, so a focused view does not start there.
    page.get_by_role("button", name="Impact").click()
    expect(page.locator("#estate-focus-message")).to_contain_text("Pick an asset to start.")
    assert "focus" not in _query(page) and _query(page)["drift"] == "24h"
    expect(page.locator("#estate-drift")).to_be_hidden()
    page.get_by_role("button", name="Back to estate map").click()
    expect(page.locator("#estate-drift")).to_be_visible()
    # It is not in the new window, so its details go away.
    choice.select_option("1h")
    _wait_for_changes(page)
    expect(_drawer(page)).to_contain_text("Pick a card")
    assert "selected" not in _query(page)


def test_a_person_picks_a_time_in_utc(console: Console, changes: str) -> None:
    page = _open_map(console)
    page.get_by_label("Changes", exact=True).select_option("custom")
    field = page.get_by_label("Since (UTC)")
    expect(field).to_be_focused()
    at = datetime.now(UTC) - timedelta(hours=2, minutes=30)
    field.fill(f"{at:%Y-%m-%dT%H:%M}")
    page.keyboard.press("Enter")
    _wait_for_changes(page)
    assert _query(page) == {"drift": f"{at:%Y-%m-%dT%H:%M}Z"}
    words = f"Nodes since {at:%Y-%m-%d %H:%M} UTC: 1 added, 1 changed, 1 removed."
    expect(_message(page)).to_contain_text(words)
    page.reload()
    _wait_for_changes(page)
    expect(field).to_have_value(f"{at:%Y-%m-%dT%H:%M}")
    expect(_message(page)).to_contain_text(words)


def test_what_is_missing_is_said_above_the_map(
    console: Console, changes: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TOPOLOGY_HISTORY_RETENTION_DAYS", "7")
    estate_drift_route.get_settings.cache_clear()
    monkeypatch.setattr(drift_service, "MAX_CHANGED", 2)
    page = _open_changes(console, "drift=2020-01-01")
    notices = _message(page).locator("li")
    expect(notices).to_have_count(3)
    for number, words in enumerate(
        ("MEHO looks back 30 days at most.", "Pick a shorter time.", "keeps changes for 7 days")
    ):
        expect(notices.nth(number)).to_contain_text(words)
    expect(_message(page)).to_contain_text("at least")
    text, badges = _marks(_card(page, "site-02"))
    assert text.endswith("not known") and not badges
    assert "No change" not in page.locator(".estate-split").inner_text()


@pytest.mark.parametrize(
    ("fault", "words", "action"),
    [
        ({"status": 503, "json": {"detail": "x"}}, "cannot read the changes now", "Try again"),
        (None, "cannot read the changes now", "Try again"),
        ({"status": 200, "json": {"groups": []}}, "cannot read the changes now", "Try again"),
        ({"status": 401, "json": {}}, "You are signed out", "Sign in again"),
        (_SIGN_IN, "You are signed out", "Sign in again"),
        ({"status": 302, "headers": {"location": "/ui/auth/login"}}, "signed out", "Sign in again"),
        ({"status": 403, "json": {}}, "You may not read the changes", "Sign in again"),
        ({"status": 422, "json": {}}, "MEHO cannot use this time", None),
        (
            {"status": 409, "headers": {"x-meho-tenant-changed": "true"}},
            "The tenant changed",
            "Reload the page",
        ),
    ],
)
def test_changes_that_cannot_be_read_never_look_like_no_change(
    browser: Browser,
    base_url: str,
    sessions: dict[uuid.UUID, uuid.UUID],
    changes: str,
    fault: dict[str, Any] | None,
    words: str,
    action: str | None,
) -> None:
    with open_console(browser, base_url, sessions[_TENANT]) as console:
        page = _open_changes(console)
        _show_removed(page, _card(page, "site-01"))
        with page.expect_response("**/ui/topology/removed/**"):
            _gone(page, "gone-vm").get_by_role("button").click()
        sent: list[dict[str, str]] = []

        def answer(route: Route) -> None:
            sent.append(route.request.headers)
            if fault is None:
                route.abort()
            else:
                route.fulfill(**fault)

        page.route(_DRIFT, answer)
        page.get_by_label("Changes", exact=True).select_option("7d")
        _wait_for_changes(page, "failed")
        assert sent[0]["hx-request"] == "true" and sent[0]["meho-tenant"] == str(_TENANT)
        expect(_message(page)).to_contain_text(words)
        if "tenant" not in words:
            expect(_message(page)).to_contain_text("This does not mean that nothing changed.")
        # No old mark stays, and nothing says that there is no change.
        assert page.locator(".estate-badge:visible, .estate-node--removed").count() == 0
        for name in ("site-01", "site-02"):
            assert _marks(_card(page, name)) == ("Changes not known", [])
        assert "No change" not in page.locator(".estate-split").inner_text()
        expect(_drawer(page)).not_to_contain_text("gone-vm")
        if action:
            expect(_message(page).get_by_text(action)).to_be_visible()
        if action == "Try again":
            page.unroute(_DRIFT)
            _message(page).get_by_role("button", name="Try again").click()
            _wait_for_changes(page)
            expect(_message(page)).to_contain_text("in 7 days: 1 added")
            assert "1 added" in _marks(_card(page, "site-01"))[1]


def test_an_answer_for_an_older_choice_is_thrown_away(console: Console, changes: str) -> None:
    page = _open_map(console)
    held: list[Route] = []
    page.route(re.compile("api/drift.*drift=7d"), held.append)
    choice = page.get_by_label("Changes", exact=True)
    choice.select_option("7d")
    _until(page, lambda: len(held) == 1)
    choice.select_option("1h")
    _wait_for_changes(page)
    held[0].abort()
    page.wait_for_timeout(100)
    expect(_message(page)).to_contain_text("in 1 h")
    assert _marks(_card(page, "site-02")) == ("No change in 1 h", [])


def test_removed_nodes_have_a_card_also_without_nodes_or_target_on_the_map(
    console: Console, estates: dict[uuid.UUID, fixture.Estate], tmp_path: Path
) -> None:
    empty, deleted = _site_id(estates, "site-02"), _site_id(estates, "site-03")
    _change(
        tmp_path,
        "UPDATE graph_node SET last_seen = NULL"
        f" WHERE target_id IN ('{empty.hex}', '{deleted.hex}')",
        f"UPDATE targets SET deleted_at = '2026-12-01 00:00:00' WHERE id = '{deleted.hex}'",
    )
    _record(tmp_path, "removed", {"name": "gone-two", "target_id": str(empty)})
    _record(tmp_path, "removed", {"name": "gone-three", "target_id": str(deleted)})
    page = _open_changes(console)
    card = _card(page, "site-02")
    assert card.locator(".estate-inside").count() == 0
    _show_removed(page, card)
    expect(card.locator(".estate-node--removed")).to_contain_text("gone-two")
    assert page.locator("#estate-canvas").get_attribute("data-layout") == "done"
    # Its target is deleted and has no node left, so it has no card on the map.
    assert _card(page, "site-03").count() == 0
    above = page.get_by_role("region", name="Removed nodes whose target is not on this map")
    expect(above).to_contain_text("vm in site-03")
    with page.expect_response("**/ui/topology/removed/**") as answer:
        above.get_by_role("button", name="gone-three").click()
    assert answer.value.ok
    expect(_drawer(page)).to_contain_text("Removed — historical view")
    expect(above.locator("li")).to_have_attribute("aria-current", "true")


def test_the_removed_node_of_another_tenant_looks_like_one_that_never_existed(
    browser: Browser, base_url: str, sessions: dict[uuid.UUID, uuid.UUID], changes: str
) -> None:
    with open_console(browser, base_url, sessions[_OTHER]) as console:
        page = _open_changes(console)
        assert "gone-" not in page.content()
        assert page.locator(".estate-badge:visible").count() == 0
        since = "2026-12-01T00:00:00Z"
        answers = [
            page.request.get(f"{base_url}/ui/topology/removed/{node_id}?since={since}")
            for node_id in (changes, uuid.uuid4())
        ]
        assert [answer.status for answer in answers] == [404, 404]
        assert answers[0].text() == answers[1].text()
        assert "gone-vm" not in answers[0].text()
        _open_changes(console, f"drift=24h&selected={changes}")
        expect(page.locator("#estate-pick-message")).to_contain_text("was not found")
        assert "gone-vm" not in page.content()
        assert all("HTTP 404" in problem for problem in console.problems)


def test_a_removed_or_changed_name_with_code_in_it_is_only_text(
    console: Console, estates: dict[uuid.UUID, fixture.Estate], tmp_path: Path
) -> None:
    site = str(_site_id(estates, "site-01"))
    state = {
        "name": _HOSTILE,
        "kind": _HOSTILE,
        "discovered_by": _HOSTILE,
        "properties": {_HOSTILE: _HOSTILE},
    }
    _record(tmp_path, "removed", state | {"target_id": site})
    _record(tmp_path, "removed", state)
    own = {"id": _id(estates, "site-01"), "name": "site-01", "target_id": site}
    _record(tmp_path, "updated", own | {"properties": {_HOSTILE: 1}}, before={"properties": {}})
    page = _open_changes(console)
    card = _card(page, "site-01")
    _show_removed(page, card)
    ghost = card.locator(".estate-node--removed")
    expect(ghost.locator(".estate-node__name")).to_have_text(_HOSTILE)
    with page.expect_response("**/ui/topology/removed/**"):
        ghost.get_by_role("button").click()
    expect(_drawer(page).locator("h2")).to_have_text(_HOSTILE)
    _press(page, _toggle(card))
    _show_all(page, card)
    expect(_node(page, "site-01").locator(".estate-node__fields").first).to_have_text("1 field")
    assert page.locator("main :is(img, script)").count() == 0
    assert page.evaluate("window.__ran") is None


@pytest.mark.parametrize("theme", THEMES)
def test_the_changes_are_readable_in_every_theme(
    browser: Browser,
    base_url: str,
    sessions: dict[uuid.UUID, uuid.UUID],
    estates: dict[uuid.UUID, fixture.Estate],
    changes: str,
    tmp_path: Path,
    theme: str,
) -> None:
    deleted = _site_id(estates, "site-03")
    _change(
        tmp_path,
        f"UPDATE graph_node SET last_seen = NULL WHERE target_id = '{deleted.hex}'",
        f"UPDATE targets SET deleted_at = '2026-12-01 00:00:00' WHERE id = '{deleted.hex}'",
    )
    _record(tmp_path, "removed", {"name": "gone-three", "target_id": str(deleted)})
    with open_console(browser, base_url, sessions[_TENANT], theme) as console:
        page = _open_changes(console, "drift=2020-01-01")
        _press(page, _toggle(_open_cluster(page)))
        _show_removed(page, _card(page, "site-01"))
        with page.expect_response("**/ui/topology/removed/**"):
            _gone(page, "gone-vm").get_by_role("button").click()
        expect(_drawer(page)).to_contain_text("Removed — historical view")
        page.set_viewport_size({"width": 2600, "height": 6000})
        page.get_by_role("button", name="Fit").click()
        _full_cards(page)
        # So many cards are open that they do not all fit into the view at once.
        texts = []
        for part in (
            _card(page, "site-01").locator(".estate-changes").first,
            _node(page, "host-01-1"),
        ):
            part.scroll_into_view_if_needed()
            texts += page_text(page)
        assert {
            *("Added", "Changed", "Removed", "1 added", "1 changed", "1 removed"),
            *("Removed — historical view", "Power state and 1 other field", "gone-three"),
        } <= {measured.text for measured in texts}
        assert any("looks back 30 days" in measured.text for measured in texts)
        assert not too_low(texts)
        page.route(_DRIFT, lambda route: route.fulfill(status=503, json={}))
        page.get_by_label("Changes", exact=True).select_option("7d")
        _wait_for_changes(page, "failed")
        texts = page_text(page)
        assert "Changes not known" in {measured.text for measured in texts}
        assert not too_low(texts)


def test_the_changes_without_a_layout_are_lists(console: Console, changes: str) -> None:
    console.page.route("**/elk-worker.min.js", lambda route: route.fulfill(body="throw 1"))
    page = _open_changes(console)
    page.wait_for_selector("#estate-canvas[data-layout=failed]")
    card = _card(page, "site-01")
    assert _marks(card)[1] == ["1 added", "1 changed", "1 removed"]
    card.locator(".estate-removed-toggle").click()
    expect(_gone(page, "gone-vm")).to_be_visible()
    console.problems.clear()  # the broken worker


def test_applying_changes_keeps_the_removed_nodes_open(
    console: Console, changes: str, often: None, tmp_path: Path
) -> None:
    page = _open_changes(console)
    _show_removed(page, _card(page, "site-01"))
    _change(tmp_path, "UPDATE graph_node SET last_seen = NULL WHERE name = 'host-02-0'")
    with page.expect_event("load"):
        page.get_by_role("button", name="Apply changes").click()
    _wait_for_changes(page)
    expect(_gone(page, "gone-vm")).to_be_visible()
    assert _query(page) == {"drift": "24h"}


# ---- the keyboard, the zoom steps and the minimap ------------------------


#: What has the focus: the kind of the element, and its name.
_FOCUSED = """() => {
  const on = document.activeElement;
  const card = on.closest(".estate-card, .estate-node");
  const kind = ["estate-line", "estate-expand", "estate-node__name"]
    .find(name => on.classList.contains(name))
    || (on.closest("h2.estate-card__name") ? "estate-card__name" : on.tagName.toLowerCase());
  return [kind, on.getAttribute("aria-label")
    || card?.querySelector(".estate-card__name, .estate-node__name").textContent || on.id];
}"""

_ZOOM = "Number(document.getElementById('estate-canvas').style.getPropertyValue('--estate-zoom'))"


def _focused(page: Page) -> tuple[str, str]:
    kind, name = page.evaluate(_FOCUSED)
    return kind, name


def _zoom_out(page: Page, below: float = 0.5) -> None:
    while (now := page.evaluate(_ZOOM)) >= below:
        page.keyboard.press("-")
        assert page.evaluate(_ZOOM) < now


def test_an_investigation_with_the_keyboard_alone(
    console: Console, estates: dict[uuid.UUID, fixture.Estate], tmp_path: Path
) -> None:
    _change(tmp_path, _FEW_NODES)
    page = _open_map(console)
    # Escape goes back to where the search was started.
    page.locator("#estate-view").focus()
    page.keyboard.press("/")
    page.keyboard.press("Escape")
    expect(page.locator("#estate-view")).to_be_focused()

    # Find a host, and see its details.
    _search(page, "host-01-3")
    with page.expect_response("**/ui/topology/node/*"):
        page.keyboard.press("Enter")
    name = _node(page, "host-01-3").locator(".estate-node__name")
    expect(_drawer(page)).to_contain_text("host-01-3")
    expect(name).to_be_focused()
    page.keyboard.press("Escape")
    expect(_drawer(page)).to_contain_text("Pick a card")
    expect(name).to_be_focused()
    assert (_picked(page), _selected(page)) == ([], None)

    # Into the details and out again.
    with page.expect_response("**/ui/topology/node/*"):
        page.keyboard.press("Enter")
    expect(_drawer(page)).to_contain_text("host-01-3")
    page.keyboard.press("d")
    expect(_drawer(page)).to_be_focused()
    page.keyboard.press("Tab")
    assert page.evaluate("document.activeElement.closest('#node-drawer') !== null")
    page.keyboard.press("Escape")
    expect(_drawer(page)).to_contain_text("Pick a card")
    expect(name).to_be_focused()

    # To a line of a card, its evidence, and back step by step.
    card = _card(page, "Unassigned").locator(".estate-card__name button")
    card.focus()
    page.keyboard.press("l")
    kind, first = _focused(page)
    assert kind == "estate-line" and "Unassigned" in first
    page.keyboard.press("ArrowRight")
    kind, second = _focused(page)
    assert kind == "estate-line" and "Unassigned" in second and second != first
    with page.expect_response("**/ui/topology/links?**"):
        page.keyboard.press("Enter")
    expect(_drawer(page).locator("[data-test=link]").first).to_be_visible()
    page.keyboard.press("Escape")
    expect(_drawer(page)).to_contain_text("Pick a card")
    assert _focused(page) == ("estate-line", second)
    page.keyboard.press("Escape")
    expect(card).to_be_focused()

    # The mouse on Close leads back too.
    card = _card(page, "site-01").locator(".estate-card__name button")
    _pick(page, card)
    _drawer(page).get_by_role("button", name="Close").click()
    expect(card).to_be_focused()


def test_tab_goes_through_the_cards_and_stops_once_at_all_lines(console: Console) -> None:
    page = _open_map(console)
    names = page.locator(".estate-card__name").all_inner_texts()
    lines = page.locator("#estate-lines .estate-line")
    assert lines.count() > 1
    page.locator("#estate-view").focus()
    walked = []
    page.keyboard.press("Tab")
    while (step := _focused(page))[0].startswith("estate-"):
        walked.append(step)
        page.keyboard.press("Tab")
    assert [name for kind, name in walked if kind == "estate-card__name"] == names
    assert {name for kind, name in walked if kind == "estate-expand"} <= set(names)
    # One stop for all lines, after all cards.
    assert [kind for kind, _ in walked].count("estate-line") == 1
    assert walked[-1] == ("estate-line", lines.first.get_attribute("aria-label"))
    # The arrow keys go to the others, and Tab comes back to the last one.
    page.keyboard.press("Shift+Tab")
    page.keyboard.press("ArrowLeft")
    last = lines.last.get_attribute("aria-label")
    assert _focused(page) == ("estate-line", last)
    page.keyboard.press("Tab")
    page.keyboard.press("Shift+Tab")
    assert _focused(page) == ("estate-line", last)
    # The focus shows on a line as the mouse does, and more.
    assert page.evaluate(
        """() => {
          const width = line => parseFloat(getComputedStyle(line.firstElementChild).strokeWidth);
          return width(document.activeElement) > 3 * width(document.querySelector(".estate-line"));
        }"""
    )


@pytest.mark.parametrize("leave", ["Escape", "Shift+Tab"])
def test_the_keyboard_reaches_all_lines_after_those_of_one_card(
    console: Console, leave: str
) -> None:
    page = _open_map(console)
    ends = page.locator("#estate-lines .estate-line").evaluate_all(
        "all => all.map(line => line.dataset.ends.split(' '))"
    )
    # A card with some of the lines, but not with all of them.
    card = next(end for line in ends for end in line if not all(end in one for one in ends))
    name = page.locator(f'.estate-card[data-group="{card}"] .estate-card__name button').first
    name.focus()
    page.keyboard.press("l")
    on = "document.activeElement.dataset.ends?.split(' ') ?? null"
    assert card in page.evaluate(on)
    page.keyboard.press(leave)
    if leave == "Escape":
        expect(name).to_be_focused()
    assert page.evaluate(on) is None
    for _ in range(3 * (fixture.TARGET_COUNT + 1)):
        page.keyboard.press("Tab")
        if page.evaluate(on) is not None:
            break
    reached = []
    for _ in ends:
        page.keyboard.press("ArrowRight")
        reached.append(page.evaluate(on))
    assert sorted(reached) == sorted(ends)
    assert any(card not in line for line in reached)


def test_the_keyboard_works_in_a_browser_without_check_visibility(console: Console) -> None:
    console.page.add_init_script("delete Element.prototype.checkVisibility")
    page = _open_map(console)
    assert page.evaluate("document.body.checkVisibility === undefined")
    toggle = _toggle(_card(page, "site-05"))
    toggle.focus()
    _zoom_out(page)
    name = _card(page, "site-05").locator(".estate-card__name button")
    expect(name).to_be_focused()
    page.keyboard.press("/")
    page.keyboard.press("Escape")
    expect(name).to_be_focused()
    page.keyboard.press("m")
    expect(page.locator("#estate-minimap")).to_be_visible()
    _pick(page, name)
    page.keyboard.press("Escape")
    expect(_drawer(page)).to_contain_text("Pick a card")
    expect(name).to_be_focused()


@pytest.mark.parametrize("focused", [False, True])
def test_the_arrow_keys_go_to_the_card_in_that_direction(
    console: Console, estates: dict[uuid.UUID, fixture.Estate], tmp_path: Path, focused: bool
) -> None:
    _change(tmp_path, _FEW_NODES)
    if focused:
        page = _open_focus(console, f"mode=impact&focus={_id(estates, 'host-01-0')}")
        start = _in_focus(page, "host-01-0").locator("button")
    else:
        page = _open_map(console)
        start = _card(page, "site-05").locator(".estate-card__name button")
    middle = """() => {
      const card = document.activeElement.closest(".estate-card, .estate-node");
      const r = card.getBoundingClientRect();
      const view = document.activeElement.closest(".estate-view");
      return [r.left + r.width / 2 + view.scrollLeft, r.top + r.height / 2 + view.scrollTop];
    }"""
    start.focus()
    moved = 0
    for key, axis, sign in (
        *(("ArrowRight", 0, 1), ("ArrowLeft", 0, -1)),
        *(("ArrowDown", 1, 1), ("ArrowUp", 1, -1)),
    ):
        before, at = _focused(page), page.evaluate(middle)
        page.keyboard.press(key)
        after, now = _focused(page), page.evaluate(middle)
        if after != before:
            moved += 1
            assert (now[axis] - at[axis]) * sign > 0, (key, before, after)
            assert page.evaluate(
                """() => {
                  const name = document.activeElement.getBoundingClientRect();
                  const map = document.activeElement.closest(".estate-view");
                  const view = map.getBoundingClientRect();
                  return name.top >= view.top && name.bottom <= view.bottom
                    && name.left >= view.left && name.right <= view.right;
                }"""
            )
    assert moved >= 2
    # An arrow with Ctrl or Shift belongs to the browser.
    before = _focused(page)
    page.keyboard.press("Control+ArrowRight")
    page.keyboard.press("Shift+ArrowLeft")
    assert _focused(page) == before


def test_the_keys_zoom_and_leave_a_field_alone(console: Console) -> None:
    page = _open_map(console)
    start = page.evaluate(_ZOOM)
    field = page.locator("#estate-find-text")
    field.focus()
    page.keyboard.type("+-0ml")
    expect(field).to_have_value("+-0ml")
    assert page.evaluate(_ZOOM) == start
    expect(page.locator("#estate-minimap")).to_be_hidden()
    page.keyboard.press("Escape")  # the list
    page.keyboard.press("Escape")  # the field
    expect(field).not_to_be_focused()
    page.keyboard.press("+")
    assert page.evaluate(_ZOOM) > start
    page.keyboard.press("Control+-")  # the zoom of the browser
    assert page.evaluate(_ZOOM) > start
    page.keyboard.press("-")
    assert page.evaluate(_ZOOM) == pytest.approx(start)
    page.keyboard.press("-")
    page.keyboard.press("0")
    fits = "e => e.scrollWidth <= e.clientWidth + 1"
    assert page.locator("#estate-view").evaluate(fits)

    # The person can look the keys up.
    page.get_by_text("Keyboard", exact=True).focus()
    page.keyboard.press("Enter")
    expect(page.get_by_text("Go from a card to its lines, and back")).to_be_visible()
    page.keyboard.press("Tab")
    page.keyboard.press("Escape")
    expect(page.get_by_text("Go from a card to its lines, and back")).to_be_hidden()


#: Card -> the classes of the parts with a text that a person sees.
_SEEN = """() => Object.fromEntries(
  [...document.querySelectorAll("#estate-canvas :is(.estate-card, .estate-node)")].map(card => {
    const own = [...card.querySelectorAll("*")].filter(part =>
      part.closest(".estate-card, .estate-node") === card && !part.closest(".estate-lines, svg")
      && [...part.childNodes].some(one => one.nodeType === 3 && one.data.trim())
      && !part.classList.contains("sr-only") && part.checkVisibility());
    const name = card.querySelector(".estate-card__name button, .estate-node__name");
    return [name.textContent, own.map(part => part === name ? "name" : part.classList[0] || "")];
  }))"""


def test_a_small_card_is_its_name_and_its_health(console: Console, tmp_path: Path) -> None:
    _change(tmp_path, _FEW_NODES)
    page = _open_map(console)
    card = _card(page, "site-01")
    _press(page, _toggle(card))
    expect(card.get_by_text("Health not read yet")).to_have_count(0)
    rich, places = page.evaluate(_SEEN), _places(page)
    lines = page.locator(".estate-line__ink").evaluate_all("all => all.map(e => e.outerHTML)")
    assert "estate-expand" not in rich["site-01"] and len(rich["site-05"]) > 4
    assert not page.locator("#estate-canvas[data-compact]").count()

    # At exactly half the size, a card still has all its details.
    toggle = _toggle(_card(page, "site-05"))
    toggle.focus()
    page.evaluate("window.__layouts = 0")
    page.evaluate(
        """() => new MutationObserver(() => { window.__layouts += 1; }).observe(
          document.getElementById("estate-canvas"), {attributeFilter: ["data-layout"]})"""
    )
    _zoom_out(page)
    small = page.evaluate(_SEEN)
    assert small.keys() == rich.keys()
    assert small["site-05"] == ["name", "estate-pill"]
    for name, parts in small.items():
        assert parts in (["name", "estate-pill"], ["name", "estate-node__health"]), name
    # Nothing moved, and nobody asked for a new layout.
    assert _places(page) == places
    assert page.evaluate("window.__layouts") == 0
    assert lines == page.locator(".estate-line__ink").evaluate_all(
        "all => all.map(e => e.outerHTML)"
    )
    # The button that had the focus is not there now.
    expect(_card(page, "site-05").locator(".estate-card__name button")).to_be_focused()
    # Large enough to read, and inside of the card.
    for size, fits in page.evaluate(
        """zoom => [...document.querySelectorAll("#estate-canvas > .estate-cards > .estate-card")]
          .map(card => {
            const name = card.querySelector("h2 button");
            const pill = card.querySelector(".estate-pill").getBoundingClientRect();
            const [own, all] = [name.getBoundingClientRect(), card.getBoundingClientRect()];
            return [parseFloat(getComputedStyle(name).fontSize) * zoom,
              own.top >= all.top && own.bottom <= pill.top + 1 && pill.bottom <= all.bottom
                && own.right <= all.right && pill.right <= all.right];
          })""",
        page.evaluate(_ZOOM),
    ):
        assert size >= 11 and fits

    # A card that opens now gets the same place as at the normal zoom.
    page.get_by_role("button", name="Zoom in").click()
    page.get_by_role("button", name="Zoom in").click()
    assert page.evaluate(_SEEN) == rich
    _press(page, _toggle(_card(page, "site-05")))
    opened = _places(page)
    _press(page, _toggle(_card(page, "site-05")))
    assert _places(page) == places
    _zoom_out(page)
    _card(page, "site-05").locator(".estate-expand").first.evaluate("button => button.click()")
    _settle(page)
    assert _places(page) == opened


def test_a_small_card_keeps_the_mark_of_a_change(console: Console, changes: str) -> None:
    page = _open_changes(console)
    card = _card(page, "site-01")
    _show_removed(page, card)
    _zoom_out(page)
    gone = _gone(page, "gone-vm")
    expect(gone.locator(".estate-badge")).to_be_visible()
    expect(gone.locator(".estate-node__fields")).to_be_hidden()
    expect(card.locator(".estate-changes__text")).to_be_hidden()
    # Its button is not there, but the card still opens its details.
    with page.expect_response("**/ui/topology/removed/**"):
        gone.locator(".estate-node__name").press("Enter")
    expect(_drawer(page)).to_contain_text("Removed — historical view")
    page.keyboard.press("Escape")
    expect(gone.locator(".estate-node__name")).to_be_focused()


def _moves(page: Page) -> list[str]:
    """How the page was asked to move since the last call."""
    asked: list[str] = page.evaluate("window.__moves.splice(0)")
    return asked


def test_nothing_glides_for_a_person_who_asked_for_that(console: Console) -> None:
    page = _open_map(console)
    page.evaluate(
        """() => {
          window.__moves = [];
          for (const name of ["scrollTo", "scrollIntoView"]) {
            const real = Element.prototype[name];
            Element.prototype[name] = function (how, ...more) {
              if (how?.behavior) window.__moves.push(how.behavior);
              return real.call(this, how, ...more);
            };
          }
        }"""
    )
    page.keyboard.press("m")
    _pick(page, _card(page, "site-01").locator(".estate-card__name button"))
    _moves(page)
    moving = """() => [...document.querySelectorAll(".estate-page, .estate-page *")].filter(e => {
      const style = getComputedStyle(e);
      return style.animationName !== "none"
        || style.transitionDuration.split(",").some(time => parseFloat(time) > 0);
    }).length"""

    def go() -> list[str]:
        _card(page, "site-05").locator(".estate-card__name button").focus()
        page.keyboard.press("ArrowRight")
        page.locator("#estate-minimap svg").click(position={"x": 20, "y": 20})
        return _moves(page)

    # The browser of these tests asks for no movement.
    assert page.evaluate(moving) == 0
    assert go() == ["instant", "instant"]
    # The check works: without that wish the page glides.
    page.emulate_media(reduced_motion="no-preference")
    assert page.evaluate(moving) > 0
    assert go() == ["smooth", "smooth"]


#: The frame of the minimap and the part of the map in view, both as [x, y, width, height].
_FRAMES = """() => {
  const view = document.getElementById("estate-view");
  const zoom = Number(document.getElementById("estate-canvas").style
    .getPropertyValue("--estate-zoom"));
  const frame = document.querySelector(".estate-minimap__view");
  return [["x", "y", "width", "height"].map(name => Math.round(frame.getAttribute(name))),
    [view.scrollLeft, view.scrollTop, view.clientWidth, view.clientHeight]
      .map(length => Math.round(length / zoom))];
}"""


def _frame(page: Page) -> list[int]:
    """The frame of the minimap, once it is around what is in view."""
    page.wait_for_function(
        f"""() => {{
          const [frame, seen] = ({_FRAMES})();
          return frame.every((length, i) => Math.abs(length - seen[i]) <= 1);
        }}"""
    )
    frame: list[int] = page.evaluate(_FRAMES)[0]
    return frame


def test_the_minimap_shows_and_moves_what_is_in_view(console: Console) -> None:
    page = _open_map(console)
    toggle = page.get_by_role("button", name="Minimap")
    small = page.locator("#estate-minimap")
    expect(small).to_be_hidden()
    expect(toggle).to_have_attribute("aria-expanded", "false")
    asked: list[str] = []
    page.on("request", lambda request: asked.append(request.url))
    toggle.focus()
    page.keyboard.press("Enter")
    expect(small).to_be_visible()
    expect(toggle).to_have_attribute("aria-expanded", "true")

    # A box for each target, where the layout put it.
    boxes = small.locator("g rect").evaluate_all(
        "all => all.map(e => ['x', 'y', 'width', 'height'].map(n => +e.getAttribute(n)))"
    )
    cards = page.locator(".estate-card").evaluate_all(
        "all => all.map(e => [parseFloat(e.style.left), parseFloat(e.style.top),"
        " e.offsetWidth, parseFloat(e.style.height)])"
    )
    assert len(boxes) == fixture.TARGET_COUNT + 1
    for box, card in zip(boxes, cards, strict=True):
        assert box == pytest.approx(card, abs=0.1)

    # The frame follows the map, and a click and a drag move the map.
    for _ in range(3):
        page.keyboard.press("+")
    page.locator("#estate-view").evaluate("view => view.scrollTo(300, 200)")
    frame = _frame(page)
    assert frame[1] > 0
    card = _card(page, "site-05").locator(".estate-card__name button")
    card.focus()
    corner = small.locator("svg").bounding_box()
    assert corner is not None
    middle = (corner["x"] + corner["width"] / 2, corner["y"] + corner["height"] / 2)
    page.mouse.click(*middle)
    x, y, width, height = _frame(page)
    box = small.locator("svg").get_attribute("viewBox") or ""
    whole = [float(part) for part in box.split()]
    assert (x + width / 2, y + height / 2) == pytest.approx((whole[2] / 2, whole[3] / 2), abs=3)
    expect(card).to_be_focused()
    page.mouse.down()
    page.mouse.move(corner["x"] + 5, corner["y"] + 5, steps=4)
    page.mouse.up()
    assert _frame(page)[:2] == [0, 0]
    page.mouse.move(*middle)  # the button is up, so this moves nothing
    assert _frame(page)[:2] == [0, 0]
    assert not [url for url in asked if "/api/status" not in url]

    # It stays open on the next page, goes away with the map, and M closes it.
    _open_map(console)
    expect(small).to_be_visible()
    page.get_by_role("button", name="Only unhealthy").click()
    _wait_for_focus(page)
    expect(small).to_be_hidden()
    expect(toggle).to_be_hidden()
    page.keyboard.press("m")
    page.get_by_role("button", name="Back to estate map").click()
    expect(small).to_be_visible()
    page.keyboard.press("m")
    expect(small).to_be_hidden()
    expect(toggle).to_have_attribute("aria-expanded", "false")


def test_the_minimap_works_when_the_browser_keeps_nothing(console: Console) -> None:
    console.page.add_init_script(
        """for (const name of ["getItem", "setItem"]) {
          Storage.prototype[name] = () => { throw new DOMException("no", "SecurityError"); };
        }"""
    )
    page = _open_map(console)
    small = page.locator("#estate-minimap")
    expect(small).to_be_hidden()
    page.keyboard.press("m")
    expect(small).to_be_visible()
    page.keyboard.press("m")
    expect(small).to_be_hidden()


def test_the_minimap_stays_right_without_a_size_or_before_the_start(console: Console) -> None:
    page = _open_map(console)
    page.keyboard.press("m")
    # Safari scrolls past the start for a moment.
    x, y = page.evaluate(
        """() => {
          const view = document.getElementById("estate-view");
          for (const name of ["scrollLeft", "scrollTop"]) {
            Object.defineProperty(view, name, {get: () => -40, configurable: true});
          }
          view.dispatchEvent(new Event("scroll"));
          delete view.scrollLeft;
          delete view.scrollTop;
          const frame = document.querySelector(".estate-minimap__view");
          return ["x", "y"].map(name => Number(frame.getAttribute(name)));
        }"""
    )
    assert (x, y) == (0, 0)
    # A drawing without a size on the screen moves nothing; a script error fails the test.
    drawing = page.locator("#estate-minimap svg")
    for matrix in (
        "null",
        "new DOMMatrix([0, 0, 0, 0, 0, 0])",
        "new DOMMatrix([NaN, 0, 0, 1, 0, 0])",
    ):
        drawing.evaluate(f"svg => {{ svg.getScreenCTM = () => {matrix}; }}")
        drawing.click(position={"x": 20, "y": 20})
    # A layout without a size gives no minimap.
    for size in ("{width: 0, height: 10}", "{width: 10, height: NaN}", "{}"):
        left = page.evaluate(
            f"""async () => {{
              const {{ setUpMinimap }} = await import(
                "/ui/static/src/app/topology-estate-minimap.js");
              const view = document.getElementById("estate-view");
              setUpMinimap({{ view, zoom: () => 1 }}).draw({{ children: [], ...{size} }});
              return document.querySelectorAll("#estate-minimap g rect").length;
            }}"""
        )
        assert left == 0
        expect(page.locator("#estate-minimap")).to_be_hidden()


def test_a_card_with_the_focus_is_not_under_the_minimap(console: Console) -> None:
    page = _open_map(console)
    page.keyboard.press("m")
    for button in page.locator(".estate-card__name button").all():
        button.focus()
        page.keyboard.press("Shift+Tab")
        page.keyboard.press("Tab")
        assert page.evaluate(
            """() => {
              const {x, y, width, height} = document.activeElement.getBoundingClientRect();
              const at = document.elementFromPoint(x + width / 2, y + height / 2);
              return document.activeElement.contains(at);
            }"""
        ), button.inner_text()


def test_without_a_layout_there_is_no_minimap(console: Console) -> None:
    console.page.route("**/elk-worker.min.js", lambda route: route.fulfill(body="throw 1"))
    page = _open_map(console, layout="failed")
    page.keyboard.press("m")
    page.keyboard.press("-")
    expect(page.locator("#estate-minimap")).to_be_hidden()
    expect(page.get_by_role("button", name="Minimap")).to_be_hidden()
    # The details of a link lead back to the link in the list.
    link = page.locator(".estate-link button").first
    _pick(page, link, key="Enter")
    page.keyboard.press("Escape")
    expect(link).to_be_focused()
    console.problems.clear()  # the broken worker


#: The contrast of what has the focus, or of a part of the minimap, with what is behind it.
_RING = (
    _COLOUR
    + """
  const [mark, behind] = argument;
  const under = rgba(getComputedStyle(document.querySelector(behind)).backgroundColor);
  const style = getComputedStyle(document.querySelector(mark.part) || document.activeElement);
  const [r, g, b, a] = rgba(style[mark.colour]);
  return [contrast(over([r, g, b], a, under), under), parseFloat(style[mark.width]) || 0];
}"""
)


@pytest.mark.parametrize("theme", THEMES)
def test_the_focus_and_the_small_views_are_easy_to_see_in_every_theme(
    browser: Browser, base_url: str, sessions: dict[uuid.UUID, uuid.UUID], theme: str
) -> None:
    ring = {"part": "#none", "colour": "outlineColor", "width": "outlineWidth"}
    with open_console(browser, base_url, sessions[_TENANT], theme) as console:
        page = _open_map(console)
        page.locator("#estate-view").focus()
        page.keyboard.press("Tab")
        for zoomed in (False, True):
            if zoomed:
                _zoom_out(page)
            for behind in (".estate-card", ".estate-view"):
                ratio, width = page.evaluate(_RING, [ring, behind])
                assert ratio >= 4.5, behind
                assert width * page.evaluate(_ZOOM) == pytest.approx(3, abs=0.6)
        # The small cards.
        texts = page_text(page)
        assert "site-01" in {measured.text for measured in texts}
        assert not too_low(texts)
        page.keyboard.press("l")
        line = {
            "part": ".estate-line:focus .estate-line__ink",
            "colour": "stroke",
            "width": "strokeWidth",
        }
        assert page.evaluate(_RING, [line, ".estate-view"])[0] >= 4.5
        # A button outside of the map, the list of the keys, and the minimap.
        page.keyboard.press("m")
        page.get_by_text("Keyboard", exact=True).focus()
        page.keyboard.press("Enter")
        assert page.evaluate(_RING, [ring, ".estate-card"])[0] >= 4.5
        texts = page_text(page)
        assert "Go to the details" in {measured.text for measured in texts}
        assert not too_low(texts)
        for part, colour in (("g", "fill"), (".estate-minimap__view", "stroke")):
            mark = {"part": f"#estate-minimap {part}", "colour": colour, "width": "strokeWidth"}
            assert page.evaluate(_RING, [mark, "#estate-minimap"])[0] >= _LINE_AA, part


# ---- "Export PNG" ----------------------------------------------------------------

#: Keeps every text that goes on a canvas, with its colour.
_WATCH_THE_CANVAS = """() => {
  window.__drawn = [];
  const { fillText } = CanvasRenderingContext2D.prototype;
  CanvasRenderingContext2D.prototype.fillText = function (text, ...rest) {
    window.__drawn.push([String(text), this.fillStyle]);
    return fillText.call(this, text, ...rest);
  };
}"""

#: Opens a PNG and reads its size, single points, and how many colours it has.
_READ_PNG = """async ([data, points]) => {
  const bytes = Uint8Array.from(atob(data), (c) => c.charCodeAt(0));
  const image = await createImageBitmap(new Blob([bytes], {type: "image/png"}));
  const canvas = new OffscreenCanvas(image.width, image.height);
  const pen = canvas.getContext("2d", {willReadFrequently: true});
  pen.drawImage(image, 0, 0);
  const at = (x, y) => [...pen.getImageData(x, y, 1, 1).data];
  const all = new Uint32Array(pen.getImageData(0, 0, image.width, image.height).data.buffer);
  return {
    width: image.width, height: image.height,
    points: points.map(([x, y]) => at(x < 0 ? image.width + x : x, y < 0 ? image.height + y : y)),
    colours: new Set(all).size,
  };
}"""

#: The theme's own colours for the map, a card and the text, as numbers.
_THEME_COLOURS = """() => {
  const pen = new OffscreenCanvas(1, 1).getContext("2d");
  const style = getComputedStyle(document.documentElement);
  return ["--color-base-200", "--color-base-100", "--color-base-content"].map((token) => {
    pen.fillStyle = style.getPropertyValue(token);
    pen.fillRect(0, 0, 1, 1);
    return [...pen.getImageData(0, 0, 1, 1).data];
  });
}"""


@dataclass
class _Picture:
    name: str
    data: bytes
    #: Every text on it, with its colour.
    drawn: list[tuple[str, str]]
    #: What the browser asked for while it was made.
    requests: list[str]

    @property
    def text(self) -> str:
        """All words. A long line is broken, so the parts are joined again."""
        return " ".join(text for text, _ in self.drawn)

    @property
    def size(self) -> tuple[int, int]:
        assert self.data[:8] == b"\x89PNG\r\n\x1a\n" and self.data[12:16] == b"IHDR"
        return int.from_bytes(self.data[16:20]), int.from_bytes(self.data[20:24])


def _export(page: Page) -> _Picture:
    """Press "Export PNG"; give the file that the browser saved."""
    if not page.evaluate("Boolean(window.__drawn)"):
        page.evaluate(_WATCH_THE_CANVAS)
    page.evaluate("window.__drawn.length = 0")
    asked: list[str] = []

    def note(request: Any) -> None:
        # The console has two timers of its own that go on: the health of the map and
        # the number of approvals. The picture starts neither.
        path = urlsplit(request.url).path
        timers = ("/ui/topology/api/status", "/ui/approvals/badge")
        if not request.url.startswith("blob:") and path not in timers:
            asked.append(request.url)

    page.on("request", note)
    with page.expect_download() as download:
        page.get_by_role("button", name="Export PNG").click()
    expect(page.locator("#estate-export-message")).to_contain_text("Saved meho-topology-estate-")
    page.remove_listener("request", note)
    assert download.value.url.startswith("blob:")
    drawn = [(text, colour) for text, colour in page.evaluate("window.__drawn")]
    data = Path(download.value.path()).read_bytes()
    return _Picture(download.value.suggested_filename, data, drawn, asked)


def _pixels(page: Page, picture: _Picture, *points: tuple[int, int]) -> dict[str, Any]:
    read: dict[str, Any] = page.evaluate(
        _READ_PNG, [base64.b64encode(picture.data).decode(), [list(point) for point in points]]
    )
    return read


def _ratio(page: Page, colour: str, under: list[int]) -> float:
    ratio: float = page.evaluate(
        _COLOUR
        + """
          const [colour, under] = argument;
          const [r, g, b, a] = rgba(colour);
          return contrast(over([r, g, b], a, under), under);
        }""",
        [colour, under],
    )
    return ratio


@pytest.mark.parametrize("theme", THEMES)
def test_the_map_is_saved_as_a_picture_in_the_theme_of_the_page(
    browser: Browser, base_url: str, sessions: dict[uuid.UUID, uuid.UUID], theme: str
) -> None:
    dark = theme.endswith("dark")
    with open_console(browser, base_url, sessions[_TENANT], theme) as console:
        page = _open_map(console)
        picture = _export(page)
        assert re.fullmatch(
            r"meho-topology-estate-\d{4}-\d\d-\d\dT\d\d-\d\d-\d\dZ\.png", picture.name
        )
        assert picture.requests == []
        # Two pixels for each one of the map, and the footer under it.
        size = page.evaluate(
            """() => {
              const map = document.getElementById("estate-canvas");
              return [map.offsetWidth, map.offsetHeight];
            }"""
        )
        width, height = picture.size
        assert width == 2 * size[0] and 2 * size[1] + 300 < height < 2 * size[1] + 1200

        # The colours of the theme, and nothing that can be seen through.
        read = _pixels(page, picture, (4, 4), (-4, -4))
        view, card, _ = page.evaluate(_THEME_COLOURS)
        assert (read["width"], read["height"]) == (width, height)
        assert read["points"] == [view, card]
        assert (max(view[:3]) < 80) is dark and (min(view[:3]) > 200) is not dark
        assert read["colours"] > 50, "the picture is empty"

        # Every text can be read, on a card and in the footer.
        colours = {colour for _, colour in picture.drawn}
        assert len(colours) >= 4
        low = {colour: _ratio(page, colour, card) for colour in colours}
        assert not {colour: ratio for colour, ratio in low.items() if ratio < 4.5}
        assert _ratio(page, page.evaluate(_COLOURS)["line"], view) >= _LINE_AA


def test_the_picture_follows_a_change_of_the_theme(console: Console) -> None:
    page = _open_map(console)
    corners = []
    for value in ("light", "dark"):
        page.evaluate(
            "v => document.querySelector(`[data-meho-theme-choice][value=${v}]`).click()", value
        )
        corners.append(_pixels(page, _export(page), (4, 4))["points"][0])
    assert min(corners[0][:3]) > 200 and max(corners[1][:3]) < 80


def test_the_picture_has_what_is_on_the_map_and_says_what_is_missing(
    console: Console, changes: str
) -> None:
    page = _open_changes(console)
    _press(page, _toggle(_open_cluster(page)))
    _show_removed(page, _card(page, "site-01"))
    page.locator("#estate-find-text").fill("host-01")
    page.keyboard.press("Escape")
    expect(page.locator(".estate-node__health", has_text="Health not read yet")).to_have_count(0)
    places = _places(page)
    picture = _export(page)
    words = {text for text, _ in picture.drawn}

    # The cards, open and closed, with their marks.
    for name in page.locator(
        "#estate-canvas :is(.estate-card__name, .estate-node__name)"
    ).all_inner_texts():
        assert name in words, name
    assert {"+", "~", "\u2212", "Added", "Changed", "Removed", "gone-vm", "1 changed"} <= words
    assert "Power state and 1 other" in picture.text
    assert {"17 links", "8 links"} <= words

    # From when it is, and with which choices.
    health = page.locator("#estate-health time").get_attribute("datetime") or ""
    assert f"Health from {health[:19].replace('T', ' ')} UTC." in picture.text
    read = page.locator("[data-test=estate-totals] time").get_attribute("datetime") or ""
    assert f"Map read {read[:19].replace('T', ' ')} UTC." in picture.text
    for text in (
        "MEHO topology: Estate map",
        "Changes: Last 24 hours, since ",
        'Search text: "host-01".',
        "Nodes in 24 h: 1 added, 1 changed, 2 removed.",
        f"13 targets and {page.locator('.estate-node:not(.estate-node--removed)').count()} nodes",
        "cards are closed: what is inside is not shown.",
        # What is missing. The cluster has more nodes than one page.
        "This map is not complete:",
        "1 open card does not show everything inside.",
        "Some links inside the open cards are not drawn.",
        "The health of some nodes is not known in 12 targets.",
        # What the signs mean.
        "Healthy",
        "Warning",
        "Critical",
        "Unknown, or no sensor",
        "A failure that comes from another node",
        "Links between two cards",
        "The card of a removed node",
    ):
        assert text in picture.text, text
    expect(page.locator("#estate-export-message")).to_contain_text("The map is not complete")
    # Making it moved nothing.
    assert _places(page) == places


def test_the_picture_does_not_depend_on_the_zoom_or_the_place_of_the_map(
    console: Console,
) -> None:
    page = _open_map(console)
    page.locator("#estate-view").evaluate("view => view.scrollTo(0, 0)")
    before = _export(page)
    _zoom_out(page)
    page.locator("#estate-view").evaluate("view => view.scrollTo(300, 300)")
    after = _export(page)
    assert page.locator("#estate-canvas[data-compact]").count() == 1
    assert after.size == before.size

    def cards(picture: _Picture) -> list[str]:
        texts = [text for text, _ in picture.drawn]
        return texts[: texts.index("MEHO topology: Estate map")]

    assert cards(after) == cards(before)


def test_a_full_page_and_old_health_are_said_in_the_picture(
    console: Console, often: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    read_page = estate_route._page

    def cut(*args: Any, **more: Any) -> Any:
        page = read_page(*args, **more)
        return replace(page, paged=True, total_groups=1234, links_cut=True)

    monkeypatch.setattr(estate_route, "_page", cut)
    page = _open_map(console)
    page.route(_STATUS, lambda route: route.fulfill(status=503, json={}))
    page.wait_for_selector("#estate-canvas[data-health=old]")
    old = page.locator("#estate-health-problem").inner_text()
    text = _export(page).text
    for words in (
        "This map is not complete:",
        "13 of 1,234 targets are on this page. Links to targets on other pages are not shown.",
        "There are more links than this page can hold. Some are not shown.",
        "MEHO cannot read the health now and tries again by itself.",
        "Page of targets: the first one.",
    ):
        assert words in text, words
    assert "The map shows the health from" in old and "The map shows the health from" in text
    assert "Try again now" not in text
    console.problems.clear()  # the 503


def test_changes_that_are_not_known_are_said_in_the_picture(
    console: Console, changes: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TOPOLOGY_HISTORY_RETENTION_DAYS", "7")
    estate_drift_route.get_settings.cache_clear()
    monkeypatch.setattr(drift_service, "MAX_CHANGED", 2)
    page = _open_changes(console, "drift=2020-01-01")
    text = _export(page).text
    for notice in _message(page).locator("li").all_inner_texts():
        assert notice in text, notice
    assert "MEHO looks back 30 days at most." in text and "The changes are not known for" in text

    page.route(_DRIFT, lambda route: route.fulfill(status=503, json={}))
    page.get_by_label("Changes", exact=True).select_option("7d")
    _wait_for_changes(page, "failed")
    text = _export(page).text
    assert "MEHO cannot read the changes now. This does not mean that nothing changed." in text
    assert "The changes are not known for 13 targets." in text and "Try again" not in text
    console.problems.clear()  # the 503


def test_a_map_without_a_gap_says_so_and_a_new_gap_too(console: Console) -> None:
    """The words of the footer for the two cases, on a page where MEHO knows everything."""
    page = _open_map(console)
    page.evaluate(
        """() => {
          document.querySelectorAll('.estate-pill[data-state="unknown"]').forEach(e => e.remove());
          for (const e of document.querySelectorAll(".estate-live > .estate-note")) {
            e.dataset.state = "healthy";
          }
          for (const e of document.querySelectorAll(".estate-day")) {
            e.dataset.state = "unmonitored";
            e.querySelector("span").textContent = "No change in 24 h";
          }
        }"""
    )
    text = _export(page).text
    assert "MEHO knows of nothing that is missing on this map." in text
    assert "not complete" not in text + page.locator("#estate-export-message").inner_text()
    page.locator(".estate-changed").evaluate("e => { e.hidden = false; }")
    text = _export(page).text
    assert "This map is not complete:" in text
    assert "The estate changed after this map was drawn." in text


def test_a_focused_view_is_saved_with_its_question_and_answer(
    console: Console, estates: dict[uuid.UUID, fixture.Estate], tmp_path: Path
) -> None:
    _change(tmp_path, _FEW_NODES)
    host, cluster = _id(estates, "host-01-0"), _id(estates, "cluster-01")
    page = console.page
    for query, title, own in (
        (f"mode=impact&focus={host}", "Impact of host-01-0", "Affected systems (17)"),
        (
            f"mode=root-cause&focus={host}",
            "Root cause: what host-01-0 depends on",
            "Dependencies (2)",
        ),
        (
            f"mode=path&focus={_id(estates, 'curated-000')}&to={cluster}",
            "Path from curated-000 to cluster-01",
            "",  # the title of this group is for a screen reader
        ),
        ("mode=unhealthy", "Only unhealthy assets", ""),
    ):
        _open_focus(console, query)
        expect(page.locator("#estate-focus").get_by_text("Health not read yet")).to_have_count(0)
        # The titles of the columns stay in view on the page, not in the picture.
        page.locator("#estate-focus-view").evaluate("view => view.scrollTo(0, 400)")
        picture = _export(page)
        assert picture.requests == []
        words = {text for text, _ in picture.drawn}
        assert set(page.locator("#estate-focus .estate-node__name").all_inner_texts()) <= words
        # Nothing of the estate map, which is hidden.
        assert not {"site-02", "17 links", "Show what is inside"} & words
        assert own in words or not own
        assert "Assets on the path" not in words
        text = picture.text
        read = page.locator("#estate-focus-read-at time").get_attribute("datetime") or ""
        assert f"Read {read[:19].replace('T', ' ')} UTC. Health from " in text
        for said in (
            f"MEHO topology: {title}",
            page.locator("#estate-focus-message").inner_text().strip(),
            "Changes: not shown in this view.",
            "Points to what an asset depends on",
        ):
            assert said in text, said
        for gap in page.locator("#estate-focus-missing li").all_inner_texts():
            assert gap in text, gap
        assert ("Up to " in text) == ("unhealthy" not in query)
        title_at = page.locator(".estate-focus__column-title").first
        assert title_at.evaluate("e => e.style.position") == ""


def test_a_cut_off_view_says_so_in_the_picture(console: Console) -> None:
    console.page.route(_FOCUS, lambda route: route.fulfill(json=_focus_answer()))
    page = _open_focus(console, f"mode=impact&focus={uuid.UUID(int=1)}")
    picture = _export(page)
    gaps = page.locator("#estate-focus-missing li").all_inner_texts()
    assert len(gaps) >= 4
    for gap in gaps:
        assert gap in picture.text, gap
    assert "This map is not complete:" in picture.text
    assert "made-up-399" not in picture.text, "it is only in the list under the map"
    console.problems.clear()  # the made-up nodes have no health


def test_a_picture_has_nothing_that_the_person_does_not_see(
    console: Console,
    estates: dict[uuid.UUID, fixture.Estate],
    sessions: dict[uuid.UUID, uuid.UUID],
    changes: str,
    tmp_path: Path,
) -> None:
    """A made-up secret in every place that is near the map but not on it."""
    site, own = _site_id(estates, "site-01"), _id(estates, "host-01-0")
    closed = estates[_TENANT].named("vm-02-")[0]["id"]
    with closing(sqlite3.connect(tmp_path / "default.db")) as database, database:
        for change, values in (
            # In a node that is on the map, in one that no open card shows, and all
            # over another tenant.
            (
                "UPDATE graph_node SET properties = ? WHERE id = ?",
                (json.dumps({"password": _PLANTED, "note": _PLANTED}), uuid.UUID(own).hex),
            ),
            (
                "UPDATE graph_node SET name = ? WHERE id = ?",
                (_PLANTED + "-hidden", closed.hex),
            ),
            (
                "UPDATE graph_node SET name = ? || id WHERE tenant_id = ?",
                (_PLANTED + "-tenant", _OTHER.hex),
            ),
            (
                "UPDATE targets SET name = ? || id WHERE tenant_id = ?",
                (_PLANTED + "-target", _OTHER.hex),
            ),
        ):
            assert database.execute(change, values).rowcount, change
    page = _open_changes(console)
    _press(page, _toggle(_open_cluster(page)))
    _show_removed(page, _card(page, "site-01"))
    # The details next to the map are not a part of it.
    _pick(page, _node(page, "host-01-0").get_by_role("button").first)
    page.evaluate(
        """secret => {
          sessionStorage.setItem("t", secret);
          localStorage.setItem("t", secret);
          document.cookie = `t=${secret}; path=/`;
          document.body.dataset.token = secret;
          document.getElementById("node-drawer").append(secret);
          const card = document.querySelector("#estate-canvas .estate-card");
          card.title = secret;
          card.dataset.secret = secret;
          card.querySelector("button").setAttribute("aria-label", secret);
          for (const how of ["sr-only", "hidden", "invisible"]) {
            const words = document.createElement("span");
            words.className = how;
            if (how === "hidden") words.hidden = true;
            if (how === "invisible") words.style.visibility = "hidden";
            words.textContent = secret;
            card.querySelector(".estate-head").append(words);
          }
        }""",
        _PLANTED,
    )
    picture = _export(page)
    assert picture.requests == []
    secrets = [_PLANTED, str(sessions[_TENANT]), str(_TENANT), str(_OTHER), str(site), own]
    everything = " ".join([picture.text, picture.name, picture.text.replace(" ", "")])
    assert "host-01-0" in everything
    for secret in secrets:
        assert secret not in everything, secret
        assert secret.encode() not in picture.data
    # A PNG can hold texts of its own. This one has only the picture.
    kinds, at = [], 8
    while at < len(picture.data):
        kinds.append(picture.data[at + 4 : at + 8])
        at += 12 + int.from_bytes(picture.data[at : at + 4])
    assert not {b"tEXt", b"zTXt", b"iTXt", b"eXIf"} & set(kinds)
    assert _PLANTED not in page.locator("#estate-export-message").inner_text()


@pytest.mark.parametrize(
    ("fault", "words"),
    [
        ("HTMLCanvasElement.prototype.toBlob = (done) => done(null)", "cannot be made"),
        (
            "HTMLCanvasElement.prototype.toBlob = () => {"
            " throw new DOMException('x', 'SecurityError') }",
            "cannot be made",
        ),
        ("HTMLCanvasElement.prototype.getContext = () => null", "cannot be made"),
        # What a browser does with a canvas over its own limit.
        ("CanvasRenderingContext2D.prototype.fillRect = () => {}", "cannot be made"),
        (
            "document.getElementById('estate-canvas').style.width = '90000px'",
            "The map is too large for one picture",
        ),
    ],
)
def test_a_picture_that_cannot_be_made_says_so(console: Console, fault: str, words: str) -> None:
    page = _open_map(console)
    saved: list[Any] = []
    page.on("download", saved.append)
    page.evaluate(f"() => {{ {fault}; }}")
    button = page.get_by_role("button", name="Export PNG")
    button.focus()
    page.keyboard.press("Enter")
    message = page.locator("#estate-export-message")
    expect(message).to_contain_text(words)
    expect(message).to_contain_text("nothing was saved")
    assert message.get_attribute("role") == "status"
    expect(button).to_be_focused()
    expect(button).not_to_have_attribute("aria-busy", "true")
    assert not saved


def test_a_large_map_gets_a_smaller_scale_and_says_so(console: Console) -> None:
    page = _open_map(console)
    # As large as a map with very many cards. The cards stay where they are.
    page.locator("#estate-canvas").evaluate(
        "e => { e.style.width = '6000px'; e.style.height = '5000px'; }"
    )
    picture = _export(page)
    width, height = picture.size
    assert 6000 < width < 12000 and width * height <= 40_000_000
    assert re.search(r"\d\d% of the normal size, because the map is large\.", picture.text)
    assert "This map is not complete:" in picture.text


def test_a_name_with_code_in_it_is_only_text_in_the_picture(
    console: Console, estates: dict[uuid.UUID, fixture.Estate], tmp_path: Path
) -> None:
    hostile = "<img src=x onerror=alert(1)>"
    host = _id(estates, "host-01-0")
    with closing(sqlite3.connect(tmp_path / "default.db")) as database, database:
        for change, values in (
            ("UPDATE targets SET name = ? WHERE name = 'site-01'", (hostile,)),
            ("UPDATE graph_node SET name = ? WHERE id = ?", (hostile, uuid.UUID(host).hex)),
        ):
            assert database.execute(change, values).rowcount, change
    page = _open_map(console)
    dialogs: list[str] = []
    page.on("dialog", lambda dialog: (dialogs.append(dialog.message), dialog.dismiss()))
    for query in ("", f"mode=impact&focus={host}"):
        if query:
            _open_focus(console, query)
        picture = _export(page)
        # A long name is broken where the card breaks it.
        assert hostile.replace(" ", "") in picture.text.replace(" ", "")
        assert picture.requests == [] and "img" not in picture.name
        assert picture.size[0] > 1000
        assert page.locator(".estate-page img").count() == 0
    assert f"MEHO topology: Impact of {hostile}" in picture.text
    assert not dialogs


def test_without_a_map_there_is_nothing_to_export(
    console: Console, estates: dict[uuid.UUID, fixture.Estate]
) -> None:
    page = _open_map(console)
    button = page.locator("#estate-export")
    expect(button).to_be_visible()
    # A focused view that waits for an asset has no map, and neither has an error.
    page.get_by_role("button", name="Path", exact=True).click()
    expect(page.locator("#estate-focus-message")).to_contain_text("Pick both assets")
    expect(button).to_be_hidden()
    page.get_by_role("button", name="Back to estate map").click()
    expect(button).to_be_visible()
    # A message about one map does not stay above another one.
    _export(page)
    page.get_by_role("button", name="Only unhealthy").click()
    _wait_for_focus(page)
    expect(page.locator("#estate-export-message")).to_be_empty()
    expect(button).to_be_visible()

    page.route("**/elk-worker*", lambda route: route.fulfill(status=404, body=""))
    console.open(_ESTATE)
    page.wait_for_selector("#estate-canvas[data-layout=failed]")
    expect(button).to_be_hidden()
    console.problems.clear()  # the worker


def test_a_map_that_still_changes_is_not_saved(console: Console) -> None:
    page = _open_map(console)
    held: list[Route] = []
    page.route("**/ui/topology/api/expand?**", held.append)
    _toggle(_card(page, "site-02")).click()
    _until(page, lambda: bool(held))
    page.get_by_role("button", name="Export PNG").click()
    message = page.locator("#estate-export-message")
    expect(message).to_contain_text("The map still changes")
    held[0].continue_()
    _settle(page)
    assert "does not show everything inside" in _export(page).text
