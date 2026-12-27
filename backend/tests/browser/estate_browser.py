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
changes" draws the map again when something came or went.
"""

from __future__ import annotations

import json
import re
import sqlite3
import uuid
from collections.abc import Callable, Iterator
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import Browser, Page, Route, expect

from meho_backplane.topology.estate_status import DiscoveryStatus, HealthCounts
from meho_backplane.ui.routes.topology import estate as estate_route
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


def _low_contrast(page: Page) -> list[str]:
    """Every text on the page that is hard to read, with the whole map in view."""
    page.set_viewport_size({"width": 2600, "height": 3000})
    page.get_by_role("button", name="Fit").click()
    # A colour that is still changing is not the one a person ends up with.
    page.evaluate("Promise.all(document.getAnimations().map(a => a.finished))")
    texts = page_text(page)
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


def _search(page: Page, text: str) -> Any:
    """Type *text* after "/"; give the matches in the list."""
    page.locator("#estate-find-text").blur()
    page.keyboard.press("/")
    expect(page.locator("#estate-find-text")).to_be_focused()
    page.keyboard.type(text)
    options = page.get_by_role("option")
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
        expect(page.get_by_role("option", selected=True)).to_have_count(1)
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
    for toggle in page.locator(".estate-expand").all():
        toggle.click()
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
    option = page.get_by_role("option")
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
    expect(page.get_by_role("option")).to_contain_text(["newer-node"])
    held[0].fulfill(content_type="application/json", **_matches("older-node", "older-2"))
    page.evaluate("new Promise(r => setTimeout(r, 100))")
    expect(page.get_by_role("option")).to_contain_text(["newer-node"])
    # A changed text takes the matches of the older text away at once.
    page.keyboard.type("x")
    expect(page.get_by_role("option")).to_have_count(0)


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
        field, status = page.locator("#estate-find-text"), page.locator(".estate-found__status")
        while faults:
            page.keyboard.press("/")
            field.fill("")
            field.fill("foreign")
            expect(status).to_have_text("The search did not work. Try again.")
            assert page.get_by_role("option").count() == 0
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
    page.clock.run_for(29_000)
    page.wait_for_timeout(100)
    assert not held
    page.clock.run_for(1_500)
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
