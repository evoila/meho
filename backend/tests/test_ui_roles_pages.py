# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The pages "Roles" and "People and roles" of the web console.

Each test signs in through the console's own routes and calls the real
console app, like :mod:`tests.test_ui_policy_page`. Keycloak is faked.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from typing import Any

import httpx
import pytest
import respx

from meho_backplane.auth import operator as operator_module
from meho_backplane.auth.operator import GroupGrant, RoleGroup, TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import TenantPolicy
from tests.test_ui_connectors_registry_review import (  # noqa: F401 -- the autouse fixture applies by import
    _DEFAULT_ISSUER,
    _TENANT_A,
    _TENANT_B,
    _bff_env,
    _seed_tenant,
    get_settings_cache_clear,
)
from tests.test_ui_policy_page import _signed_in

_KC_ADMIN = "https://keycloak-admin.test/admin/realms/meho"
_LEVELS = ("safe", "caution", "dangerous", "destructive")


@pytest.fixture(autouse=True)
def _tenant_and_admin_client(_bff_env: None, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    monkeypatch.setenv("KEYCLOAK_ADMIN_URL", _KC_ADMIN)
    monkeypatch.setenv("KEYCLOAK_ADMIN_CLIENT_ID", "meho-admin")
    monkeypatch.setenv("KEYCLOAK_ADMIN_CLIENT_SECRET", "made-up-admin-secret")
    monkeypatch.delenv("KEYCLOAK_DISCOVERY_URL", raising=False)
    get_settings_cache_clear()
    _seed_tenant(_TENANT_A, "tenant-a")


def _store_policy(document: dict[str, Any], tenant_id: uuid.UUID = _TENANT_A) -> None:
    async def _do() -> None:
        async with get_sessionmaker()() as session, session.begin():
            session.add(TenantPolicy(tenant_id=tenant_id, document=document, set_by_sub="fixture"))

    asyncio.run(_do())


def _get(monkeypatch: pytest.MonkeyPatch, path: str, role: TenantRole, **login: Any) -> Any:
    with _signed_in(monkeypatch, role, **login) as (client, _csrf):
        return client.get(path)


def _row(page: str, role: str) -> tuple[str, list[str]]:
    """The login groups and the yes/no cells of one role."""
    found = re.search(rf'<tr data-role="{role}">(.*?)</tr>', page, re.S)
    assert found is not None, page
    cells = [
        " ".join(re.sub(r"<[^>]+>", "", cell).split())
        for cell in re.findall(r"<td[^>]*>(.*?)</td>", found.group(1), re.S)
    ]
    return cells[0], cells[1:]


# --- Roles ------------------------------------------------------------------------------


def test_the_roles_page_shows_the_four_roles(monkeypatch: pytest.MonkeyPatch) -> None:
    page = _get(monkeypatch, "/ui/roles", TenantRole.OPERATOR)
    assert page.status_code == 200, page.text
    # asks for changes, approves safe / caution / dangerous / destructive, rights, every tenant
    assert _row(page.text, "Reader") == ("Readers", ["no"] * 7)
    assert _row(page.text, "Operator") == ("Operators", ["yes"] * 4 + ["no"] * 3)
    assert _row(page.text, "Admin") == ("Admins", ["yes"] * 6 + ["no"])
    assert _row(page.text, "Platform Admin") == ("Platform-Admins", ["yes"] * 7)
    assert 'href="/ui/roles"' in page.text
    assert 'href="/ui/roles/people"' not in page.text


def test_the_roles_page_reads_the_tables_of_the_code(monkeypatch: pytest.MonkeyPatch) -> None:
    grants = {
        **operator_module._GROUP_GRANTS,
        RoleGroup.READERS: GroupGrant(TenantRole.OPERATOR, approver=False, self_approval=False),
    }
    monkeypatch.setattr(operator_module, "_GROUP_GRANTS", grants)
    needed = {**dict.fromkeys(_LEVELS, "Operator"), "safe": "Admin", "destructive": "Admin"}
    monkeypatch.setattr("meho_backplane.policy.approve_rule.DEFAULT_APPROVER", needed)
    page = _get(monkeypatch, "/ui/roles", TenantRole.TENANT_ADMIN).text
    assert 'href="/ui/roles/people"' in page
    assert _row(page, "Reader")[0] == ""
    groups, cells = _row(page, "Operator")
    assert groups == "Readers, Operators"
    assert cells[1:5] == ["no", "yes", "yes", "no"]


@pytest.mark.parametrize(("tenant", "dangerous"), [(_TENANT_A, "no"), (_TENANT_B, "yes")])
def test_a_stricter_policy_counts_only_in_its_own_tenant(
    monkeypatch: pytest.MonkeyPatch, tenant: uuid.UUID, dangerous: str
) -> None:
    _seed_tenant(_TENANT_B, "tenant-b")
    _store_policy({"policy": "v1", "approvals": {"levels": {"dangerous": "Admin"}}})
    page = _get(monkeypatch, "/ui/roles", TenantRole.TENANT_ADMIN, tenant_id=tenant).text
    assert _row(page, "Operator")[1][1:5] == ["yes", "yes", dangerous, "no"]


def test_a_policy_that_cannot_be_read_leaves_only_the_platform_admin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _store_policy({"approvals": {"levels": {"dangerous": 42}}})
    page = _get(monkeypatch, "/ui/roles", TenantRole.TENANT_ADMIN).text
    assert "data-roles-policy-not-readable" in page
    assert _row(page, "Admin")[1][1:5] == ["no"] * len(_LEVELS)
    assert _row(page, "Platform Admin")[1][1:5] == ["yes"] * len(_LEVELS)


# --- People and roles -------------------------------------------------------------------


def _realm_group(name: str, tenant: uuid.UUID | None, kind: str, **more: Any) -> dict[str, Any]:
    entry = {"meho_tenant": [f"{tenant}:main:{kind}"]} if tenant else {"platform_admin": ["true"]}
    return {"id": name, "name": name, "path": f"/{name}", "attributes": entry, "subGroupCount": 0}


_GROUPS = [
    _realm_group("MEHO-Operators", _TENANT_A, "Operators"),
    _realm_group("MEHO-Admins", _TENANT_A, "Admins"),
    _realm_group("MEHO-Approvers", _TENANT_A, "Approvers"),
    _realm_group("MEHO-b-Admins", _TENANT_B, "Admins"),
    _realm_group("MEHO-Platform-Admins", None, ""),
]
_MEMBERS = {
    "MEHO-Operators": [{"id": "u-olga", "username": "olga<script>"}],
    "MEHO-Admins": [{"id": "u-adam", "username": "adam"}],
    "MEHO-Approvers": [{"id": "u-anna", "username": "anna"}],
    "MEHO-b-Admins": [{"id": "u-ben", "username": "ben-of-tenant-b"}],
    "MEHO-Platform-Admins": [{"id": "u-pat", "username": "pat-platform"}],
}


def _people(
    monkeypatch: pytest.MonkeyPatch,
    *,
    failing_group: str = "",
    groups: list[dict[str, Any]] = _GROUPS,
    more_members: dict[str, list[dict[str, Any]]] | None = None,
    **login: Any,
) -> httpx.Response:
    with (
        _signed_in(monkeypatch, TenantRole.TENANT_ADMIN, **login) as (client, _csrf),
        respx.mock(assert_all_called=False) as mock,
    ):
        mock.post(f"{_DEFAULT_ISSUER}/protocol/openid-connect/token").respond(
            200, json={"access_token": "made-up-token"}
        )
        mock.get(f"{_KC_ADMIN}/groups").respond(200, json=groups)
        for group, members in _MEMBERS.items():
            mock.get(f"{_KC_ADMIN}/groups/{group}/members").respond(
                500 if group == failing_group else 200,
                json=members + (more_members or {}).get(group, []),
            )
        answer: httpx.Response = client.get("/ui/roles/people")
        return answer


def _section(page: str, role: str) -> str:
    found = re.search(rf'<section[^>]*data-role-section="{role}">(.*?)</section>', page, re.S)
    assert found is not None, page
    return found.group(1)


def test_an_admin_sees_the_people_of_each_role(monkeypatch: pytest.MonkeyPatch) -> None:
    page = _people(monkeypatch)
    assert page.status_code == 200, page.text
    assert "olga&lt;script&gt;" in _section(page.text, "Operator")
    assert "adam" in _section(page.text, "Admin")
    assert "No group in Keycloak gives this role" in _section(page.text, "Reader")
    assert "anna" in _section(page.text, "no-access")
    assert "ben-of-tenant-b" not in page.text
    assert "made-up-admin-secret" not in page.text and "made-up-token" not in page.text


def test_two_entries_with_the_same_role_are_marked(monkeypatch: pytest.MonkeyPatch) -> None:
    lab = _realm_group("MEHO-Approvers", _TENANT_A, "Operators")
    lab["attributes"] = {"meho_tenant": [f"{_TENANT_A}:lab:Operators"]}
    page = _people(
        monkeypatch,
        groups=[_GROUPS[0], _GROUPS[1], lab],
        more_members={"MEHO-Approvers": _MEMBERS["MEHO-Operators"]},
    )
    assert page.status_code == 200, page.text
    rows = re.findall(r'<tr data-person="([^"]+)">(.*?)</tr>', page.text, re.S)
    marked = [(person, 'data-note="several-groups"' in row) for person, row in rows]
    assert sorted(marked) == [("u-adam", False), ("u-anna", False)] + [("u-olga", True)] * 2


def test_an_admin_of_another_tenant_sees_only_their_own(monkeypatch: pytest.MonkeyPatch) -> None:
    _seed_tenant(_TENANT_B, "tenant-b")
    page = _people(monkeypatch, tenant_id=_TENANT_B)
    assert page.status_code == 200, page.text
    assert "ben-of-tenant-b" in _section(page.text, "Admin")
    for name in ("olga", "adam", "anna"):
        assert name not in page.text


@pytest.mark.parametrize("platform_admin", [True, None])
def test_only_a_platform_admin_sees_the_platform_admins(
    monkeypatch: pytest.MonkeyPatch, platform_admin: bool | None
) -> None:
    page = _people(monkeypatch, platform_admin=platform_admin)
    assert page.status_code == 200, page.text
    assert ("pat-platform" in page.text) is bool(platform_admin)
    assert ("Only a Platform Admin sees their names" in page.text) is not bool(platform_admin)


@pytest.mark.parametrize("platform_admin", [True, None])
def test_a_platform_admin_in_a_role_group_shows_only_to_a_platform_admin(
    monkeypatch: pytest.MonkeyPatch, platform_admin: bool | None
) -> None:
    pat = _MEMBERS["MEHO-Platform-Admins"]
    own_value = {"id": "u-oz", "username": "oz", "attributes": {"platform_admin": ["true"]}}
    page = _people(
        monkeypatch,
        platform_admin=platform_admin,
        more_members={
            "MEHO-Admins": pat,
            "MEHO-Operators": [own_value],
            "MEHO-Approvers": pat,
        },
    )
    assert page.status_code == 200, page.text
    sections = [("Admin", "u-pat"), ("Operator", "u-oz"), ("no-access", "u-pat")]
    shown = [f'data-person="{person}"' in _section(page.text, role) for role, person in sections]
    assert shown == [bool(platform_admin)] * len(sections)
    if not platform_admin:
        assert "u-pat" not in page.text and "pat-platform" not in page.text
        assert "u-oz" not in page.text
    assert "adam" in _section(page.text, "Admin")


@pytest.mark.parametrize("platform_admin", [True, None])
def test_with_a_platform_admin_realm_role_only_a_platform_admin_sees_the_list(
    monkeypatch: pytest.MonkeyPatch, platform_admin: bool | None
) -> None:
    monkeypatch.setenv("JWT_PLATFORM_ADMIN_ROLE_NAME", "made-up-role")
    get_settings_cache_clear()
    page = _people(monkeypatch, platform_admin=platform_admin)
    if platform_admin:
        assert page.status_code == 200, page.text
        assert "adam" in _section(page.text, "Admin")
    else:
        assert page.status_code == 403
        assert "Only a Platform Admin can open this list" in page.text
        assert "data-role-section" not in page.text and "adam" not in page.text


@pytest.mark.parametrize(
    "attributes", ["text", {"meho_tenant": f"{_TENANT_A}:main:Admins"}, {"meho_tenant": [None]}]
)
def test_odd_group_attributes_show_no_part_of_the_list(
    monkeypatch: pytest.MonkeyPatch, attributes: Any
) -> None:
    odd = {**_GROUPS[1], "attributes": attributes}
    page = _people(monkeypatch, groups=[_GROUPS[0], odd])
    assert page.status_code == 503
    assert "data-people-not-read" in page.text
    assert "data-role-section" not in page.text and "olga" not in page.text


def test_a_failed_read_shows_no_part_of_the_list(monkeypatch: pytest.MonkeyPatch) -> None:
    page = _people(monkeypatch, failing_group="MEHO-Admins")
    assert page.status_code == 503
    assert "data-people-not-read" in page.text
    assert "data-role-section" not in page.text and "olga" not in page.text


def test_no_admin_client_names_the_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KEYCLOAK_ADMIN_URL", "")
    get_settings_cache_clear()
    page = _get(monkeypatch, "/ui/roles/people", TenantRole.TENANT_ADMIN)
    assert page.status_code == 503
    assert "KEYCLOAK_ADMIN_URL" in page.text


@pytest.mark.parametrize("role", [TenantRole.READ_ONLY, TenantRole.OPERATOR])
def test_only_an_admin_opens_the_people_page(
    monkeypatch: pytest.MonkeyPatch, role: TenantRole
) -> None:
    page = _get(monkeypatch, "/ui/roles/people", role)
    assert page.status_code == 403
    assert page.json()["detail"] == "tenant_admin_required"


@pytest.mark.parametrize("kind", ["agent", "service"])
@pytest.mark.parametrize("platform_admin", [True, None])
def test_a_machine_login_does_not_open_the_people_page(
    monkeypatch: pytest.MonkeyPatch, kind: str, platform_admin: bool | None
) -> None:
    page = _people(monkeypatch, principal_kind=kind, platform_admin=platform_admin)
    assert page.status_code == 403
    assert page.json()["detail"] == "human_principal_required"
    assert "adam" not in page.text
