# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Keyboard, theme and failure checks of the two map candidates.

Each check returns what it saw, and raises when a candidate does not pass.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

from playwright.sync_api import Browser, Page, Route
from tests.browser._console import THEMES
from tests.browser._contrast import AA, page_text

_HOSTILE = "<img src=x onerror=\"document.title='owned'\">"
_FOCUSED = """() => {
  const e = document.activeElement, m = document.getElementById("map").getBoundingClientRect();
  const r = e.getBoundingClientRect(), s = getComputedStyle(e);
  return {
    id: e.dataset.id ?? null, onPage: e.id, role: e.getAttribute("role") ?? e.tagName,
    label: e.getAttribute("aria-label"),
    inView: r.right > m.left && r.left < m.right && r.bottom > m.top && r.top < m.bottom,
    ring: s.outlineStyle !== "none" && parseFloat(s.outlineWidth) >= 2,
  };
}"""


def wait_until_settled(page: Page, limit_s: float = 120) -> dict[str, Any]:
    """Wait until the map is drawn or has given up; return what it recorded.

    Playwright's own ``wait_for_function`` needs ``eval`` in the page, which the
    strict policy refuses.
    """
    deadline = time.monotonic() + limit_s
    while time.monotonic() < deadline:
        bench: dict[str, Any] | None = page.evaluate("window.__bench")
        if bench and bench["state"] != "loading":
            return bench
        page.wait_for_timeout(50)
    raise TimeoutError(f"{page.url} did not settle")


def _must(passed: bool, name: str, what: str, seen: object) -> None:
    if not passed:
        raise RuntimeError(f"{name}: {what}: {seen}")


def _reply(answer: dict[str, Any]) -> Callable[[Route], None]:
    return lambda route: route.fulfill(**answer)


@contextmanager
def _open(
    browser: Browser, url: str, routes: dict[str, Any] | None = None, **options: Any
) -> Iterator[Page]:
    context = browser.new_context(viewport={"width": 1440, "height": 1000}, **options)
    try:
        page = context.new_page()
        for path, answer in (routes or {}).items():
            page.route(f"**/{path}", _reply(answer))
        page.goto(url)
        wait_until_settled(page)
        yield page
    finally:
        context.close()


def keyboard_check(browser: Browser, base: str, name: str, scene: str) -> dict[str, Any]:
    """Use the map with real key presses only."""
    with _open(browser, f"{base}/{name}.html?scene={scene}") as page:
        total = page.locator(".map-node").count()
        # A card is 52 pixels high at full size, with text of 13 pixels.
        fitted = page.evaluate(
            "Math.min(...[...document.querySelectorAll('.map-node')]"
            ".map(e => e.getBoundingClientRect().height))"
        )
        # Zoomed in, so that most nodes start outside the visible part.
        page.mouse.move(700, 500)
        for _ in range(12):
            page.mouse.wheel(0, -200)
        page.focus("#before")
        page.keyboard.press("Tab")
        page.keyboard.press("Home")
        seen = [page.evaluate(_FOCUSED)]
        for _ in range(total - 1):
            page.keyboard.press("ArrowRight")
            page.evaluate("() => new Promise(requestAnimationFrame)")
            seen.append(page.evaluate(_FOCUSED))
        last = seen[-1]
        page.keyboard.press("ArrowUp")
        up = page.evaluate(_FOCUSED)
        page.keyboard.press("Enter")
        opened = page.inner_text("#node-drawer")
        page.keyboard.press("Escape")
        back = page.evaluate(_FOCUSED)["id"]
        tabs = 0
        while page.evaluate(_FOCUSED)["onPage"] not in {"after", "node-drawer"} and tabs <= total:
            page.keyboard.press("Tab")
            tabs += 1
        found = {
            "nodes": total,
            "card_height_when_fitted": round(fitted, 1),
            "reached": len({f["id"] for f in seen if f["id"]}),
            "named": sum(bool(f["label"]) for f in seen),
            "with_focus_ring": sum(f["ring"] for f in seen),
            "in_view": sum(f["inView"] for f in seen),
            "role": last["role"],
            "up_moves": up["id"] != last["id"],
            "enter_opens_details": opened == up["label"],
            "escape_comes_back": back == up["id"],
            "tabs_to_leave": tabs,
        }
        for key in ("reached", "named", "with_focus_ring", "in_view"):
            _must(found[key] == total > 0, name, f"{scene}: not every node is {key}", found)
        for key in ("up_moves", "enter_opens_details", "escape_comes_back"):
            _must(found[key] is True, name, f"{scene}: {key}", found)
        _must(tabs <= 2, name, f"{scene}: the map holds the Tab key", found)
        return found


def theme_check(browser: Browser, base: str, name: str) -> dict[str, Any]:
    """Switch a drawn map through every theme and measure the contrast of its text."""
    found: dict[str, Any] = {}
    # The contrast check adds a style tag, which the strict policy refuses.
    with _open(browser, f"{base}/{name}.html?scene=flat", bypass_csp=True) as page:
        # Fitted to the window the text is about 1 pixel high. Zoom in to read it.
        page.mouse.move(700, 80)
        for _ in range(9):
            page.mouse.wheel(0, -200)
        for theme, (_, attribute, computer) in THEMES.items():
            page.emulate_media(color_scheme=computer)
            page.evaluate("t => { document.documentElement.dataset.theme = t }", attribute)
            page.wait_for_timeout(300)
            text = page_text(page)
            found[theme] = {
                "card": page.evaluate(
                    "getComputedStyle(document.querySelector('.map-node')).backgroundColor"
                ),
                "link": page.evaluate(
                    "getComputedStyle(document.querySelector('.map-link')).stroke"
                ),
                "map": page.evaluate(
                    "getComputedStyle(document.querySelector('.react-flow') ?? map).backgroundColor"
                ),
                "texts": len(text),
                "lowest_contrast": round(min(m.ratio for m in text), 2),
                "layouts": page.evaluate("window.__bench.layouts"),
            }
    for part in ("card", "link", "map"):
        colours = {theme: seen[part] for theme, seen in found.items()}
        light = {colours["light"], colours["system-light"]}
        dark = {colours["dark"], colours["system-dark"]}
        follows = len(light) == len(dark) == 1 and light != dark
        _must(follows, name, f"the {part} does not follow the theme", colours)
    for theme, seen in found.items():
        _must(seen["texts"] > 20 and seen["lowest_contrast"] >= AA, name, f"{theme} text", seen)
        _must(seen["layouts"] == 1, name, f"{theme}: a theme must not start a layout", seen)
    return found


def failure_checks(browser: Browser, base: str, name: str) -> dict[str, Any]:
    """What the page says and draws when something is wrong."""
    node = {"id": "a", "name": _HOSTILE, "kind": "vm", "health": "ok", "parent": None}

    def scene(**changes: Any) -> dict[str, Any]:
        body = {"complete": True, "nodes": [node], "edges": [], **changes}
        return {"status": 200, "json": body}

    loose = {"id": "e", "from": "a", "to": "gone", "kind": "mounts"}
    loop = {"id": "e", "from": "a", "to": "a", "kind": "mounts"}
    cases: dict[str, tuple[str, str, dict[str, Any]]] = {
        "worker missing": ("failed", "", {"elk-worker.min.js": {"status": 404, "body": ""}}),
        "layout too slow": ("failed", "&limit=1", {}),
        # A full map with an error status: only the status says that it is wrong.
        "server error": ("failed", "", {"flat.json": {**scene(), "status": 500}}),
        "not JSON": ("failed", "", {"flat.json": {"status": 200, "body": "<html>"}}),
        "wrong shape": (
            "failed",
            "",
            {"flat.json": scene(nodes=None)},
        ),
        "link to a missing node": ("failed", "", {"flat.json": scene(edges=[loose])}),
        "no nodes": ("empty", "", {"flat.json": scene(nodes=[])}),
        "cut off": ("drawn", "", {"flat.json": scene(complete=False)}),
        "node linked to itself": ("drawn", "", {"flat.json": scene(edges=[loop])}),
        "HTML in a name": ("drawn", "", {"flat.json": scene()}),
    }
    found: dict[str, Any] = {}
    for case, (state, extra, routes) in cases.items():
        with _open(browser, f"{base}/{name}.html?scene=flat{extra}", routes) as page:
            found[case] = {
                "state": page.evaluate("window.__bench.state"),
                "says": page.inner_text("#map-status"),
                "drawn": page.locator(".map-node").count(),
            }
            seen = found[case]
            right = seen["state"] == state and bool(seen["drawn"]) == (state == "drawn")
            _must(right, name, case, seen)
            _must(
                ("table" in seen["says"]) == (state == "failed" or case == "cut off"),
                name,
                case,
                seen,
            )
            if case == "HTML in a name":
                shown = page.locator(".map-node span").first.text_content()
                _must(shown == _HOSTILE and page.title() != "owned", name, case, shown)
    return found
