# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The Knowledge and the Settings workspace in a real browser.

* The upload page: a person picks one file, many files, or a wrong one, and MEHO
  stores what the page showed. No file chosen is no script error.
* Docs & Search: the three pages share one tab, and the old addresses open.
* Settings: each role sees its tabs. Vault and Keycloak show what they answered,
  say so when a list was not read, and show no secret.
* A person of another tenant finds nothing of the first one.

Vault and Keycloak do not run here: their answers are made up. The look of the
pages is checked in ``visual_hygiene_browser.py``, and which role opens which page
in ``console_roles_browser.py``.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import respx
from cryptography.fernet import Fernet
from playwright.sync_api import Browser, Locator, Page, expect, sync_playwright

from meho_backplane.auth.jwt import clear_jwks_cache
from meho_backplane.auth.operator import TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import Tenant
from meho_backplane.main import app
from meho_backplane.settings import get_settings
from meho_backplane.ui.auth.flow import clear_discovery_cache
from meho_backplane.ui.auth.session_store import create_session, reset_fernet_cache_for_testing
from tests._kb_embedding_stub import fake_embedding_service
from tests._oidc_jwt_helpers import (
    AUDIENCE,
    ISSUER,
    make_rsa_keypair,
    mint_token,
    mock_discovery_and_jwks,
    public_jwks,
)
from tests.browser._console import Console, open_console, serve_console
from tests.browser._knowledge_settings_rows import MADE_UP_SECRET, fake_operations, rows

_A = uuid.UUID("11111111-1111-1111-1111-111111111111")
_B = uuid.UUID("22222222-2222-2222-2222-222222222222")
_WORD = {_A: "amber", _B: "cobalt"}
#: Everybody who signs in here, with their tenant and role.
_PEOPLE = {
    "admin": (_A, TenantRole.TENANT_ADMIN),
    "operator": (_A, TenantRole.OPERATOR),
    "reader": (_A, TenantRole.READ_ONLY),
    "other": (_B, TenantRole.TENANT_ADMIN),
}

type Site = tuple[Browser, str, dict[str, uuid.UUID]]


async def _seed(tokens: dict[str, str]) -> dict[str, uuid.UUID]:
    now, sessions = datetime.now(UTC), dict[str, uuid.UUID]()
    async with get_sessionmaker()() as session, session.begin():
        for tenant, word in _WORD.items():
            session.add(Tenant(id=tenant, slug=word, name=f"Tenant {word}"))
            await session.flush()
            first, second = rows(tenant, word, now, articles=4)
            session.add_all(first)
            await session.flush()
            session.add_all(second)
        for person, (tenant, role) in _PEOPLE.items():
            made = await create_session(
                session,
                operator_sub=f"made-up-{person}",
                tenant_id=tenant,
                access_token=tokens[person],
                refresh_token=MADE_UP_SECRET,
                lifetime=timedelta(hours=1),
                tenant_admin=role is TenantRole.TENANT_ADMIN,
                reader=role is TenantRole.READ_ONLY,
            )
            sessions[person] = made.id
    return sessions


@pytest.fixture
def site(monkeypatch: pytest.MonkeyPatch) -> Iterator[Site]:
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
        "UI_KEYCLOAK_CLIENT_SECRET": MADE_UP_SECRET,
    }.items():
        monkeypatch.setenv(name, value)
    reset()
    # No model runs here: every text has the same place.
    embedding = fake_embedding_service()
    for module in ("indexer", "retriever"):
        monkeypatch.setattr(
            f"meho_backplane.retrieval.{module}.get_embedding_service", lambda: embedding
        )
    key = make_rsa_keypair("browser-knowledge")
    tokens = {
        person: mint_token(
            key, sub=f"made-up-{person}", tenant_id=str(tenant), tenant_role=role.value
        )
        for person, (tenant, role) in _PEOPLE.items()
    }
    sessions = asyncio.run(_seed(tokens))
    with respx.mock(assert_all_called=False) as router, serve_console(app) as url:
        mock_discovery_and_jwks(router, public_jwks(key))
        monkeypatch.setenv("BACKPLANE_URL", url)
        get_settings.cache_clear()
        with sync_playwright() as playwright:
            chromium = playwright.chromium.launch()
            yield chromium, url, sessions
            chromium.close()
    reset()


@contextmanager
def _console(site: Site, person: str = "admin") -> Iterator[Console]:
    """The console of one of :data:`_PEOPLE`; at the end no error and no secret."""
    browser, url, sessions = site
    with open_console(browser, url, sessions[person]) as console:
        console.page.set_viewport_size({"width": 1280, "height": 800})
        console.page.on(
            "console",
            lambda m: (
                console.problems.append(f"console error: {m.text}") if m.type == "error" else None
            ),
        )
        yield console
        assert MADE_UP_SECRET not in console.page.content()
        console.assert_clean()


def _hrefs(links: Locator) -> list[str]:
    return [str(link.get_attribute("href")) for link in links.all()]


def _files(tmp_path: Path, *names: str) -> list[Path]:
    made = []
    for name in names:
        path = tmp_path / name
        path.write_text(f"# {name}\n\nMade up for this test.\n", encoding="utf-8")
        made.append(path)
    return made


# ---------------------------------------------------------------------------
# The upload page
# ---------------------------------------------------------------------------


def _upload_page(console: Console) -> Page:
    console.open("/ui/kb/upload")
    page = console.page
    expect(page.get_by_text("No files selected")).to_be_visible()
    # Alpine runs: the forms for a chosen file are hidden, and the button is there.
    expect(page.get_by_role("button", name="Browse files")).to_be_visible()
    expect(page.locator("#kb-single-upload-form")).to_be_hidden()
    expect(page.locator("#kb-bulk-upload-form")).to_be_hidden()
    return page


def test_a_person_uploads_one_file_and_finds_the_article(site: Site, tmp_path: Path) -> None:
    with _console(site) as console:
        page = _upload_page(console)
        # The button opens the file window of the browser.
        with page.expect_file_chooser() as chooser:
            page.get_by_role("button", name="Browse files").click()
        chooser.value.set_files(_files(tmp_path, "Night Shift Notes.md"))
        expect(page.get_by_text("1 file selected: Night Shift Notes.md")).to_be_visible()
        slug = page.get_by_label("Slug")
        expect(slug).to_have_value("night-shift-notes")
        slug.fill("night-notes")
        page.get_by_role("button", name="Upload the selected file").click()
        results = page.locator("#upload-results")
        expect(results).to_contain_text("Uploaded night-notes successfully")
        results.get_by_role("link", name="View entry").click()
        expect(page.locator("h1").first).to_have_text("night-notes")
        expect(page.locator("article")).to_contain_text("Made up for this test.")


def test_a_person_uploads_many_files(site: Site, tmp_path: Path) -> None:
    with _console(site) as console:
        page = _upload_page(console)
        page.locator("#kb-file-input").set_input_files(_files(tmp_path, "one.md", "two.md"))
        expect(page.locator("#kb-single-upload-form")).to_be_hidden()
        expect(page.locator("#kb-bulk-upload-form")).to_contain_text("one.md")
        page.get_by_role("button", name="Upload all selected files").click()
        expect(page.locator("#upload-results")).to_contain_text("2 succeeded")
        console.open("/ui/kb")
        expect(page.locator("#kb-results")).to_contain_text("one")


def test_a_wrong_file_is_named_and_never_sent(site: Site, tmp_path: Path) -> None:
    with _console(site) as console:
        page = _upload_page(console)
        chooser = page.locator("#kb-file-input")
        chooser.set_input_files(_files(tmp_path, "picture.png"))
        expect(
            page.get_by_text("(1 file is not a .md file and will not be uploaded)")
        ).to_be_visible()
        expect(page.get_by_text("No files selected")).to_be_visible()
        expect(page.locator("#kb-single-upload-form")).to_be_hidden()
        # One good file next to it: only that one is kept to be sent.
        chooser.set_input_files(_files(tmp_path, "good.md", "bad.txt"))
        expect(page.get_by_text("1 file selected: good.md")).to_be_visible()
        assert chooser.evaluate("e => [...e.files].map(f => f.name)") == ["good.md"]
        # Clear leaves nothing behind, and the same file can be chosen again.
        page.locator("#kb-single-upload-form").get_by_role("button", name="Clear").click()
        expect(page.get_by_text("No files selected")).to_be_visible()
        assert chooser.evaluate("e => e.files.length") == 0
        chooser.set_input_files(_files(tmp_path, "good.md"))
        expect(page.get_by_text("1 file selected: good.md")).to_be_visible()


# ---------------------------------------------------------------------------
# Knowledge
# ---------------------------------------------------------------------------


def test_docs_and_search_is_one_tab_with_three_pages(site: Site) -> None:
    with _console(site, "operator") as console:
        page = console.page
        console.open("/ui/kb")
        tabs = page.locator("nav.meho-tabs a")
        assert _hrefs(tabs) == ["/ui/kb", "/ui/memory", "/ui/conventions", "/ui/corpus"]
        tabs.filter(has_text="Docs & Search").click()
        expect(page.locator("h1")).to_contain_text("Docs Corpus")
        for name, title in (("Collections", "Docs collections"), ("Retrieval", "Retrieval")):
            page.locator("nav.meho-views").get_by_role("link", name=name).click()
            expect(page.locator("h1")).to_contain_text(title)
            expect(page.locator('nav.meho-views a[aria-current="page"]')).to_have_text(name)
            expect(page.locator('nav.meho-tabs a[aria-current="page"]')).to_have_text(
                re.compile("Docs & Search")
            )


def test_the_new_entry_window_and_the_memory_window_open_and_close(site: Site) -> None:
    with _console(site) as console:
        page = console.page
        console.open("/ui/kb")
        page.get_by_role("button", name="New entry").click()
        window = page.locator("#kb-editor-modal")
        expect(window).to_be_visible()
        window.get_by_role("button", name="Cancel").click()
        expect(window).to_be_hidden()
        console.open("/ui/memory")
        page.get_by_role("button", name="New memory").click()
        window = page.locator("#memory-create-modal")
        expect(window).to_be_visible()
        window.get_by_role("button", name="Cancel").click()
        expect(window).to_be_hidden()


def test_another_tenant_finds_none_of_the_knowledge(site: Site) -> None:
    pages = ("/ui/kb", "/ui/memory", "/ui/conventions", "/ui/corpus/collections")
    for person, own, foreign in (("admin", "amber", "cobalt"), ("other", "cobalt", "amber")):
        with _console(site, person) as console:
            for path in pages:
                console.open(path)
                html = console.page.locator("main").inner_html()
                assert own in html, path
                assert foreign not in html, path


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

_TABS = {
    "reader": ["/ui/settings/general", "/ui/account"],
    "operator": ["/ui/settings/general", "/ui/vault", "/ui/keycloak", "/ui/account"],
    "admin": [
        "/ui/settings/general",
        "/ui/vault",
        "/ui/keycloak",
        "/ui/settings",
        "/ui/account",
    ],
}


@pytest.mark.parametrize("person", _TABS)
def test_the_menu_opens_settings_with_the_tabs_of_the_role(
    site: Site, monkeypatch: pytest.MonkeyPatch, person: str
) -> None:
    fake_operations(monkeypatch)
    with _console(site, person) as console:
        page = console.page
        console.open("/ui/memory")
        page.locator("nav.meho-nav").get_by_role("link", name="Settings").click()
        expect(page.locator("h1")).to_have_text("General & Deploy")
        for path in _TABS[person]:
            console.open(path)
            assert _hrefs(page.locator("nav.meho-tabs a")) == _TABS[person], path
            expect(page.locator('nav.meho-tabs a[aria-current="page"]')).to_have_attribute(
                "href", path
            )


def test_vault_shows_keys_and_versions_newest_first(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = fake_operations(monkeypatch)
    with _console(site, "operator") as console:
        page = console.page
        console.open("/ui/vault")
        page.get_by_label("KV path").fill("example/backup")
        page.get_by_role("button", name="List keys").click()
        expect(page.locator("#vault-keys-region")).to_contain_text("system-3-service-login")
        page.get_by_role("button", name="Versions", exact=True).click()
        versions = page.locator("[data-vault-version-row]")
        expect(versions).to_have_count(11)
        shown = [str(row.get_attribute("data-vault-version-row")) for row in versions.all()]
        assert shown == [str(n) for n in range(11, 0, -1)]
        expect(versions.first).to_contain_text("2026-11-20 08:15 UTC")
        page.locator("nav.meho-views").get_by_role("link", name="Status").click()
        expect(page.locator("[data-vault-status]")).to_contain_text("Unsealed")
    assert {call["op_id"] for call in asked} >= {"vault.kv.list", "vault.kv.versions"}


def test_keycloak_opens_a_client_beside_the_list_and_closes_it(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_operations(monkeypatch)
    with _console(site, "operator") as console:
        page = console.page
        console.open("/ui/keycloak")
        page.locator("[data-client-detail-link]").nth(2).click()
        drawer = page.locator("#keycloak-client")
        expect(drawer).to_be_visible()
        box, window = drawer.bounding_box(), page.viewport_size
        assert box is not None and window is not None
        assert box["height"] <= window["height"], "the drawer is taller than the window"
        table = page.locator("[data-keycloak-clients] table").bounding_box()
        assert table is not None
        assert box["x"] >= table["x"] + table["width"], "the drawer is not beside the list"
        assert box["x"] + box["width"] <= window["width"], "the drawer is cut off"
        expect(drawer).to_contain_text("oidc-usermodel-attribute-mapper")
        full = page.locator("[data-keycloak-clients]").bounding_box()
        assert full is not None
        for close in (
            lambda: page.keyboard.press("Escape"),
            lambda: page.get_by_role("button", name="Close client detail").click(),
        ):
            close()
            # Gone, not only hidden: the list gets the whole width back.
            expect(drawer).to_have_count(0)
            expect(page.locator("#keycloak-drawer-container")).to_be_empty()
            wide = page.locator("[data-keycloak-clients] table").bounding_box()
            assert wide is not None and wide["width"] >= full["width"] - 4, "a gap is left"
            page.locator("[data-client-detail-link]").nth(2).click()
            expect(drawer).to_be_visible()
        page.locator("nav.meho-views").get_by_role("link", name="Users").click()
        expect(page.locator("[data-keycloak-users]")).to_contain_text("(40 of 412)")


def test_a_system_that_does_not_answer_is_not_an_empty_one(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    down: dict[str, Any] = {
        "status": "error",
        "error": "connector_error: the system did not answer",
        "result": None,
        "extras": {},
    }
    operations = (
        "keycloak.client.list",
        "keycloak.user.list",
        "vault.kv.list",
        "vault.sys.health",
    )
    fake_operations(monkeypatch, dict.fromkeys(operations, down))
    with _console(site, "operator") as console:
        page = console.page
        console.open("/ui/keycloak")
        clients = page.locator("[data-keycloak-clients]")
        expect(clients).to_contain_text("MEHO could not read the clients")
        expect(clients).not_to_contain_text("No clients")
        console.open("/ui/keycloak/users")
        expect(page.locator("main")).to_contain_text("Could not list users")
        expect(page.locator("main")).not_to_contain_text("No users")
        console.open("/ui/vault")
        page.get_by_role("button", name="List keys").click()
        expect(page.locator("#vault-keys-region")).to_contain_text("did not answer")


def test_the_account_page_closes_another_device(site: Site) -> None:
    with _console(site) as console:
        page = console.page
        console.open("/ui/account")
        # ISO times are for machines; a person reads UTC.
        assert not re.search(r"\d{4}-\d\d-\d\dT\d\d:", page.locator("main").inner_text())
        page.get_by_role("button", name="Revoke all other sessions").click()
        window = page.locator("#account-revoke-others-modal")
        expect(window).to_be_visible()
        window.get_by_role("button", name="Revoke others").click()
        expect(window).to_be_hidden()
        expect(page.locator("[data-session-row]")).to_have_count(1)


def test_the_settings_of_another_tenant_stay_hidden(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = fake_operations(monkeypatch)
    with _console(site, "other") as console:
        for path in ("/ui/keycloak?target=amber-keycloak", "/ui/settings", "/ui/account"):
            console.open(path)
            assert "amber" not in console.page.locator("main").inner_html(), path
    assert "amber" not in str(asked)
