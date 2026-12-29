# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The "Policy" page of the web console (``GET /ui/policy``): the read parts.

The forms of the page are tested in :mod:`tests.test_ui_policy_editor`.

Each test runs the whole path: the person signs in through the console's
own sign-in and callback routes (the identity provider is faked), then
calls the real console app (:data:`meho_backplane.main.app`) with the
session cookie the callback set. The data helpers come from the review
drawer suite (its autouse fixture applies by import).
"""

from __future__ import annotations

import asyncio
import re
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from types import MappingProxyType
from urllib.parse import parse_qs, urlparse

import httpx2
import pytest
import respx
from fastapi.testclient import TestClient

from meho_backplane.auth.jwt import clear_jwks_cache
from meho_backplane.auth.operator import TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import OperationPolicyOverride, TenantPolicy
from meho_backplane.main import app as console_app
from meho_backplane.policy import fixed_rules
from meho_backplane.ui.auth import SESSION_COOKIE_NAME
from meho_backplane.ui.csrf import CSRF_COOKIE_NAME
from meho_backplane.ui.paths import templates_dir
from meho_backplane.ui.routes.policy import POLICY_NEEDS_ADMIN, build_policy_router
from meho_backplane.ui.routes.policy import page as page_route
from tests._oidc_jwt_helpers import make_rsa_keypair, mint_token, public_jwks
from tests.test_ui_auth_flow import (
    _mock_oidc_metadata,
    _patch_oauth_token_transport,
    sign_in_return_url,
)
from tests.test_ui_connectors_registry_review import (  # noqa: F401 -- the autouse fixture applies by import
    _CONNECTOR_ID,
    _OP_ADMIN,
    _OP_ID,
    _OP_OPERATOR,
    _TENANT_A,
    _bff_env,
    _edit_headers,
    _seed_connector,
    _seed_tenant,
    _store_policy_edit,
    get_settings_cache_clear,
)

_MENU_LINK = 'href="/ui/policy"'
_RISK_LEVELS = "/ui/policy/risk-levels"
_TENANT_B = uuid.UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")


@contextmanager
def _signed_in(
    monkeypatch: pytest.MonkeyPatch,
    role: TenantRole,
    *,
    sub: str = _OP_ADMIN,
    platform_admin: bool | None = None,
    fresh_sign_in: bool = True,
    principal_kind: str | None = None,
    tenant_id: uuid.UUID = _TENANT_A,
) -> Iterator[tuple[TestClient, str]]:
    """Sign in through ``/ui/auth/login`` and ``/ui/auth/callback``.

    Yields the client, which holds the session cookie, and the CSRF token.
    ``fresh_sign_in=False`` gives a token with no sign-in time.
    """
    key = make_rsa_keypair("policy-page-kid")
    access_token = mint_token(
        key,
        sub=sub,
        tenant_id=str(tenant_id),
        tenant_role=role.value,
        platform_admin=platform_admin,
        fresh_sign_in=fresh_sign_in,
        principal_kind=principal_kind,
    )
    clear_jwks_cache()
    with respx.mock(assert_all_called=False) as mock_router:
        _mock_oidc_metadata(mock_router, jwks=public_jwks(key))
        _patch_oauth_token_transport(
            monkeypatch,
            httpx2.Response(
                200,
                json={
                    "access_token": access_token,
                    "refresh_token": "made-up-refresh-token",
                    "expires_in": 3600,
                    "token_type": "Bearer",
                },
            ),
        )
        client = TestClient(console_app, base_url="https://testserver", follow_redirects=False)
        login = client.get("/ui/auth/login?return_to=/ui/")
        assert login.status_code in (302, 303, 307), login.text
        state = parse_qs(urlparse(login.headers["location"]).query)["state"][0]
        callback = client.get(f"/ui/auth/callback?code=made-up-code&state={state}")
        assert sign_in_return_url(callback) == "/ui/"
        assert SESSION_COOKIE_NAME in callback.cookies
        # A console page sets the CSRF cookie on its answer. On an install
        # with no target, an admin's `/ui/` goes on to the settings page.
        client.get("/ui/", follow_redirects=True)
        csrf = client.cookies.get(CSRF_COOKIE_NAME)
        assert csrf, "the console set no CSRF cookie"
        yield client, csrf


def _get_as(
    monkeypatch: pytest.MonkeyPatch, role: TenantRole, *paths: str, sub: str = _OP_ADMIN
) -> list[str | int]:
    """GET each of *paths* as a person who signed in with *role*; status and text of each."""
    with _signed_in(monkeypatch, role, sub=sub) as (client, _csrf):
        answers: list[str | int] = []
        for path in paths:
            response = client.get(path)
            answers += [response.status_code, response.text]
        return answers


def test_page_lists_every_fixed_rule(monkeypatch: pytest.MonkeyPatch) -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    status, text = _get_as(monkeypatch, TenantRole.TENANT_ADMIN, "/ui/policy")
    assert status == 200, text
    assert isinstance(text, str)
    assert "data-policy-fixed-rules" in text
    for rule_id, sentence in fixed_rules.FIXED_RULES.items():
        assert f'data-policy-fixed-rule="floor:{rule_id}"' in text
        assert f">floor:{rule_id}<" in text
        assert sentence.replace("'", "&#39;") in text
    assert text.count("data-policy-fixed-rule=") == len(fixed_rules.FIXED_RULES)


def test_fixed_rules_come_from_the_module_not_a_copy(monkeypatch: pytest.MonkeyPatch) -> None:
    """The page reads ``FIXED_RULES`` when it renders: a changed module shows on the page."""
    _seed_tenant(_TENANT_A, "tenant-a")
    monkeypatch.setattr(
        fixed_rules,
        "FIXED_RULES",
        MappingProxyType({"made_up_rule": "A made-up rule only this test knows."}),
    )
    status, text = _get_as(monkeypatch, TenantRole.TENANT_ADMIN, "/ui/policy")
    assert status == 200, text
    assert 'data-policy-fixed-rule="floor:made_up_rule"' in text
    assert "A made-up rule only this test knows." in text
    assert "floor:credential_waits" not in text


def test_page_lists_the_risk_level_edits(monkeypatch: pytest.MonkeyPatch) -> None:
    """An approved edit of one operation shows on the page, with reason, who and when."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_connector(tenant_id=_TENANT_A, safety_level="caution", requires_approval=True)
    with _signed_in(monkeypatch, TenantRole.TENANT_ADMIN) as (client, _csrf):
        empty = client.get(_RISK_LEVELS)
        _store_policy_edit(safety_level="dangerous", reason="touches shared storage")
        page = client.get(_RISK_LEVELS)
    assert empty.status_code == 200, empty.text
    assert "data-policy-risk-edits-empty" in empty.text
    assert page.status_code == 200, page.text
    assert "data-policy-risk-edits-empty" not in page.text
    row = re.search(r'<tr data-policy-risk-edit data-op-id="([^"]+)">(.*?)</tr>', page.text, re.S)
    assert row is not None, page.text
    assert row.group(1) == _OP_ID
    cells = row.group(2)
    assert _CONNECTOR_ID in cells
    assert "dangerous" in cells
    assert "touches shared storage" in cells
    assert _OP_ADMIN in cells
    at = re.search(r'<time datetime="[^"]+"[^>]*>(.*?)</time>', cells)
    assert at is not None, cells
    text = re.sub(r"<[^>]+>", "", at.group(1))
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2} UTC", text)


def test_the_admin_of_another_tenant_sees_no_risk_level_edit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_tenant(_TENANT_B, "tenant-b")
    _seed_connector(tenant_id=_TENANT_A, safety_level="caution", requires_approval=True)
    _store_policy_edit(safety_level="dangerous", reason="touches shared storage")
    with _signed_in(monkeypatch, TenantRole.TENANT_ADMIN, tenant_id=_TENANT_B) as (client, _csrf):
        other = client.get(_RISK_LEVELS)
    assert other.status_code == 200, other.text
    assert "data-policy-risk-edits-empty" in other.text
    assert "touches shared storage" not in other.text and _OP_ID not in other.text


@pytest.mark.parametrize(
    ("mine", "other"), [(_TENANT_A, _TENANT_B), (_TENANT_B, _TENANT_A)], ids=["a", "b"]
)
def test_a_platform_admin_sees_only_the_risk_level_edits_of_the_current_tenant(
    monkeypatch: pytest.MonkeyPatch, mine: uuid.UUID, other: uuid.UUID
) -> None:
    """A Platform Admin may read every tenant, but the page says "this tenant"."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_tenant(_TENANT_B, "tenant-b")
    edits = {None: "for the install", _TENANT_A: "for tenant a", _TENANT_B: "for tenant b"}

    async def _store() -> None:
        async with get_sessionmaker()() as session, session.begin():
            for tenant_id, reason in edits.items():
                session.add(
                    OperationPolicyOverride(
                        tenant_id=tenant_id,
                        product="vmware",
                        version="9.0",
                        impl_id="vmware-rest",
                        op_id="GET:/made-up",
                        safety_level="dangerous",
                        reason=reason,
                        set_by_sub="fixture",
                    )
                )

    asyncio.run(_store())
    with _signed_in(monkeypatch, TenantRole.TENANT_ADMIN, platform_admin=True, tenant_id=mine) as (
        client,
        _csrf,
    ):
        page = client.get(_RISK_LEVELS)
    assert page.status_code == 200, page.text
    rows = re.findall(r"<tr data-policy-risk-edit data-op-id.*?</tr>", page.text, re.S)
    assert len(rows) == 2
    for row in rows:
        assert ("whole install" in row) == (edits[None] in row)
        assert ("this tenant" in row) == (edits[mine] in row)
    assert edits[other] not in page.text


@pytest.mark.parametrize(
    "role", [TenantRole.READ_ONLY, TenantRole.OPERATOR], ids=["reader", "operator"]
)
def test_the_risk_levels_are_refused_to_everyone_but_an_admin(
    monkeypatch: pytest.MonkeyPatch, role: TenantRole
) -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    status, text = _get_as(monkeypatch, role, _RISK_LEVELS, sub=_OP_OPERATOR)
    assert status == 403
    assert "data-policy-risk-edits" not in str(text)


def _level_row(page: str, level: str) -> str:
    row = re.search(rf'<tr data-risk-level="{level}">(.*?)</tr>', page, re.S)
    assert row is not None, page
    return row.group(1)


def test_the_risk_levels_say_who_approves_and_never_guess(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With a stored policy that cannot be read, everything above safe waits."""
    _seed_tenant(_TENANT_A, "tenant-a")
    with _signed_in(monkeypatch, TenantRole.TENANT_ADMIN) as (client, _csrf):
        readable = client.get(_RISK_LEVELS).text
        _store_a_policy_that_cannot_be_read()
        damaged = client.get(_RISK_LEVELS).text
    assert "cannot be read" not in readable
    assert _level_row(readable, "safe").count("runs at once") == 2
    for level in ("caution", "dangerous", "destructive"):
        assert "runs at once" not in _level_row(readable, level)
    assert "Operator" in _level_row(readable, "caution")
    assert "The stored policy of this tenant cannot be read." in damaged
    assert "Platform Admin" in _level_row(damaged, "caution")
    for level in ("safe", "caution", "dangerous", "destructive"):
        assert "runs at once" not in _level_row(damaged, level)


def test_page_forms_post_with_htmx_and_have_no_inline_script(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The forms post with htmx and their own CSRF header; the page has no inline script."""
    _seed_tenant(_TENANT_A, "tenant-a")
    with _signed_in(monkeypatch, TenantRole.TENANT_ADMIN) as (client, csrf):
        response = client.get("/ui/policy")
    assert response.status_code == 200, response.text
    page = re.search(r"<section[^>]*data-policy-page.*", response.text, re.S)
    assert page is not None, response.text
    content = page.group(0)
    assert "<script" not in content.split("</main>")[0]
    assert not re.search(r"\son[a-z]+=", content)
    assert 'hx-post="/ui/policy/file/preview"' in content
    assert 'hx-post="/ui/policy/explain"' in content
    tokens = content.count(f'"X-CSRF-Token": "{client.cookies.get(CSRF_COOKIE_NAME)}"')
    assert tokens == content.count("<form hx-post=") >= 4
    assert csrf
    methods = {m for route in build_policy_router().routes for m in getattr(route, "methods", ())}
    assert methods == {"GET", "POST"}


def test_default_install_shows_the_page_and_its_menu_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    """On a default install, a tenant admin has the page and its menu entry."""
    _seed_tenant(_TENANT_A, "tenant-a")
    page_status, page_text, other_status, other_text, missing_status, _missing = _get_as(
        monkeypatch,
        TenantRole.TENANT_ADMIN,
        "/ui/policy",
        "/ui/connectors/overrides",
        "/ui/no-such-page",
    )
    assert page_status == 200, page_text
    assert "data-policy-page" in str(page_text)
    assert _MENU_LINK in str(page_text)
    assert other_status == 200, other_text
    assert _MENU_LINK in str(other_text)
    assert missing_status == 404


@pytest.mark.parametrize(
    ("role", "sub", "status", "marker"),
    [
        pytest.param(
            TenantRole.TENANT_ADMIN, _OP_ADMIN, 200, "data-policy-fixed-rules", id="case5-admin"
        ),
        pytest.param(
            TenantRole.READ_ONLY, _OP_OPERATOR, 403, "operator_required", id="case6-reader"
        ),
        pytest.param(
            TenantRole.OPERATOR, _OP_OPERATOR, 403, POLICY_NEEDS_ADMIN, id="case7-operator"
        ),
    ],
)
def test_policy_page_answers_by_role(
    monkeypatch: pytest.MonkeyPatch, role: TenantRole, sub: str, status: int, marker: str
) -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    got_status, text = _get_as(monkeypatch, role, "/ui/policy", sub=sub)
    assert got_status == status, text
    assert marker in str(text)
    if status == 200:
        assert "data-policy-fixed-rules" in str(text)


@pytest.mark.parametrize(
    ("role", "refusal"),
    [(TenantRole.OPERATOR, POLICY_NEEDS_ADMIN), (TenantRole.READ_ONLY, "operator_required")],
)
def test_page_is_refused_to_a_person_who_may_not_read_the_overrides(
    monkeypatch: pytest.MonkeyPatch, role: TenantRole, refusal: str
) -> None:
    """The same check as the override report: an Operator or a Reader gets 403 on both."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_connector(tenant_id=_TENANT_A, safety_level="caution", requires_approval=True)
    status, text, report_status, report_text = _get_as(
        monkeypatch, role, "/ui/policy", "/ui/connectors/overrides", sub=_OP_OPERATOR
    )
    assert report_status == 403
    assert status == 403
    assert isinstance(text, str)
    assert refusal in text
    assert "data-policy-fixed-rules" not in text
    assert "data-policy-risk-edits" not in text
    assert "floor:" not in text
    assert _MENU_LINK not in text
    assert _MENU_LINK not in str(report_text)


def test_fixed_rules_lead_line_says_what_a_fixed_rule_is(monkeypatch: pytest.MonkeyPatch) -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    status, text = _get_as(monkeypatch, TenantRole.TENANT_ADMIN, "/ui/policy")
    assert status == 200, text
    words = " ".join(str(text).split())
    assert (
        "A fixed rule is one of MEHO's own checks. These checks decide whether a call runs "
        "or waits for a person. Nothing after them lets a call run where they make it wait: "
        "no standing grant, no run approval and no policy rule." in words
    )
    assert "These rules always hold" not in words
    assert "No policy and no admin can lower them" not in words


def test_first_line_names_the_parts_and_says_an_import_waits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    status, text = _get_as(monkeypatch, TenantRole.TENANT_ADMIN, "/ui/policy")
    assert status == 200, text
    words = " ".join(str(text).split())
    first_line = (
        "Build a rule for agents, try a call, and then ask for the change. "
        "Every change waits for approval."
    )
    assert first_line in words
    old_line = "The rules that decide which operations run at once and which wait for a person"
    assert old_line not in words


@pytest.mark.parametrize("damaged", ["tenant", "install"])
def test_a_mistake_in_another_part_of_the_policy_never_lowers_who_approves(
    monkeypatch: pytest.MonkeyPatch, damaged: str
) -> None:
    """The page names the role the approve rule asks for, whatever else cannot be read."""
    _seed_tenant(_TENANT_A, "tenant-a")
    stricter = {"approvals": {"levels": {"caution": "Admin", "dangerous": "Platform Admin"}}}
    if damaged == "tenant":
        _store_tenant_policy({**stricter, "agents": "damaged"})
    else:
        _store_tenant_policy(stricter)
        monkeypatch.setattr(
            "meho_backplane.policy.service.builtin_install_document", lambda: {"limits": "damaged"}
        )
        monkeypatch.setattr(page_route, "builtin_install_document", lambda: {"limits": "damaged"})
    with _signed_in(monkeypatch, TenantRole.TENANT_ADMIN) as (client, _csrf):
        page = client.get(_RISK_LEVELS)
    assert page.status_code == 200, page.text
    shown = [
        re.sub(r"<[^>]+>", "", _level_row(page.text, level).rsplit("<td>", 1)[1]).strip()
        for level in ("safe", "caution", "dangerous", "destructive")
    ]
    assert shown == ["Operator", "Admin", "Platform Admin", "Admin"]


_RUNS_ALL = {
    "agents": [
        {"name": f"all-{caller}", "caller": caller, "roles": ["Operator"], "up_to": "caution"}
        for caller in ("personal_agent", "service_agent")
    ]
    + [
        {"name": f"admin-{caller}", "caller": caller, "roles": ["Admin"], "up_to": "dangerous"}
        for caller in ("personal_agent", "service_agent")
    ]
}


@pytest.mark.parametrize(
    ("install", "personal", "service"),
    [
        pytest.param(
            {"limits": {"personal_agent": "dangerous", "service_agent": "dangerous"}},
            ["safe", "caution", "dangerous"],
            ["safe", "caution", "dangerous"],
            id="limits-above-the-rules",
        ),
        pytest.param(
            {"limits": {"personal_agent": "safe", "service_agent": "caution"}},
            ["safe"],
            ["safe", "caution"],
            id="limits-lowered-later",
        ),
        pytest.param({}, ["safe"], ["safe"], id="no-limits"),
        pytest.param({"limits": "damaged"}, ["safe"], ["safe"], id="limits-not-readable"),
        pytest.param(
            {"limits": {"personal_agent": "destructive", "service_agent": 42}},
            ["safe"],
            ["safe"],
            id="limit-values-not-readable",
        ),
    ],
)
def test_a_rule_above_the_outer_limit_never_shows_as_running(
    monkeypatch: pytest.MonkeyPatch,
    install: dict[str, object],
    personal: list[str],
    service: list[str],
) -> None:
    """Both pages show what a real call does: it waits above the limit of the install."""
    _seed_tenant(_TENANT_A, "tenant-a")
    _store_tenant_policy(_RUNS_ALL)
    _store_tenant_policy(install, tenant_id=None)
    with _signed_in(monkeypatch, TenantRole.TENANT_ADMIN) as (client, _csrf):
        risk_levels = client.get(_RISK_LEVELS)
        policy = client.get("/ui/policy")
    assert (risk_levels.status_code, policy.status_code) == (200, 200)
    for at, (column, runs) in enumerate((("personal_agent", personal), ("service_agent", service))):
        shown = {
            level: "runs at once" in _level_row(risk_levels.text, level).split("<td>")[at + 1]
            for level in ("safe", "caution", "dangerous", "destructive")
        }
        assert [level for level, at_once in shown.items() if at_once] == runs
        grid_row = policy.text.split(f'data-policy-grid-row="{column}"', 1)[1].split("</tr>")[0]
        assert re.findall(r'data-policy-cell="(\w+)"', grid_row) == [
            "run" if level in runs else "wait" for level in ("caution", "dangerous")
        ]


def test_the_rules_of_one_tenant_let_nothing_run_in_another(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_tenant(_TENANT_B, "tenant-b")
    _store_tenant_policy(_RUNS_ALL)
    _store_tenant_policy(
        {"limits": {"personal_agent": "dangerous", "service_agent": "dangerous"}}, tenant_id=None
    )
    with _signed_in(monkeypatch, TenantRole.TENANT_ADMIN, tenant_id=_TENANT_B) as (client, _csrf):
        page = client.get(_RISK_LEVELS)
    assert page.status_code == 200, page.text
    assert _level_row(page.text, "safe").count("runs at once") == 2
    for level in ("caution", "dangerous", "destructive"):
        assert "runs at once" not in _level_row(page.text, level)


def _store_a_policy_that_cannot_be_read() -> None:
    _store_tenant_policy({"approvals": {"levels": {"dangerous": 42}}})


def _store_tenant_policy(
    document: dict[str, object], *, tenant_id: uuid.UUID | None = _TENANT_A
) -> None:
    """Write a stored policy row by hand: no route can store a part MEHO cannot read.

    ``tenant_id=None`` is the policy of the install.
    """

    async def _do() -> None:
        async with get_sessionmaker()() as session, session.begin():
            session.add(
                TenantPolicy(
                    tenant_id=tenant_id,
                    document=document,
                    set_by_sub="fixture",
                )
            )

    asyncio.run(_do())


def test_page_says_when_the_stored_policy_cannot_be_read(monkeypatch: pytest.MonkeyPatch) -> None:
    with _signed_in(monkeypatch, TenantRole.TENANT_ADMIN) as (client, _csrf):
        readable = client.get("/ui/policy")
        _store_a_policy_that_cannot_be_read()
        damaged = client.get("/ui/policy")
    assert readable.status_code == 200
    assert "data-policy-not-readable" not in readable.text
    assert damaged.status_code == 200
    page = " ".join(damaged.text.split())
    assert "data-policy-not-readable" in page
    assert "The stored policy of this tenant cannot be read." in page
    assert "only a Platform Admin may approve it" in page
    assert "A Platform Admin must store the policy again" in page
    assert "data-policy-fixed-rules" in page


@pytest.mark.parametrize("folder", ["grants", "policy", "principal_blocks", "roles"])
def test_no_message_of_the_access_hub_is_a_solid_block_of_colour(folder: str) -> None:
    """A solid alert outshines the whole page in the dark theme."""
    pages = sorted((templates_dir() / folder).glob("*.html"))
    assert pages
    alerts = [
        (page.name, classes)
        for page in pages
        for classes in re.findall(r'class="([^"]*\balert alert-[^"]*)"', page.read_text())
    ]
    assert [alert for alert in alerts if "alert-soft" not in alert[1]] == []
