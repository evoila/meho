# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Every policy read answers the same callers as the overrides report.

The policy reads (``GET /api/v1/policy/export``, ``GET /api/v1/policy/history``
and ``POST /api/v1/policy/validate``) and the overrides report
(``GET /api/v1/connectors/operation-overrides``) follow one rule: the
caller's role is ``tenant_admin`` (``Operator.effective_tenant_role``). A
platform admin counts as a tenant admin only as a person. An agent login and
a service login keep their own role, also with the platform admin claim. The
install's policy (``scope=install``) needs a person who is a platform admin.

Each request goes through the real REST routes with a signed token.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from typing import Any

import pytest

from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import PolicyRevision, Tenant, TenantPolicy
from meho_backplane.policy.document import document_of, parse_policy_file
from tests._hard_to_undo_helpers import TENANT
from tests._policy_doors_helpers import doors_env, seed_tenant
from tests._shared_role_check_logins import Login, rest

#: ``(role group, kind of login, platform admin claim)`` of each caller.
_CALLERS: dict[str, tuple[str, str, bool]] = {
    "admin": ("Admins", "personal_agent", False),
    "platform_admin_in_the_admins_group": ("Admins", "personal_agent", True),
    "platform_admin_in_the_readers_group": ("Readers", "personal_agent", True),
    "operator": ("Operators", "personal_agent", False),
    "reader": ("Readers", "personal_agent", False),
    "agent_login_in_the_operators_group": ("Operators", "agent_login", False),
    "agent_login_in_the_admins_group_with_the_claim": ("Admins", "agent_login", True),
    "service_login_in_the_admins_group": ("Admins", "service_login", False),
    "service_login_in_the_admins_group_with_the_claim": ("Admins", "service_login", True),
    "service_login_in_the_readers_group_with_the_claim": ("Readers", "service_login", True),
}
_MAY_READ = {
    "admin",
    "platform_admin_in_the_admins_group",
    "platform_admin_in_the_readers_group",
    "service_login_in_the_admins_group",
    "service_login_in_the_admins_group_with_the_claim",
}
_MAY_READ_THE_INSTALL = {
    "platform_admin_in_the_admins_group",
    "platform_admin_in_the_readers_group",
}

_OTHER_TENANT = uuid.UUID("00000000-0000-4000-8000-000000001899")
_FILE_OF_THE_TENANT = "policy: v1\n# the file of the first tenant\n"
_POLICY_OF_THE_TENANT = "the stored policy of the first tenant"
_POLICY_OF_THE_OTHER_TENANT = "the stored policy of the second tenant"


class _OtherTenantLogin(Login):
    """An Admin of the second tenant."""

    def _claims(self, *, mcp: bool) -> dict[str, Any]:
        return {**super()._claims(mcp=mcp), "tenant_id": str(_OTHER_TENANT)}


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    with doors_env(monkeypatch):
        seed_tenant()
        asyncio.run(_seed())
        yield


async def _seed() -> None:
    """A second tenant, a stored policy for each tenant, and one imported file of the first."""
    async with get_sessionmaker()() as session, session.begin():
        session.add(Tenant(id=_OTHER_TENANT, slug="second", name="Second tenant"))
        for tenant_id, description in (
            (TENANT, _POLICY_OF_THE_TENANT),
            (_OTHER_TENANT, _POLICY_OF_THE_OTHER_TENANT),
        ):
            session.add(
                TenantPolicy(
                    tenant_id=tenant_id, document=_document(description), set_by_sub="admin"
                )
            )
        session.add(
            PolicyRevision(
                tenant_id=TENANT,
                imported_by_sub="person-admins",
                approved_by_sub="person-admins",
                file_sha256="0" * 64,
                file_text=_FILE_OF_THE_TENANT,
                document={"policy": "v1"},
                diff={},
            )
        )


def _document(description: str) -> dict[str, Any]:
    parsed = parse_policy_file(f"policy: v1\ndescription: {description}\n".encode())
    assert parsed.model is not None, parsed.mistakes
    return document_of(parsed.model)


def _login(caller: str) -> Login:
    group, column, platform_admin = _CALLERS[caller]
    return Login(group, column=column, platform_admin=platform_admin)


def _reads(login: Login, scope: str) -> dict[str, Any]:
    query = {"scope": scope}
    return {
        "export": rest(login, "GET", "/api/v1/policy/export", params=query),
        "history": rest(login, "GET", "/api/v1/policy/history", params=query),
        "validate": rest(
            login, "POST", "/api/v1/policy/validate", params=query, content=b"policy: v1\n"
        ),
    }


@pytest.mark.parametrize("caller", sorted(_CALLERS))
def test_each_policy_read_answers_as_the_overrides_report(caller: str) -> None:
    login = _login(caller)
    report = rest(login, "GET", "/api/v1/connectors/operation-overrides")
    reads = _reads(login, "tenant")

    expected = 200 if caller in _MAY_READ else 403
    assert report.status_code == expected, report.text
    assert {name: r.status_code for name, r in reads.items()} == dict.fromkeys(reads, expected)
    if expected == 403:
        assert all(r.json() == {"detail": "insufficient_role"} for r in reads.values())
    else:
        assert [h["file"] for h in reads["history"].json()] == [_FILE_OF_THE_TENANT]
        assert _POLICY_OF_THE_TENANT in reads["export"].text
        assert _POLICY_OF_THE_OTHER_TENANT not in reads["export"].text


@pytest.mark.parametrize("caller", sorted(_CALLERS))
def test_only_a_person_who_is_a_platform_admin_reads_the_install_policy(caller: str) -> None:
    reads = _reads(_login(caller), "install")

    expected = 200 if caller in _MAY_READ_THE_INSTALL else 403
    assert {name: r.status_code for name, r in reads.items()} == dict.fromkeys(reads, expected)
    if caller in _MAY_READ_THE_INSTALL:
        assert reads["history"].json() == []


def test_a_read_with_no_token_is_refused() -> None:
    client = _login("admin").client
    for method, path in (
        ("GET", "/api/v1/policy/export"),
        ("GET", "/api/v1/policy/history"),
        ("POST", "/api/v1/policy/validate"),
        ("GET", "/api/v1/connectors/operation-overrides"),
    ):
        assert client.request(method, path).status_code == 401, path


def test_an_admin_of_another_tenant_reads_only_their_own_tenant() -> None:
    admin = _OtherTenantLogin("Admins", column="personal_agent")
    history = rest(admin, "GET", "/api/v1/policy/history")
    exported = rest(admin, "GET", "/api/v1/policy/export")

    assert history.status_code == 200, history.text
    assert history.json() == []
    assert exported.status_code == 200, exported.text
    assert _POLICY_OF_THE_OTHER_TENANT in exported.text
    assert _POLICY_OF_THE_TENANT not in exported.text
    assert "the file of the first tenant" not in exported.text
