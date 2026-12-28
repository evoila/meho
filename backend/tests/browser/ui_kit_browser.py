# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Every macro of ``_ui_kit.html`` on one dense page, in a real browser.

``ui_kit_page.html`` extends the console's own ``base.html``, so the macros get
the real frame, CSS and scripts. The page is checked in both themes at a laptop
and a desktop size: nothing sticks out of its box, no button is cut off, the
drawer stays inside the window, and all text reaches 4.5:1. Then the copy button
is used, also under a Content Security Policy that forbids inline scripts.

``MEHO_UI_SNAPSHOT_DIR=<folder>`` saves a picture of each case to look at.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from playwright.sync_api import Browser, Page, expect, sync_playwright
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from meho_backplane.ui.paths import static_mounts
from meho_backplane.ui.templating import get_jinja_env
from tests.browser._console import Console, open_console, serve_console
from tests.browser._contrast import page_text, too_low

_GALLERY = Path(__file__).with_name("ui_kit_page.html")
_SIZES = {"laptop": (1280, 800), "desktop": (1440, 900)}
_ROWS = 120
_IDS = [str(uuid.UUID(int=0xA1B2C3D4_0000_4000_8000_000000000000 + n)) for n in range(_ROWS)]
_LONG = "/mcp/tools/call/" + "an_operation_name_without_any_place_to_break_" * 4
#: No time zone, as SQLite gives it back.
_AT = datetime(2026, 12, 22, 14, 45, 26, 844448)

_STRICT = """<!doctype html><html lang="en" data-theme="evoila-system"><head><title>Strict</title>
{% include "_head_assets.html" %}</head><body>{% from "_ui_kit.html" import copy_id %}
<main><p>{{ copy_id(id) }}</p></main></body></html>"""

#: Elements that stick out of a box around them, or whose text does, and
#: buttons that a scrolling box cuts off.
_STICKS_OUT = """() => {
  const found = [], root = document.documentElement;
  if (root.scrollWidth > root.clientWidth) found.push(`page: ${root.scrollWidth}px wide`);
  const name = e => `${e.tagName.toLowerCase()} "${e.textContent.trim().slice(0, 40)}"`;
  for (const e of document.querySelectorAll("main *")) {
    if (!e.checkVisibility() || e.closest(".sr-only, svg")) continue;
    const r = e.getBoundingClientRect();
    const open = getComputedStyle(e).overflowX === "visible";
    const over = e.clientWidth && e.scrollWidth > e.clientWidth + 1;
    if (open && over) found.push(`text of ${name(e)}`);
    for (let box = e.parentElement; box.tagName !== "BODY"; box = box.parentElement) {
      const b = box.getBoundingClientRect(), shows = getComputedStyle(box).overflowX === "visible";
      if ((shows || e.matches("button, a.btn")) && (r.right > b.right + 1 || r.left < b.left - 1)) {
        found.push(`${name(e)} out of ${box.tagName.toLowerCase()}`);
        break;
      }
      if (!shows) break;
    }
  }
  return found;
}"""


#: How many lines the text of an element takes.
_LINES = "e => new Set([...e.getClientRects()].map(r => Math.round(r.top))).size"


async def _gallery(request: Request) -> HTMLResponse:
    page = get_jinja_env().from_string(_GALLERY.read_text(encoding="utf-8"))
    rows = [(n, _IDS[n], _AT - timedelta(hours=7 * n)) for n in range(_ROWS)]
    return HTMLResponse(page.render(ready=True, rows=rows, long=_LONG, at=_AT))


async def _strict(request: Request) -> HTMLResponse:
    html = get_jinja_env().from_string(_STRICT).render(id=_IDS[0])
    return HTMLResponse(html, headers={"Content-Security-Policy": "script-src 'self'"})


async def _nothing(request: Request) -> HTMLResponse:
    return HTMLResponse("")


@pytest.fixture(scope="module")
def base_url() -> Iterator[str]:
    app = Starlette(
        routes=[
            *(Mount(prefix, StaticFiles(directory=folder)) for prefix, folder in static_mounts()),
            Route("/ui/approvals/badge", _nothing),
            Route("/kit", _gallery),
            Route("/strict", _strict),
        ]
    )
    with serve_console(app) as url:
        yield url


@pytest.fixture(scope="module")
def browser(base_url: str) -> Iterator[Browser]:
    with sync_playwright() as playwright:
        launched = playwright.chromium.launch()
        yield launched
        launched.close()


def _open(console: Console, size: str) -> Page:
    width, height = _SIZES[size]
    console.page.set_viewport_size({"width": width, "height": height})
    console.open("/kit")
    console.page.evaluate("document.fonts.ready")
    return console.page


def _picture(page: Page, name: str, *, full_page: bool = False) -> None:
    folder = os.environ.get("MEHO_UI_SNAPSHOT_DIR")
    if folder:
        page.screenshot(path=Path(folder) / f"ui_kit_{name}.png", full_page=full_page)


@pytest.mark.parametrize("size", _SIZES)
@pytest.mark.parametrize("theme", ["light", "dark"])
def test_every_macro_fits_and_is_readable(
    browser: Browser, base_url: str, theme: str, size: str
) -> None:
    with open_console(browser, base_url, "no-session", theme) as console:
        page = _open(console, size)
        _picture(page, f"{theme}_{size}")
        _picture(page, f"{theme}_{size}_whole", full_page=True)

        assert page.evaluate(_STICKS_OUT) == []

        # The drawer has more in it than fits: it scrolls inside and stays in
        # view while the page scrolls.
        body = page.locator("#kit-drawer > div")
        assert body.evaluate("e => e.scrollHeight > e.clientHeight")
        page.evaluate("window.scrollTo(0, document.body.scrollHeight / 2)")
        _picture(page, f"{theme}_{size}_scrolled")
        box = page.locator("#kit-drawer").bounding_box()
        bar = page.locator(".meho-console-topbar").bounding_box()
        assert box is not None and bar is not None
        assert box["y"] >= bar["y"] + bar["height"]
        assert box["y"] + box["height"] <= _SIZES[size][1]

        page.evaluate("window.scrollTo(0, 0)")
        measured = page_text(page)
        assert len(measured) > 200
        assert too_low(measured) == []
        console.assert_clean()


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width", ["22rem", "16rem", "14rem"])
def test_a_narrow_drawer_holds_its_facts_with_wide_letters(
    browser: Browser, base_url: str, width: str, theme: str
) -> None:
    # Another computer draws the same font a little wider, so a value that just
    # fits here sticks out there.
    with open_console(browser, base_url, "no-session", theme) as console:
        page = _open(console, "laptop")
        page.add_style_tag(content="main { letter-spacing: 0.04em; }")
        page.locator("#kit-drawer").evaluate(
            """(e, width) => {
              e.parentElement.style.gridTemplateColumns = `minmax(0, 1fr) ${width}`; }""",
            width,
        )
        _picture(page, f"{theme}_narrow_{width}")
        page.evaluate("window.scrollTo(0, 600)")
        _picture(page, f"{theme}_narrow_{width}_scrolled")

        assert page.evaluate(_STICKS_OUT) == []
        # A time breaks between the day and the time of day, nowhere else.
        for at in page.locator("#kit-drawer time").all():
            assert at.evaluate(_LINES) <= 2
        for clock in page.locator("#kit-drawer time > span").all():
            assert clock.evaluate(_LINES) == 1
        # In a table it stays on one line.
        cell = page.locator("tbody time").first
        assert cell.evaluate(_LINES) == 1
        console.assert_clean()


def test_the_check_sees_what_sticks_out(browser: Browser, base_url: str) -> None:
    with open_console(browser, base_url, "no-session") as console:
        page = _open(console, "laptop")
        page.locator("main").evaluate(
            """main => { main.innerHTML = `
              <div style="width: 200px"><p style="white-space: nowrap">${"word ".repeat(40)}</p>
              </div>
              <div style="width: 200px; overflow: auto"><div style="width: 400px">
                <button style="margin-left: 300px">Cut</button></div></div>`; }"""
        )
        found = page.evaluate(_STICKS_OUT)
        assert any(line.startswith("text of p") for line in found)
        assert any(line.startswith('button "Cut"') for line in found)


def _read_clipboard(page: Page) -> str:
    text = page.evaluate("navigator.clipboard.readText()")
    assert isinstance(text, str)
    return text


def test_the_copy_button_copies_the_whole_id_under_a_strict_policy(
    browser: Browser, base_url: str
) -> None:
    with open_console(browser, base_url, "no-session") as console:
        page = console.page
        page.context.grant_permissions(["clipboard-read", "clipboard-write"], origin=base_url)
        console.open("/strict")
        page.evaluate("document.addEventListener('click', () => { window.pageClicked = true; })")
        expect(page.locator("code")).to_have_text(_IDS[0][:12] + "…")

        # From the keyboard, as a person without a mouse uses it.
        page.get_by_role("button", name="Copy id").focus()
        page.keyboard.press("Enter")

        expect(page.get_by_role("status")).to_have_text("Copied")
        assert _read_clipboard(page) == _IDS[0]
        expect(page.locator("[data-icon=check]")).to_be_visible()
        assert page.evaluate("window.pageClicked") is None, "the click reached the page behind"
        expect(page.get_by_role("status")).to_have_text("")
        expect(page.locator("[data-icon=copy]")).to_be_visible()
        console.assert_clean()


@pytest.mark.parametrize(
    "broken",
    [
        "Object.defineProperty(navigator, 'clipboard', {value: undefined})",
        "() => { navigator.clipboard.writeText = () => Promise.reject(new Error('not allowed')); }",
    ],
    ids=["no-clipboard", "refused"],
)
@pytest.mark.parametrize("theme", ["light", "dark"])
def test_a_failed_copy_says_so_and_selects_the_whole_id(
    browser: Browser, base_url: str, theme: str, broken: str
) -> None:
    with open_console(browser, base_url, "no-session", theme) as console:
        page = _open(console, "laptop")
        page.evaluate(broken)
        cell = page.locator("tbody tr").first
        cell.get_by_role("button", name="Copy request id").click()

        expect(cell.get_by_role("status")).to_have_text(
            "Not copied. The value is selected: copy it by hand."
        )
        assert page.evaluate("window.getSelection().toString()") == _IDS[0]
        expect(cell.locator("[data-icon=check]")).to_be_hidden()
        _picture(page, f"{theme}_copy_failed")
        assert page.evaluate(_STICKS_OUT) == []
        assert too_low(page_text(page)) == []
        console.assert_clean()


def test_a_failed_copy_without_a_selection_does_not_promise_one(
    browser: Browser, base_url: str
) -> None:
    with open_console(browser, base_url, "no-session") as console:
        page = _open(console, "laptop")
        page.evaluate(
            """() => { navigator.clipboard.writeText = () => Promise.reject(new Error("no"));
              window.getSelection = () => null; }"""
        )
        cell = page.locator("tbody tr").first
        cell.get_by_role("button", name="Copy request id").click()

        expect(cell.get_by_role("status")).to_have_text("Not copied.")
        expect(cell.locator("code")).to_have_text(_IDS[0])
        console.assert_clean()


@pytest.mark.parametrize("works", [True, False], ids=["copied", "refused"])
def test_a_copy_button_alone_in_other_markup_raises_no_script_error(
    browser: Browser, base_url: str, works: bool
) -> None:
    with open_console(browser, base_url, "no-session") as console:
        page = _open(console, "laptop")
        page.context.grant_permissions(["clipboard-read", "clipboard-write"], origin=base_url)
        page.evaluate(
            """works => {
              if (!works) navigator.clipboard.writeText = () => Promise.reject(new Error("no"));
              document.querySelector("main").innerHTML =
                '<button type="button" data-meho-copy="the value">Copy</button>'; }""",
            works,
        )
        button = page.get_by_role("button", name="Copy", exact=True)
        button.click()

        expect(button).to_have_attribute("data-copy-state", "copied" if works else "failed")
        if works:
            assert _read_clipboard(page) == "the value"
        console.assert_clean()


def test_a_copy_button_that_htmx_adds_later_works(browser: Browser, base_url: str) -> None:
    with open_console(browser, base_url, "no-session") as console:
        page = _open(console, "laptop")
        page.context.grant_permissions(["clipboard-read", "clipboard-write"], origin=base_url)
        page.evaluate(
            """() => { const main = document.querySelector("main");
              const copy = main.querySelector("tbody tr:nth-child(3)").outerHTML;
              htmx.swap(main, `<table id="late"><tbody>${copy}</tbody></table>`,
                        {swapStyle: "innerHTML"}); }"""
        )
        page.locator("#late").get_by_role("button", name="Copy request id").click()

        expect(page.locator("#late").get_by_role("status")).to_have_text("Copied")
        assert _read_clipboard(page) == _IDS[2]
        console.assert_clean()
