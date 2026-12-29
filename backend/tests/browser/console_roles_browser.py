# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""What each console role gets, and does not get, in a real browser.

Four people of one tenant sign in to the production app
(:data:`meho_backplane.main.app`, with its middleware and its error pages): a
Reader, an Operator, an Admin and a Platform Admin. :data:`PAGES` names, for
each page, the lowest role that opens it, and for each control on it the lowest
role that sees it. So one table gives both halves for every role: the page
opens, or its address is refused with a page that says so.

``test_ui_operator_read_floor.py`` checks the status of every route without a
browser. Here: what the person sees, and that nothing goes wrong on the way. A
script error, a console error (the browser reports a blocked script or picture
as one), an unwanted error status or a secret in the page fails the test.

All records and secrets are made up. No target or connector is called.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from itertools import product

import pytest
import respx
from cryptography.fernet import Fernet
from playwright.sync_api import Browser, ConsoleMessage, Locator, Response, expect, sync_playwright

from meho_backplane.auth.jwt import clear_jwks_cache
from meho_backplane.auth.operator import TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import (
    AgentDefinition,
    ApprovalRequest,
    DocCollection,
    Document,
    EventSource,
    RunbookTemplate,
    ScheduledTrigger,
    ServicePrincipalGrant,
    Target,
    Tenant,
    TenantConvention,
)
from meho_backplane.main import app
from meho_backplane.settings import get_settings
from meho_backplane.ui.auth.flow import clear_discovery_cache
from meho_backplane.ui.auth.session_store import create_session, reset_fernet_cache_for_testing
from meho_backplane.ui.csrf import CSRF_COOKIE_NAME, CSRF_FORM_FIELD
from meho_backplane.ui.navigation import WORKSPACES
from meho_backplane.ui.routes.policy.edit import POLICY_NEEDS_ADMIN
from meho_backplane.ui.routes.policy.limits_edit import LIMITS_NEED_PLATFORM_ADMIN
from tests._oidc_jwt_helpers import (
    AUDIENCE,
    ISSUER,
    make_rsa_keypair,
    mint_token,
    mock_discovery_and_jwks,
    public_jwks,
)
from tests.browser._console import Console, open_console, serve_console

READER, OPERATOR, ADMIN, PLATFORM_ADMIN = "reader", "operator", "admin", "platform-admin"
#: The lowest role first. ``(role in the tenant, platform admin claim)``: the
#: Platform Admin is only a Reader in the tenant, so the claim alone counts.
ROLES: dict[str, tuple[TenantRole, bool]] = {
    READER: (TenantRole.READ_ONLY, False),
    OPERATOR: (TenantRole.OPERATOR, False),
    ADMIN: (TenantRole.TENANT_ADMIN, False),
    PLATFORM_ADMIN: (TenantRole.READ_ONLY, True),
}
_RANK = {role: rank for rank, role in enumerate(ROLES)}

_TENANT = uuid.UUID("11111111-1111-1111-1111-111111111111")
_OTHER = uuid.UUID("22222222-2222-2222-2222-222222222222")
#: A word in the name of every record of the tenant, and in nothing else.
_WORD = {_TENANT: "amberwharf", _OTHER: "cobaltmill"}
_NAME = {_TENANT: "First tenant", _OTHER: "Second tenant"}

#: Stands for every secret that MEHO keeps on the server. No page shows it.
_SECRET = "made-up-secret-7f3a9c51"


class PageFaultError(AssertionError):
    """The page is there, but something went wrong on it."""


@dataclass(frozen=True)
class PageRule:
    """One page: its title, who opens it, and who sees each control on it."""

    path: str
    title: str
    lowest: str
    #: The text of a button or link, or a CSS selector in ``[]`` -> the lowest role.
    controls: dict[str, str] = field(default_factory=dict)
    #: Why the page is not opened here for a role that may open it. It is
    #: still refused for the others.
    refusal_only: str = ""


_FRAGMENT = "a part of a page; its button is checked on the page"

#: ``{word}`` is the word of the tenant, ``{trigger}`` the id of its trigger.
PAGES: dict[str, tuple[PageRule, ...]] = {
    "console": (
        PageRule("/ui/", "Overview", READER),
        PageRule("/ui/get-started", "Get started", OPERATOR),
        PageRule("/ui/first-start", "First-start checks", ADMIN),
        PageRule("/ui/broadcast", "Live broadcast", OPERATOR),
        PageRule("/ui/approvals", "Pending approvals", OPERATOR),
        PageRule("/ui/approvals/history", "Approval history", OPERATOR),
        PageRule("/ui/approvals/notifications", "Chat channels", ADMIN),
        PageRule("/ui/run-approvals", "Run approvals", OPERATOR),
        PageRule("/ui/audit", "Audit timeline", OPERATOR),
        PageRule("/ui/operations", "Run operation", OPERATOR),
        PageRule(
            "/ui/connectors",
            "Targets",
            OPERATOR,
            {"View": OPERATOR, "Add target": ADMIN, "Bulk import": ADMIN},
        ),
        PageRule("/ui/connectors/create", "", ADMIN, refusal_only=_FRAGMENT),
        PageRule("/ui/connectors/target-form/new", "Add target", ADMIN, {"Next: login": ADMIN}),
        PageRule("/ui/connectors/import", "Bulk import targets", ADMIN, {"Preview import": ADMIN}),
        PageRule("/ui/connectors/overrides", "Operations running with reduced approval", ADMIN),
        PageRule(
            "/ui/connectors/target/{word}-target",
            "{word}-target",
            OPERATOR,
            {"Edit": ADMIN, "Delete": ADMIN, "Test connection": ADMIN},
        ),
        PageRule(
            "/ui/connectors/registry",
            "Connectors",
            OPERATOR,
            {"Review": OPERATOR, "Ingest": ADMIN, "Enable": ADMIN, "Disable": ADMIN},
        ),
        PageRule("/ui/connectors/registry/ingest", "", ADMIN, refusal_only=_FRAGMENT),
    ),
    "admin": (
        PageRule("/ui/blocked-people", "Blocked people", ADMIN, {"Block login": ADMIN}),
        PageRule("/ui/roles", "Roles", OPERATOR, {"People and roles": ADMIN}),
        PageRule(
            "/ui/roles/people", "", ADMIN, refusal_only="it reads the people from a login server"
        ),
        PageRule("/ui/runners", "Runners", OPERATOR),
        PageRule("/ui/keycloak", "Keycloak", OPERATOR),
        PageRule("/ui/vault", "Vault", OPERATOR),
        PageRule("/ui/pairing", "Pairing", OPERATOR),
        PageRule("/ui/settings", "Settings file", ADMIN, {"Export": ADMIN, "Show preview": ADMIN}),
        PageRule(
            "/ui/policy",
            "Policy",
            ADMIN,
            {
                "Add a rule": ADMIN,
                "[data-policy-file-preview]": ADMIN,
                "[data-policy-approvals-levels-form]": ADMIN,
                "[data-policy-limits]": ADMIN,
                "[data-policy-limits-form]": PLATFORM_ADMIN,
            },
        ),
        PageRule(
            "/ui/policy/risk-levels",
            "Risk levels",
            ADMIN,
            {"Classify operations": ADMIN, "Change a risk level": ADMIN},
        ),
        PageRule("/ui/policy/classify", "Classify operations", ADMIN, {"Show what changes": ADMIN}),
        PageRule("/ui/policy/agents/form", "", ADMIN, refusal_only=_FRAGMENT),
    ),
    "automation": (
        PageRule("/ui/automation", "Automation add-on", READER),
        PageRule(
            "/ui/scheduler",
            "Schedules & Triggers",
            OPERATOR,
            {"View": OPERATOR, "New schedule or trigger": ADMIN, "Cancel": ADMIN},
        ),
        PageRule("/ui/scheduler/create", "", ADMIN, refusal_only=_FRAGMENT),
        PageRule("/ui/scheduler/{trigger}", "cron", OPERATOR, {"Cancel trigger": ADMIN}),
        PageRule(
            "/ui/event-sources",
            "Event sources",
            OPERATOR,
            {"New event source": ADMIN, "Edit": ADMIN, "Delete": ADMIN},
        ),
        PageRule("/ui/event-sources/new", "New event source", ADMIN, {"Create": ADMIN}),
        PageRule(
            "/ui/event-sources/{word}-source/edit", "Edit event source", ADMIN, {"Save": ADMIN}
        ),
        PageRule("/ui/runbooks", "Runbooks", OPERATOR, {"View": OPERATOR, "Deprecate": ADMIN}),
        PageRule("/ui/runbooks/new", "New runbook", ADMIN, {"Create draft": ADMIN}),
        PageRule(
            "/ui/runbooks/{word}-runbook",
            "{word}-runbook",
            OPERATOR,
            {"Deprecate": ADMIN, "Edit (forks draft)": ADMIN},
        ),
        PageRule(
            "/ui/runbooks/{word}-runbook/edit",
            "Edit {word}-runbook",
            ADMIN,
            {"Save changes": ADMIN},
        ),
        PageRule("/ui/runbooks/runs", "Runbook runs", OPERATOR, {"Start run": OPERATOR}),
        PageRule("/ui/checks", "Health & Sensors", OPERATOR),
        # The old address leads to the page above.
        PageRule("/ui/sensors", "Health & Sensors", OPERATOR),
        PageRule("/ui/topology/estate", "Topology", OPERATOR),
    ),
    "grants": (
        PageRule(
            "/ui/agents",
            "Agents",
            OPERATOR,
            {"View": OPERATOR, "Runs": OPERATOR, "New agent": ADMIN, "Disable": ADMIN},
        ),
        PageRule(
            "/ui/agents/{word}-agent",
            "{word}-agent",
            OPERATOR,
            {
                "Runs": OPERATOR,
                "Identity": OPERATOR,
                "Run": OPERATOR,
                "Grants": ADMIN,
                "Edit": ADMIN,
                "Delete": ADMIN,
            },
        ),
        PageRule("/ui/agents/{word}-agent/runs", "{word}-agent", OPERATOR, {"Grants": ADMIN}),
        PageRule("/ui/agents/{word}-agent/identity", "{word}-agent", OPERATOR, {"Grants": ADMIN}),
        PageRule(
            "/ui/agents/{word}-agent/grants",
            "{word}-agent",
            ADMIN,
            {"New grant": ADMIN, "Elevate": ADMIN},
        ),
        PageRule("/ui/agents/create", "", ADMIN, refusal_only=_FRAGMENT),
        PageRule("/ui/agents/runs", "Agent runs", OPERATOR),
        PageRule(
            "/ui/agents/principals", "Agent principals", OPERATOR, {"Register principal": ADMIN}
        ),
        PageRule(
            "/ui/agents/grants", "Agent grants", ADMIN, {"New grant": ADMIN, "Elevate": ADMIN}
        ),
        PageRule("/ui/agents/grants/create", "", ADMIN, refusal_only=_FRAGMENT),
        PageRule(
            "/ui/grants",
            "Permission grants",
            OPERATOR,
            {"Apply filters": OPERATOR, "Issue grant": ADMIN, "Revoke": ADMIN},
        ),
        PageRule("/ui/grants/create", "", ADMIN, refusal_only=_FRAGMENT),
    ),
    "knowledge": (
        PageRule("/ui/memory", "Memory", READER, {"Create": READER}),
        PageRule("/ui/kb", "Knowledge Base", OPERATOR, {"New entry": OPERATOR, "View": OPERATOR}),
        PageRule("/ui/kb/{word}-entry", "{word}-entry", OPERATOR, {"Show history": OPERATOR}),
        PageRule("/ui/kb/{word}-entry/edit", "Edit {word}-entry", ADMIN, {"Save": ADMIN}),
        PageRule("/ui/kb/upload", "", ADMIN, refusal_only="see _FAULTY"),
        PageRule("/ui/corpus", "Docs Corpus", OPERATOR),
        PageRule(
            "/ui/corpus/collections",
            "Docs Corpus",
            OPERATOR,
            {"View": OPERATOR, "Register collection": ADMIN},
        ),
        PageRule("/ui/corpus/collections/register", "", ADMIN, refusal_only=_FRAGMENT),
        PageRule(
            "/ui/corpus/collections/{word}-docs",
            "{word}-docs",
            OPERATOR,
            {"Disable": ADMIN, "Re-probe": ADMIN},
        ),
        PageRule(
            "/ui/conventions",
            "Conventions",
            OPERATOR,
            {"View": OPERATOR, "New convention": ADMIN},
        ),
        PageRule("/ui/conventions/create", "", ADMIN, refusal_only=_FRAGMENT),
        PageRule(
            "/ui/conventions/{word}-convention",
            "{word} convention",
            OPERATOR,
            {"History": OPERATOR, "Edit": ADMIN, "Delete": ADMIN},
        ),
        PageRule("/ui/retrieval", "Retrieval", OPERATOR, {"Run": OPERATOR}),
    ),
}

#: Pages that open but have a script fault today: the page, its title, a
#: control, the lowest role that opens it, the fault.
_FAULTY = (
    pytest.param(
        PageRule("/ui/kb/upload", "Upload Knowledge Entries", ADMIN, {"Browse files": ADMIN}),
        id="upload",
        marks=pytest.mark.xfail(
            strict=True,
            raises=PageFaultError,
            reason="an apostrophe in a comment ends the x-data attribute of the page, so its "
            "script never starts; and a text reads files[0].name while no file is chosen",
        ),
    ),
)

#: Pages of one record: another tenant gets "Page not found".
_RECORDS = (
    "/ui/approvals/{approval}",
    "/ui/connectors/target/{word}-target",
    "/ui/agents/{word}-agent",
    "/ui/agents/{word}-agent/runs",
    "/ui/agents/{word}-agent/identity",
    "/ui/agents/{word}-agent/grants",
    "/ui/scheduler/{trigger}",
    "/ui/event-sources/{word}-source/edit",
    "/ui/runbooks/{word}-runbook",
    "/ui/runbooks/{word}-runbook/edit",
    "/ui/kb/{word}-entry",
    "/ui/kb/{word}-entry/edit",
    "/ui/corpus/collections/{word}-docs",
    "/ui/conventions/{word}-convention",
)
#: Lists: each tenant sees its own record only.
_LISTS = (
    "/ui/approvals",
    "/ui/connectors",
    "/ui/agents",
    "/ui/grants",
    "/ui/scheduler",
    "/ui/event-sources",
    "/ui/runbooks",
    "/ui/kb",
    "/ui/corpus/collections",
    "/ui/conventions",
)


def _trigger_id(tenant: uuid.UUID) -> uuid.UUID:
    return uuid.uuid5(tenant, "trigger")


def _approval_id(tenant: uuid.UUID) -> uuid.UUID:
    return uuid.uuid5(tenant, "approval")


def _fill(text: str, tenant: uuid.UUID) -> str:
    return text.format(
        word=_WORD[tenant], trigger=_trigger_id(tenant), approval=_approval_id(tenant)
    )


def _records(tenant: uuid.UUID) -> list[object]:
    """One record of each kind for *tenant*; the agent of the trigger is seeded before."""
    word, now = _WORD[tenant], datetime.now(UTC)
    return [
        ScheduledTrigger(
            id=_trigger_id(tenant),
            tenant_id=tenant,
            agent_definition_id=uuid.uuid5(tenant, "agent"),
            kind="cron",
            cron_expr="*/15 * * * *",
            next_fire_at=now + timedelta(hours=1),
            created_by_sub="made-up-admin",
            work_ref=f"{word}-ticket",
        ),
        EventSource(
            tenant_id=tenant,
            name=f"{word} source",
            slug=f"{word}-source",
            kind="generic-json",
            auth_strategy="hmac-sha256",
            created_by_sub="made-up-admin",
        ),
        RunbookTemplate(
            tenant_id=tenant,
            slug=f"{word}-runbook",
            version=1,
            title=f"{word} runbook",
            description="Made up.",
            status="published",
            created_by="made-up-admin",
            edited_by="made-up-admin",
            steps=[
                {
                    "id": "look",
                    "title": "Look",
                    "body": "Look at it.",
                    "type": "manual",
                    "verify": {"type": "confirm", "prompt": "Done?"},
                }
            ],
        ),
        ServicePrincipalGrant(
            tenant_id=tenant,
            principal_sub=f"{word}-service",
            op_id="notes.item.read",
            connector_id="notes-1.x",
            reason="Made up.",
            created_by_sub="made-up-admin",
            creator_role="Admin",
        ),
        Document(
            tenant_id=tenant,
            source="kb",
            source_id=f"{word}-entry",
            kind="kb-entry",
            body=f"The {word} entry.",
            body_hash="0" * 64,
            embedding=[0.1] * 384,
        ),
        DocCollection(
            tenant_id=tenant,
            collection_key=f"{word}-docs",
            vendor="made-up",
            backend={"type": "corpus-http"},
            status="ready",
        ),
        TenantConvention(
            tenant_id=tenant,
            slug=f"{word}-convention",
            title=f"{word} convention",
            body="Made up.",
            kind="operational",
        ),
        Target(tenant_id=tenant, name=f"{word}-target", product="vault", host="target.example"),
        ApprovalRequest(
            id=_approval_id(tenant),
            tenant_id=tenant,
            principal_sub="made-up-requester",
            op_id=f"{word}.item.change",
            connector_id="notes-1.x",
            params_hash="0" * 64,
            # MEHO keeps the full parameters for the run and never shows them.
            params={"password": _SECRET},
            proposed_effect={"op_id": f"{word}.item.change", "connector_id": "notes-1.x"},
            created_at=now,
        ),
    ]


async def _seed() -> None:
    async with get_sessionmaker()() as session, session.begin():
        for tenant, word in _WORD.items():
            session.add(Tenant(id=tenant, slug=_NAME[tenant][:5].lower(), name=_NAME[tenant]))
            await session.flush()
            session.add(
                AgentDefinition(
                    id=uuid.uuid5(tenant, "agent"),
                    tenant_id=tenant,
                    name=f"{word}-agent",
                    identity_ref="__scheduler__",
                    model_tier="standard",
                    system_prompt="Made up.",
                    turn_budget=5,
                    created_by_sub="made-up-admin",
                )
            )
            await session.flush()
            session.add_all(_records(tenant))


@pytest.fixture
def base_url(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """The production app on this computer, with the records of both tenants."""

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
    asyncio.run(_seed())
    with serve_console(app) as url:
        monkeypatch.setenv("BACKPLANE_URL", url)
        get_settings.cache_clear()
        yield url
    reset()


@dataclass(frozen=True)
class SignedIn:
    """The console session of one person, and the token MEHO keeps for it."""

    session_id: uuid.UUID
    access_token: str


type People = dict[tuple[uuid.UUID, str], SignedIn]


@pytest.fixture
def people(base_url: str) -> Iterator[People]:
    """One person for each role in each tenant, with a real signed token."""
    key = make_rsa_keypair("browser-roles")

    async def sign_in(tenant: uuid.UUID, role: str) -> SignedIn:
        tenant_role, platform_admin = ROLES[role]
        token = mint_token(
            key,
            sub=f"made-up-{role}",
            name="Test Person",
            email=None,
            tenant_id=str(tenant),
            tenant_role=tenant_role.value,
            platform_admin=platform_admin,
        )
        async with get_sessionmaker()() as session, session.begin():
            made = await create_session(
                session,
                operator_sub=f"made-up-{role}",
                tenant_id=tenant,
                access_token=token,
                refresh_token=_SECRET,
                lifetime=timedelta(hours=1),
                # As the sign-in does it.
                can_switch_tenant=platform_admin,
                tenant_admin=_RANK[role] >= _RANK[ADMIN],
                reader=role == READER,
            )
        return SignedIn(made.id, token)

    made = {(t, role): asyncio.run(sign_in(t, role)) for t, role in product(_WORD, ROLES)}
    with respx.mock(assert_all_called=False) as router:
        mock_discovery_and_jwks(router, public_jwks(key))
        yield made


@pytest.fixture
def browser(people: People) -> Iterator[Browser]:
    # After ``people``: ``asyncio.run`` refuses to start next to Playwright.
    with sync_playwright() as playwright:
        chromium = playwright.chromium.launch()
        yield chromium
        chromium.close()


@dataclass
class Person:
    """One signed-in person: opens an address and checks all that comes back."""

    console: Console
    tenant: uuid.UUID
    access_token: str

    def go(self, path: str) -> Response:
        response = self.console.page.goto(self.console.base_url + path, wait_until="load")
        assert response is not None
        self.settle()
        return response

    def settle(self) -> None:
        """Wait for the parts that the page loads after itself."""
        # The Broadcast page keeps one request open, so it is never idle.
        if not self.console.page.url.endswith("/ui/broadcast"):
            self.console.page.wait_for_load_state("networkidle")

    def assert_clean(self) -> None:
        """No error of any kind, and no secret in the page."""
        html = self.console.page.content()
        for secret in (_SECRET, self.access_token):
            assert secret not in html, f"a secret is in {self.console.page.url}"
        if self.console.problems:
            raise PageFaultError("\n".join(self.console.problems))

    def opens(self, path: str, title: str) -> None:
        self.reaches(path, title)
        self.assert_clean()

    def reaches(self, path: str, title: str) -> None:
        response = self.go(path)
        assert response.status == 200, f"{path}: {response.status}"
        expect(self.console.page.locator("h1").first).to_contain_text(title)

    def assert_refused(self, response: Response, status: int = 403) -> None:
        """The answer is a page that says no, and shows no record of any tenant."""
        page = self.console.page
        assert response.status == status, f"{response.url}: {response.status}"
        said = {
            403: ("Not allowed", "This account may not open that page."),
            404: ("Page not found", "That address does not match a page in the console."),
        }[status]
        if response.url.endswith("/ui/settings"):  # this page has its own sentence
            said = ("Settings file", "Only a tenant admin or a platform admin may use this page.")
        expect(page.locator("h1")).to_have_text(said[0])
        expect(page.locator("main").first).to_contain_text(said[1])
        assert page.locator("main form").count() == 0
        for word in _WORD.values():
            assert word not in page.content(), f"a record is on the refusal of {response.url}"
        # The refusal itself is the one error status, and it came once.
        assert self.console.problems == [f"HTTP {status}: {response.url}"]
        self.console.problems.clear()
        self.assert_clean()

    def assert_form_refused(self, path: str, fields: dict[str, str], sentence: str) -> None:
        """Send a form that the page does not have, with the person's own token and tenant."""
        page = self.console.page
        kept = {c["name"]: c["value"] for c in page.context.cookies(page.url)}
        own = {CSRF_FORM_FIELD: kept[CSRF_COOKIE_NAME], "meho_tenant": str(self.tenant)}
        with page.expect_navigation() as sent:
            page.evaluate(
                """([action, fields]) => {
                  const form = document.createElement("form");
                  form.method = "post";
                  form.action = action;
                  for (const [name, value] of Object.entries(fields)) {
                    const input = document.createElement("input");
                    input.name = name;
                    input.value = value;
                    form.append(input);
                  }
                  document.body.append(form);
                  form.submit();
                }""",
                [path, own | fields],
            )
        assert sent.value.status == 403, f"{path}: {sent.value.status}"
        expect(page.locator("body")).to_contain_text(sentence)
        assert self.console.problems == [f"HTTP 403: {sent.value.url}"]
        self.console.problems.clear()
        self.assert_clean()


@contextmanager
def _signed_in(
    browser: Browser, base_url: str, people: People, role: str, tenant: uuid.UUID = _TENANT
) -> Iterator[Person]:
    signed_in = people[tenant, role]
    with open_console(browser, base_url, signed_in.session_id) as console:

        def keep_errors(message: ConsoleMessage) -> None:
            # ``Console`` already notes every error status, with its address.
            if message.type == "error" and not message.text.startswith("Failed to load resource"):
                console.problems.append(f"console error: {message.text}")

        console.page.on("console", keep_errors)
        yield Person(console, tenant, signed_in.access_token)


def _control(person: Person, control: str) -> Locator:
    """The buttons and links with this text (an icon may stand before it), or a selector."""
    main = person.console.page.locator("main")
    if control.startswith("["):
        return main.locator(control)
    return main.locator("button, a").filter(
        has_text=re.compile(rf"^\W*{re.escape(control)}\s*$"),
    )


def _check_controls(person: Person, rule: PageRule, role: str) -> None:
    for control, lowest in rule.controls.items():
        found = _control(person, control)
        if _RANK[role] >= _RANK[lowest]:
            expect(found.first, f"{rule.path}: {control}").to_be_visible()
        else:
            assert found.count() == 0, f"{rule.path}: the {role} has the control {control}"


@pytest.mark.parametrize("role", ROLES)
@pytest.mark.parametrize("area", PAGES)
def test_each_page_opens_or_is_refused(
    browser: Browser, base_url: str, people: People, area: str, role: str
) -> None:
    with _signed_in(browser, base_url, people, role) as person:
        for rule in PAGES[area]:
            path = _fill(rule.path, _TENANT)
            if _RANK[role] < _RANK[rule.lowest]:
                person.assert_refused(person.go(path))
            elif not rule.refusal_only:
                person.opens(path, _fill(rule.title, _TENANT))
                _check_controls(person, rule, role)


@pytest.mark.parametrize("rule", _FAULTY)
def test_a_page_with_a_known_fault_opens_clean(
    browser: Browser, base_url: str, people: People, rule: PageRule
) -> None:
    with _signed_in(browser, base_url, people, rule.lowest) as person:
        person.reaches(rule.path, rule.title)
        _check_controls(person, rule, rule.lowest)
        person.assert_clean()


_LOWEST = {rule.path: rule.lowest for rules in PAGES.values() for rule in rules}


def _hrefs(links: Locator) -> list[str]:
    return [str(link.get_attribute("href")) for link in links.all()]


def test_the_menu_picks_its_pages_by_the_roles_of_the_pages() -> None:
    """A page with another lowest role in the menu would send people to a refusal."""
    pages = [page for workspace in WORKSPACES for page in workspace.all_pages]
    assert {page.href for page in pages} <= _LOWEST.keys(), (
        "give each new menu page its lowest role in PAGES"
    )
    assert {p.href: p.lowest.name.lower() for p in pages} == {
        p.href: _LOWEST[p.href] for p in pages
    }


@pytest.mark.parametrize("role", ROLES)
def test_every_role_reaches_its_pages_from_the_menu(
    browser: Browser, base_url: str, people: People, role: str
) -> None:
    """By clicking: the link of each workspace, then what its tabs and their views offer."""
    with _signed_in(browser, base_url, people, role) as person:
        page = person.console.page
        person.opens("/ui/", "Overview")
        menu = page.locator("nav.meho-nav li a")
        # Tabs lead to the views of a tab, so both count.
        tabs, views = page.locator("nav.meho-tabs a"), page.locator("nav.meho-views a")
        # The tenant box is a link only for a person who can switch.
        switch = page.locator("nav.meho-nav").get_by_test_id("tenant-switch")
        assert switch.count() == (1 if role == PLATFORM_ADMIN else 0)
        links, reached = _hrefs(menu), set[str]()
        assert len(links) == 9
        for number, href in enumerate(links):
            workspace = WORKSPACES[number]
            offered = [p.href for p in workspace.all_pages]
            if _RANK[role] < _RANK[_LOWEST[href]]:
                # No page of this workspace is for this role.
                assert all(_RANK[role] < _RANK[_LOWEST[path]] for path in offered), href
                continue
            with page.expect_navigation(url=base_url + href):
                menu.nth(number).click()
            person.settle()
            person.assert_clean()
            landing = next(p for p in workspace.all_pages if p.href == href)
            tab = workspace.tab_of(landing.key)
            assert tab is not None
            current = page.locator('nav.meho-tabs a[aria-current="page"]')
            if len(workspace.pages) > 1:
                expect(current).to_have_attribute("href", tab.href)
            else:
                expect(tabs).to_have_count(0)
                reached.add(href)
            if tab.views:
                expect(views.and_(page.locator("[aria-current=page]"))).to_have_attribute(
                    "href", href
                )
            expect(page.locator("nav.meho-nav li a[aria-current]")).to_have_attribute("href", href)
            reached |= {*_hrefs(tabs), *_hrefs(views)}
            for other in _hrefs(tabs):
                if other != tab.href and _RANK[role] >= _RANK[_LOWEST[other]]:
                    person.go(other)
                    person.assert_clean()
                    reached |= set(_hrefs(views))
        allowed = {
            p.href
            for workspace in WORKSPACES
            for p in workspace.all_pages
            if _RANK[role] >= _RANK[_LOWEST[p.href]]
        }
        assert allowed <= reached
        assert ("/ui/blocked-people" in reached) is (_RANK[role] >= _RANK[ADMIN])


#: What sticks out of its box, or out of the window, in the menu and the tabs.
_CUT_OFF = """() => {
  const wide = document.documentElement;
  const bad = wide.scrollWidth > wide.clientWidth ? ["the page is wider than the window"] : [];
  const menu = innerWidth >= 1024 ? [...document.querySelectorAll("nav.meho-nav li a")] : [];
  for (const link of [...menu, ...document.querySelectorAll("nav.meho-tabs a")]) {
    const box = link.getBoundingClientRect();
    const text = link.querySelector("span") ?? link;
    const inside = box.width > 0 && box.left >= 0 && box.right <= innerWidth;
    const seen = link.closest(".meho-tabs") || (box.top >= 0 && box.bottom <= innerHeight);
    if (!inside || !seen || text.scrollWidth > text.clientWidth) bad.push(link.innerText.trim());
  }
  // Each row of tabs starts where the page starts, also the second one on a phone.
  const main = document.querySelector("main"), rows = {};
  const left = main.getBoundingClientRect().left + parseFloat(getComputedStyle(main).paddingLeft);
  for (const tab of document.querySelectorAll("nav.meho-tabs a")) {
    const box = tab.getBoundingClientRect();
    rows[box.top] ??= box.left + parseFloat(getComputedStyle(tab).paddingLeft);
  }
  if (Object.values(rows).some((x) => Math.abs(x - left) > 1)) bad.push("a row starts elsewhere");
  return bad;
}"""


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("size", [(1280, 800), (1440, 900), (390, 844)], ids=lambda s: str(s[0]))
def test_no_link_of_the_menu_or_the_tabs_is_cut_off(
    browser: Browser, base_url: str, people: People, size: tuple[int, int], theme: str
) -> None:
    """The Admin has the most tabs. On a wide window the whole menu shows without scrolling."""
    session_id = people[_TENANT, ADMIN].session_id
    with open_console(browser, base_url, session_id, theme) as console:
        console.page.set_viewport_size({"width": size[0], "height": size[1]})
        for workspace in WORKSPACES:
            path = workspace.pages[0].href
            console.open(path)
            console.page.evaluate("document.fonts.ready")
            assert console.page.evaluate(_CUT_OFF) == [], path
        # The check can fail.
        console.page.add_style_tag(content=".meho-tabs a { width: 2rem; }")
        assert "Keycloak" in console.page.evaluate(_CUT_OFF)


@pytest.mark.parametrize(
    ("role", "sentence"),
    [
        (READER, "You have the Reader role. A Reader cannot ask for changes"),
        (OPERATOR, POLICY_NEEDS_ADMIN),
        (ADMIN, LIMITS_NEED_PLATFORM_ADMIN),
    ],
)
def test_only_a_platform_admin_changes_the_limits_of_the_install(
    browser: Browser, base_url: str, people: People, role: str, sentence: str
) -> None:
    """A form that the person made up is refused too, not only hidden."""
    with _signed_in(browser, base_url, people, role) as person:
        for path in ("/ui/policy/limits/preview", "/ui/policy/limits/request"):
            person.opens("/ui/", "Overview")
            person.assert_form_refused(path, {}, sentence)


def test_a_platform_admin_previews_the_limits_of_the_install(
    browser: Browser, base_url: str, people: People
) -> None:
    with _signed_in(browser, base_url, people, PLATFORM_ADMIN) as person:
        person.opens("/ui/policy", "Policy")
        page = person.console.page
        page.locator("[data-policy-limits-preview]").click()
        expect(page.locator("#policy-limits-result")).to_contain_text(
            "These are the stored limits."
        )
        person.assert_clean()


def test_another_tenant_never_sees_a_record(
    browser: Browser, base_url: str, people: People
) -> None:
    """Even an Admin there. The Admin of the tenant opens the same addresses."""
    with (
        _signed_in(browser, base_url, people, ADMIN) as owner,
        _signed_in(browser, base_url, people, ADMIN, _OTHER) as stranger,
    ):
        for record in _RECORDS:
            path = _fill(record, _TENANT)
            assert owner.go(path).status == 200, path
            assert _WORD[_TENANT] in owner.console.page.content(), path
            stranger.assert_refused(stranger.go(path), status=404)
        for path in _LISTS:
            for person, other in ((owner, _OTHER), (stranger, _TENANT)):
                assert person.go(path).status == 200, path
                html = person.console.page.content()
                assert _WORD[person.tenant] in html, f"{path}: its own record is missing"
                assert _WORD[other] not in html, f"{path}: a record of another tenant"
        owner.assert_clean()
        stranger.assert_clean()


def test_only_a_platform_admin_changes_to_another_tenant(
    browser: Browser, base_url: str, people: People
) -> None:
    with _signed_in(browser, base_url, people, ADMIN, _OTHER) as person:
        page = person.console.page
        person.opens("/ui/tenant", "Choose a tenant")
        assert _NAME[_TENANT] not in page.content()
        person.assert_form_refused(
            "/ui/tenant/switch", {"tenant": str(_TENANT)}, "You cannot work in this tenant."
        )
        person.opens("/ui/kb", "Knowledge Base")
        assert _WORD[_OTHER] in page.content() and _WORD[_TENANT] not in page.content()

    with _signed_in(browser, base_url, people, PLATFORM_ADMIN) as person:
        page = person.console.page
        person.opens("/ui/tenant", "Choose a tenant")
        with page.expect_navigation():
            page.locator("form").filter(has_text=_NAME[_OTHER]).get_by_role("button").click()
        person.opens("/ui/kb", "Knowledge Base")
        assert _WORD[_OTHER] in page.content() and _WORD[_TENANT] not in page.content()


@pytest.mark.parametrize("role", [OPERATOR, ADMIN, PLATFORM_ADMIN])
def test_an_approval_request_does_not_show_its_secret(
    browser: Browser, base_url: str, people: People, role: str
) -> None:
    with _signed_in(browser, base_url, people, role) as person:
        person.opens("/ui/approvals", "Pending approvals")
        page = person.console.page
        page.get_by_role("button", name=f"for {_WORD[_TENANT]}.item.change").click()
        modal = page.locator("#meho-approvals-modal-container")
        expect(modal).to_contain_text(f"{_WORD[_TENANT]}.item.change")
        person.assert_clean()


@pytest.mark.parametrize("role", ROLES)
def test_a_refusal_does_not_repeat_the_address(
    browser: Browser, base_url: str, people: People, role: str
) -> None:
    """A secret that a person pasted into an address does not come back on the page."""
    with _signed_in(browser, base_url, people, role) as person:
        missing = 403 if role == READER else 404
        person.assert_refused(person.go(f"/ui/kb/{_SECRET}"), status=missing)
        person.assert_refused(person.go(f"/ui/{_SECRET}?token={_SECRET}"), status=404)


def test_the_checks_can_fail(browser: Browser, base_url: str, people: People) -> None:
    """A console error, a blocked picture, a server error and a secret are each seen."""
    plants = {
        "console error: planted": "console.error('planted')",
        "Content Security Policy": """() => {
          const rule = document.createElement("meta");
          rule.httpEquiv = "Content-Security-Policy";
          rule.content = "img-src 'none'";
          document.head.append(rule);
          document.body.append(Object.assign(new Image(), {src: "/ui/static/none.png"}));
        }""",
        "HTTP 500": "fetch('/ui/planted-error')",
        "a secret is in": f"document.body.append('{_SECRET}')",
    }
    for seen, plant in plants.items():
        with _signed_in(browser, base_url, people, READER) as person:
            person.console.page.route("**/planted-error", lambda route: route.fulfill(status=500))
            person.opens("/ui/", "Overview")
            person.console.page.evaluate(plant)
            person.settle()
            with pytest.raises(AssertionError, match=seen):
                person.assert_clean()
