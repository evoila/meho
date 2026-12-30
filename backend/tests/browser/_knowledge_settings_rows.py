# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Made-up rows and answers for the Knowledge and the Settings workspace.

Used by the behaviour tests (``knowledge_settings_browser.py``) and by the visual
check (``visual_hygiene_browser.py``): many articles, memories in every scope,
conventions over the token budget, document collections, applied settings files.

Vault and Keycloak do not run here. :func:`fake_operations` gives the console
their answers, in the shape that ``call_operation`` returns.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from typing import Any

import pytest

from meho_backplane.db.models import (
    DocCollection,
    Document,
    InstanceSettingsRevision,
    KbRevision,
    Target,
    TenantConvention,
)

__all__ = ["MADE_UP_SECRET", "fake_operations", "rows"]

#: Stands for a value that MEHO must never write into a page by itself.
MADE_UP_SECRET = "made-up-value-that-no-page-shows"

_TOPICS = (
    "restart-the-web-servers-of-the-customer-portal-without-an-interruption",
    "vcenter-certificate-renewal",
    "backup-store-full",
    "keycloak-login-loop",
    "how-to-read-the-audit-timeline",
    "network-change-window",
    "k8s-node-not-ready",
)
_TEXT = (
    "# {title}\n\nWhat to do when this happens at night.\n\n"
    "1. Look at the health page.\n2. Ask the owner of the system.\n\n"
    "```yaml\nretries: 3\nurl: https://backup.example.test/api/v1/repositories?state=degraded&all=1\n"
    "```\n\n| Step | Who |\n|---|---|\n| Look | Operator |\n| Change | Admin |\n"
)


def _article(tenant: uuid.UUID, word: str, number: int, now: datetime) -> list[object]:
    slug = f"{word}-{_TOPICS[number % len(_TOPICS)]}-{number}"
    entry = uuid.uuid5(tenant, f"article-{number}")
    body = _TEXT.format(title=slug.replace("-", " "))
    at = now - timedelta(hours=7 * number)
    return [
        Document(
            id=entry,
            tenant_id=tenant,
            source="kb",
            source_id=slug,
            kind="kb-entry",
            body=body,
            body_hash=f"{number:064d}",
            embedding=[0.1] * 384,
            # None: a row from an old import has the key and no value.
            doc_metadata={"kind": None if number % 5 == 4 else "runbook", "path": f"kb/{slug}.md"},
            created_at=at,
            updated_at=at,
        ),
        KbRevision(
            tenant_id=tenant,
            entry_id=entry,
            revision_number=1,
            body=body,
            body_hash=f"{number:064d}",
            origin="write",
            created_at=at,
        ),
    ]


def _memory(tenant: uuid.UUID, word: str, number: int, now: datetime) -> Document:
    scope, owner, target = (
        ("tenant", None, None),
        ("target", None, "cluster-apps-01"),
        ("user", "made-up-admin", None),
    )[number % 3]
    slug = f"{word}-note-about-the-maintenance-window-of-the-northern-region-{number}"
    place = {"tenant": "", "target": f"{target}:", "user": f"{owner}:"}[scope]
    ends = (None, now + timedelta(days=3), now - timedelta(hours=5), now + timedelta(minutes=40))
    expires = ends[number % 4]
    return Document(
        tenant_id=tenant,
        source="memory",
        source_id=f"{scope}:{place}{slug}",
        kind=f"memory-{scope}",
        body="The storage team changes disks on the first Monday of a month. "
        "Do not page anybody for a degraded disk before 10:00. " * (1 + number % 3),
        body_hash=f"{number:064d}",
        embedding=[0.1] * 384,
        doc_metadata={
            "scope": scope,
            "user_sub": owner,
            "target_name": target,
            "expires_at": expires.isoformat() if expires else None,
            "tags": ["maintenance", "storage", "northern-region"][: number % 4],
        },
        created_at=now - timedelta(days=number),
        updated_at=now - timedelta(days=number),
    )


def _convention(tenant: uuid.UUID, word: str, number: int, now: datetime) -> TenantConvention:
    kind = ("operational", "workflow", "reference")[number % 3]
    return TenantConvention(
        tenant_id=tenant,
        slug=f"{word}-ask-before-you-change-production-{number}",
        title=f"Ask the owner before you change a production system of site {number}",
        # Long enough that the first ones fill the budget and the others are left out.
        body="Always name the ticket. " * 40,
        kind=kind,
        priority=100 - number,
        created_by_sub="made-up-admin",
        created_at=now - timedelta(days=number),
        updated_at=now - timedelta(days=number, minutes=7),
    )


def _collection(tenant: uuid.UUID, word: str, number: int, now: datetime) -> DocCollection:
    status = ("ready", "provisioning", "rebuilding", "disabled")[number % 4]
    seen = status != "provisioning"
    return DocCollection(
        tenant_id=tenant,
        collection_key=f"{word}-docs-{number}",
        vendor=("Example Software", "Example Networks and Storage International")[number % 2],
        products=["example-hypervisor", "example-manager", "example-network-edge"][: number % 4],
        description="The administration guides of the last two versions.",
        when_to_use="For questions about the installation, an upgrade or an error code.",
        backend={"type": "corpus-http", "ref": {"index": f"{word}-{number}"}},
        status=status,
        last_ingested_at=now - timedelta(days=number, hours=2) if seen else None,
        doc_count=1200 * (number + 1) if seen else None,
        readiness={"index_built": status == "ready"} if seen else None,
        created_at=now - timedelta(days=90),
        updated_at=now - timedelta(days=number),
    )


def _applied_file(tenant: uuid.UUID, number: int, now: datetime) -> InstanceSettingsRevision:
    spec: dict[str, object] = {"tenants": [{"id": str(tenant), "slug": "example"}]}
    return InstanceSettingsRevision(
        ts=now - timedelta(days=11 * number, minutes=3),
        actor_sub="made-up-admin-with-a-long-name-from-the-login-server",
        audit_id=uuid.uuid5(tenant, f"audit-{number}"),
        file_sha256=f"{number:064d}",
        api_version="meho.ai/v1",
        exported_from=None,
        spec_before=spec,
        spec_after=spec,
        summary={"targets": {"added": number, "changed": 2, "not_in_file": 0}},
    )


def rows(
    tenant: uuid.UUID, word: str, now: datetime, *, articles: int = 60
) -> tuple[list[object], list[object]]:
    """The rows of *tenant*, in two parts: save the second after the first.

    *word* is in the name of every row, so a test sees at once whose row it is.
    """
    first: list[object] = [_memory(tenant, word, n, now) for n in range(18)]
    first += [_convention(tenant, word, n, now) for n in range(12)]
    first += [_collection(tenant, word, n, now) for n in range(9)]
    first += [_applied_file(tenant, n, now) for n in range(6)]
    first += [
        Target(
            tenant_id=tenant,
            name=f"{word}-{product}",
            product=product,
            host=f"{product}.example.test",
        )
        for product in ("keycloak",)
    ]
    second: list[object] = []
    for number in range(articles):
        entry, revision = _article(tenant, word, number, now)
        first.append(entry)
        second.append(revision)
    return first, second


def _ok(result: object, **more: object) -> dict[str, Any]:
    return {"status": "ok", "error": None, "result": result, "handle": None, "extras": {}} | more


_REALM = {
    "realm": "example-realm",
    "enabled": True,
    "displayName": "Example company and its partners",
    "loginWithEmailAllowed": True,
    "registrationAllowed": False,
    "accessTokenLifespan": 300,
    "ssoSessionIdleTimeout": 1800,
}


def _client(number: int) -> dict[str, Any]:
    return {
        "id": str(uuid.UUID(int=number + 1)),
        "clientId": ("shop-web", "warehouse-scanner-of-the-northern-region-with-a-long-name")[
            number % 2
        ]
        + f"-{number}",
        "enabled": number % 4 != 3,
        "publicClient": number % 3 == 0,
        "protocol": None if number % 7 == 6 else "openid-connect",
        "standardFlowEnabled": True,
        "serviceAccountsEnabled": False,
        "redirectUris": [f"https://shop-{number}.example.test/oauth/callback/of/the/main/site"] * 9,
        "webOrigins": ["+"],
        "defaultClientScopes": ["profile", "email", "roles", "web-origins", "acr"],
        "optionalClientScopes": ["offline_access", "microprofile-jwt"],
        "protocolMappers": [
            {"name": f"tenant-{n}", "protocolMapper": "oidc-usermodel-attribute-mapper"}
            for n in range(9)
        ],
        "secret": "REDACTED",
    }


def _user(number: int) -> dict[str, Any]:
    return {
        "id": str(uuid.UUID(int=number + 1000)),
        "username": f"made-up-person-{number}",
        # A program has no address.
        "email": None if number % 6 == 5 else f"made-up-person-{number}@example.test",
        "enabled": number % 5 != 4,
        "emailVerified": None if number % 6 == 5 else number % 2 == 0,
    }


_ANSWERS: dict[str, dict[str, Any]] = {
    "keycloak.realm.get": _ok({"realm": _REALM}),
    "keycloak.client.list": _ok({"rows": [_client(n) for n in range(24)], "complete": True}),
    "keycloak.client_scope.list": _ok(
        {
            "rows": [
                {"name": f"scope-{n}", "protocol": "openid-connect", "description": None}
                for n in range(8)
            ],
        }
    ),
    "keycloak.client.get": _ok({"client": _client(1)}),
    # A long list: MEHO keeps all of it and answers with the first rows.
    "keycloak.user.list": _ok(
        {"summary": "many users"},
        handle={"handle_id": "h", "total_rows": 412, "sample_rows": [_user(n) for n in range(40)]},
    ),
    "keycloak.role_mapping.get": _ok(
        {
            "role_mappings": {
                "realmMappings": [
                    {"name": f"{word}-of-the-northern-region-{n}"}
                    for n in range(9)
                    for word in ("viewer", "operator-for-backup-and-storage")
                ]
            }
        }
    ),
    "vault.kv.list": _ok(
        {"keys": ["backup/", "network/"] + [f"system-{n}-service-login" for n in range(14)]}
    ),
    "vault.kv.versions": _ok(
        {
            "current_version": 11,
            "versions": {
                str(n): {
                    "created_time": f"2026-11-{n + 9:02d}T08:15:30.123456789Z",
                    "deletion_time": "2026-12-01T10:00:00.5Z" if n == 3 else "",
                    "destroyed": n == 1,
                }
                for n in range(1, 12)
            },
        }
    ),
    "vault.kv.read": _ok(
        {"version": 11, "data": {"username": "svc-backup", "password": MADE_UP_SECRET}}
    ),
    "vault.sys.seal_status": _ok(
        {
            "sealed": False,
            "initialized": True,
            "type": "shamir",
            "t": 3,
            "n": 5,
            "progress": 0,
            "version": "1.19.2",
        }
    ),
    "vault.sys.health": _ok(
        {"ok": True, "sealed": False, "version": "1.19.2", "cluster_name": "vault-cluster-example"}
    ),
    "vault.sys.mounts.list": _ok(
        {"mounts": {f"team-{n}/": {"type": "kv"} for n in range(9)} | {"sys/": {"type": "system"}}}
    ),
    "vault.sys.auth.list": _ok(
        {"auth_methods": {"oidc/": {"type": "oidc"}, "token/": {"type": "token"}}}
    ),
}


def fake_operations(
    monkeypatch: pytest.MonkeyPatch, answers: dict[str, dict[str, Any]] | None = None
) -> list[dict[str, Any]]:
    """Answer the calls of the Vault and Keycloak pages; gives back what they asked.

    *answers* replaces the answer of an operation. An operation without one fails,
    as a real system that does not know it.
    """
    known = _ANSWERS | (answers or {})
    asked: list[dict[str, Any]] = []

    async def answer(_operator: object, arguments: dict[str, Any], **_more: object) -> Any:
        asked.append(arguments)
        failed = {"status": "error", "error": "unknown_op", "result": None, "extras": {}}
        return known.get(arguments["op_id"], failed)

    async def connector(_operator: object) -> str:
        return "vault-1.x"

    async def secret_connector(_operator: object) -> str:
        return "secret-broker-1.x"

    pages = "meho_backplane.ui.routes"
    for module in ("vault.routes", "vault.status", "vault.writes", "keycloak.routes"):
        monkeypatch.setattr(f"{pages}.{module}.call_operation", answer)
    for module in ("vault.routes", "vault.status", "vault.writes"):
        monkeypatch.setattr(f"{pages}.{module}._vault_connector_id", connector)
    monkeypatch.setattr(f"{pages}.vault.writes._secret_broker_connector_id", secret_connector)
    return asked
