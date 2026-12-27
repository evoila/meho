# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Change one agent rule, or the stricter approvals, in a tenant's stored policy.

The forms of the policy page send one rule or a few approver roles, not a
file. :func:`plan_edit` reads the stored policy of the tenant, changes that
one part and plans the import of the whole policy
(:func:`~meho_backplane.policy.stored_edit.plan_document`). Every other part
stays as stored. Nothing is written here: the file goes through
``policy.apply``, with every check of an imported file.

Nothing is planned when the stored policy of the tenant
(:class:`TenantPolicyNotReadableError`) or of the install
(:data:`~meho_backplane.policy.service.INSTALL_POLICY_UNREADABLE`) cannot be
read in full, or when it is no longer the one the
person had on the page (:data:`CHANGED_SINCE_PAGE`). No refusal here repeats
a value that the person sent.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Collection, Mapping
from typing import Any, Final

from pydantic import ValidationError
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.db.models import EndpointDescriptor, TenantPolicy
from meho_backplane.instance_settings.schema import format_validation_errors
from meho_backplane.operations._code_presence import code_missing_connectors
from meho_backplane.operations._lookup import (
    enabled_for_tenant_clause,
    installed_owner_clause,
    visible_scope_clause,
)
from meho_backplane.policy.agent_rules import PolicyAgentRule, rules_are_readable
from meho_backplane.policy.document import canonical_sha256
from meho_backplane.policy.named_actions import NAMED_ACTIONS
from meho_backplane.policy.service import (
    INSTALL_POLICY_UNREADABLE,
    PolicyPlan,
    _stored_document,
    _stored_row,
)
from meho_backplane.policy.stored_edit import plan_document, reads_back

__all__ = [
    "CHANGED_SINCE_PAGE",
    "NO_SUCH_RULE",
    "TENANT_POLICY_NOT_READABLE",
    "Change",
    "PolicyEditError",
    "TenantPolicyNotReadableError",
    "agent_rule",
    "knows_operation",
    "plan_edit",
    "readable_tenant_document",
    "rule_connector_choices",
    "stored_tenant_document",
    "with_approver_levels",
    "with_operation",
    "with_rule",
    "without_operation",
    "without_rule",
]

TENANT_POLICY_NOT_READABLE: Final[str] = (
    "MEHO cannot read the whole stored policy of this tenant, so it cannot change one part of "
    "it here: MEHO would lose the parts it cannot read. Nothing changed. Import a readable "
    "policy file for this tenant first."
)

CHANGED_SINCE_PAGE: Final[str] = (
    "The policy changed after you opened this form. Nothing was asked. Load the page again "
    "and look at the policy of now."
)
_NAME_TAKEN: Final[str] = (
    "There is already a rule with this name. Choose another name, or edit that rule."
)
NO_SUCH_RULE: Final[str] = "The policy has no such rule. Load the page again."
_NO_SUCH_OPERATION: Final[str] = (
    "The policy has no such rule for an operation. Load the page again."
)
_NO_SUCH_CONNECTOR: Final[str] = "Choose the connectors from the list of this tenant."

#: Changes one part of a stored document and returns a new document.
Change = Callable[[dict[str, Any]], dict[str, Any]]


class PolicyEditError(ValueError):
    """The change cannot be made; the text is for the person and repeats no value."""


class TenantPolicyNotReadableError(PolicyEditError):
    """The tenant's stored policy cannot be read in full."""

    def __init__(self) -> None:
        super().__init__(TENANT_POLICY_NOT_READABLE)


def readable_tenant_document(row: TenantPolicy | None) -> dict[str, Any]:
    """The stored policy of *row*; ``{}`` only when the tenant has none.

    Raises :class:`TenantPolicyNotReadableError` when MEHO cannot read every part.
    """
    if row is None:
        return {}
    if not reads_back("tenant", row.document) or not rules_are_readable(row.document):
        raise TenantPolicyNotReadableError
    return row.document


async def stored_tenant_document(session: AsyncSession, tenant_id: uuid.UUID) -> dict[str, Any]:
    """The stored policy of *tenant_id* (:func:`readable_tenant_document`)."""
    return readable_tenant_document(await _stored_row(session, "tenant", tenant_id))


# ---------------------------------------------------------------------------
# What the forms offer
# ---------------------------------------------------------------------------


async def rule_connector_choices(session: AsyncSession, tenant_id: uuid.UUID) -> list[str]:
    """The connectors with an operation that a call of this tenant can find now."""
    row = EndpointDescriptor
    keys = await session.execute(
        select(row.tenant_id, row.product, row.version, row.impl_id)
        .where(
            visible_scope_clause(
                row,
                tenant_id=tenant_id,
                product=row.product,
                version=row.version,
                impl_id=row.impl_id,
            ),
            enabled_for_tenant_clause(tenant_id=tenant_id),
            installed_owner_clause(),
        )
        .distinct()
    )
    missing = await code_missing_connectors(session, operator_tenant_id=tenant_id)
    # The same name as in the check of an imported rule (validate.load_known_ops).
    return sorted({f"{key[3]}-{key[2]}" for key in keys.tuples() if tuple(key) not in missing})


async def knows_operation(session: AsyncSession, tenant_id: uuid.UUID, op_id: str) -> bool:
    """True when an ``approvals.operations`` entry of the tenant may name *op_id*."""
    if op_id in NAMED_ACTIONS:
        return True
    row = EndpointDescriptor
    found = await session.execute(
        select(row.id)
        .where(row.op_id == op_id, or_(row.tenant_id.is_(None), row.tenant_id == tenant_id))
        .limit(1)
    )
    return found.first() is not None


# ---------------------------------------------------------------------------
# The changes: each returns a new document and leaves the other parts alone
# ---------------------------------------------------------------------------


def agent_rule(values: Mapping[str, Any]) -> dict[str, Any]:
    """The stored form of one rule, or :class:`PolicyEditError` with every mistake."""
    try:
        return PolicyAgentRule.model_validate(values).model_dump(exclude_none=True)
    except ValidationError as exc:
        raise PolicyEditError(" ".join(format_validation_errors(exc))) from None


def _with_part(document: dict[str, Any], key: str, value: Any) -> dict[str, Any]:
    """A copy of *document* with *value* as the part *key*; an empty part goes."""
    changed = {name: part for name, part in document.items() if name != key}
    return {**changed, key: value} if value else changed


def _rules(document: dict[str, Any], name: str | None = None) -> tuple[list[dict[str, Any]], int]:
    """The rules of *document*, and the place of the rule *name* (at the end for ``None``)."""
    rules = list(document.get("agents") or [])
    if name is None:
        return rules, len(rules)
    for index, rule in enumerate(rules):
        if rule["name"] == name:
            return rules, index
    raise PolicyEditError(NO_SUCH_RULE)


def with_rule(
    document: dict[str, Any],
    rule: dict[str, Any],
    *,
    replaces: str | None,
    connectors: Collection[str],
) -> dict[str, Any]:
    """*document* with *rule* added, or in the place of the rule *replaces*.

    The rule may name one of *connectors*, or a connector that the replaced
    rule already names.
    """
    rules, index = _rules(document, replaces)
    before, old, after = rules[:index], rules[index : index + 1], rules[index + 1 :]
    if any(other["name"] == rule["name"] for other in before + after):
        raise PolicyEditError(_NAME_TAKEN)
    known = {*connectors, *(name for each in old for name in each.get("connectors") or [])}
    if not known.issuperset(rule.get("connectors") or []):
        raise PolicyEditError(_NO_SUCH_CONNECTOR)
    return _with_part(document, "agents", [*before, rule, *after])


def without_rule(document: dict[str, Any], name: str) -> dict[str, Any]:
    """*document* without the rule *name*."""
    rules, index = _rules(document, name)
    return _with_part(document, "agents", rules[:index] + rules[index + 1 :])


def _with_approvals(document: dict[str, Any], key: str, value: Any) -> dict[str, Any]:
    approvals = _with_part(dict(document.get("approvals") or {}), key, value)
    return _with_part(document, "approvals", approvals)


def with_approver_levels(document: dict[str, Any], levels: Mapping[str, str]) -> dict[str, Any]:
    """*document* with the lowest approver role of each level in *levels*; ``""`` removes one."""
    stored = (document.get("approvals") or {}).get("levels") or {}
    merged = {level: role for level, role in {**stored, **levels}.items() if role}
    return _with_approvals(document, "levels", merged)


def _operations(document: dict[str, Any]) -> list[dict[str, Any]]:
    return list((document.get("approvals") or {}).get("operations") or [])


def with_operation(document: dict[str, Any], entry: dict[str, Any]) -> dict[str, Any]:
    """*document* with *entry*, in the place of the entry of the same operation if there is one."""
    entries = _operations(document)
    places = [i for i, old in enumerate(entries) if old["op_id"] == entry["op_id"]]
    index = places[0] if places else len(entries)
    return _with_approvals(document, "operations", [*entries[:index], entry, *entries[index + 1 :]])


def without_operation(document: dict[str, Any], op_id: str) -> dict[str, Any]:
    """*document* without the entry of the operation *op_id*."""
    entries = _operations(document)
    kept = [entry for entry in entries if entry["op_id"] != op_id]
    if len(kept) == len(entries):
        raise PolicyEditError(_NO_SUCH_OPERATION)
    return _with_approvals(document, "operations", kept)


async def plan_edit(
    session: AsyncSession, tenant_id: uuid.UUID, *, based_on: str, change: Change
) -> tuple[bytes, PolicyPlan]:
    """The tenant's policy file after *change*, and the plan of its import.

    *based_on* is the hash of the stored policy that the person's page
    showed. Raises :class:`PolicyEditError` when it is not the one of now, when the
    change cannot be made, or when the stored policy of the tenant or of the
    install cannot be read in full.
    """
    if not reads_back("install", await _stored_document(session, "install", None)):
        raise PolicyEditError(INSTALL_POLICY_UNREADABLE)
    stored = await stored_tenant_document(session, tenant_id)
    if canonical_sha256(stored) != based_on:
        raise PolicyEditError(CHANGED_SINCE_PAGE)
    return await plan_document(
        session,
        scope="tenant",
        tenant_id=tenant_id,
        stored=stored,
        document=change(stored),
        not_readable=TenantPolicyNotReadableError(),
    )
