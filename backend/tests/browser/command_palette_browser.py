# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The command palette in a real browser: the keys, the search and the look.

The app is the production app, with the people and the sign-in of
``approvals_browser.py``. What the search finds is tested in
``test_ui_command_palette.py``.

``MEHO_UI_SNAPSHOT_DIR=<folder>`` saves a picture of each case to look at.
"""

from __future__ import annotations

import os
import re
import uuid
from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from playwright.sync_api import Browser, Locator, Page, Route, expect
from sqlalchemy.orm import Session

from meho_backplane.db.models import AgentDefinition, RunbookTemplate, Target
from tests.browser import approvals_browser
from tests.browser._console import Console, open_console
from tests.browser._contrast import page_text, too_low
from tests.browser.approvals_browser import _HOSTILE, _OTHER, _TENANT, _refused, _Store

runs = approvals_browser.runs
base_url = approvals_browser.base_url
tokens = approvals_browser.tokens
sessions = approvals_browser.sessions
store = approvals_browser.store
browser = approvals_browser.browser
signed_in = approvals_browser.signed_in

type _Open = Callable[[str], AbstractContextManager[Console]]

_SIZES = {"laptop": (1280, 800), "desktop": (1440, 900), "phone": (390, 844)}
_SEARCH = "**/ui/palette/search?*"
_LONG = "prod-" + "a-name-that-does-not-fit-on-one-line-" * 5


def _save(store: _Store, *rows: object) -> None:
    with Session(store._engine) as session, session.begin():
        session.add_all(rows)


def _target(name: str, tenant: uuid.UUID = _TENANT, **values: object) -> Target:
    return Target(tenant_id=tenant, name=name, **{"product": "vault", "host": "h.test"} | values)


def _agent(name: str, **values: object) -> AgentDefinition:
    fixed: dict[str, object] = {
        "tenant_id": _TENANT,
        "name": name,
        "identity_ref": "agent:made-up",
        "model_tier": "standard",
        "system_prompt": "Made up.",
        "toolset": {},
        "turn_budget": 5,
        "created_by_sub": "ada-admin",
    }
    return AgentDefinition(**fixed | values)


def _runbook(slug: str, title: str, status: str = "published") -> RunbookTemplate:
    return RunbookTemplate(
        tenant_id=_TENANT,
        slug=slug,
        version=1,
        title=title,
        description="Made up.",
        steps=[],
        status=status,
        created_by="ada-admin",
        edited_by="ada-admin",
    )


def _dense(store: _Store) -> None:
    """More of everything than fits, with long and odd names."""
    now = datetime.now(UTC)
    products = ("vcenter", "nsx", "kubernetes", "vault", "keycloak")
    _save(
        store,
        *(
            _target(f"prod-site-{n:02}", product=products[n % 5], host=f"10.20.0.{n}")
            for n in range(40)
        ),
        _target("prod", host="prod.example.test"),
        _target(_LONG, product="vcenter", host="a-long-host-name." * 6 + "example.test"),
        *(_agent(f"prod-agent-{n}", enabled=n % 2 == 0) for n in range(9)),
        *(_runbook(f"prod-restart-{n}", f"Restart production service {n}") for n in range(4)),
        _runbook("prod-draft", "Production certificate renewal " * 5, "draft"),
    )
    for n in range(8):
        store.add(f"vcenter.prod.vm_power_off_{n}", created_at=now - timedelta(minutes=7 * n))


def _palette(page: Page) -> Locator:
    return page.locator("dialog#meho-palette")


def _open_with_keys(page: Page) -> Locator:
    page.keyboard.press("Control+k")
    field = page.get_by_role("combobox", name="Search pages, targets")
    expect(field).to_be_focused()
    return field


def _picked(page: Page) -> Locator:
    return _palette(page).locator('[role="option"][aria-selected="true"]')


def _expect_picked(page: Page, text: str) -> None:
    expect(_picked(page)).to_have_count(1)
    expect(_picked(page)).to_contain_text(text)
    # What a screen reader reads out is the same line.
    line = str(_picked(page).get_attribute("id"))
    expect(page.locator("#meho-palette-text")).to_have_attribute("aria-activedescendant", line)


@pytest.mark.parametrize("keys", ["Control+k", "Meta+k", "Control+K"])
def test_the_keys_open_and_close_it_and_enter_opens_a_page(signed_in: _Open, keys: str) -> None:
    with signed_in("otto-operator") as console:
        page = console.page
        console.open("/ui/kb")
        page.locator("main input").first.focus()  # also from inside a field
        page.keyboard.press(keys)
        expect(_palette(page)).to_be_visible()
        _expect_picked(page, "Dashboard")
        page.keyboard.press(keys)
        expect(_palette(page)).to_be_hidden()
        expect(page.locator("main input").first).to_be_focused()

        page.keyboard.press(keys)
        page.keyboard.type("topol")
        _expect_picked(page, "Topology")
        page.keyboard.press("Enter")
        page.wait_for_url("**/ui/topology/estate")
        # Back to the page before: no palette is open there.
        page.go_back()
        expect(_palette(page)).to_be_hidden()


def test_each_kind_of_record_opens_with_the_keyboard(signed_in: _Open, store: _Store) -> None:
    _save(
        store,
        _target("site-a"),
        _agent("site-helper"),
        _runbook("site-restart", "Restart the site"),
    )
    request = store.add("site.item.change")
    # The records come in the order target, approval, agent, runbook.
    opens = [
        "/ui/connectors/target/site-a",
        f"/ui/approvals?open={request}",
        "/ui/agents/site-helper",
        "/ui/runbooks/site-restart",
    ]
    with signed_in("otto-operator") as console:
        page = console.page
        console.open("/ui/")
        for downs, address in enumerate(opens):
            _open_with_keys(page)
            page.keyboard.type("site")
            _expect_picked(page, "site-a")
            for _ in range(downs):
                page.keyboard.press("ArrowDown")
            page.keyboard.press("Enter")
            page.wait_for_url(console.base_url + address)
            if "open=" in address:  # the page opens the window of the request
                expect(page.get_by_role("heading", name="Review approval")).to_be_visible()
        page.goto(console.base_url + opens[1])
        expect(page.get_by_role("heading", name="Review approval request")).to_be_visible()

        # Over the open approval window, and up from the first line to the last.
        _open_with_keys(page)
        page.keyboard.type("site")
        _expect_picked(page, "site-a")
        page.keyboard.press("ArrowUp")
        _expect_picked(page, "Restart the site")
        page.keyboard.press("Escape")
        expect(_palette(page)).to_be_hidden()
        expect(page.get_by_role("heading", name="Review approval request")).to_be_visible()


def test_enter_waits_for_the_answer_and_an_old_answer_is_dropped(
    signed_in: _Open, store: _Store
) -> None:
    _save(store, _target("old-site"), _target("new-site"))
    held: list[Route] = []
    with signed_in("otto-operator") as console:
        page = console.page
        console.open("/ui/")
        page.route(_SEARCH, held.append)
        field = _open_with_keys(page)
        with page.expect_request(_SEARCH):
            field.fill("old-site")
        # The next text drops the first question, and Enter comes too early.
        with page.expect_request(re.compile("q=new-site")):
            field.fill("new-site")
            page.keyboard.press("Enter")
        expect(_palette(page).locator("[data-palette-busy]")).to_be_visible()
        expect(_palette(page)).not_to_contain_text("Nothing matches")
        assert page.url.endswith("/ui/")
        held[-1].continue_()
        page.wait_for_url("**/ui/connectors/target/new-site")
        # htmx writes the request it dropped to the error log, and nothing else is there.
        assert console.problems
        assert all(
            re.match(r"error log: htmx:(afterRequest|sendAbort)", p) for p in console.problems
        )
        console.problems.clear()


def test_a_failed_search_says_so_and_pages_still_open(signed_in: _Open, store: _Store) -> None:
    _save(store, _target("agent-site"))
    with signed_in("otto-operator") as console:
        page = console.page
        console.open("/ui/")
        _open_with_keys(page)
        page.keyboard.type("agent")
        expect(_palette(page)).to_contain_text("agent-site")

        page.route(_SEARCH, lambda route: route.fulfill(status=503, body="{}"))
        page.keyboard.type("s")
        note = _palette(page).get_by_role("status")
        expect(note).to_contain_text("failed, so matches can be missing")
        expect(_palette(page)).not_to_contain_text("agent-site")
        expect(_palette(page)).not_to_contain_text("Nothing matches")
        # The palette says it, so the message bar of the page stays away.
        expect(page.locator(".meho-error-bar:visible")).to_have_count(0)
        _picture(page, "failed")

        page.unroute(_SEARCH)
        page.keyboard.press("Backspace")
        expect(_palette(page)).to_contain_text("agent-site")
        expect(note).to_be_empty()
        _refused(console, 503, "/ui/palette/search?q=agents")

        # No answer at all is a failure too.
        page.route(_SEARCH, lambda route: route.abort())
        page.keyboard.type("s")
        expect(note).to_contain_text("failed, so matches can be missing")
        _expect_picked(page, "Agents")
        page.keyboard.press("Enter")
        page.wait_for_url("**/ui/agents")
        console.problems.clear()  # the request this test stopped


def test_a_reader_finds_pages_and_the_search_is_asked_once(signed_in: _Open, store: _Store) -> None:
    _save(store, _target("topology-site"))
    with signed_in("rita-reader") as console:
        page = console.page
        console.open("/ui/")
        _open_with_keys(page)
        page.keyboard.type("topol")
        note = _palette(page).get_by_role("status")
        expect(note).to_contain_text("need the Operator role")
        page.keyboard.type("o")
        expect(note).to_contain_text("need the Operator role")
        page.wait_for_timeout(400)
        _refused(console, 403, "/ui/palette/search?q=topol")
        expect(_palette(page)).not_to_contain_text("topology-site")
        _expect_picked(page, "Topology")


def test_another_tenant_finds_nothing_and_a_hostile_name_stays_text(
    signed_in: _Open, store: _Store
) -> None:
    _save(store, _target(f"odd {_HOSTILE}"), _agent(f"odd {_HOSTILE}"))
    _save(store, _target("odd-other", _OTHER))
    with signed_in("otto-operator") as console:
        page = console.page
        console.open("/ui/")
        _open_with_keys(page).fill("odd")
        expect(_palette(page).get_by_role("option").filter(has_text=_HOSTILE)).to_have_count(2)
        expect(_palette(page)).not_to_contain_text("odd-other")
        _open_text = f"none {_HOSTILE}"
        page.locator("#meho-palette-text").fill(_open_text)
        expect(_palette(page).get_by_role("status")).to_have_text(
            f"Nothing matches “{_open_text}”."
        )
        assert page.evaluate("window.__ran") is None
    with signed_in("bela-admin") as console:
        console.open("/ui/")
        _open_with_keys(console.page).fill("odd")
        expect(_palette(console.page)).to_contain_text("odd-other")
        assert _HOSTILE not in _palette(console.page).inner_text()


def _picture(page: Page, name: str) -> None:
    folder = os.environ.get("MEHO_UI_SNAPSHOT_DIR")
    if folder:
        # "disabled" shows the end of the opening fade.
        page.screenshot(path=Path(folder) / f"palette_{name}.png", animations="disabled")


#: Parts of the palette that stick out of it, or that something cuts off.
_CUT = """() => {
  const found = [], box = document.querySelector("#meho-palette .modal-box");
  const outer = box.getBoundingClientRect(), root = document.documentElement;
  const name = e => `${e.tagName.toLowerCase()} "${e.textContent.trim().slice(0, 40)}"`;
  if (outer.top < 0 || outer.left < 0 || outer.right > innerWidth || outer.bottom > innerHeight)
    found.push("the window");
  if (root.scrollWidth > root.clientWidth) found.push("the page");
  for (const e of box.querySelectorAll("*")) {
    if (!e.checkVisibility() || e.closest("svg")) continue;
    const r = e.getBoundingClientRect();
    if (r.right > outer.right + 1 || r.left < outer.left - 1) found.push(name(e));
    const whole = getComputedStyle(e).textOverflow !== "ellipsis";
    if (whole && e.clientWidth && e.scrollWidth > e.clientWidth + 1) found.push(`text: ${name(e)}`);
    if (e.matches("[role=option]") && r.height > 44) found.push(`two lines: ${name(e)}`);
  }
  return found;
}"""


@pytest.mark.parametrize("size", _SIZES)
@pytest.mark.parametrize("theme", ["light", "dark"])
def test_it_fits_and_is_readable(
    browser: Browser,
    base_url: str,
    sessions: dict[str, uuid.UUID],
    store: _Store,
    theme: str,
    size: str,
) -> None:
    _dense(store)
    with open_console(browser, base_url, sessions["ada-admin"], theme) as console:
        page = console.page
        width, height = _SIZES[size]
        page.set_viewport_size({"width": width, "height": height})
        console.open("/ui/connectors")
        page.evaluate("document.fonts.ready")
        expect(page.locator("[data-palette-open]")).to_be_visible()
        _picture(page, f"{theme}_{size}_button")
        page.get_by_role("button", name="Search the console").click()
        expect(page.locator("#meho-palette-text")).to_be_focused()
        for name, text, shows in (
            ("pages", "", "Dashboard"),
            ("found", "prod", "prod-site-00"),
            ("approvals", "power_off", "More match"),
            ("nothing", "no such thing", "Nothing matches"),
        ):
            page.locator("#meho-palette-text").fill(text)
            expect(_palette(page)).to_contain_text(shows)
            expect(_palette(page).locator("[data-palette-busy]")).to_be_hidden()
            _picture(page, f"{theme}_{size}_{name}")
            assert page.evaluate(_CUT) == [], name
        page.locator("#meho-palette-text").fill("prod")
        _expect_picked(page, "prod")
        # The last line comes into view with the keys, whole.
        page.keyboard.press("ArrowUp")
        _expect_picked(page, "Restart production service 3")
        inside = _picked(page).evaluate(
            """e => { const r = e.getBoundingClientRect();
              const b = document.querySelector("#meho-palette-list").parentElement
                .getBoundingClientRect(); return r.top >= b.top && r.bottom <= b.bottom; }"""
        )
        assert inside
        _picture(page, f"{theme}_{size}_last")
        measured = [m for m in page_text(page) if m]
        assert len(measured) > 10
        assert too_low(measured) == []
        console.assert_clean()
