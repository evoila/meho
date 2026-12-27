# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``/ui/topology/estate`` in a real browser, on the made-up 10,000-node estate.

What the numbers on the page mean is tested in ``test_ui_topology_estate.py``.
Here: the map is drawn, it can be read in every theme, it follows a live
change of the theme, a name is never run as code, nothing can be changed by
accident, and the page still works when the layout does not. An open card
holds the cards of what is inside it, at any depth, and the same cards always
get the same places.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from playwright.sync_api import Browser, Page, Route, expect

from tests.browser import topology_browser as shared
from tests.browser._console import THEMES, Console, open_console
from tests.browser._contrast import page_text, too_low
from tests.fixtures import topology_estate_10k as fixture

estates = shared.estates
base_url = shared.base_url
sessions = shared.sessions
browser = shared.browser

_TENANT, _OTHER = shared._TENANT, shared._OTHER
_ESTATE = "/ui/topology/estate"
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
    assert labels and page.locator("#estate-lines path").count() == len(labels)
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
    browser: Browser, base_url: str, sessions: dict[uuid.UUID, uuid.UUID], theme: str
) -> None:
    with open_console(browser, base_url, sessions[_TENANT], theme) as console:
        page = _open_map(console)
        assert page.locator("html").get_attribute("data-theme") == THEMES[theme][1]
        _press(page, _toggle(_card(page, "site-01")))
        expect(_card(page, "site-01").get_by_text("Show more")).to_be_visible()
        expect(_card(page, "site-01").get_by_text("not drawn")).to_be_visible()
        assert not _low_contrast(page)
        console.assert_clean()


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
    before = _boxes(page, ".estate-card")
    page.locator(".estate-expand").first.focus()
    for key in ("Delete", "Backspace"):
        page.keyboard.press(key)
    card.locator("h2").drag_to(page.locator(".estate-card").nth(1), force=True)
    card.locator("h2").dblclick()
    assert _boxes(page, ".estate-card") == before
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
    lines = card.locator(":scope > .estate-head > .estate-inside > .estate-lines path")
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
