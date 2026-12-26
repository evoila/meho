# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``/ui/topology/estate`` in a real browser, on the made-up 10,000-node estate.

What the numbers on the page mean is tested in ``test_ui_topology_estate.py``.
Here: the map is drawn, it can be read in every theme, it follows a live
change of the theme, a name is never run as code, nothing can be changed by
accident, and the page still works when the layout does not.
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
        _card(page, "site-01").get_by_role("button").click()
        expect(_card(page, "site-01").get_by_text("Show more")).to_be_visible()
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
    expect(rows.nth(20).get_by_role("button")).to_be_focused()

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
    inside = page.locator(".estate-inside li").filter(has_text="onerror")
    while not inside.count():
        for more in page.get_by_role("button", name="Show more").all():
            more.click()
        page.wait_for_load_state("networkidle")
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
    zoom = "parseFloat(document.getElementById('estate-canvas').style.zoom)"
    start = page.evaluate(zoom)
    page.get_by_role("button", name="Zoom in").click()
    assert page.evaluate(zoom) > start
    view = page.locator("#estate-view")
    view.focus()
    page.keyboard.press("ArrowDown")
    page.wait_for_function("document.getElementById('estate-view').scrollTop > 0")
    for _ in range(12):
        page.get_by_role("button", name="Zoom out").click()
    assert page.evaluate(zoom) == 0.25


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
        _card(page, "site-02").get_by_role("button").click()
        expect(_card(page, "site-02").locator(".estate-inside li")).to_have_count(20)


def test_a_list_that_cannot_be_read_says_so_and_can_be_tried_again(
    browser: Browser, base_url: str, sessions: dict[uuid.UUID, uuid.UUID]
) -> None:
    """An error, a wrong body and a cut-off list never look like an empty card."""
    bad = [
        {"status": 503, "body": "{}"},
        {"status": 200, "body": "{}"},
        {"status": 200, "body": "not json"},
    ]
    short = {
        "nodes": [],
        "total_count": 7,
        "complete": False,
        "limit_reason": "changed",
        "next_cursor": None,
    }
    with open_console(browser, base_url, sessions[_TENANT]) as console:
        page = _open_map(console)
        answers = [*bad, {"status": 200, "body": json.dumps(short)}]
        page.route(
            "**/ui/topology/api/expand?**",
            lambda route: route.fulfill(content_type="application/json", **answers.pop(0)),
        )
        card = _card(page, "site-03")
        card.get_by_role("button").click()
        retry = card.get_by_role("button", name="Try again")
        for left in (3, 2, 1):
            expect(retry).to_be_visible()
            page.wait_for_function("() => true")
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
        _card(page, "site-01").get_by_role("button").click()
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
        console.assert_clean()
