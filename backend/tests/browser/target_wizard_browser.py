# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The "Add target" wizard in a real browser: the three steps, and how they look.

The app is the production app with the made-up tenants of ``pickers_browser``, a
made-up product, and a stand-in for the answers of Vault. Who may use the wizard
and what the server refuses is tested in ``tests/test_ui_target_wizard.py``.

``MEHO_UI_SNAPSHOT_DIR`` names a directory for a picture of each step.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
from playwright.sync_api import Browser, Locator, Page, expect

from meho_backplane.connectors.registry import register_connector_v2
from meho_backplane.connectors.schemas import FingerprintResult
from meho_backplane.connectors.target_form import CredentialField, CredentialWay, TargetField
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.ui.routes.connectors import (
    connection_check,
    credential,
    secret_folder,
    target_wizard,
)
from meho_backplane.ui.routes.vault import routes as vault_routes
from tests.browser._console import Console, open_console
from tests.browser._contrast import page_text, too_low
from tests.browser.pickers_browser import _TENANT, console_of  # noqa: F401  (a fixture)
from tests.test_ui_connectors_test_connection import _PING, _op_row, _WithTestRead

_NEW = "/ui/connectors/target-form/new"
_ROOT = f"tenants/{_TENANT}"
_SECRET = "made-up-password-77c0"
_VIEWPORTS = {"laptop": (1280, 800), "desktop": (1440, 900)}
_LONG = "backup-account-of-the-second-storage-array-in-the-frankfurt-data-centre-read-only"
_FOLDERS: dict[str, list[str]] = {
    _ROOT: [
        "every-host/",
        "network/",
        "storage/",
        *(f"vcenter-{site}-login" for site in ("frankfurt", "sarajevo", "vienna", "zurich")),
        *(f"esx-{n:02}-root" for n in range(1, 13)),
    ],
    f"{_ROOT}/storage": [_LONG, "array-01"],
    f"{_ROOT}/network": [],
    # More than the page shows, so it must say that names are missing.
    f"{_ROOT}/every-host": [
        *(f"rack-{n:02}/" for n in range(1, 41)),
        *(f"esx-{n:04}-root" for n in range(1, 1161)),
    ],
}
#: What Vault answers instead of a list, and the text that the page shows.
_FAULTS: dict[str, tuple[dict[str, Any], str]] = {
    "error": (
        {
            "status": "error",
            "error": "The secret store did not answer.",
            "extras": {"error_code": "connector_error"},
        },
        "The secret store did not answer.",
    ),
    "denied": (
        {"status": "denied", "error": "A policy rule refuses this read.", "extras": {}},
        "A policy rule refuses this read.",
    ),
    "tenant-scope": (
        {"status": "error", "extras": {"exception_class": "VaultTenantScopeError"}},
        "Outside your tenant scope",
    ),
    "approval": ({"status": "awaiting_approval", "extras": {}}, "waits for approval"),
    "unreadable": ({"status": "ok", "result": None}, "could not read the whole answer"),
}


class _StorageArray(_WithTestRead):
    """A made-up product with settings and a login of its own."""

    default_port = 8443
    summary = "A storage array with a REST API."
    target_fields = (
        TargetField("site", "Site", help="The site name on the array.", required=True),
        TargetField("mode", "Mode", kind="choice", choices=("active", "standby")),
    )
    credential_ways = (
        CredentialWay(
            key="password",
            label="User and password",
            fields=(
                CredentialField(name="username", label="User", hidden=False),
                CredentialField(name="password", label="Password"),
            ),
        ),
    )
    answers = True

    async def fingerprint(self, target: Any, operator: Any = None) -> FingerprintResult:
        if not self.answers:
            raise ConnectionError(_SECRET)
        return await super().fingerprint(target, operator)


#: One answer for every list, while a test looks at a fault.
_answer_instead: list[dict[str, Any]] = []


async def _vault(operator: Any, arguments: dict[str, Any], **_: Any) -> dict[str, Any]:
    path = arguments["params"]["path"]
    if arguments["op_id"] == "vault.kv.list":
        if _answer_instead:
            return _answer_instead[0]
        if path not in _FOLDERS:
            return {"status": "error", "error": "The secret store did not answer.", "extras": {}}
        return {"status": "ok", "result": {"keys": _FOLDERS[path]}}
    if path == f"{_ROOT}/array-later":  # nothing is stored there yet
        return {"status": "error", "extras": {"exception_class": "InvalidPath"}}
    version = {"created_time": "2026-12-01T10:00:00Z", "deletion_time": "", "destroyed": False}
    return {"status": "ok", "result": {"current_version": 3, "versions": {"3": version}}}


async def _vault_id(operator: Any) -> str:
    return "vault-1.x"


@pytest.fixture
def signed_in(
    console_of: tuple[Browser, str, uuid.UUID],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Browser, str, uuid.UUID]:
    # As the shipped connectors do: one entry for a target whose version is not known yet.
    register_connector_v2(product="tcprod", version="", impl_id="", cls=_StorageArray)
    register_connector_v2(product="tcprod", version="3", impl_id="tcprod-rest", cls=_StorageArray)
    monkeypatch.setattr(_StorageArray, "answers", True)
    monkeypatch.setattr(vault_routes, "call_operation", _vault)
    for module in (secret_folder, connection_check, credential):
        monkeypatch.setattr(module, "_vault_connector_id", _vault_id)

    async def save() -> None:
        async with get_sessionmaker()() as session, session.begin():
            session.add(_op_row(_PING))

    # The browser has an event loop in this thread already.
    with ThreadPoolExecutor(1) as other_thread:
        other_thread.submit(asyncio.run, save()).result()
    return console_of


@pytest.fixture
def console(signed_in: tuple[Browser, str, uuid.UUID]) -> Iterator[Console]:
    with open_console(*signed_in) as opened:
        opened.page.set_viewport_size({"width": 1280, "height": 800})
        yield opened
        assert _SECRET not in opened.page.content()
        opened.assert_clean()


def _step(page: Page) -> Locator:
    return page.locator("[data-wizard-mark][aria-current=step]")


def _fill_system(page: Page, name: str) -> None:
    page.get_by_label("Product").select_option("tcprod")
    page.get_by_label("Site").fill("Frankfurt")
    page.get_by_label("Name", exact=False).first.fill(name)
    page.get_by_label("Host").fill("array.example.test")


def _to_login(page: Page, name: str = "array-01") -> None:
    _fill_system(page, name)
    page.get_by_role("button", name="Next: login").click()
    expect(_step(page)).to_contain_text("Login")


def _state(page: Page) -> Locator:
    return page.locator("[data-step-state]")


def test_a_person_picks_a_secret_and_the_test_runs_by_itself(console: Console) -> None:
    page = console.page
    console.open("/ui/connectors")
    page.get_by_role("link", name="Add target").click()
    expect(_step(page)).to_contain_text("System")

    # The browser stops at the first empty field that is needed.
    page.get_by_role("button", name="Next: login").click()
    expect(page.get_by_label("Product")).to_be_focused()
    expect(_step(page)).to_contain_text("System")
    _fill_system(page, "array-01")
    expect(page.get_by_label("Port")).to_have_value("8443")
    page.get_by_label("Host").press("Enter")  # goes on, it does not send the form
    expect(_step(page)).to_contain_text("Login")

    page.get_by_label("Pick it from Vault").check()
    rows = page.locator("[data-secret-name]")
    expect(rows).to_have_count(19)
    find = page.get_by_label("Find in this folder")
    find.fill("VIENNA")
    expect(rows.filter(visible=True)).to_have_text(["vcenter-vienna-login"])
    find.press("Enter")
    expect(_step(page)).to_contain_text("Login")
    find.fill("")
    page.get_by_role("button", name="storage/").click()
    page.get_by_role("radio", name="array-01").check()

    # Back and forth keeps what the person entered.
    page.get_by_role("button", name="Back").click()
    expect(page.get_by_label("Host")).to_have_value("array.example.test")
    page.get_by_role("button", name="Next: login").click()
    expect(page.get_by_role("radio", name="array-01")).to_be_checked()

    page.get_by_role("button", name="Add target and test it").click()
    expect(page.get_by_role("heading", name="array-01 is added")).to_be_focused()
    expect(_step(page)).to_contain_text("Test")
    expect(_state(page)).to_have_count(3)
    assert [s.get_attribute("data-step-state") for s in _state(page).all()] == ["ok"] * 3
    expect(page.locator("[data-credential-path]")).to_have_text(f"secret/{_ROOT}/storage/array-01")
    assert page.url.endswith("/ui/connectors/target/array-01")

    page.reload()  # the page of the target, and no second test
    expect(page.get_by_role("heading", name="array-01", exact=True)).to_be_visible()
    expect(_state(page)).to_have_count(0)


def test_a_login_for_later_is_entered_in_the_last_step(console: Console) -> None:
    page = console.page
    console.open(_NEW)
    _to_login(page, "array-later")
    page.get_by_role("button", name="Add target", exact=True).click()
    expect(page.get_by_text("No credential is stored yet.")).to_be_visible()
    expect(page.locator("#credential-card").get_by_label("Password")).to_be_visible()
    expect(_state(page)).to_have_count(0)
    page.get_by_role("button", name="Test connection of array-later").click()
    expect(_state(page).first).to_have_attribute("data-step-state", "failed")


def test_a_refused_name_comes_back_to_its_step(console: Console) -> None:
    page = console.page
    console.open(_NEW)
    _to_login(page, "vcenter-core-vienna-01")  # taken
    page.get_by_label("Pick it from Vault").check()
    page.get_by_role("radio", name="esx-07-root").check()
    page.get_by_role("button", name="Add target and test it").click()
    expect(page.get_by_text("already has a target with this name")).to_be_visible()
    expect(_step(page)).to_contain_text("System")
    field = page.locator("[name=name]")
    expect(field).to_be_focused()
    field.fill("array-02")
    page.get_by_role("button", name="Next: login").click()
    expect(page.get_by_role("radio", name="esx-07-root")).to_be_checked()
    page.get_by_role("button", name="Add target and test it").click()
    expect(page.get_by_role("heading", name="array-02 is added")).to_be_visible()
    expect(_state(page)).to_have_count(3)
    assert console.problems == [f"HTTP 422: {console.base_url}{_NEW}"]
    console.problems.clear()


def test_vault_that_does_not_answer_shows_no_empty_list(
    console: Console, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = console.page
    console.open(_NEW)
    _to_login(page)
    with monkeypatch.context() as broken:
        broken.delitem(_FOLDERS, _ROOT)
        page.get_by_label("Pick it from Vault").check()
        expect(page.get_by_text("The secret store did not answer.")).to_be_visible()
    page.get_by_role("button", name="Try again").click()
    expect(page.locator("[data-secret-name]")).to_have_count(19)


def test_a_folder_with_too_many_names_says_so_and_scrolls_inside(console: Console) -> None:
    page = console.page
    console.open(_NEW)
    _to_login(page)
    page.get_by_label("Pick it from Vault").check()
    page.get_by_role("button", name="every-host/").click()
    rows = page.locator("[data-secret-name]")
    expect(rows).to_have_count(secret_folder.MAX_NAMES)
    expect(page.get_by_text("more names than MEHO shows here (1000)")).to_be_visible()
    box = page.get_by_role("list", name="Secrets").bounding_box()
    assert box is not None and box["height"] <= 180
    # The list scrolls, not the page: the button stays in the window.
    expect(page.get_by_role("button", name="Add target and test it")).to_be_in_viewport(ratio=1)
    page.get_by_label("Find in this folder").fill("esx-0777")
    expect(rows.filter(visible=True)).to_have_text(["esx-0777-root"])
    page.get_by_role("radio", name="esx-0777-root").check()
    page.get_by_role("button", name="Add target and test it").click()
    expect(page.locator("[data-credential-path]")).to_have_text(
        f"secret/{_ROOT}/every-host/esx-0777-root"
    )


def test_a_host_that_meho_may_not_reach_says_why(console: Console) -> None:
    page = console.page
    console.open(_NEW)
    _fill_system(page, "array-01")
    page.get_by_label("Host").fill("169.254.169.254")
    page.get_by_role("button", name="Next: login").click()
    page.get_by_role("button", name="Add target", exact=True).click()
    expect(page.locator("[data-error-for=host]")).to_contain_text("not a public address")
    expect(_step(page)).to_contain_text("System")
    expect(page.locator("[name=host]")).to_be_focused()
    assert console.problems == [f"HTTP 422: {console.base_url}{_NEW}"]
    console.problems.clear()


def test_a_refusal_without_a_field_is_in_view_on_both_steps(
    console: Console, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = console.page
    console.open(_NEW)
    _to_login(page)
    with monkeypatch.context() as broken:
        broken.setattr(target_wizard, "_create_body", Mock(side_effect=ValueError(_SECRET)))
        page.get_by_role("button", name="Add target", exact=True).click()
        problem = page.locator("[data-error-for=_form]")
        expect(problem).to_be_focused()
    expect(problem).to_be_in_viewport()
    expect(problem).to_contain_text("The target was not added")
    page.get_by_role("button", name="Next: login").click()
    expect(problem).to_be_visible()
    page.get_by_role("button", name="Add target", exact=True).click()
    expect(page.get_by_role("heading", name="array-01 is added")).to_be_visible()
    console.problems.clear()


def _picture(page: Page, name: str) -> None:
    """Take the picture, then check that nothing is cut off, too wide or faint."""
    directory = os.environ.get("MEHO_UI_SNAPSHOT_DIR")
    if directory:
        page.screenshot(path=Path(directory) / f"wizard-{name}.png", animations="disabled")
    wide = page.evaluate(
        "() => document.documentElement.scrollWidth - document.documentElement.clientWidth"
    )
    assert wide <= 0, f"{name}: the page is {wide}px too wide"
    cut = page.locator("main").evaluate(
        """box => [...box.querySelectorAll("a, button, input, select, span, p, code")]
             .filter(e => e.checkVisibility() && e.getBoundingClientRect().width > 0)
             .filter(e => e.getBoundingClientRect().right > box.getBoundingClientRect().right + 1)
             .map(e => e.outerHTML.slice(0, 120))"""
    )
    assert not cut, f"{name}: {cut}"


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("size", _VIEWPORTS)
def test_every_step_is_whole_and_easy_to_read(
    signed_in: tuple[Browser, str, uuid.UUID],
    monkeypatch: pytest.MonkeyPatch,
    theme: str,
    size: str,
) -> None:
    width, height = _VIEWPORTS[size]
    with open_console(*signed_in, theme=theme) as console:
        page = console.page

        def look(name: str) -> None:
            page.set_viewport_size({"width": width, "height": height})
            _picture(page, f"{name}-{size}-{theme}")
            assert not too_low(page_text(page)), name
            page.set_viewport_size({"width": width, "height": height})

        page.set_viewport_size({"width": width, "height": height})
        console.open("/ui/connectors")
        look("0-targets")
        console.open("/ui/runners")
        look_tabs = page.get_by_role("navigation", name="Infrastructure")
        expect(look_tabs.get_by_role("link")).to_have_text(
            ["Targets", "Topology", "Connectors", "Runners", "Pairing"]
        )
        console.open(_NEW)
        _fill_system(page, "array-01")
        look("1-system")
        page.get_by_role("button", name="Next: login").click()
        look("2-login-later")
        page.get_by_label("Pick it from Vault").check()
        expect(page.locator("[data-secret-name]")).to_have_count(19)
        page.get_by_role("radio", name="esx-02-root").check()
        look("2-login-vault")
        page.get_by_role("button", name="storage/").click()
        page.get_by_role("radio", name=_LONG).check()
        look("2-login-vault-long-name")
        page.get_by_role("button", name="Your tenant's folder").click()
        page.get_by_role("button", name="every-host/").click()
        expect(page.locator("[data-secret-name]")).to_have_count(secret_folder.MAX_NAMES)
        page.locator("[data-secret-name]").nth(48).get_by_role("radio").check()
        look("2-login-vault-dense")
        for fault, (answer, text) in _FAULTS.items():
            with monkeypatch.context() as broken:
                broken.setitem(globals(), "_answer_instead", [answer])
                page.get_by_role("button", name="Your tenant's folder").click()
                expect(page.locator("[data-secrets-state=error]")).to_contain_text(text)
                look(f"2-login-vault-{fault}")
        page.get_by_role("button", name="Try again").click()
        page.get_by_role("button", name="storage/").click()
        page.get_by_role("radio", name=_LONG).check()
        page.get_by_label("Type its path").check()
        look("2-login-typed")
        page.get_by_label("Pick it from Vault").check()

        monkeypatch.setattr(_StorageArray, "answers", False)
        page.get_by_role("button", name="Add target and test it").click()
        expect(_state(page)).to_have_count(3)
        expect(page.locator("[data-credential-path]")).to_be_visible()
        look("3-test-failed")
        monkeypatch.setattr(_StorageArray, "answers", True)
        page.get_by_role("button", name="Test connection of array-01").click()
        expect(page.locator("[data-step-state=ok]")).to_have_count(3)
        look("3-test-ok")

        console.open(_NEW)
        _to_login(page)
        page.get_by_role("button", name="Add target", exact=True).click()
        expect(page.get_by_text("already has a target with this name")).to_be_visible()
        look("4-refused")
        page.locator("[name=name]").fill("array-02")
        page.get_by_label("Host").fill("169.254.169.254")
        page.get_by_role("button", name="Next: login").click()
        page.get_by_role("button", name="Add target", exact=True).click()
        expect(page.locator("[data-error-for=host]")).to_be_visible()
        look("4-refused-host")
        page.get_by_label("Host").fill("array.example.test")
        page.get_by_role("button", name="Next: login").click()
        with monkeypatch.context() as broken:
            broken.setattr(target_wizard, "_create_body", Mock(side_effect=ValueError(_SECRET)))
            page.get_by_role("button", name="Add target", exact=True).click()
            expect(page.locator("[data-error-for=_form]")).to_be_visible()
        look("4-refused-without-a-field")
        console.problems.clear()
        page.locator("[name=name]").fill("array-later")
        page.get_by_role("button", name="Next: login").click()
        page.get_by_role("button", name="Add target", exact=True).click()
        expect(page.get_by_text("No credential is stored yet.")).to_be_visible()
        look("5-login-in-the-last-step")
        console.assert_clean()
