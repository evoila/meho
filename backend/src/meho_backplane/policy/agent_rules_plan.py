# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The agent rules in the import plan.

:func:`agents_plan` adds to the diff of :func:`~meho_backplane.policy.service.build_plan`:

* for a tenant's file: ``agents`` (the rules added, changed and removed)
  and ``runs_at_once`` (for each role, the operations that run at once for
  a personal agent with the file, and do not run at once with the stored
  policy). ``agents`` only when one side has a rule; ``runs_at_once`` also
  when only the ``approvals`` part changes and an operation then runs at
  once. With the ``CUSTOM_POLICY`` switch off, only ``agents``.
* for the install's file, with the switch on: ``agents_above_limit``,
  each tenant with a stored rule above the file's outer limit, with one
  warning each. Only when there is such a tenant.

``runs_at_once`` comes from the decision of a call: the policy gate
(:func:`~meho_backplane.operations._validate.gate_decision`) is asked for
each operation and each role, once with the stored policy files and once
with the file in the place of the tenant's stored one. So the list holds
exactly the calls whose answer changes to "run", for every kind of
operation, also a multi-step one.

It reads the database and writes nothing. The rules themselves are in
:mod:`meho_backplane.policy.agent_rules`.
"""

from __future__ import annotations

import uuid
from dataclasses import replace
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.db.models import EndpointDescriptor, PermissionVerdict, TenantPolicy
from meho_backplane.operations._code_presence import row_code_missing
from meho_backplane.operations._lookup import (
    enabled_for_tenant_clause,
    installed_owner_clause,
    visible_scope_clause,
)
from meho_backplane.operations.call_level import call_level
from meho_backplane.operations.decide_call import CallFacts, PolicyDocuments
from meho_backplane.policy.agent_rules import (
    RULE_ROLES,
    AgentRule,
    agents_diff,
    rule_for,
    rule_ref,
    rules_above_limit,
    rules_from_document,
)
from meho_backplane.policy.approvals_part import approvals_diff
from meho_backplane.policy.classification import Scope
from meho_backplane.policy.explain_asker import WHAT_IF_SUB
from meho_backplane.policy.limits import personal_agent_limit
from meho_backplane.policy.store import connector_id_of

__all__ = ["agents_plan"]

#: The tenant role of each rule role.
_TENANT_ROLE: dict[str, TenantRole] = {
    "Reader": TenantRole.READ_ONLY,
    "Operator": TenantRole.OPERATOR,
    "Admin": TenantRole.TENANT_ADMIN,
}


def _personal_agent(tenant_id: uuid.UUID, role: str) -> Operator:
    """A made-up person of *role* who calls with a token: the ``personal_agent`` column."""
    return Operator(
        sub=WHAT_IF_SUB,
        tenant_id=tenant_id,
        tenant_role=_TENANT_ROLE[role],
        principal_kind=PrincipalKind.USER,
        raw_jwt="",
        in_code_kind="personal_agent",
    )


async def _visible_rows(session: AsyncSession, tenant_id: uuid.UUID) -> list[EndpointDescriptor]:
    """Each operation a call by a login of the tenant finds.

    The same rows as dispatch
    (:func:`~meho_backplane.operations._lookup.lookup_descriptor`): the
    tenant's own copy of a connector in place of the built-in rows, the
    tenant's on/off choice of a built-in operation, and the installed
    packages. A row whose code is missing is left out.
    """
    stmt = select(EndpointDescriptor).where(
        visible_scope_clause(
            EndpointDescriptor,
            tenant_id=tenant_id,
            product=EndpointDescriptor.product,
            version=EndpointDescriptor.version,
            impl_id=EndpointDescriptor.impl_id,
        ),
        enabled_for_tenant_clause(tenant_id=tenant_id),
        installed_owner_clause(),
    )
    rows = list((await session.execute(stmt)).scalars())
    return [
        row for row in rows if not await row_code_missing(session, tenant_id=tenant_id, row=row)
    ]


async def _runs_at_once(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    *,
    before: PolicyDocuments,
    after: PolicyDocuments,
    rules: list[AgentRule],
) -> dict[str, list[dict[str, str]]]:
    """For each role, the operations a personal agent runs at once with *after*, not with *before*.

    Each answer is the answer of the policy gate for a call with no target
    and no params. The level in force is worked out once for each
    operation; the two policy files change only the run-or-wait answer.
    Each item names the connector, the operation, its level in force and
    the rule of the file for that role (:func:`rule_ref`), when one fits.
    """
    from meho_backplane.operations._validate import gate_decision

    out: dict[str, list[dict[str, str]]] = {role: [] for role in RULE_ROLES}
    for row in await _visible_rows(session, tenant_id):
        connector_id = connector_id_of(row)
        # The caller is a person's token: not an agent login, a service login or a hosted run.
        level = await call_level(tenant_id, row, None, machine=False, session=session)
        for role in RULE_ROLES:
            facts = CallFacts(
                operator=_personal_agent(tenant_id, role),
                descriptor=row,
                target=None,
                connector_id=connector_id,
                decide_only=True,
                documents=after,
                level=level,
            )
            if (await gate_decision(facts)).verdict is not PermissionVerdict.AUTO_EXECUTE:
                continue
            stored = await gate_decision(replace(facts, documents=before))
            if stored.verdict is PermissionVerdict.AUTO_EXECUTE:
                continue
            rule = rule_for(rules, role, connector_id)
            out[role].append(
                {
                    "connector_id": connector_id,
                    "op_id": row.op_id,
                    "risk": level.level,
                    "rule": rule_ref(rule) if rule is not None else "",
                }
            )
    for items in out.values():
        items.sort(key=lambda item: (item["connector_id"], item["op_id"]))
    return out


async def _tenants_above_limit(session: AsyncSession, limit: str) -> list[dict[str, Any]]:
    rows = await session.execute(select(TenantPolicy).where(TenantPolicy.tenant_id.is_not(None)))
    found: list[dict[str, Any]] = []
    for row in rows.scalars():
        sentences = rules_above_limit(row.document, limit, place=f"tenant {row.tenant_id}:agents")
        if sentences:
            found.append({"tenant_id": str(row.tenant_id), "entries": sentences})
    found.sort(key=lambda item: str(item["tenant_id"]))
    return found


async def agents_plan(
    session: AsyncSession,
    *,
    scope: Scope,
    tenant_id: uuid.UUID | None,
    before: dict[str, Any] | None,
    document: dict[str, Any],
    install_document: dict[str, Any] | None,
    custom_policy: bool,
) -> tuple[dict[str, Any], list[str]]:
    """The diff sections and the warnings of the personal agent rules.

    *document* is the planned document, without mistakes; *before* is the
    stored one of the same scope, and *install_document* the install's
    stored file. With the ``CUSTOM_POLICY`` switch off, only the rules
    added, changed and removed are shown (``agents``).
    """
    if not custom_policy:
        return (agents_diff(before, document) if scope == "tenant" else {}), []
    if scope == "install":
        limit = personal_agent_limit(document, custom_policy=True)
        found = await _tenants_above_limit(session, limit)
        warnings = [
            f"Tenant {item['tenant_id']}: {sentence}"
            for item in found
            for sentence in item["entries"]
        ]
        return ({"agents_above_limit": found} if found else {}), warnings
    diff = agents_diff(before, document)
    if tenant_id is None or not (diff or _approvals_change(before, document)):
        return diff, []
    # Imported here: the plan service imports this module.
    from meho_backplane.policy.service import builtin_install_document

    install = builtin_install_document() if install_document is None else install_document
    runs_at_once = await _runs_at_once(
        session,
        tenant_id,
        before=PolicyDocuments(install, before),
        after=PolicyDocuments(install, document),
        rules=rules_from_document(document),
    )
    if diff or any(runs_at_once.values()):
        diff["runs_at_once"] = runs_at_once
    return diff, []


def _approvals_change(before: dict[str, Any] | None, document: dict[str, Any]) -> bool:
    """True when the file adds, changes or removes an entry of its ``approvals`` part."""
    changes = approvals_diff(before, document).get("approvals") or {}
    return any(changes.get(key) for key in ("added", "changed", "removed"))
