# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The console's navigation: eight workspaces, and Settings at the bottom.

The side menu has one link for each workspace. The pages of a workspace are the
tabs above its content. ``base.html`` draws both from :data:`WORKSPACES`, so a
page is in the menu and in the tabs from one entry here.

The pages keep their addresses: a workspace only groups them, so an old
bookmark or a link in a message still opens the same page, now with its tabs.

This list hides nothing for safety. Each page checks the role itself. The roles
here only choose which page the link of a workspace opens, because a refused
page has no menu: a Reader who lands on one finds no way to the next tab.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum
from typing import Final

__all__ = ["WORKSPACES", "MenuRole", "NavPage", "Workspace", "menu_role", "workspace_of"]


class MenuRole(IntEnum):
    """The roles the menu tells apart, the lowest first."""

    READER = 0
    OPERATOR = 1
    ADMIN = 2


def menu_role(*, reader: bool, admin: bool) -> MenuRole:
    """The role of the session; an unknown role counts as Operator."""
    if admin:
        return MenuRole.ADMIN
    return MenuRole.READER if reader else MenuRole.OPERATOR


@dataclass(frozen=True)
class NavPage:
    """One tab: *key* is the ``active_surface`` that the routes of the page pass."""

    key: str
    href: str
    label: str
    #: The lowest role that may open the page.
    lowest: MenuRole = MenuRole.OPERATOR
    #: Do not show the tab to a person below *lowest*.
    hidden_below: bool = False
    #: More pages under the same tab. ``_page_views.html`` links them on the page.
    views: tuple[NavPage, ...] = ()
    #: What the page is called in that row, when the tab has a wider name.
    view_label: str = ""
    #: Another name that the search (Cmd+K) finds the page by, such as its old one.
    also: str = ""

    @property
    def all_views(self) -> tuple[NavPage, ...]:
        """The page itself, then its other views."""
        return (self, *self.views)


@dataclass(frozen=True)
class Workspace:
    """One link of the side menu, and its tabs."""

    key: str
    label: str
    icon: str
    pages: tuple[NavPage, ...]
    #: At the bottom of the menu, apart from the others.
    pinned: bool = False

    def tabs(self, role: MenuRole) -> tuple[NavPage, ...]:
        """The tabs that a person with *role* sees."""
        return tuple(p for p in self.pages if role >= p.lowest or not p.hidden_below)

    @property
    def all_pages(self) -> tuple[NavPage, ...]:
        """Every page of the workspace, with the views that share a tab."""
        return tuple(view for page in self.pages for view in page.all_views)

    def tab_of(self, active_surface: str) -> NavPage | None:
        """The tab that holds the page with this key."""
        return next(
            (p for p in self.pages if any(v.key == active_surface for v in p.all_views)), None
        )

    def landing(self, role: MenuRole) -> NavPage:
        """The page the menu link opens: the first one that *role* may open.

        With none, the first page. It says which role it needs.
        """
        return next((p for p in self.all_pages if role >= p.lowest), self.pages[0])


_READER, _ADMIN = MenuRole.READER, MenuRole.ADMIN

WORKSPACES: Final[tuple[Workspace, ...]] = (
    Workspace(
        "home",
        "Home",
        "gauge",
        (
            NavPage("dashboard", "/ui/", "Overview", _READER),
            NavPage("get-started", "/ui/get-started", "Get started"),
        ),
    ),
    Workspace(
        "activity",
        "Activity",
        "radio-tower",
        (
            NavPage("audit", "/ui/audit", "Audit timeline"),
            NavPage("broadcast", "/ui/broadcast", "Live broadcast"),
            NavPage("operations", "/ui/operations", "Run operation"),
        ),
    ),
    Workspace(
        "approvals",
        "Approvals",
        "shield-check",
        (
            NavPage("approvals", "/ui/approvals", "Pending"),
            NavPage("run-approvals", "/ui/run-approvals", "Run approvals"),
            NavPage("approvals-history", "/ui/approvals/history", "History"),
            NavPage(
                "approval-channels", "/ui/approvals/notifications", "Chat channels", _ADMIN, True
            ),
        ),
    ),
    Workspace(
        "access",
        "Access & Policy",
        "key-round",
        (
            NavPage("policy", "/ui/policy", "Policy", _ADMIN),
            NavPage("grants", "/ui/grants", "Grants"),
            NavPage("risk-levels", "/ui/policy/risk-levels", "Risk levels", _ADMIN),
            NavPage("roles", "/ui/roles", "Roles"),
            NavPage("blocked-people", "/ui/blocked-people", "Blocked people", _ADMIN, True),
        ),
    ),
    Workspace(
        "infrastructure",
        "Infrastructure",
        "server",
        (
            NavPage("connectors", "/ui/connectors", "Targets"),
            NavPage("topology", "/ui/topology/estate", "Topology"),
            NavPage("connectors-registry", "/ui/connectors/registry", "Connectors"),
            NavPage("runners", "/ui/runners", "Runners"),
            NavPage("pairing", "/ui/pairing", "Pairing"),
        ),
    ),
    Workspace(
        "automation",
        "Automation",
        "activity",
        (
            NavPage("checks", "/ui/checks", "Health & Sensors"),
            NavPage("runbooks", "/ui/runbooks", "Runbooks"),
            NavPage(
                "scheduler",
                "/ui/scheduler",
                "Schedules & Triggers",
                view_label="Schedules",
                views=(
                    NavPage("event-source", "/ui/event-sources", "Event sources"),
                    NavPage("automation", "/ui/automation", "Automation add-on", _READER),
                ),
            ),
        ),
    ),
    Workspace(
        "agents",
        "Agents",
        "bot",
        (
            NavPage("agents", "/ui/agents", "Agents"),
            NavPage("agent-runs", "/ui/agents/runs", "Runs"),
            NavPage("agent-principals", "/ui/agents/principals", "Principals"),
            NavPage("agent-grants", "/ui/agents/grants", "Agent grants", _ADMIN, True),
        ),
    ),
    Workspace(
        "knowledge",
        "Knowledge",
        "book-open",
        (
            NavPage("knowledge", "/ui/kb", "Articles", also="Knowledge Base"),
            NavPage("memory", "/ui/memory", "Memory", _READER),
            NavPage("conventions", "/ui/conventions", "Conventions"),
            NavPage(
                "corpus",
                "/ui/corpus",
                "Docs & Search",
                view_label="Docs Corpus",
                also="Docs Corpus",
                views=(
                    NavPage(
                        "corpus-collections",
                        "/ui/corpus/collections",
                        "Docs collections",
                        view_label="Collections",
                    ),
                    NavPage("retrieval", "/ui/retrieval", "Retrieval"),
                ),
            ),
        ),
    ),
    Workspace(
        "settings",
        "Settings",
        "settings",
        (
            NavPage("general", "/ui/settings/general", "General & Deploy", _READER),
            NavPage(
                "vault",
                "/ui/vault",
                "Vault",
                hidden_below=True,
                view_label="Secrets",
                views=(
                    NavPage(
                        "vault-status", "/ui/vault/status", "Vault status", view_label="Status"
                    ),
                ),
            ),
            NavPage(
                "keycloak",
                "/ui/keycloak",
                "Identity / Keycloak",
                hidden_below=True,
                view_label="Realm",
                views=(
                    NavPage(
                        "keycloak-users",
                        "/ui/keycloak/users",
                        "Keycloak users",
                        view_label="Users",
                    ),
                ),
            ),
            NavPage("settings", "/ui/settings", "Settings file", _ADMIN, True),
            NavPage("account", "/ui/account", "Account & Passkeys", _READER),
        ),
        pinned=True,
    ),
)


def workspace_of(active_surface: str) -> Workspace | None:
    """The workspace of a page; ``None`` for a page in none, like the tenant picker."""
    return next((w for w in WORKSPACES if w.tab_of(active_surface) is not None), None)
