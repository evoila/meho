# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The targets without nodes on ``/ui/topology/estate``, in a real browser.

The estate here has 106 targets: 26 with nodes and links between them, and 80
that MEHO knows no node of. The 80 stand in a tray above the map, so that the
map of the other 26 can be read. The rest of the page is tested in
``estate_browser.py``, which has the helpers.
"""

from __future__ import annotations

import re
import uuid
from itertools import combinations
from pathlib import Path
from typing import Any

import pytest
from playwright.sync_api import Browser, Page, expect

from meho_backplane.ui.routes.topology import estate as estate_route
from tests.browser import estate_browser as estate
from tests.browser import topology_browser as shared
from tests.browser._console import THEMES, Console, open_console
from tests.browser._contrast import page_text, too_low
from tests.fixtures import topology_estate_10k as fixture

base_url = shared.base_url
sessions = shared.sessions
browser = shared.browser
console = estate.console

_TENANT, _OTHER = shared._TENANT, shared._OTHER
_MAPPED, _EMPTY = 26, 80
_ON_THE_MAP = "#estate-canvas .estate-card"
_IN_THE_TRAY = "#estate-tray .estate-card"
_HOSTILE = estate._HOSTILE


def _add_target(built: fixture.Estate, name: str, product: str) -> uuid.UUID:
    target = built.make_id("target", name)
    built.targets.append(
        {
            "id": target,
            "tenant_id": built.tenant_id,
            "name": name,
            "product": product,
            "host": f"{name}.example.test",
        }
    )
    return target


def _build(tenant_id: uuid.UUID, mapped: int, empty: int, prefix: str = "") -> fixture.Estate:
    """*mapped* targets with nodes, each linked to an earlier one, and *empty* without any."""
    built = fixture.Estate(tenant_id)
    tops: list[uuid.UUID] = []
    for number in range(mapped):
        name = f"{prefix}mapped-{number:02}"
        target = _add_target(built, name, "vmware")
        top = built.add_node("target", name, target=target, scope="global")
        for machine in range(3):
            vm = built.add_node("vm", f"vm-{number:02}-{machine}", target=target)
            built.add_edge(vm, top, "belongs-to")
        if tops:
            built.add_edge(top, tops[number // 4], "runs-on")
        tops.append(top)
    for number in range(empty):
        _add_target(built, f"{prefix}empty-{number:02}", "harbor" if number % 8 else "vault")
    return built


@pytest.fixture(scope="module")
def estates() -> dict[uuid.UUID, fixture.Estate]:
    return {_TENANT: _build(_TENANT, _MAPPED, _EMPTY), _OTHER: _build(_OTHER, 1, 2, "other-")}


@pytest.fixture
def page(console: Console) -> Page:
    return estate._open_map(console)


def _tray(page: Page) -> Any:
    return page.locator("#estate-tray")


def _open_tray(page: Page) -> Any:
    page.get_by_role("button", name="80 targets without nodes are not on the map").click()
    return page.get_by_role("list", name="Targets without nodes")


def _show_all(page: Page) -> Any:
    return page.get_by_role("checkbox", name="Show targets without nodes on the map")


def _shown(page: Page) -> int:
    return page.locator(f"{_IN_THE_TRAY}:visible").count()


def _zoom(page: Page) -> float:
    return float(
        page.locator("#estate-canvas").evaluate("e => e.style.getPropertyValue('--estate-zoom')")
    )


def _assert_each_has_a_place(page: Page, count: int) -> None:
    cards = estate._boxes(page, _ON_THE_MAP)
    assert len(cards) == count
    placed = cards + estate._boxes(page, ".estate-link")
    crossing = [
        (one["name"], two["name"])
        for one, two in combinations(placed, 2)
        if estate._overlaps(one, two)
    ]
    assert not crossing


def _site(estates: dict[uuid.UUID, fixture.Estate], name: str) -> uuid.UUID:
    return estates[_TENANT].make_id("target", name)


def _give_a_node(tmp_path: Path, target: uuid.UUID) -> None:
    """Move one node to *target*, as if MEHO had found its first one."""
    estate._change(
        tmp_path, f"UPDATE graph_node SET target_id = '{target.hex}' WHERE name = 'vm-00-0'"
    )


def test_only_the_targets_with_nodes_are_on_the_map(page: Page) -> None:
    _assert_each_has_a_place(page, _MAPPED)
    assert page.locator("#estate-lines .estate-line").count() == _MAPPED - 1
    names = page.locator(f"{_ON_THE_MAP} h2").all_inner_texts()
    assert names == [f"mapped-{number:02}" for number in range(_MAPPED)]
    # The cards can be read, at the start and when the whole width fits.
    assert _zoom(page) >= 0.5
    page.get_by_role("button", name="Fit").click()
    assert _zoom(page) >= 0.5
    assert page.locator("#estate-canvas[data-compact]").count() == 0
    expect(estate._card(page, "mapped-00").get_by_text("Show what is inside")).to_be_visible()

    # The tray is closed, but it says how many there are. The totals count all.
    assert (_shown(page), page.locator(_IN_THE_TRAY).count()) == (0, _EMPTY)
    expect(page.locator("[data-test=estate-totals]")).to_contain_text(
        "106 targets, 104 nodes (104 assets)."
    )


def test_the_tray_lists_every_target_and_opens_its_details(page: Page) -> None:
    rows = _open_tray(page).get_by_role("listitem")
    expect(rows).to_have_count(_EMPTY)
    names = page.locator(f"{_IN_THE_TRAY} h2").all_inner_texts()
    assert names == [f"empty-{number:02}" for number in range(_EMPTY)]
    expect(rows.first).to_contain_text("vault")
    expect(rows.first).to_contain_text("Never read")

    # With the keyboard: the name of a card is a button here too.
    button = page.get_by_role("button", name="empty-41")
    button.focus()
    page.keyboard.press("Enter")
    drawer = estate._drawer(page)
    expect(drawer.get_by_role("heading")).to_have_text("empty-41")
    expect(drawer).to_contain_text("MEHO knows no nodes of this target")
    expect(drawer).to_contain_text("Never read.")
    marked = page.locator(f"{_IN_THE_TRAY}[data-picked][aria-current=true] h2")
    expect(marked).to_have_text("empty-41")
    page.keyboard.press("Escape")
    expect(button).to_be_focused()
    expect(marked).to_have_count(0)


def test_the_search_finds_by_name_and_product(page: Page) -> None:
    _open_tray(page)
    search = page.get_by_label("Search these targets")
    status = page.locator("#estate-tray-status")
    for text, count, words in (
        ("EMPTY-4", 10, "10 of 80 targets"),
        ("  vault ", 10, "10 of 80 targets"),
        ("mapped", 0, "No target here has this name or product."),
        (".*", 0, "No target here has this name or product."),
        ("   ", _EMPTY, ""),
    ):
        search.fill(text)
        expect(status).to_have_text(words)
        assert _shown(page) == count, text
    # A card that the search hides still comes to the map.
    search.fill("empty-07")
    _show_all(page).check()
    estate._settle(page)
    assert page.locator(f"{_ON_THE_MAP}:visible").count() == _MAPPED + _EMPTY


def test_the_person_can_put_all_targets_on_the_map_and_back(page: Page) -> None:
    places = estate._places(page)
    _show_all(page).check()
    estate._settle(page)
    _assert_each_has_a_place(page, _MAPPED + _EMPTY)
    names = page.locator(f"{_ON_THE_MAP} h2").all_inner_texts()
    assert names == sorted(names)
    assert page.locator(_IN_THE_TRAY).count() == 0
    expect(page.locator("#estate-tray-toggle")).to_be_hidden()
    expect(page.locator("[data-test=estate-totals]")).to_contain_text("106 targets,")

    _show_all(page).uncheck()
    estate._settle(page)
    _assert_each_has_a_place(page, _MAPPED)
    assert page.locator(_IN_THE_TRAY).count() == _EMPTY
    now = estate._places(page)
    assert {name: now[name] for name in now if name.split("/")[0] in _groups(page)} == {
        name: places[name] for name in places if name.split("/")[0] in _groups(page)
    }


def _groups(page: Page) -> list[str]:
    ids: list[str] = page.eval_on_selector_all(_ON_THE_MAP, "all => all.map(e => e.dataset.group)")
    return ids


def test_the_address_of_a_target_in_the_tray_opens_the_tray(
    console: Console, estates: dict[uuid.UUID, fixture.Estate]
) -> None:
    page = estate._open_with(console, f"selected={_site(estates, 'empty-63')}")
    expect(estate._drawer(page)).to_contain_text("MEHO knows no nodes of this target")
    card = page.locator(f"{_IN_THE_TRAY}[data-picked]")
    expect(card).to_contain_text("empty-63")
    expect(card).to_be_in_viewport()
    expect(card.get_by_role("button")).to_be_focused()


def test_a_target_that_lost_its_nodes_is_on_the_map_with_the_changes(
    console: Console, estates: dict[uuid.UUID, fixture.Estate], tmp_path: Path
) -> None:
    """The person asks what changed, so the tray must not hide the answer."""
    target = _site(estates, "empty-05")
    estate._record(tmp_path, "removed", {"name": "gone-vm", "target_id": str(target)})
    page = estate._open_changes(console)
    expect(page.locator(_ON_THE_MAP)).to_have_count(_MAPPED + 1)
    card = page.locator(_ON_THE_MAP).filter(has_text="empty-05")
    estate._show_removed(page, card)
    expect(card.locator(".estate-node--removed")).to_contain_text("gone-vm")
    expect(page.locator("#estate-tray-toggle")).to_have_text(
        "79 targets without nodes are not on the map"
    )
    page.get_by_label("Changes", exact=True).select_option("")
    expect(page.locator(_ON_THE_MAP)).to_have_count(_MAPPED)
    estate._settle(page)
    _assert_each_has_a_place(page, _MAPPED)
    # The day line of the card says it in the tray too.
    _open_tray(page)
    expect(page.locator(_IN_THE_TRAY).filter(has_text="empty-05")).to_contain_text("1 gone in 24 h")


def test_changes_that_cannot_be_read_leave_the_tray_as_it_is(console: Console) -> None:
    console.page.route(
        "**/ui/topology/api/drift?**", lambda route: route.fulfill(status=503, json={})
    )
    page = estate._open_changes(console, state="failed")
    assert page.locator(_ON_THE_MAP).count() == _MAPPED
    _open_tray(page)
    expect(page.locator(_IN_THE_TRAY).first).to_contain_text("Changes not known")
    assert console.problems and all("HTTP 503" in problem for problem in console.problems)
    console.problems.clear()


def test_an_estate_without_any_node_stays_on_the_map(console: Console, tmp_path: Path) -> None:
    estate._change(tmp_path, "UPDATE graph_node SET last_seen = NULL")
    page = estate._open_map(console)
    _assert_each_has_a_place(page, _MAPPED + _EMPTY)
    expect(_tray(page)).to_be_hidden()


def test_an_estate_without_empty_targets_has_no_tray(console: Console, tmp_path: Path) -> None:
    estate._change(
        tmp_path, "UPDATE targets SET deleted_at = '2026-12-01 00:00:00' WHERE name LIKE 'empty-%'"
    )
    page = estate._open_map(console)
    assert page.locator(_ON_THE_MAP).count() == _MAPPED
    expect(_tray(page)).to_be_hidden()


def test_another_tenant_sees_only_its_own_targets_in_the_tray(
    browser: Browser, base_url: str, sessions: dict[uuid.UUID, uuid.UUID]
) -> None:
    with open_console(browser, base_url, sessions[_OTHER]) as other:
        page = estate._open_map(other)
        assert page.locator(f"{_ON_THE_MAP} h2").all_inner_texts() == ["other-mapped-00"]
        page.get_by_role("button", name="2 targets without nodes are not on the map").click()
        names = page.locator(f"{_IN_THE_TRAY} h2").all_inner_texts()
        assert names == ["other-empty-00", "other-empty-01"]
        assert ">empty-" not in page.content()
        other.assert_clean()


def test_a_name_with_code_in_it_is_only_text_in_the_tray(
    console: Console, estates: dict[uuid.UUID, fixture.Estate], tmp_path: Path
) -> None:
    quoted = _HOSTILE.replace("'", "''")
    target = _site(estates, "empty-00")
    estate._change(tmp_path, f"UPDATE targets SET name = '{quoted}' WHERE id = '{target.hex}'")
    page = estate._open_map(console)
    _open_tray(page)
    page.get_by_label("Search these targets").fill("onerror")
    assert _shown(page) == 1
    page.locator(f"{_IN_THE_TRAY}:visible h2 button").click()
    expect(estate._drawer(page).get_by_role("heading")).to_have_text(_HOSTILE)
    assert page.locator("#estate-tray :is(img, script)").count() == 0
    assert page.evaluate("window.__ran") is None


def test_the_tray_works_without_a_layout(console: Console) -> None:
    console.page.route("**/elk-worker.min.js", lambda route: route.abort())
    page = estate._open_map(console, "failed")
    assert page.locator(f"{_ON_THE_MAP}:visible").count() == _MAPPED
    _open_tray(page)
    assert _shown(page) == _EMPTY
    _show_all(page).check()
    assert page.locator(f"{_ON_THE_MAP}:visible").count() == _MAPPED + _EMPTY


def test_a_focused_view_hides_the_tray(page: Page) -> None:
    page.get_by_role("button", name="Only unhealthy").click()
    expect(page.locator("#estate-focus")).to_be_visible()
    expect(_tray(page)).to_be_hidden()
    page.get_by_role("button", name="Back to estate map").click()
    expect(_tray(page)).to_be_visible()


def test_applying_changes_keeps_the_choice_and_moves_a_target_that_got_nodes(
    console: Console,
    monkeypatch: pytest.MonkeyPatch,
    estates: dict[uuid.UUID, fixture.Estate],
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(estate_route, "_CHECK_SECONDS", 1)
    page = estate._open_map(console)
    _give_a_node(tmp_path, _site(estates, "empty-11"))
    apply = page.get_by_role("button", name="Apply changes")
    expect(apply).to_be_visible()
    assert page.locator(_ON_THE_MAP).count() == _MAPPED  # the person decides when
    _show_all(page).check()
    estate._settle(page)
    with page.expect_event("load"):
        apply.click()
    page.wait_for_selector("#estate-canvas[data-layout=done]")
    expect(_show_all(page)).to_be_checked()
    assert page.locator(_ON_THE_MAP).count() == _MAPPED + _EMPTY
    _show_all(page).uncheck()
    estate._settle(page)
    names = page.locator(f"{_ON_THE_MAP} h2").all_inner_texts()
    assert names == ["empty-11", *(f"mapped-{number:02}" for number in range(_MAPPED))]


def test_the_picture_says_that_targets_are_missing(page: Page) -> None:
    text = estate._export(page).text
    assert "26 targets and 0 nodes in open cards." in text
    assert "80 targets without nodes are not in this picture." in text
    assert "empty-" not in text
    _show_all(page).check()
    estate._settle(page)
    text = estate._export(page).text
    assert "106 targets and 0 nodes in open cards." in text
    assert "not in this picture" not in text and "empty-79" in text


@pytest.mark.parametrize("theme", THEMES)
def test_the_tray_is_readable_in_every_theme(
    browser: Browser, base_url: str, sessions: dict[uuid.UUID, uuid.UUID], theme: str
) -> None:
    with open_console(browser, base_url, sessions[_TENANT], theme) as opened:
        page = estate._open_map(opened)
        assert page.locator("html").get_attribute("data-theme") == THEMES[theme][1]
        _open_tray(page)
        page.get_by_label("Search these targets").fill("empty-1")
        page.get_by_role("button", name="empty-12").click()
        texts = page_text(page)
        shown = {re.sub(r"\s+", " ", measured.text) for measured in texts}
        assert {"empty-10", "empty-19", "10 of 80 targets"} <= shown
        assert not too_low(texts)
        opened.assert_clean()
