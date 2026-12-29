# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The command palette (Cmd+K / Ctrl+K) in a real browser, on the production app.

Who finds what is tested in ``test_ui_palette.py``. Here: the keys open it on
any page, the keyboard alone finds and opens a record, a list never stands for
another text than the one in the field, a failure is said, a name is never run
as code, and it can be read in both themes on both window sizes.

``MEHO_UI_SNAPSHOT_DIR=<folder>`` keeps the pictures of the looks test.
All records are made up.
"""

from __future__ import annotations

import asyncio
import os
import re
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from playwright.sync_api import Browser, Locator, Page, Route, expect

from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AgentDefinition, ApprovalRequest, RunbookTemplate, Target
from tests.browser import console_roles_browser as shared
from tests.browser._console import Console, open_console
from tests.browser._contrast import page_text, too_low

base_url = shared.base_url
people = shared.people
browser = shared.browser

_TENANT, _OTHER = shared._TENANT, shared._OTHER
_HOSTILE = '<img src=x onerror="window.__ran=1"><script>window.__ran=1</script>'
_LONG = "a-very-long-name-" * 9
_PRODUCTS = ("vcenter", "nsx", "sddc-manager", "kubernetes", "vault")


def _dense() -> list[object]:
    """More records than one list shows, with short, long and hostile names."""
    now = datetime.now(UTC)
    targets = [
        Target(
            tenant_id=_TENANT,
            name=f"prod-{_PRODUCTS[n % 5]}-{n:02}",
            product=_PRODUCTS[n % 5],
            host=f"prod-{_PRODUCTS[n % 5]}-{n:02}.site-a.example",
        )
        for n in range(30)
    ]
    odd = [
        Target(tenant_id=_TENANT, name=name, product="vault", host="odd.example")
        for name in (f"prod-{_LONG}", f"odd-{_HOSTILE}")
    ]
    approvals = [
        ApprovalRequest(
            tenant_id=_TENANT,
            principal_sub="made-up-requester",
            op_id=op_id,
            connector_id="vcenter-9.x",
            work_ref="gh:example/changes#1204",
            params_hash="0" * 64,
            params={},
            proposed_effect={"op_id": op_id, "connector_id": "vcenter-9.x"},
            created_at=now - timedelta(minutes=n),
        )
        for n, op_id in enumerate(("prod.vm.power_off", f"prod.{_LONG}", *["prod.vm.move"] * 7))
    ]
    agents = [
        AgentDefinition(
            tenant_id=_TENANT,
            name=f"prod-{name}",
            identity_ref="made-up",
            model_tier="standard",
            system_prompt="Made up.",
            turn_budget=5,
            created_by_sub="made-up-admin",
        )
        for name in ("incident-triage", "capacity-report")
    ]
    runbooks = [
        RunbookTemplate(
            tenant_id=_TENANT,
            slug=f"prod-{slug}",
            version=1,
            title=title,
            description="Made up.",
            status="published",
            created_by="made-up-admin",
            edited_by="made-up-admin",
            steps=[],
        )
        for slug, title in (("patch-host", "Patch a host"), ("rotate-key", "Rotate a key"))
    ]
    return [*targets, *odd, *approvals, *agents, *runbooks]


async def _save(rows: list[object]) -> None:
    async with get_sessionmaker()() as session, session.begin():
        session.add_all(rows)


@pytest.fixture(autouse=True)
def _records(base_url: str) -> None:
    # Autouse, so before ``browser``: ``asyncio.run`` refuses to start next to Playwright.
    asyncio.run(_save(_dense()))


@pytest.fixture
def console(browser: Browser, base_url: str, people: shared.People) -> Iterator[Console]:
    with open_console(browser, base_url, people[_TENANT, shared.OPERATOR].session_id) as opened:
        yield opened
        opened.assert_clean()


def _field(page: Page) -> Locator:
    return page.get_by_role("combobox", name="Find a page, target, approval, agent or runbook")


def _open(page: Page) -> None:
    page.keyboard.press("ControlOrMeta+k")
    expect(_field(page)).to_be_focused()
    # The first list is there: it always ends with the pages.
    expect(page.locator("#meho-palette-list")).to_contain_text("Account")


def _chosen(page: Page) -> str:
    """The link that Enter opens; it is the one the field tells a screen reader about."""
    row = page.locator('#meho-palette-list [aria-selected="true"]')
    expect(row).to_have_count(1)
    assert _field(page).get_attribute("aria-activedescendant") == row.get_attribute("id")
    href = row.get_attribute("href")
    assert href is not None
    return href


def test_the_keyboard_alone_opens_finds_and_goes(console: Console) -> None:
    page = console.page
    console.open("/ui/account")
    _open(page)
    # The first list: what waits for a decision, then the pages.
    assert _chosen(page).startswith("/ui/approvals?open=")

    # Enter right after typing: the list for this text is not there yet.
    page.keyboard.type("amberwharf-target")
    with page.expect_navigation(url="**/ui/connectors/target/amberwharf-target"):
        page.keyboard.press("Enter")

    _open(page)
    page.keyboard.type("prod")
    expect(page.locator("#meho-palette-list")).to_contain_text("6 of 31 shown")
    first = _chosen(page)
    page.keyboard.press("ArrowDown")
    second = _chosen(page)
    assert second != first
    page.keyboard.press("ArrowUp")
    page.keyboard.press("ArrowUp")  # from the first to the last
    assert _chosen(page) == "/ui/runbooks/prod-rotate-key"
    page.keyboard.press("ArrowDown")
    assert _chosen(page) == first
    page.keyboard.press("ArrowDown")
    with page.expect_navigation(url=f"**{second}"):
        page.keyboard.press("Enter")


def test_an_approval_opens_in_its_window(console: Console) -> None:
    page = console.page
    console.open("/ui/")
    _open(page)
    page.keyboard.type("power_off")
    with page.expect_navigation(url="**/ui/approvals?open=*"):
        page.keyboard.press("Enter")
    window = page.locator("dialog[open]")
    expect(window).to_contain_text("prod.vm.power_off")
    # It opens over a window too, and Escape closes the upper one only.
    _open(page)
    page.keyboard.press("Escape")
    expect(page.locator("#meho-palette")).not_to_be_visible()
    expect(window).to_be_visible()


def test_the_button_the_keys_and_escape_open_and_close_it(console: Console) -> None:
    page = console.page
    dialog = page.locator("#meho-palette")
    console.open("/ui/connectors")
    page.get_by_role("button", name="Search", exact=True).click()
    expect(_field(page)).to_be_focused()
    page.keyboard.type("prod")
    expect(page.locator("#meho-palette-list")).to_contain_text("6 of 31 shown")
    page.keyboard.press("ControlOrMeta+k")
    expect(dialog).not_to_be_visible()
    _open(page)
    expect(_field(page)).to_have_value("")  # it starts again
    page.keyboard.press("Escape")
    expect(dialog).not_to_be_visible()
    for keys in ("k", "Control+Shift+k", "Control+Alt+k"):
        page.keyboard.press(keys)
        expect(dialog).not_to_be_visible()


def test_a_click_beside_the_dialog_closes_it(console: Console) -> None:
    page = console.page
    console.open("/ui/account")
    _open(page)
    page.mouse.click(8, 400)
    expect(page.locator("#meho-palette")).to_be_hidden()
    assert page.url.endswith("/ui/account")


def test_a_mac_uses_the_command_key_and_leaves_ctrl_k_alone(console: Console) -> None:
    page = console.page
    page.add_init_script(
        "Object.defineProperty(Navigator.prototype, 'platform', {get: () => 'MacIntel'})"
    )
    console.open("/ui/")
    expect(page.locator("[data-palette-open] kbd")).to_have_text("⌘ K")
    page.keyboard.press("Control+k")
    expect(page.locator("#meho-palette")).not_to_be_visible()
    page.keyboard.press("Meta+k")
    expect(_field(page)).to_be_focused()


def test_a_late_answer_to_an_older_text_is_never_opened(console: Console) -> None:
    page = console.page
    console.open("/ui/")
    _open(page)
    held: list[Route] = []
    page.route(re.compile(r"/ui/palette\?q=prod$"), held.append)
    page.keyboard.type("prod")
    page.wait_for_function("document.querySelector('#meho-palette-input').matches('.htmx-request')")
    page.keyboard.type("-incident")
    expect(page.locator("#meho-palette-status")).to_have_text("1 match")
    assert _chosen(page) == "/ui/agents/prod-incident-triage"
    assert len(held) == 1  # it was asked for, and given up


def test_a_failed_search_says_so_and_leaves_no_old_link(console: Console) -> None:
    page = console.page
    console.open("/ui/")
    _open(page)
    failing = re.compile(r"/ui/palette\?q=prod$")
    problem = page.locator("#meho-palette-problem")
    links = page.locator("#meho-palette-list a")
    for answer in (
        lambda route: route.fulfill(status=503, json={"detail": "palette_unavailable"}),
        lambda route: route.abort(),
    ):
        page.route(failing, answer)
        _field(page).fill("prod")
        page.keyboard.press("Enter")
        expect(problem).to_contain_text("The search did not work")
        expect(links).to_have_count(0)
        assert page.url.endswith("/ui/")
        page.unroute(failing)
        _field(page).fill("prod-incident")
        expect(problem).not_to_be_visible()
        expect(links).to_have_count(1)
    assert console.problems, "the 503 is the one error status of this test"
    assert all(line.startswith("HTTP 503: ") for line in console.problems)
    console.problems.clear()


def test_an_ended_session_shows_the_sign_in_message_not_a_dead_dialog(console: Console) -> None:
    page = console.page
    console.open("/ui/")
    _open(page)
    page.route("**/ui/palette?*", lambda r: r.fulfill(status=401, json={"detail": "gone"}))
    page.keyboard.type("prod")
    expect(page.locator("#meho-session-expired-banner")).to_be_visible()
    expect(page.locator("#meho-palette")).not_to_be_visible()
    assert all(line.startswith("HTTP 401: ") for line in console.problems)
    console.problems.clear()


def test_a_name_is_never_run_as_code(console: Console) -> None:
    page = console.page
    console.open("/ui/")
    _open(page)
    page.keyboard.type("onerror")
    links = page.locator("#meho-palette-list a")
    expect(links).to_have_count(1)
    expect(links).to_contain_text(_HOSTILE)
    _field(page).fill(_HOSTILE + " nothing")
    expect(page.locator("[data-palette-empty]")).to_contain_text(_HOSTILE)
    assert page.evaluate("window.__ran") is None
    assert page.locator("#meho-palette-list img, #meho-palette-list script").count() == 0


def test_a_reader_and_another_tenant_find_no_record(
    browser: Browser, base_url: str, people: shared.People
) -> None:
    for tenant, role in ((_TENANT, shared.READER), (_OTHER, shared.OPERATOR)):
        with open_console(browser, base_url, people[tenant, role].session_id) as opened:
            opened.open("/ui/")
            _open(opened.page)
            for text in ("prod", shared._WORD[_TENANT]):
                _field(opened.page).fill(text)
                expect(opened.page.locator("[data-palette-empty]")).to_contain_text(text)
            opened.assert_clean()


_OUTSIDE = """dialog => {
  const box = dialog.querySelector(".modal-box");
  const out = [];
  for (const e of [box, ...box.querySelectorAll("*")]) {
    const r = e.getBoundingClientRect(), b = box.getBoundingClientRect();
    if (!r.width || e.closest(".sr-only")) continue;
    if (r.left < b.left - 1 || r.right > b.right + 1) out.push(e.outerHTML.slice(0, 90));
  }
  const b = box.getBoundingClientRect();
  if (b.left < 0 || b.top < 0 || b.right > innerWidth || b.bottom > innerHeight) out.push("window");
  return out;
}"""

#: Waits for the dialog to be open. Only transitions end: an animation can go on for ever.
_STILL = """Promise.all(document.getAnimations()
  .filter(a => a instanceof CSSTransition).map(a => a.finished))"""


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("size", [(1280, 800), (1440, 900), (390, 844)], ids=str)
def test_it_fits_and_can_be_read(
    browser: Browser, base_url: str, people: shared.People, theme: str, size: tuple[int, int]
) -> None:
    pictures = os.environ.get("MEHO_UI_SNAPSHOT_DIR")
    session_id: uuid.UUID = people[_TENANT, shared.OPERATOR].session_id
    with open_console(browser, base_url, session_id, theme) as opened:
        page = opened.page
        page.set_viewport_size({"width": size[0], "height": size[1]})
        opened.open("/ui/connectors")
        page.wait_for_load_state("networkidle")
        # The top bar must not push the page wider than the window.
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        if pictures:
            page.screenshot(path=Path(pictures) / f"bar-{theme}-{size[0]}.png")
        _open(page)
        for name, text, status in (
            ("start", "", ""),
            ("found", "prod", "44 matches"),
            ("none", "nothing-like-this", "0 matches"),
        ):
            page.set_viewport_size({"width": size[0], "height": size[1]})
            _field(page).fill(text)
            expect(page.locator("#meho-palette-status")).to_have_text(status)
            page.evaluate(_STILL)
            assert page.locator("#meho-palette").evaluate(_OUTSIDE) == []
            if pictures:
                page.screenshot(path=Path(pictures) / f"{name}-{theme}-{size[0]}.png")
            shown = set(page.locator("#meho-palette .modal-box").inner_text().split("\n"))
            assert too_low([t for t in page_text(page) if t.text in shown]) == []
        opened.assert_clean()
