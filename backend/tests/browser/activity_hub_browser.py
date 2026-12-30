# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The Activity workspace in a real browser: run an operation, read the timeline.

A person fills in the form of an operation, gets a wrong value shown at its field,
corrects it, runs the call and follows it into the audit timeline, without typing
JSON. The answer of the system is made up; the parameters are checked with the real
schema check. ``tests/test_ui_operation_param_form.py`` has the rules of the form.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from datetime import timedelta
from typing import Any
from urllib.parse import quote

import pytest
import respx
from cryptography.fernet import Fernet
from playwright.sync_api import Locator, Route, expect, sync_playwright

from meho_backplane.auth.jwt import clear_jwks_cache
from meho_backplane.auth.operator import TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AuditEventClass, AuditLog, Tenant
from meho_backplane.main import app
from meho_backplane.operations._validate import validate_params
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
from tests.browser._activity_records import (
    CONNECTOR,
    DELETE_OP,
    FAILED_ROW_ID,
    RUN_OP,
    RUN_SCHEMA,
    SECRET,
    activity_records,
    utc_now,
)
from tests.browser._console import Console, open_console, serve_console

_TENANT = uuid.UUID("11111111-1111-1111-1111-111111111111")
_OTHER = uuid.UUID("22222222-2222-2222-2222-222222222222")
_OTHER_ROW = uuid.UUID("00000000-0000-0000-0000-0000000000c1")
_OTHER_TEXT = "other-tenant-only"


async def _seed(token: str) -> uuid.UUID:
    now = utc_now()
    async with get_sessionmaker()() as session, session.begin():
        session.add_all(
            [
                Tenant(id=_TENANT, slug="example", name="Example Tenant"),
                Tenant(id=_OTHER, slug="other", name="Other Tenant"),
            ]
        )
        await session.flush()
        session.add_all(activity_records(_TENANT, now))
        session.add(
            AuditLog(
                id=_OTHER_ROW,
                tenant_id=_OTHER,
                operator_sub=_OTHER_TEXT,
                method="DISPATCH",
                path=RUN_OP,
                status_code=200,
                occurred_at=now,
                payload={"op_id": RUN_OP, "params": {"name": _OTHER_TEXT}},
                event_class=AuditEventClass.OPERATION_EXECUTION,
            )
        )
        made = await create_session(
            session,
            operator_sub="made-up-operator",
            tenant_id=_TENANT,
            access_token=token,
            refresh_token="made-up-refresh-token",
            lifetime=timedelta(hours=1),
        )
        return made.id


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The calls that MEHO would have sent to the system."""
    sent: list[dict[str, Any]] = []

    async def call(_operator: Any, arguments: dict[str, Any], **_: Any) -> dict[str, Any]:
        wrong = validate_params(RUN_SCHEMA, arguments["params"])
        base = {"op_id": arguments["op_id"], "duration_ms": 12.0}
        if wrong:
            extras = {"error_code": "invalid_params", "validation_errors": wrong}
            return {**base, "status": "error", "error": "invalid_params", "extras": extras}
        sent.append(arguments)
        return {**base, "status": "ok", "result": {"machine": "web-01", "state": "starting"}}

    monkeypatch.setattr("meho_backplane.operations.meta_tools.call_operation", call)
    monkeypatch.setattr("meho_backplane.ui.routes.operations.routes.ANSWER_WAIT_SECONDS", 20.0)
    return sent


@pytest.fixture
def console(monkeypatch: pytest.MonkeyPatch, calls: list[dict[str, Any]]) -> Iterator[Console]:
    """The production app, and an Operator of one tenant who is signed in."""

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
        "UI_KEYCLOAK_CLIENT_SECRET": "made-up",
    }.items():
        monkeypatch.setenv(name, value)
    reset()
    key = make_rsa_keypair("browser-activity")
    token = mint_token(
        key,
        sub="made-up-operator",
        tenant_id=str(_TENANT),
        tenant_role=TenantRole.OPERATOR.value,
    )
    session_id = asyncio.run(_seed(token))
    with respx.mock(assert_all_called=False) as router, serve_console(app) as url:
        mock_discovery_and_jwks(router, public_jwks(key))
        monkeypatch.setenv("BACKPLANE_URL", url)
        get_settings.cache_clear()
        with sync_playwright() as playwright:
            chromium = playwright.chromium.launch()
            with open_console(chromium, url, session_id) as opened:
                opened.page.set_viewport_size({"width": 1280, "height": 800})
                yield opened
            chromium.close()
    reset()


def _open_run(console: Console, op_id: str) -> Locator:
    console.open(f"/ui/operations?connector_id={CONNECTOR}&op={quote(op_id, safe='')}")
    dialog = console.page.locator("dialog[open]")
    expect(dialog).to_be_visible()
    return dialog


def _fill(dialog: Locator) -> None:
    dialog.get_by_label("Target name").fill("cloud-main")
    dialog.locator("[name='p:/organisation']").fill("example")
    dialog.locator("[name='p:/template']").fill("ubuntu")
    dialog.locator("[name='p:/body/name']").fill("web-01")
    dialog.locator("[name='p:/body/size']").select_option(label="medium")
    dialog.locator("[name='p:/body/admin_password']").fill(SECRET)


def test_a_person_runs_an_operation_without_any_json(
    console: Console, calls: list[dict[str, Any]]
) -> None:
    dialog = _open_run(console, RUN_OP)
    _fill(dialog)
    password = dialog.locator("[name='p:/body/admin_password']")
    hidden = "e => getComputedStyle(e).webkitTextSecurity"
    assert password.evaluate(hidden) == "disc"
    dialog.get_by_label("Show admin_password").check()
    assert password.evaluate(hidden) == "none"
    # The same for a number that only the schema marks as a secret.
    code = dialog.locator("[name='p:/body/unlock_code']")
    code.fill("48213")
    assert code.evaluate(hidden) == "disc"
    dialog.get_by_label("Show unlock_code").check()
    assert code.evaluate(hidden) == "none"
    dialog.locator("[name='p:/body/networks']").fill("front\nback\n")
    dialog.get_by_label("web", exact=True).check()
    dialog.get_by_label("backup", exact=True).check()

    # A wrong value: the server says so at the field, and nothing is sent.
    count = dialog.locator("[name='p:/body/cpu_count']")
    count.fill("two")
    run = dialog.locator("button[data-action='run']")
    run.click()
    result = dialog.locator("#operations-run-result-region")
    expect(result).to_contain_text("body.cpu_count: Enter a whole number, such as 10.")
    expect(count).to_have_attribute("aria-invalid", "true")
    expect(count).to_be_focused()
    # The value fits the field and not the schema: the check of the call finds it.
    count.fill("99")
    expect(count).not_to_have_attribute("aria-invalid", "true")
    run.click()
    expect(result).to_contain_text("number <= 64")
    expect(count).to_have_attribute("aria-invalid", "true")
    assert calls == []

    count.fill("4")
    run.click()
    expect(result).to_contain_text("starting")
    expect(count).not_to_have_attribute("aria-invalid", "true")
    assert [call["target"] for call in calls] == ["cloud-main"]
    assert calls[0]["params"] == {
        "organisation": "example",
        "template": "ubuntu",
        "body": {
            "name": "web-01",
            "size": "medium",
            "cpu_count": 4,
            "admin_password": SECRET,
            "unlock_code": 48213,
            "networks": ["front", "back"],
            "roles": ["web", "backup"],
        },
    }
    assert SECRET not in console.page.content()
    assert not any(SECRET in str(v) for v in console.page.evaluate("Object.values(localStorage)"))

    # On to the row of the timeline.
    result.get_by_role("link", name="audit timeline").click()
    expect(console.page.locator("h1")).to_contain_text("Audit timeline")
    expect(console.page.locator("[name=op_id]")).to_have_value(RUN_OP)
    # The two 400 answers are the form errors above.
    console.problems[:] = [p for p in console.problems if not p.startswith("HTTP 400: ")]
    console.assert_clean()


def test_the_json_view_sends_its_text_and_the_form_keeps_its_values(
    console: Console, calls: list[dict[str, Any]]
) -> None:
    dialog = _open_run(console, RUN_OP)
    _fill(dialog)
    dialog.get_by_role("radio", name="JSON").check()
    text = dialog.get_by_label("Operation params as JSON")
    expect(dialog.locator("[name='p:/organisation']")).to_be_hidden()
    # The sample is only a hint in the empty box; it is never sent.
    assert text.input_value() == ""
    text.fill(
        '{"organisation": "o", "template": "t",'
        ' "body": {"name": "n", "size": "small", "admin_password": "p"}}'
    )
    dialog.locator("button[data-action='run']").click()
    expect(dialog.locator("#operations-run-result-region")).to_contain_text("starting")
    assert calls[0]["params"]["organisation"] == "o"
    dialog.get_by_role("radio", name="Form").check()
    expect(dialog.locator("[name='p:/organisation']")).to_have_value("example")
    console.assert_clean()


def test_an_edit_drops_the_preview_of_a_delete_and_one_in_flight(console: Console) -> None:
    """#5015: a late preview must not put its hash next to changed values."""
    page = console.page
    dialog = _open_run(console, DELETE_OP)
    region = dialog.locator("#operations-run-preview-region")
    preview = dialog.locator("button[data-action='run-preview']")
    # A form error of the preview shows, too.
    preview.click()
    expect(region).to_contain_text("organisation: This parameter is required.")
    console.problems.clear()

    dialog.get_by_label("Target name").fill("cloud-main")
    dialog.locator("[name='p:/organisation']").fill("example")
    dialog.locator("[name='p:/template']").fill("ubuntu")
    preview.click()
    expect(region.locator("[name=preview_hash]")).to_have_count(1)
    dialog.locator("[name='p:/template']").fill("debian")
    expect(region).to_be_empty()

    held: list[Route] = []
    page.route("**/ui/operations/preview", held.append)
    with page.expect_request("**/ui/operations/preview"):
        preview.click()
    with page.expect_event("requestfailed"):
        dialog.locator("[name='p:/organisation']").fill("another")
    page.unroute("**/ui/operations/preview")
    expect(preview).to_be_enabled()
    expect(region).to_be_empty()
    console.assert_clean()


def test_the_timeline_has_days_and_shows_no_row_of_a_second_tenant(console: Console) -> None:
    page = console.page
    console.open("/ui/audit")
    days = [d.get_attribute("data-audit-day") for d in page.locator("[data-audit-day]").all()]
    assert len(days) == len(set(days)) >= 3
    assert days == sorted(days, key=lambda day: str(day).split(", ")[1], reverse=True)
    expect(page.locator("main")).not_to_contain_text(_OTHER_TEXT)

    page.locator(f"button[hx-get='/ui/audit/show/{FAILED_ROW_ID}']").first.click()
    drawer = page.get_by_role("dialog", name="Audit row detail drawer")
    expect(drawer).to_contain_text("no host with 64 processors")
    page.keyboard.press("Escape")
    expect(drawer).to_be_hidden()

    # The row of the other tenant: not in the list, and its address finds nothing.
    answer = page.request.get(f"{console.base_url}/ui/audit/show/{_OTHER_ROW}")
    assert _OTHER_TEXT not in answer.text()
    console.assert_clean()


def test_the_tabs_lead_through_the_hub(console: Console) -> None:
    page = console.page
    console.open("/ui/audit")
    for tab in ("Live broadcast", "Run operation", "Audit timeline"):
        page.locator("nav.meho-tabs").get_by_role("link", name=tab).click()
        expect(page.locator("h1")).to_contain_text(tab)
        expect(page.locator("nav.meho-tabs [aria-current]")).to_have_text(tab)
    console.assert_clean()
