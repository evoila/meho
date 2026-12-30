# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The console navigation: eight workspaces, Settings, and the tabs of each.

The browser tests (``tests/browser/console_roles_browser.py``) check that every
role reaches its pages by clicking. Here: no page got lost on the way from the
long menu, each address still has a route, and the menu works from a role that
belongs to the tenant of the session.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterator
from typing import Any

import pytest

from meho_backplane.auth.operator import TenantRole
from meho_backplane.settings import get_settings
from meho_backplane.ui.auth import revalidation
from meho_backplane.ui.navigation import WORKSPACES, MenuRole, menu_role, workspace_of
from meho_backplane.ui.routes import build_router
from meho_backplane.ui.templating import get_jinja_env
from tests._route_tree_helpers import iter_routes
from tests.test_ui_principal_blocks import (  # noqa: F401 -- the fixture applies by import
    _OP_A,
    _TENANT_A,
    _TENANT_B,
    _blocks_bff_env,
    _signed_in,
    _tenants,
)

#: The entries of the long menu before the workspaces. Bookmarks, guides and
#: messages link to them, so none may go away.
_OLD_MENU = [
    "/ui/get-started",
    "/ui/",
    "/ui/broadcast",
    "/ui/approvals",
    "/ui/audit",
    "/ui/grants",
    "/ui/connectors",
    "/ui/operations",
    "/ui/agents",
    "/ui/kb",
    "/ui/runbooks",
    "/ui/topology/estate",
    "/ui/checks",
    "/ui/scheduler",
    "/ui/event-sources",
    "/ui/automation",
    "/ui/memory",
    "/ui/conventions",
    "/ui/corpus",
    "/ui/retrieval",
    "/ui/connectors/registry",
    "/ui/blocked-people",
    "/ui/roles",
    "/ui/runners",
    "/ui/keycloak",
    "/ui/vault",
    "/ui/pairing",
    "/ui/settings",
    "/ui/policy",
    "/ui/run-approvals",
]

#: The Sensors were a page of their own. The address leads to ``/ui/checks``.
_MOVED = "/ui/sensors"

#: Tabs that came later.
_NEW_TABS = [
    "/ui/approvals/history",
    "/ui/approvals/notifications",
    "/ui/policy/risk-levels",
    "/ui/agents/runs",
    "/ui/agents/principals",
    "/ui/agents/grants",
    "/ui/corpus/collections",
    "/ui/settings/general",
    "/ui/vault/status",
    "/ui/keycloak/users",
    "/ui/account",
]

READER, OPERATOR, ADMIN = MenuRole.READER, MenuRole.OPERATOR, MenuRole.ADMIN


@pytest.fixture(autouse=True)
def _clean_roles() -> Iterator[None]:
    revalidation.reset_read_revalidation_cache_for_testing()
    yield
    revalidation.reset_read_revalidation_cache_for_testing()


def _links(html: str, nav: str) -> dict[str, bool]:
    """The addresses in one ``<nav>`` -> whether the link is marked as the current one."""
    found = re.search(rf'<nav\s+class="{nav}.*?</nav>', html, re.S)
    if found is None:
        return {}
    links = re.findall(r'<a\s+href="(/ui/[^"]*)"([^>]*)>', found.group(0))
    return {href: "aria-current" in rest for href, rest in links if href != "/ui/tenant"}


def _render(**context: Any) -> str:
    return get_jinja_env().get_template("base.html").render(ready=True, **context)


def test_eight_workspaces_and_settings_hold_every_old_page_once() -> None:
    assert len(_OLD_MENU) == 30
    assert [w.key for w in WORKSPACES if w.pinned] == ["settings"]
    assert len(WORKSPACES) == 9
    pages = [page for workspace in WORKSPACES for page in workspace.all_pages]
    assert sorted(page.href for page in pages) == sorted(_OLD_MENU + _NEW_TABS)
    assert len({page.key for page in pages}) == len(pages)


def test_the_activity_hub_holds_the_timeline_the_broadcast_and_the_runs() -> None:
    for page in ("audit", "broadcast", "operations"):
        hub = workspace_of(page)
        assert hub is not None and hub.key == "activity"
        assert [p.label for p in hub.pages] == ["Audit timeline", "Live broadcast", "Run operation"]


def test_every_page_of_the_navigation_has_a_route() -> None:
    routes = {
        route.path
        for route in iter_routes(build_router().routes)
        if "GET" in (getattr(route, "methods", None) or ())
    }
    assert _MOVED in routes
    for workspace in WORKSPACES:
        for page in workspace.all_pages:
            assert page.href in routes, page


@pytest.mark.parametrize("workspace", WORKSPACES, ids=lambda w: w.key)
def test_each_page_marks_its_tab_and_its_workspace(workspace: Any) -> None:
    for page in workspace.pages:
        html = _render(active_surface=page.key, session_menu_role=ADMIN)
        menu, tabs = _links(html, "meho-nav"), _links(html, "meho-tabs")
        assert len(menu) == 9
        assert [href for href, current in menu.items() if current] == [
            workspace.landing(ADMIN).href
        ]
        # One page needs no tabs: the menu already names it.
        assert list(tabs) == ([p.href for p in workspace.pages] if len(workspace.pages) > 1 else [])
        assert [href for href, current in tabs.items() if current] == [page.href] * bool(tabs)


@pytest.mark.parametrize(
    ("surface", "address"),
    [
        ("scheduler", "/ui/scheduler"),
        ("event-source", "/ui/event-sources"),
        ("automation", "/ui/automation"),
    ],
)
def test_pages_that_share_a_tab_mark_it_and_show_their_own_switch(
    surface: str, address: str
) -> None:
    tabs = _links(_render(active_surface=surface, session_menu_role=ADMIN), "meho-tabs")
    assert list(tabs) == ["/ui/checks", "/ui/runbooks", "/ui/scheduler"]
    assert [href for href, current in tabs.items() if current] == ["/ui/scheduler"]
    views = get_jinja_env().get_template("_page_views.html").render(active_surface=surface)
    links = dict(re.findall(r'<a\s+[^>]*?href="(/ui/[^"]*)"([^>]*)>', views))
    assert list(links) == ["/ui/scheduler", "/ui/event-sources", "/ui/automation"]
    assert [href for href, rest in links.items() if "aria-current" in rest] == [address]


@pytest.mark.parametrize(
    ("views", "tab"),
    [
        (
            {
                "corpus": "/ui/corpus",
                "corpus-collections": "/ui/corpus/collections",
                "retrieval": "/ui/retrieval",
            },
            "/ui/corpus",
        ),
        ({"vault": "/ui/vault", "vault-status": "/ui/vault/status"}, "/ui/vault"),
        ({"keycloak": "/ui/keycloak", "keycloak-users": "/ui/keycloak/users"}, "/ui/keycloak"),
    ],
    ids=["docs-and-search", "vault", "keycloak"],
)
def test_each_view_of_a_tab_marks_the_tab_and_itself(views: dict[str, str], tab: str) -> None:
    for surface, address in views.items():
        tabs = _links(_render(active_surface=surface, session_menu_role=ADMIN), "meho-tabs")
        assert [href for href, current in tabs.items() if current] == [tab]
        row = get_jinja_env().get_template("_page_views.html").render(active_surface=surface)
        links = dict(re.findall(r'<a\s+[^>]*?href="(/ui/[^"]*)"([^>]*)>', row))
        assert list(links) == list(views.values())
        assert [href for href, rest in links.items() if "aria-current" in rest] == [address]


def test_the_views_keep_the_choice_of_the_person_and_escape_it() -> None:
    row = (
        get_jinja_env()
        .get_template("_page_views.html")
        .render(active_surface="keycloak", views_query='?target="><script>')
    )
    assert "<script>" not in row
    assert row.count("?target=") == 2


def test_the_knowledge_and_the_settings_hub_hold_their_tabs() -> None:
    hub = workspace_of("retrieval")
    assert hub is not None and hub.key == "knowledge"
    assert [p.label for p in hub.pages] == ["Articles", "Memory", "Conventions", "Docs & Search"]
    hub = workspace_of("account")
    assert hub is not None and hub.key == "settings" and hub.pinned
    assert [p.label for p in hub.tabs(ADMIN)] == [
        "General & Deploy",
        "Vault",
        "Identity / Keycloak",
        "Settings file",
        "Account & Passkeys",
    ]
    assert [p.key for p in hub.tabs(OPERATOR)] == ["general", "vault", "keycloak", "account"]
    assert [p.key for p in hub.tabs(READER)] == ["general", "account"]


@pytest.mark.parametrize("surface", ["", "tenant", "no-such-page", "<b>", None])
def test_a_page_in_no_workspace_has_the_menu_and_no_tabs(surface: str | None) -> None:
    assert workspace_of(surface) is None  # type: ignore[arg-type]
    html = _render(active_surface=surface)
    assert not any(_links(html, "meho-nav").values())
    assert "meho-tabs" not in html


def test_the_menu_link_opens_a_page_that_the_role_may_open() -> None:
    landing = {
        role: {w.key: w.landing(role).href for w in WORKSPACES} for role in (READER, OPERATOR)
    }
    # The four workspaces with a page for a Reader.
    assert landing[READER]["settings"] == "/ui/settings/general"
    assert landing[READER]["home"] == "/ui/"
    assert landing[READER]["knowledge"] == "/ui/memory"
    assert landing[READER]["automation"] == "/ui/automation"
    assert landing[OPERATOR]["knowledge"] == "/ui/kb"
    # Policy is for an Admin only.
    assert landing[OPERATOR]["access"] == "/ui/grants"
    for workspace in WORKSPACES:
        assert workspace.landing(ADMIN) == workspace.pages[0]
        assert workspace.landing(OPERATOR).lowest <= OPERATOR


def test_the_access_hub_holds_the_pages_about_rules_grants_and_people() -> None:
    hub = workspace_of("policy")
    assert hub is not None
    assert [p.label for p in hub.tabs(ADMIN)] == [
        "Policy",
        "Grants",
        "Risk levels",
        "Roles",
        "Blocked people",
    ]
    assert {workspace_of(p.key) for p in hub.pages} == {hub}


@pytest.mark.parametrize("role", [None, READER, OPERATOR, ADMIN])
def test_only_an_admin_sees_the_tabs_for_admins(
    role: MenuRole | None,
) -> None:
    known = {} if role is None else {"session_menu_role": role}
    tabs = _links(_render(active_surface="roles", **known), "meho-tabs")
    assert ("/ui/blocked-people" in tabs) is (role is ADMIN)
    assert "/ui/policy" in tabs
    tabs = _links(_render(active_surface="approvals", **known), "meho-tabs")
    assert ("/ui/approvals/notifications" in tabs) is (role is ADMIN)
    assert "/ui/approvals/history" in tabs
    tabs = _links(_render(active_surface="agents", **known), "meho-tabs")
    assert ("/ui/agents/grants" in tabs) is (role is ADMIN)
    assert list(tabs)[:3] == ["/ui/agents", "/ui/agents/runs", "/ui/agents/principals"]


@pytest.mark.parametrize(
    ("reader", "admin", "role"),
    [(True, False, READER), (False, False, OPERATOR), (False, True, ADMIN), (True, True, ADMIN)],
)
def test_the_role_of_the_menu(reader: bool, admin: bool, role: MenuRole) -> None:
    assert menu_role(reader=reader, admin=admin) is role


def test_a_reader_of_one_tenant_is_no_reader_of_the_next_one() -> None:
    session_id, tenant_a, tenant_b = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    assert revalidation.session_is_reader(session_id, tenant_a) is False
    revalidation.mark_session_validated(
        session_id, tenant_id=tenant_a, tenant_admin=False, reader=True
    )
    assert revalidation.session_is_reader(session_id, tenant_a) is True
    assert revalidation.session_is_reader(session_id, tenant_b) is False


@pytest.mark.parametrize(
    ("role", "platform_admin", "knowledge", "access"),
    [
        (TenantRole.READ_ONLY, None, "/ui/memory", "/ui/policy"),
        (TenantRole.OPERATOR, None, "/ui/kb", "/ui/grants"),
        (TenantRole.TENANT_ADMIN, None, "/ui/kb", "/ui/policy"),
        (TenantRole.READ_ONLY, True, "/ui/kb", "/ui/policy"),
    ],
    ids=["reader", "operator", "admin", "platform-admin"],
)
def test_the_menu_knows_the_role_from_the_sign_in_and_from_a_token_check(
    monkeypatch: pytest.MonkeyPatch,
    role: TenantRole,
    platform_admin: bool | None,
    knowledge: str,
    access: str,
) -> None:
    _tenants()
    client, mock, session_id = _signed_in(
        "user", _OP_A, None, role=role, platform_admin=platform_admin
    )
    try:
        pages = [client.get("/ui/memory")]
        # From now on every page view checks the token again.
        monkeypatch.setenv("UI_SESSION_READ_REVALIDATION_SECONDS", "0")
        get_settings.cache_clear()
        pages.append(client.get("/ui/memory"))
    finally:
        mock.stop()
    for page in pages:
        assert page.status_code == 200, page.text
        menu = _links(page.text, "meho-nav")
        assert {knowledge, access} <= set(menu)
        assert menu[knowledge] is True
    reader = role is TenantRole.READ_ONLY and not platform_admin
    assert revalidation.session_is_reader(session_id, _TENANT_A) is reader
    assert revalidation.session_is_reader(session_id, _TENANT_B) is False
