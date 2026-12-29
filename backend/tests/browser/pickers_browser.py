# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The search fields of the console forms in a real browser.

A field with ``data-picker`` (``templates/_picker.html``) offers targets,
operations, connectors, agents or agent principals. Here: the keyboard, the mouse,
what the form sends, a list that cannot be read, and the look of the open list in
both themes at 1280x800 and 1440x900. Who may see which record is tested in
``tests/test_ui_pickers.py``.

The app is the production app with two made-up tenants. ``MEHO_UI_SNAPSHOT_DIR``
names a directory for a picture of each form with its list open.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from urllib.parse import quote

import pytest
import respx
from cryptography.fernet import Fernet
from playwright.sync_api import Browser, Locator, Page, expect, sync_playwright

from meho_backplane.auth.jwt import clear_jwks_cache
from meho_backplane.auth.operator import TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import (
    AgentDefinition,
    AgentPrincipal,
    EndpointDescriptor,
    Target,
    Tenant,
)
from meho_backplane.main import app
from meho_backplane.settings import get_settings
from meho_backplane.ui.auth.flow import clear_discovery_cache
from meho_backplane.ui.auth.session_store import create_session, reset_fernet_cache_for_testing
from tests._oidc_jwt_helpers import (
    AUDIENCE,
    ISSUER,
    make_rsa_keypair,
    mint_token,
    mock_discovery_and_jwks,
    public_jwks,
)
from tests.browser._console import Console, open_console, serve_console
from tests.browser._contrast import page_text, too_low

_TENANT = uuid.UUID("11111111-1111-1111-1111-111111111111")
_OTHER = uuid.UUID("22222222-2222-2222-2222-222222222222")
_SECRET = "made-up-secret-1c7e"
_VIEWPORTS = {"laptop": (1280, 800), "desktop": (1440, 900)}
_THEMES = ("light", "dark")
_WAIT_MS = 10_000

_SITES = ("frankfurt", "vienna", "sarajevo", "zurich")
_PRODUCTS = (("vcenter-core", "vmware"), ("cluster-apps", "k8s"), ("vault-main", "vault"))
#: Names come from outside systems: this one must show as text.
_MARKUP = "<img src=x onerror=alert(1)>"
_LONG = "edge-gateway-with-a-very-long-name-that-does-not-fit-into-one-line-of-the-list-01"
_OPERATIONS = {
    "vault-kv": ("vault.kv.read", "vault.kv.list", "vault.kv.put", "vault.token.renew"),
    "vmware-rest": (
        "GET:/api/vcenter/vm/{vm}/guest/networking/interfaces/{nic}/addresses",
        "vmware.vm.power_on",
        "vmware.host.get",
    ),
}


def _target_id(name: str) -> uuid.UUID:
    return uuid.uuid5(_TENANT, name)


def _records() -> Iterator[object]:
    names = [
        (f"{role}-{site}-{n:02}", product)
        for site in _SITES
        for role, product in _PRODUCTS
        for n in range(1, 11)
    ]
    for name, product in [*names, (_MARKUP, "linux"), (_LONG, "fortios")]:
        yield Target(
            id=_target_id(name),
            tenant_id=_TENANT,
            name=name,
            product=product,
            host="target.example.test",
            secret_ref=f"kv/{_SECRET}",
        )
    yield Target(tenant_id=_OTHER, name="other-tenant", product="vault", host="other.example.test")
    for impl, operations in _OPERATIONS.items():
        for op_id in operations:
            yield EndpointDescriptor(
                tenant_id=None,
                product=impl.split("-")[0],
                version="1.x",
                impl_id=impl,
                op_id=op_id,
                source_kind="ingested",
                method="GET",
                path=f"/{op_id}",
                summary=f"Made up: what {op_id} does, in a sentence that is longer than a line",
                is_enabled=True,
            )
    for name in ("incident-triage", "backup-check", "certificate-watch"):
        yield AgentPrincipal(
            tenant_id=_TENANT,
            name=name,
            keycloak_client_id=f"agent:{name}",
            keycloak_internal_id="made-up",
            owner_sub="made-up-admin",
            created_by_sub="made-up-admin",
        )
        yield AgentDefinition(
            id=_target_id(name),
            tenant_id=_TENANT,
            name=name,
            identity_ref=f"agent:{name}",
            model_tier="standard",
            system_prompt="Made up.",
            turn_budget=5,
            created_by_sub="made-up-admin",
        )


async def _seed(token: str) -> uuid.UUID:
    async with get_sessionmaker()() as session, session.begin():
        session.add_all(
            [
                Tenant(id=_TENANT, slug="example", name="Example Tenant"),
                Tenant(id=_OTHER, slug="other", name="Other Tenant"),
            ]
        )
        await session.flush()
        session.add_all(_records())
        made = await create_session(
            session,
            operator_sub="made-up-admin",
            tenant_id=_TENANT,
            access_token=token,
            refresh_token="made-up-refresh-token",
            lifetime=timedelta(hours=1),
            tenant_admin=True,
        )
        return made.id


@pytest.fixture
def console_of(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[Browser, str, uuid.UUID]]:
    """The production app with the records, and an Admin who is signed in."""

    def reset() -> None:
        get_settings.cache_clear()
        reset_fernet_cache_for_testing()
        clear_discovery_cache()
        clear_jwks_cache()

    for name, value in {
        "KEYCLOAK_ISSUER_URL": ISSUER,
        "KEYCLOAK_AUDIENCE": AUDIENCE,
        "VAULT_ADDR": "https://vault.test",
        "UI_SESSION_ENCRYPTION_KEY": Fernet.generate_key().decode(),
        "UI_KEYCLOAK_CLIENT_ID": "meho-web",
        "UI_KEYCLOAK_CLIENT_SECRET": _SECRET,
    }.items():
        monkeypatch.setenv(name, value)
    reset()
    key = make_rsa_keypair("browser-pickers")
    token = mint_token(
        key,
        sub="made-up-admin",
        tenant_id=str(_TENANT),
        tenant_role=TenantRole.TENANT_ADMIN.value,
    )
    session_id = asyncio.run(_seed(token))
    with respx.mock(assert_all_called=False) as router, serve_console(app) as url:
        mock_discovery_and_jwks(router, public_jwks(key))
        monkeypatch.setenv("BACKPLANE_URL", url)
        get_settings.cache_clear()
        with sync_playwright() as playwright:
            chromium = playwright.chromium.launch()
            yield chromium, url, session_id
            chromium.close()
    reset()


@pytest.fixture
def console(console_of: tuple[Browser, str, uuid.UUID]) -> Iterator[Console]:
    with open_console(*console_of) as opened:
        opened.page.set_viewport_size({"width": 1280, "height": 800})
        yield opened
        assert _SECRET not in opened.page.content()
        opened.assert_clean()


def _open_grant_form(console: Console, kind: str = "agent") -> Locator:
    console.open("/ui/grants")
    console.page.get_by_role("button", name="Issue a permission grant").click()
    dialog = console.page.locator("#grants-create-modal")
    expect(dialog).to_be_visible()
    dialog.locator("[name=kind]").select_option(kind)
    return dialog


def _options(page: Page) -> Locator:
    return page.get_by_role("listbox").get_by_role("option")


def _status(page: Page) -> Locator:
    return page.locator(".picker-popup__status")


def test_the_keyboard_picks_and_escape_closes_the_list_only(console: Console) -> None:
    page = console.page
    dialog = _open_grant_form(console)
    field = dialog.get_by_role("combobox", name="Target scope")
    sent = dialog.locator("[name=target_scope]")
    expect(field).to_have_role("combobox")
    expect(field).to_have_attribute("aria-expanded", "false")

    field.focus()
    expect(page.locator(".picker-popup")).to_have_count(0)  # focus alone opens nothing
    field.press_sequentially("vienna vcenter")
    expect(_options(page)).to_have_count(10)
    expect(_status(page)).to_have_text("10 found.")
    expect(field).to_have_attribute("aria-expanded", "true")

    for key, marked in (("ArrowDown", 0), ("ArrowDown", 1), ("ArrowUp", 0), ("ArrowUp", 9)):
        field.press(key)
        row = _options(page).nth(marked)
        expect(row).to_have_attribute("aria-selected", "true")
        expect(field).to_have_attribute("aria-activedescendant", row.get_attribute("id") or "")
    expect(page.locator("[role=option][aria-selected=true]")).to_have_count(1)

    field.press("Escape")
    expect(page.locator(".picker-popup")).to_be_hidden()
    expect(dialog).to_be_visible()
    expect(field).to_have_value("vienna vcenter")

    field.press("ArrowDown")
    expect(_options(page)).to_have_count(10)
    field.press("ArrowDown")
    field.press("Enter")
    name = "vcenter-core-vienna-01"
    expect(field).to_have_value(name)
    expect(sent).to_have_value(str(_target_id(name)))
    expect(dialog.locator("[name=target_scope] + [data-picker-note]")).to_contain_text(
        f"vmware · {_target_id(name)}"
    )
    expect(field).to_be_focused()
    expect(page.locator(".picker-popup")).to_be_hidden()
    expect(dialog).to_be_visible()  # Enter picked, it did not send the form

    field.press("Escape")
    expect(dialog).to_be_hidden()


def test_the_mouse_picks_and_a_change_drops_the_picked_id(console: Console) -> None:
    page = console.page
    dialog = _open_grant_form(console)
    field = dialog.get_by_role("combobox", name="Target scope")
    sent = dialog.locator("[name=target_scope]")

    field.click()
    expect(_status(page)).to_have_text("The first 50. Type more to find fewer.")
    expect(_options(page)).to_have_count(50)
    expect(page.get_by_text("other-tenant")).to_have_count(0)
    field.fill("onerror")
    expect(_options(page)).to_have_count(1)
    expect(_options(page).locator(".picker-option__name")).to_have_text(_MARKUP)
    _options(page).first.click()
    expect(sent).to_have_value(str(_target_id(_MARKUP)))

    field.press("End")
    field.press_sequentially("x")
    expect(sent).to_have_value(_MARKUP + "x")
    expect(dialog.locator("[name=target_scope] + [data-picker-note]")).to_be_hidden()
    expect(_status(page)).to_have_text("Nothing matches. What you typed stays in the field.")

    field.fill("*")
    expect(sent).to_have_value("*")

    # A name typed in full counts as picked when the person goes on.
    field.fill("vault-main-zurich-03")
    expect(_options(page)).to_have_count(1)
    field.press("Tab")
    expect(sent).to_have_value(str(_target_id("vault-main-zurich-03")))


@pytest.mark.parametrize("theme", _THEMES)
def test_the_list_opens_above_a_low_field_and_a_pick_shows_its_note(
    console_of: tuple[Browser, str, uuid.UUID], theme: str
) -> None:
    """With no room below, the list is above the field; the note names the picked id."""
    with open_console(*console_of, theme=theme) as console:
        page = console.page
        page.set_default_timeout(_WAIT_MS)
        field = _open_grant_form(console).get_by_role("combobox", name="Target scope")
        page.set_viewport_size({"width": 1280, "height": 480})
        field.evaluate("e => e.scrollIntoView({ block: 'end' })")
        field.fill("vault-main")
        expect(_options(page).first).to_be_visible()
        _take_picture(page, f"picker-above-{theme}")
        place, box = page.locator(".picker-popup").bounding_box(), field.bounding_box()
        assert place is not None and box is not None
        assert place["y"] >= 0 and place["y"] + place["height"] <= box["y"]

        _options(page).first.click()
        page.set_viewport_size({"width": 1280, "height": 800})
        note = page.locator(".picker-note:visible")
        expect(note).to_contain_text(str(_target_id("vault-main-frankfurt-01")))
        note.scroll_into_view_if_needed()
        _take_picture(page, f"picker-note-{theme}")
        mine = [m for m in page_text(page) if "picker" in m.where]
        assert mine and not too_low(mine)
        console.assert_clean()


def test_a_browser_without_the_popover_api_opens_picks_and_closes(console: Console) -> None:
    page = console.page
    # Such a browser also refuses the selector, as it does not know it.
    page.add_init_script(
        """
        for (const name of ["popover", "showPopover", "hidePopover", "togglePopover"])
          delete HTMLElement.prototype[name];
        const matches = Element.prototype.matches;
        Element.prototype.matches = function (selector) {
          if (selector.includes(":popover-open")) throw new DOMException("", "SyntaxError");
          return matches.call(this, selector);
        };
        """
    )
    dialog = _open_grant_form(console)
    assert not page.evaluate("'popover' in HTMLElement.prototype")
    field = dialog.get_by_role("combobox", name="Target scope")
    field.fill("cluster-apps-zurich-02")
    _options(page).first.click()

    expect(page.locator(".picker-popup")).to_be_hidden()
    expect(field).to_have_attribute("aria-expanded", "false")
    sent = dialog.locator("[name=target_scope]")
    expect(sent).to_have_value(str(_target_id("cluster-apps-zurich-02")))


def test_operations_follow_the_connector_and_a_service_gets_no_agents(console: Console) -> None:
    page = console.page
    dialog = _open_grant_form(console, "service")
    principal = dialog.get_by_role("combobox", name="Principal sub")
    principal.click()
    principal.press_sequentially("agent")
    expect(page.locator(".picker-popup")).to_have_count(0)
    expect(principal).to_have_css("background-image", "none")

    dialog.get_by_role("combobox", name="Exact connector ID").click()
    expect(_options(page)).to_have_count(2)
    _options(page).filter(has_text="vault-kv-1.x").click()
    operation = dialog.get_by_role("combobox", name="Exact operation ID")
    operation.click()
    expect(_options(page)).to_have_count(4)

    dialog.locator("[name=kind]").select_option("agent")
    pattern = dialog.get_by_role("combobox", name="Op pattern")
    pattern.fill("vault.kv.*")
    expect(_options(page)).to_have_count(3)
    expect(pattern).to_have_value("vault.kv.*")
    principal.fill("triage")
    expect(_options(page)).to_have_count(1)
    principal.press("ArrowDown")
    principal.press("Enter")
    expect(principal).to_have_value("agent:incident-triage")


def test_a_form_that_comes_back_with_an_error_shows_the_name_again(console: Console) -> None:
    page = console.page
    dialog = _open_grant_form(console)
    name = "cluster-apps-zurich-02"
    dialog.get_by_role("combobox", name="Principal sub").fill("agent:incident-triage")
    dialog.get_by_role("combobox", name="Op pattern").fill("vault.kv.*")
    field = dialog.get_by_role("combobox", name="Target scope")
    field.fill(name)
    _options(page).first.click()
    dialog.get_by_label("Expiry (optional)").fill("yesterday")
    with page.expect_response("**/ui/grants/create") as answer:
        dialog.get_by_role("button", name="Issue grant").click()
    assert str(_target_id(name)) in (answer.value.request.post_data or "")

    expect(dialog.get_by_role("alert").first).to_be_visible()
    expect(field).to_have_value(name)
    expect(dialog.locator("[name=target_scope]")).to_have_value(str(_target_id(name)))
    # The refused answer of the form is the point of this test.
    console.problems[:] = [p for p in console.problems if "/ui/grants/create" not in p]


def test_a_list_that_cannot_be_read_says_so_and_keeps_the_text(console: Console) -> None:
    page = console.page
    page.route(
        "**/ui/pickers/**",
        lambda route: route.fulfill(status=503, json={"detail": "picker_unavailable"}),
    )
    dialog = _open_grant_form(console)
    field = dialog.get_by_role("combobox", name="Target scope")
    field.fill("vcenter")

    expect(_status(page)).to_have_text(
        "MEHO could not read the list. You can still type the value."
    )
    expect(_options(page)).to_have_count(0)
    expect(dialog.locator("[name=target_scope]")).to_have_value("vcenter")
    assert console.problems
    console.problems[:] = [p for p in console.problems if "/ui/pickers/" not in p]


def _agent_grant(console: Console) -> Locator:
    dialog = _open_grant_form(console)
    dialog.get_by_role("combobox", name="Principal sub").fill("agent:incident-triage")
    field = dialog.get_by_role("combobox", name="Target scope")
    field.fill("vcenter-core-vienna-01")
    _options(console.page).first.click()
    operation = dialog.get_by_role("combobox", name="Op pattern")
    operation.fill("vm")
    return operation


def _all_targets(console: Console) -> Locator:
    field = _open_grant_form(console).get_by_role("combobox", name="Target scope")
    field.fill("e")
    return field


def _scheduler(console: Console) -> Locator:
    console.open("/ui/scheduler")
    console.page.locator("[hx-get='/ui/scheduler/create']").first.click()
    field = console.page.locator("#scheduler-create-modal").get_by_role(
        "combobox", name="Agent", exact=True
    )
    field.click()
    return field


def _policy(console: Console) -> Locator:
    console.open("/ui/policy")
    field = console.page.locator("[data-policy-explain]").get_by_role("combobox", name="Operation")
    field.click()
    return field


def _always_waits(console: Console) -> Locator:
    console.open("/ui/policy")
    field = console.page.locator("[data-policy-operation-form] [name=op_id]")
    field.click()
    return field


def _agent(console: Console) -> Locator:
    console.open("/ui/agents")
    console.page.locator("[hx-get='/ui/agents/create']").first.click()
    field = console.page.get_by_role("combobox", name="Identity reference")
    field.fill("agent")
    return field


def _agent_grant_elevate(console: Console) -> Locator:
    console.open("/ui/agents/grants")
    console.page.locator("[hx-get='/ui/agents/grants/elevate']").first.click()
    field = console.page.get_by_role("combobox", name="Target scope")
    field.fill("vault-main-sarajevo")
    return field


def _run(console: Console) -> Locator:
    op_id = quote(_OPERATIONS["vault-kv"][0])
    console.open(f"/ui/operations?connector_id=vault-kv-1.x&op={op_id}")
    field = console.page.get_by_role("combobox", name="Target name")
    field.fill("vault")
    return field


def _service_connector(console: Console) -> Locator:
    dialog = _open_grant_form(console, "service")
    connector = dialog.get_by_role("combobox", name="Exact connector ID")
    connector.fill("vmware")
    _options(console.page).first.click()
    connector.click()
    return connector


_FORMS = {
    "service-connector": _service_connector,
    "agent-identity": _agent,
    "agent-grant-elevate": _agent_grant_elevate,
    "operation-run": _run,
    "grant-operation": _agent_grant,
    "grant-targets": _all_targets,
    "scheduler-agent": _scheduler,
    "policy-operation": _policy,
    "policy-always-waits": _always_waits,
}


@pytest.mark.parametrize("theme", _THEMES)
@pytest.mark.parametrize("size", _VIEWPORTS)
def test_the_open_list_is_whole_and_easy_to_read(
    console_of: tuple[Browser, str, uuid.UUID], theme: str, size: str
) -> None:
    width, height = _VIEWPORTS[size]
    with open_console(*console_of, theme=theme) as console:
        page = console.page
        page.set_default_timeout(_WAIT_MS)
        for name, open_form in _FORMS.items():
            # The contrast check makes the window as high as the page.
            page.set_viewport_size({"width": width, "height": height})
            field = open_form(console)
            expect(_options(page).first).to_be_visible()
            field.press("ArrowDown")
            _take_picture(page, f"picker-{name}-{size}-{theme}")

            popup, box = page.locator(".picker-popup"), field.bounding_box()
            place = popup.bounding_box()
            assert place is not None and box is not None
            assert place["x"] >= 0 and place["x"] + place["width"] <= width, name
            assert place["y"] >= 0 and place["y"] + place["height"] <= height, name
            above = place["y"] + place["height"] <= box["y"]
            assert above or place["y"] >= box["y"] + box["height"], f"{name}: covers its field"
            assert popup.evaluate("e => e.scrollWidth <= e.clientWidth"), name
            assert _options(page).first.evaluate(
                "e => { const r = e.getBoundingClientRect();"
                " return e.contains(document.elementFromPoint(r.x + 20, r.y + 8)); }"
            ), f"{name}: something is on top of the list"
            mine = [m for m in page_text(page) if "picker" in m.where]
            assert mine and not too_low(mine)
        console.assert_clean()


def _take_picture(page: Page, name: str) -> None:
    directory = os.environ.get("MEHO_UI_SNAPSHOT_DIR")
    if directory:
        page.screenshot(path=str(Path(directory) / f"{name}.png"), animations="disabled")
