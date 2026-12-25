# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The audit rows of ``sudo meho-host company-login`` (#8512).

``on``, ``redirect`` and ``off`` write their rows the way
:mod:`meho_backplane.core.reset_second_factor` does: they check the MEHO
database before they change anything, and they report success only after the
rows are committed. A run that stops part-way writes its rows too, with
``result: error``.

The company login belongs to the whole install, and its lines give people
the groups of one or more tenants. So each tenant that a line names, before
or after the run, gets its own row, and a row holds only the lines of its own
tenant. Lines for a group without a tenant go into one row without a tenant,
and so does a run that has no line at all.

No row holds a secret: :class:`Change` has no field for one, and an error is
not copied into a row, because its text can name a group of another tenant.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from urllib.parse import quote

from sqlalchemy import text

from meho_backplane.core.company_login import GroupLookup
from meho_backplane.core.keycloak_api import (
    REALM,
    Admin,
    RealmStageError,
    Reply,
    expect,
    json_object,
)
from meho_backplane.core.reset_second_factor import OPERATOR_SUB
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AuditEventClass, AuditLog
from meho_backplane.memory.audit import INTERNAL_METHOD

__all__ = [
    "AUDIT_PATH",
    "Change",
    "WriteWatch",
    "check_database",
    "tenants_of_groups",
    "write_audit_rows",
]

AUDIT_PATH = "meho-host.company-login"


class WriteWatch:
    """An :class:`Admin` that remembers whether Keycloak was changed."""

    def __init__(self, admin: Admin) -> None:
        self._admin = admin
        #: Keycloak made a change.
        self.changed = False
        #: Keycloak may have made a change: its reply was lost, or a 5xx.
        self.uncertain = False

    async def realm_ready(self) -> bool:
        return await self._admin.realm_ready()

    async def login(self, realm: str, client_id: str, client_secret: str) -> bool:
        return await self._admin.login(realm, client_id, client_secret)

    async def check_login(self, realm: str, client_id: str, client_secret: str) -> bool:
        return await self._admin.check_login(realm, client_id, client_secret)

    async def call(
        self,
        method: str,
        path: str,
        *,
        json: Any = None,
        params: Mapping[str, str] | None = None,
    ) -> Reply:
        # import-config reads the discovery document; it changes nothing.
        writes = method != "GET" and not path.endswith("/import-config")
        try:
            reply = await self._admin.call(method, path, json=json, params=params)
        except RealmStageError:
            self.uncertain = self.uncertain or writes
            raise
        if writes:
            self.changed = self.changed or reply.status < 400
            self.uncertain = self.uncertain or reply.status >= 500
        return reply


@dataclass(frozen=True)
class Change:
    """One run of ``on``, ``redirect`` or ``off``."""

    action: str
    by: str
    host: str
    #: The settings the run asked for, for the whole install. Never a secret.
    settings: Mapping[str, Any]
    #: Company group -> MEHO group, before the run and as the run wants it.
    before: Mapping[str, str]
    after: Mapping[str, str]
    #: The tenants of every MEHO group of the run.
    tenants: Mapping[str, frozenset[uuid.UUID]] = field(default_factory=dict)


async def check_database() -> None:
    async with get_sessionmaker()() as session:
        await session.execute(text("SELECT 1"))


def _check_group_identity(group: Mapping[str, Any], *, group_id: str, name: str, what: str) -> None:
    """Confirm the group reply identifies the group we asked for."""
    returned_id = group.get("id")
    if not isinstance(returned_id, str) or not returned_id or returned_id != group_id:
        raise RealmStageError(f"{what}: Keycloak sent a reply in another form (id)")
    has_name = "name" in group
    has_path = "path" in group
    if not has_name and not has_path:
        raise RealmStageError(f"{what}: Keycloak sent a reply in another form (name or path)")
    if has_name and (not isinstance(group["name"], str) or group["name"] != name):
        raise RealmStageError(f"{what}: Keycloak sent a reply in another form (name)")
    if has_path and (not isinstance(group["path"], str) or group["path"] != f"/{name}"):
        raise RealmStageError(f"{what}: Keycloak sent a reply in another form (path)")


def _tenant_ids_from(attributes: Mapping[str, Any], *, what: str) -> frozenset[uuid.UUID]:
    """Read the tenant UUID from a group's ``meho_tenant`` attribute, failing closed."""
    if "meho_tenant" not in attributes:
        return frozenset()
    values = attributes["meho_tenant"]
    if not isinstance(values, list) or len(values) != 1:
        raise RealmStageError(f"{what}: Keycloak sent a reply in another form (meho_tenant)")
    value = values[0]
    if not isinstance(value, str):
        raise RealmStageError(f"{what}: Keycloak sent a reply in another form (meho_tenant)")
    try:
        return frozenset({uuid.UUID(value.split(":", 1)[0])})
    except ValueError:
        raise RealmStageError(
            f"{what}: Keycloak sent a reply in another form (meho_tenant UUID)"
        ) from None


async def tenants_of_groups(
    admin: Admin, groups: GroupLookup, names: set[str]
) -> dict[str, frozenset[uuid.UUID]]:
    """The tenants of each MEHO group (``meho_tenant`` is ``<uuid>:<name>:<role>``).

    A group that is gone, or that legitimately has no ``meho_tenant`` attribute,
    has no tenant; its lines then go into the row without a tenant, so nothing
    is lost. Malformed group or tenant metadata raises :class:`RealmStageError`
    before any Keycloak write.
    """
    found: dict[str, frozenset[uuid.UUID]] = {}
    for name in sorted(names):
        ids: frozenset[uuid.UUID] = frozenset()
        group_id = await groups(name)
        if group_id is not None:
            what = f"cannot read the tenant of group {name}"
            path = f"/admin/realms/{REALM}/groups/{quote(group_id, safe='')}"
            group = json_object(
                expect(await admin.call("GET", path), 200, what=what).data, what=what
            )
            _check_group_identity(group, group_id=group_id, name=name, what=what)
            raw_attributes = group.get("attributes")
            attributes = (
                {}
                if raw_attributes is None
                else json_object(raw_attributes, what=f"{what}, its attributes")
            )
            ids = _tenant_ids_from(attributes, what=what)
        found[name] = ids
    return found


def _rows_for(change: Change) -> list[uuid.UUID | None]:
    """One row for each tenant, and ``None`` for what belongs to no tenant."""
    tenants: list[uuid.UUID | None] = [*sorted(set().union(*change.tenants.values()))]
    if not tenants or not all(change.tenants.values()):
        tenants.append(None)
    return tenants


def _lines(lines: Mapping[str, str], change: Change, tenant_id: uuid.UUID | None) -> dict[str, str]:
    """The lines of one row: those of its tenant, or those of no tenant."""

    def belongs(meho_group: str) -> bool:
        tenants = change.tenants.get(meho_group, frozenset())
        return tenant_id in tenants if tenant_id is not None else not tenants

    return {company: meho for company, meho in lines.items() if belongs(meho)}


async def write_audit_rows(
    change: Change, *, changed: bool, uncertain: bool, failed: bool, duration_ms: float
) -> list[uuid.UUID]:
    """Commit the rows of one run, in one transaction."""
    occurred_at = datetime.now(UTC)
    audit_ids: list[uuid.UUID] = []
    async with get_sessionmaker()() as session:
        for tenant_id in _rows_for(change):
            audit_ids.append(uuid.uuid4())
            session.add(
                AuditLog(
                    id=audit_ids[-1],
                    event_class=AuditEventClass.OPERATION_EXECUTION,
                    audit_query=False,
                    occurred_at=occurred_at,
                    operator_sub=OPERATOR_SUB,
                    tenant_id=tenant_id,
                    method=INTERNAL_METHOD,
                    path=AUDIT_PATH,
                    status_code=500 if failed else 200,
                    duration_ms=Decimal(str(round(duration_ms, 3))),
                    payload={
                        "op_id": AUDIT_PATH,
                        "action": change.action,
                        "linux_user": change.by,
                        "host": change.host,
                        "settings": dict(change.settings),
                        "company_groups_before": _lines(change.before, change, tenant_id),
                        "company_groups": _lines(change.after, change, tenant_id),
                        "keycloak_changed": changed,
                        "maybe_changed": uncertain,
                        "result": "error" if failed else "ok",
                    },
                )
            )
        await session.commit()
    return audit_ids
