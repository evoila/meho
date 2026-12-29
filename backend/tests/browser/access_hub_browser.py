# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The "Access & Policy" pages of the console in a real browser.

An Admin builds a rule, sees it in one sentence, and simulates a call with it before
anybody asks for it. They pick the targets of a grant by name. Every page of the hub is
measured in both themes at 1280x800 and 1440x900 on a full tenant: nothing sticks out
of its box and all text reaches 4.5:1. A second tenant sees none of it.

The app is the production app; the records come from ``pickers_browser.py``.
``MEHO_UI_SNAPSHOT_DIR`` names a directory for a picture of each case.
"""

from __future__ import annotations

import asyncio
import os
import re
import uuid
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import respx
from cryptography.fernet import Fernet
from playwright.sync_api import Locator, Page, expect, sync_playwright
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from meho_backplane.auth.jwt import clear_jwks_cache
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import (
    AgentPermission,
    OperationPolicyOverride,
    PrincipalBlock,
    ServicePrincipalGrant,
    Target,
    Tenant,
    TenantPolicy,
)
from meho_backplane.main import app
from meho_backplane.settings import get_settings
from meho_backplane.ui.auth.flow import clear_discovery_cache
from meho_backplane.ui.auth.session_store import create_session, reset_fernet_cache_for_testing
from meho_backplane.ui.routes import grants as grants_route
from tests import _install_limits_helpers as h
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
from tests.browser._layout_audit import audit_page_layout
from tests.browser.pickers_browser import _OTHER, _TENANT, _records, _target_id
from tests.browser.ui_kit_browser import _STICKS_OUT

_SIZES = {"laptop": (1280, 800), "desktop": (1440, 900)}
_AT = datetime(2026, 12, 22, 14, 45, 26, 844448, tzinfo=UTC)
_ADMIN = "0b9f6f3e-5c1d-4e0a-9d57-3a1f0c2b7e44"
_LONG_OP = "GET:/api/vcenter/vm/{vm}/guest/networking/interfaces/{nic}/addresses"
_RULES = [
    {
        "name": "operators-assistant",
        "caller": "personal_agent",
        "roles": ["Operator", "Admin"],
        "up_to": "caution",
        "connectors": ["vault-kv-1.x", "vmware-rest-1.x"],
    },
    {"name": "night-jobs", "caller": "service_agent", "roles": ["Operator"], "up_to": "safe"},
]
#: Targets of ``inslim.vm.restart``, an operation that a rule or a grant can let run.
_MACHINES = ("test-rack-01", "test-rack-02", "test-rack-03")
type _Open = Callable[..., AbstractContextManager[Console]]


def _access_records() -> Iterator[object]:
    for name in _MACHINES:
        yield Target(
            id=_target_id(name),
            tenant_id=_TENANT,
            name=name,
            product="inslim",
            host="target.example.test",
        )
    yield TenantPolicy(
        tenant_id=None,
        document={"limits": {"personal_agent": "caution", "service_agent": "safe"}},
        set_by_sub="made-up",
    )
    yield TenantPolicy(tenant_id=_TENANT, document={"agents": _RULES}, set_by_sub="made-up")
    for n, verdict in enumerate(("auto-execute", "needs-approval", "deny") * 6):
        yield AgentPermission(
            tenant_id=_TENANT,
            principal_sub=("agent:incident-triage", "agent:backup-check")[n % 2],
            op_pattern=(f"vault.kv.{n}.*", _LONG_OP)[n == 2],
            target_scope=str(_target_id("vcenter-core-vienna-01")) if n % 3 else None,
            verdict=verdict,
            created_by_sub=_ADMIN,
            created_at=_AT - timedelta(hours=n),
            expires_at=datetime.now(UTC) + timedelta(days=n) if n % 4 == 1 else None,
        )
    for n in range(12):
        yield ServicePrincipalGrant(
            tenant_id=_TENANT,
            principal_sub=str(uuid.UUID(int=0xA1B2C3D4_0000_4000_8000_000000000000 + n)),
            op_id=_LONG_OP if n % 4 == 0 else "vmware.vm.power_on",
            connector_id="vmware-rest-1.x",
            # The first one names a target that is gone.
            target_id=_target_id("vcenter-core-zurich-02") if n else uuid.uuid4(),
            reason="Made up: starts the machines of the nightly test.",
            created_by_sub=_ADMIN,
            creator_role="Admin",
            created_at=_AT - timedelta(minutes=30 * n),
        )
    for n, op_id in enumerate((_LONG_OP, "vault.kv.put", "vmware.host.get")):
        yield OperationPolicyOverride(
            tenant_id=_TENANT if n else None,
            product=("vault", "vmware")[op_id.startswith(("GET", "vmware"))],
            version="1.x",
            impl_id=("vault-kv", "vmware-rest")[op_id.startswith(("GET", "vmware"))],
            op_id=op_id,
            safety_level=("dangerous", "caution", "dangerous")[n],
            reason="Made up: touches shared storage, so a person looks at it first.",
            set_by_sub=_ADMIN,
            set_at=_AT,
        )
    for n in range(3):
        yield PrincipalBlock(
            tenant_id=_TENANT,
            scope=str(_TENANT),
            sub=f"made-up-login-{n}",
            reason="Made up: the laptop of this person is lost.",
            blocked_by_sub=_ADMIN,
            blocked_at=_AT,
        )


async def _seed(tokens: dict[uuid.UUID, str]) -> dict[uuid.UUID, uuid.UUID]:
    embedding = AsyncMock(dimension=384)
    embedding.encode_one.return_value = [0.25] * 384
    embedding.encode.return_value = [[0.25] * 384]
    await h.setup_ops(embedding)
    async with get_sessionmaker()() as session, session.begin():
        session.add_all([Tenant(id=_TENANT, slug="example", name="Example Tenant")])
        session.add_all([Tenant(id=_OTHER, slug="other", name="Other Tenant")])
        await session.flush()
        session.add_all([*_records(), *_access_records()])
        made = {}
        for tenant, token in tokens.items():
            stored = await create_session(
                session,
                operator_sub=_ADMIN,
                tenant_id=tenant,
                access_token=token,
                refresh_token="made-up-refresh-token",
                lifetime=timedelta(hours=1),
                tenant_admin=True,
            )
            made[tenant] = stored.id
        return made


@pytest.fixture
def signed_in(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Open]:
    """Open a window as an Admin of the full tenant, or of *tenant*."""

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
        "UI_KEYCLOAK_CLIENT_SECRET": "made-up-client-secret",
    }.items():
        monkeypatch.setenv(name, value)
    reset()
    key = make_rsa_keypair("browser-access-hub")
    tokens = {
        tenant: mint_token(key, sub=_ADMIN, tenant_id=str(tenant), tenant_role="tenant_admin")
        for tenant in (_TENANT, _OTHER)
    }
    sessions = asyncio.run(_seed(tokens))
    with respx.mock(assert_all_called=False) as router, serve_console(app) as url:
        mock_discovery_and_jwks(router, public_jwks(key))
        monkeypatch.setenv("BACKPLANE_URL", url)
        get_settings.cache_clear()
        with sync_playwright() as playwright:
            chromium = playwright.chromium.launch()

            def window(
                tenant: uuid.UUID = _TENANT, theme: str = "system-light"
            ) -> AbstractContextManager[Console]:
                return open_console(chromium, url, sessions[tenant], theme)

            yield window
            chromium.close()
    reset()


def _looks_right(page: Page, name: str, size: str) -> None:
    """Measure the open page, and save pictures of it when asked."""
    width, height = _SIZES[size]
    page.evaluate("window.scrollTo(0, 0)")
    page.set_viewport_size({"width": width, "height": height})
    page.evaluate("document.fonts.ready")
    if folder := os.environ.get("MEHO_UI_SNAPSHOT_DIR"):
        page.screenshot(path=Path(folder) / f"{name}_{size}.png")
        page.screenshot(path=Path(folder) / f"{name}_{size}_whole.png", full_page=True)
    assert page.evaluate(_STICKS_OUT) == [], f"{name} {size}"
    assert [str(defect) for defect in audit_page_layout(page)] == [], f"{name} {size}"
    hidden = page.locator("main .overflow-x-auto").evaluate_all(
        "boxes => boxes.filter(b => b.scrollWidth > b.clientWidth + 1).map(b => b.scrollWidth)"
    )
    assert hidden == [], f"{name} {size}: a table hides columns"
    low = too_low(page_text(page))
    assert low == [], f"{name} {size}"


def _is_soft(note: Locator) -> None:
    """A warning is a tint of the page with a border, never a solid block of colour."""
    expect(note).to_have_count(1)
    expect(note).to_have_class(re.compile(r"\balert-soft\b"))
    expect(note).to_have_class(re.compile(r"\balert-warning\b"))


def _pick(page: Page, scope: str, field: str, text: str) -> None:
    page.locator(scope).get_by_role("combobox", name=field).fill(text)
    page.get_by_role("listbox").get_by_role("option").first.click()


def _build_a_rule(page: Page) -> None:
    page.get_by_role("button", name="Add a rule").click()
    form = page.locator("[data-policy-rule-form]")
    says = form.locator("[data-rule-sentence]")
    expect(says).to_have_text("Choose at least one role.")
    form.get_by_role("checkbox", name="Admin").check()
    expect(says).to_have_text(
        "When the personal agent of an Admin calls any connector, a safe call can run at once. "
        "Every other call waits for a person."
    )
    over = form.locator("[data-rule-over-limit]")
    form.locator("[name=up_to][value=dangerous]").check()
    expect(over).to_be_visible()
    form.locator("[name=up_to][value=caution]").check()
    expect(over).to_be_hidden()
    form.get_by_role("radio", name="Service agent").check()
    expect(over).to_be_visible()
    form.get_by_role("radio", name="Personal agent").check()
    # Naming a connector means "only these".
    form.get_by_role("checkbox", name="inslim-1.x").check()
    expect(form.get_by_role("radio", name="Only these connectors")).to_be_checked()
    expect(says).to_have_text(
        "When the personal agent of an Admin calls inslim-1.x, a safe or caution call can run "
        "at once. Every other call waits for a person."
    )
    form.get_by_label("Name of the rule").fill("admins-machines")
    form.get_by_role("button", name="Show what changes").click()


def test_a_rule_is_built_and_simulated_before_anybody_asks(signed_in: _Open) -> None:
    with signed_in() as console:
        page = console.page
        console.open("/ui/policy")
        _build_a_rule(page)
        result = page.locator("#policy-rule-result")
        expect(result.get_by_role("button", name="Ask to apply")).to_be_visible()
        expect(result.locator("[data-policy-file-diff]")).to_contain_text(
            "admins-machines: a personal agent with the role Admin runs up to caution on inslim"
        )
        result.get_by_text("Simulate a call with this change").click()
        _pick(page, "#policy-rule-result", "Connector", "inslim")
        _pick(page, "#policy-rule-result", "Operation", "inslim.vm.restart")
        _pick(page, "#policy-rule-result", "Target (optional)", _MACHINES[0])
        result.get_by_role("button", name="Simulate").click()
        expect(result.locator("[data-policy-explain-change]")).to_have_text(
            "This change changes the answer: wait now, run with this change."
        )
        # Nothing changed: the page after a reload has the two old rules.
        console.open("/ui/policy")
        expect(page.locator("[data-policy-agent-rule]")).to_have_count(2)
        console.assert_clean()


def _service_grant_form(console: Console) -> Locator:
    """Open the grant window and fill all but the targets of a service grant."""
    page = console.page
    console.open("/ui/grants")
    page.get_by_role("button", name="Issue a permission grant").click()
    form = page.locator("#grants-create-modal")
    form.locator("[name=kind]").select_option("service")
    form.get_by_label("Principal sub").fill("svc-nightly")
    _pick(page, "#grants-create-modal", "Exact connector ID", "inslim")
    _pick(page, "#grants-create-modal", "Exact operation ID", "inslim.vm.restart")
    form.get_by_label("Reason").fill("Made up.")
    return form


def _targets_of_the_new_grants(tmp_path: Path) -> list[uuid.UUID | None]:
    with Session(create_engine(f"sqlite:///{tmp_path / 'default.db'}")) as session:
        return sorted(
            session.scalars(
                select(ServicePrincipalGrant.target_id).where(
                    ServicePrincipalGrant.principal_sub == "svc-nightly"
                )
            ),
            key=str,
        )


@pytest.mark.parametrize("how", ["picked", "pasted"])
def test_a_target_named_twice_goes_out_once(signed_in: _Open, tmp_path: Path, how: str) -> None:
    ids = [str(_target_id(name)) for name in _MACHINES[:2]]
    with signed_in() as console:
        page = console.page
        form = _service_grant_form(console)
        box = form.locator("[name=target_ids]")
        if how == "picked":
            for name in (*_MACHINES[:2], _MACHINES[0]):
                _pick(page, "#grants-create-modal", "Targets", name)
            expect(box).to_have_value("\n".join(ids))
        else:
            form.get_by_text("Or paste target ids").click()
            box.fill(f"{ids[0]}\n{ids[1]}, {ids[0].upper()}")
        expect(form.locator("[data-grant-target]")).to_have_count(2)
        # Nothing else is touched before the form goes out.
        with page.expect_navigation():
            form.get_by_role("button", name="Issue grant").click()
        console.assert_clean()
    assert _targets_of_the_new_grants(tmp_path) == sorted(map(_target_id, _MACHINES[:2]), key=str)


def test_a_refused_list_that_is_too_long_reads_few_names_and_drops_nothing(
    signed_in: _Open, tmp_path: Path
) -> None:
    pasted = ["no-id", *(str(uuid.UUID(int=n + 1)) for n in range(60))]
    with signed_in() as console:
        page = console.page
        form = _service_grant_form(console)
        form.get_by_text("Or paste target ids").click()
        form.locator("[name=target_ids]").fill("\n".join(pasted))
        asked: list[str] = []
        page.on(
            "requestfinished",
            lambda r: asked.append(r.url) if "/ui/pickers/targets" in r.url else None,
        )
        # The names are read one after the other: the 50th is the last one.
        with page.expect_event(
            "requestfinished", lambda r: r.url.endswith(f"q={pasted[50]}"), timeout=60_000
        ):
            form.get_by_role("button", name="Issue grant").click()
        page.wait_for_timeout(500)
        expect(form.locator("[data-error-for=target_ids]")).to_be_visible()
        assert len(asked) == 50
        assert not any("no-id" in url for url in asked)
        # The person still sees all that they sent, so nothing leaves the list unseen.
        expect(form.locator("[name=target_ids]")).to_have_value("\n".join(pasted))
        console.problems[:] = [p for p in console.problems if "/ui/grants/create" not in p]
        console.assert_clean()
    assert _targets_of_the_new_grants(tmp_path) == []


def test_the_targets_of_a_grant_are_picked_by_name(signed_in: _Open, tmp_path: Path) -> None:
    names = _MACHINES
    with signed_in() as console:
        page = console.page
        form = _service_grant_form(console)
        for name in names:
            _pick(page, "#grants-create-modal", "Targets", name)
        chips = form.locator("[data-grant-target]")
        expect(chips).to_have_count(3)
        form.get_by_role("button", name=f"Remove {names[1]}").click()
        expect(chips).to_have_count(2)

        # A refused form comes back with the ids; the chips show the names again.
        form.get_by_label("Expiry (optional)").fill("yesterday")
        form.get_by_role("button", name="Issue grant").click()
        expect(form.locator("[data-error-for=expires_at]")).to_be_visible()
        expect(chips.first).to_contain_text(names[0])
        expect(chips.nth(1)).to_contain_text(names[2])
        console.problems[:] = [p for p in console.problems if "/ui/grants/create" not in p]
        form.get_by_label("Expiry (optional)").fill("")
        with page.expect_navigation():
            form.get_by_role("button", name="Issue grant").click()
        made = page.locator("[data-grant-id]").filter(has_text="svc-nightly")
        expect(made).to_have_count(2)
        expect(made.filter(has_text=names[2])).to_have_count(1)
        console.assert_clean()
    kept = (_target_id(names[0]), _target_id(names[2]))
    assert _targets_of_the_new_grants(tmp_path) == sorted(kept, key=str)


def test_a_second_tenant_sees_no_rule_grant_edit_or_block(signed_in: _Open) -> None:
    with signed_in(_OTHER) as console:
        for path, empty in (
            ("/ui/policy", "[data-policy-agent-rules-empty]"),
            ("/ui/grants", "text=No grants match this filter."),
            ("/ui/blocked-people", "text=Nobody is blocked."),
        ):
            console.open(path)
            expect(console.page.locator(empty)).to_be_visible()
        console.open("/ui/policy/risk-levels")
        # The edit for the whole install holds here too; those of the other tenant do not.
        edits = console.page.locator("[data-policy-risk-edit]")
        expect(edits).to_have_count(1)
        expect(edits).to_contain_text("whole install")
        console.assert_clean()


@pytest.mark.parametrize("size", _SIZES)
@pytest.mark.parametrize("theme", ["light", "dark"])
def test_every_page_of_the_hub_fits_and_is_readable(
    signed_in: _Open, monkeypatch: pytest.MonkeyPatch, theme: str, size: str
) -> None:
    with signed_in(theme=theme) as console:
        page = console.page
        for path in ("grants", "policy/risk-levels", "roles", "blocked-people", "policy"):
            console.open(f"/ui/{path}")
            tabs = page.get_by_role("navigation", name="Access & Policy pages")
            expect(tabs.get_by_role("link")).to_have_count(5)
            _looks_right(page, f"{path.replace('/', '-')}_{theme}", size)
            text = page.locator("main").inner_text()
            assert not re.search(r"\d{2}:\d{2}:\d{2}[.+]", text), path  # no raw time
        page.set_viewport_size({"width": 1280, "height": 800})
        with monkeypatch.context() as patch:
            patch.setattr(grants_route, "_MAX_OFFSET", 5)
            console.open("/ui/grants?limit=5&offset=5")
        expect(page.get_by_text("Not all grants are shown")).to_be_visible()
        expect(page.get_by_role("link", name="Next")).to_have_count(0)
        _looks_right(page, f"grants-cut_{theme}", size)
        console.open("/ui/policy")
        page.set_viewport_size({"width": 1280, "height": 800})
        _build_a_rule(page)
        expect(page.locator("[data-policy-draft-simulate]")).to_be_visible()
        page.get_by_text("Simulate a call with this change").click()
        _looks_right(page, f"rule-builder_{theme}", size)
        loosens = page.locator("[data-policy-loosening]")
        expect(loosens.get_by_role("alert")).to_contain_text("This change loosens the policy")
        _is_soft(loosens.locator(".alert"))
        if folder := os.environ.get("MEHO_UI_SNAPSHOT_DIR"):
            loosens.screenshot(path=Path(folder) / f"loosening_{theme}_{size}.png")

        console.open("/ui/policy")
        page.set_viewport_size({"width": 1280, "height": 800})
        upload = page.locator("[data-policy-file]")
        upload.locator("[name=file]").set_input_files(
            {"name": "p.yaml", "mimeType": "text/yaml", "buffer": b"policy: v1\nmade_up: 1\n"}
        )
        upload.get_by_role("button", name="Show what changes").click()
        expect(upload.locator(".alert.alert-soft.alert-error").first).to_be_visible()
        _looks_right(page, f"policy-refused_{theme}", size)
        console.assert_clean()


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_the_grant_window_with_chosen_targets_fits(signed_in: _Open, theme: str) -> None:
    with signed_in(theme=theme) as console:
        page = console.page
        for size, (width, height) in _SIZES.items():
            console.open("/ui/grants")
            page.set_viewport_size({"width": width, "height": height})
            page.get_by_role("button", name="Issue a permission grant").click()
            page.locator("#grants-create-modal [name=kind]").select_option("service")
            for name in _MACHINES:
                _pick(page, "#grants-create-modal", "Targets", name)
            if folder := os.environ.get("MEHO_UI_SNAPSHOT_DIR"):
                page.screenshot(path=Path(folder) / f"grant-window_{theme}_{size}.png")
            box = page.locator("#grants-create-modal .modal-box").bounding_box()
            assert box is not None and box["y"] >= 0 and box["y"] + box["height"] <= height
            # The window itself covers the page, so it is wider than the part it sits in.
            found = [f for f in page.evaluate(_STICKS_OUT) if not f.startswith("dialog ")]
            assert found == []
            note = page.locator("#grants-create-modal .alert")
            note.scroll_into_view_if_needed()
            _is_soft(note)
            if folder := os.environ.get("MEHO_UI_SNAPSHOT_DIR"):
                page.screenshot(path=Path(folder) / f"grant-window-note_{theme}_{size}.png")
            # The focus ring of the search field touches the label above it.
            page.evaluate("document.activeElement.blur()")
            assert too_low(page_text(page)) == []
        console.assert_clean()
