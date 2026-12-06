# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``policy.switch_on``: a switch-on that waits for an Admin's approval.

Only a person in the web console (caller kind ``person``,
:func:`~meho_backplane.auth.caller_kind.caller_kind`) switches an
operation, a group or a connector on at once. Every other caller asks
for the switch-on with this operation, and it waits: a person's token
used by a tool (MCP, the CLI, REST), an agent login, a service login, a
hosted agent run and a runner login. Switching off is not changed.

One operation covers four kinds of switch-on (``what``):

* ``operation`` -- one operation of an import (``PATCH .../operations/{op}``
  with ``is_enabled=true``, MCP ``meho_connector_edit_op``);
* ``connector`` -- every group of a connector (``POST .../enable``, MCP
  ``meho_connector_enable``);
* ``tenant_operation`` / ``tenant_group`` -- a tenant's own setting for one
  built-in operation or group (``PUT .../tenant-settings/...``).

The rules:

* every check of the write runs before the request waits, and a
  switch-on that turns nothing on does not wait (:func:`switch_on_card`);
* the approval card names the connector, the group or the operation, how
  many operations go from off to on, their highest risk level and the
  kind of caller who asked (:func:`check_switch_on`);
* an Admin of the tenant approves a switch-on for the tenant. A platform
  admin approves one for the whole install (an install import, a
  built-in connector) or for another tenant
  (:func:`platform_admin_approves_switch_on`). An agent never approves,
  and the asker approves only where the rules for an own change allow it;
* the approved run works the card out again and runs only when it is the
  same as the approved card (:data:`SWITCH_ON_CHANGED`). Its audit rows
  name the kind of caller who asked and the approval request
  (:mod:`meho_backplane.operations.switch_record`).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final, Literal
from uuid import UUID

import structlog

from meho_backplane.auth.caller_kind import caller_kind
from meho_backplane.auth.delegation import resolve_actor_sub
from meho_backplane.connectors.policy.classify import (
    GROUP_KEY,
    GROUP_WHEN_TO_USE,
    POLICY_REGISTRY_CONNECTOR_ID,
)
from meho_backplane.operations._preview import approved_preview
from meho_backplane.operations.secondary_target_policy import approved_requester_sub
from meho_backplane.operations.switch_record import approved_switch
from meho_backplane.operations.typed_register import register_typed_operation

if TYPE_CHECKING:
    from meho_backplane.auth.operator import Operator
    from meho_backplane.operations._preview import PreviewContext
    from meho_backplane.operations.ingest.switch_plan import SwitchOnPlan
    from meho_backplane.retrieval.embedding import EmbeddingService

__all__ = [
    "SWITCH_ON_CHANGED",
    "SWITCH_ON_NEEDS_APPROVAL",
    "SWITCH_ON_OP_ID",
    "ask_switch_on",
    "build_switch_on_preview",
    "check_switch_on",
    "platform_admin_approves_switch_on",
    "policy_switch_on",
    "register_switch_on_operation",
    "switch_on_approver_sentence",
    "switch_on_card",
    "switch_on_park_check",
]

SWITCH_ON_OP_ID: Final[str] = "policy.switch_on"

SWITCH_ON_NEEDS_APPROVAL: Final[str] = (
    "This switch-on runs only after an Admin approves it. Nothing was switched on."
)

SWITCH_ON_CHANGED: Final[str] = (
    "What this switch-on turns on changed since the request was made. Nothing was "
    "switched on. Send the request again."
)

_NOTHING_TO_SWITCH_ON: Final[str] = "This call turns nothing on, so nothing waits for approval."

_OTHER_TENANT: Final[str] = "Only a platform admin may switch on for another tenant."

_PLATFORM_ADMIN_APPROVES: Final[str] = (
    "This switch-on is for the whole install or for another tenant. Only a platform "
    "admin may approve it."
)

_ADMIN_SENTENCE: Final[str] = (
    "The switch-on waits for approval (request {id}). An Admin of the tenant approves it "
    "in the web console or with `meho approvals approve {id}`."
)
_PLATFORM_ADMIN_SENTENCE: Final[str] = (
    "The switch-on waits for approval (request {id}). A platform admin approves it in the "
    "web console or with `meho approvals approve {id}`."
)

#: Card keys that are not part of what the run switches on.
_NOT_BOUND: Final[frozenset[str]] = frozenset({"requested_by", "reason"})

_WHATS: Final[tuple[str, ...]] = ("operation", "connector", "tenant_operation", "tenant_group")

PARAMETER_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["what", "connector_id"],
    "properties": {
        "what": {
            "type": "string",
            "enum": list(_WHATS),
            "description": (
                "operation: one operation. connector: every group of the connector. "
                "tenant_operation / tenant_group: the tenant's own setting for one "
                "built-in operation or group."
            ),
        },
        "connector_id": {
            "type": "string",
            "minLength": 1,
            "maxLength": 200,
            "description": "The connector, for example vault-1.x.",
        },
        "op_id": {
            "type": "string",
            "minLength": 1,
            "maxLength": 1000,
            "description": "The operation. Needed for operation and tenant_operation.",
        },
        "group_key": {
            "type": "string",
            "minLength": 1,
            "maxLength": 200,
            "description": "The group. Needed for tenant_group.",
        },
        "tenant_id": {
            "type": ["string", "null"],
            "format": "uuid",
            "description": (
                "operation / connector: the tenant of the import, or null for the install. "
                "tenant_operation / tenant_group: the tenant whose setting changes."
            ),
        },
        "enabled": {
            "type": ["boolean", "null"],
            "description": (
                "tenant_operation / tenant_group only: true (default) turns on, null goes "
                "back to the install default."
            ),
        },
        "reason": {
            "type": "string",
            "minLength": 1,
            "maxLength": 1024,
            "description": "Why you switch it on; written to the audit row.",
        },
    },
    "examples": [
        {
            "what": "operation",
            "connector_id": "<connector-id>",
            "op_id": "<op-id>",
            "tenant_id": "<tenant-uuid>",
            "reason": "<why>",
        },
        {
            "what": "tenant_group",
            "connector_id": "<connector-id>",
            "group_key": "<group-key>",
            "tenant_id": "<tenant-uuid>",
        },
    ],
}

_RESPONSE_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {
        "what": {"type": "string", "description": "What was switched on."},
        "connector_id": {"type": "string", "description": "The connector."},
        "ops_switched_on": {
            "type": "integer",
            "description": "How many operations went from off to on.",
        },
    },
    "required": ["what", "connector_id", "ops_switched_on"],
}

_LLM_INSTRUCTIONS: Final[dict[str, Any]] = {
    "when_to_call": (
        "You set up a connector and need an operation, a group or the whole connector switched on."
    ),
    "preconditions": (
        "The connector is imported. The request waits until an Admin approves it; a "
        "platform admin approves a switch-on for the whole install."
    ),
    "output_shape": "{'what', 'connector_id', 'ops_switched_on'}",
    "next_step": "Ask an Admin to approve the request.",
}


# ---------------------------------------------------------------------------
# What the switch-on turns on, and its card
# ---------------------------------------------------------------------------


def _uuid_or_none(value: Any) -> UUID | None:
    return None if value is None else UUID(str(value))


def _need(params: dict[str, Any], key: str) -> str:
    value = params.get(key)
    if not isinstance(value, str) or not value:
        raise ValueError(f"{key} is required when what={params.get('what')!r}")
    return value


async def _plan(operator: Operator, params: dict[str, Any]) -> SwitchOnPlan:
    """Work out what the switch-on in *params* turns on, with *operator*'s rights."""
    from meho_backplane.operations.ingest.service import ReviewService
    from meho_backplane.operations.ingest.switch_plan import (
        plan_connector_switch_on,
        plan_op_switch_on,
        plan_tenant_switch_on,
    )

    what = params.get("what")
    connector_id = params["connector_id"]
    tenant_id = _uuid_or_none(params.get("tenant_id"))
    if what == "operation":
        return await plan_op_switch_on(
            ReviewService(operator), connector_id, _need(params, "op_id"), tenant_id
        )
    if what == "connector":
        return await plan_connector_switch_on(ReviewService(operator), connector_id, tenant_id)
    if what not in ("tenant_operation", "tenant_group"):
        raise ValueError(f"what must be one of {', '.join(_WHATS)}")
    if tenant_id is None:
        raise ValueError(f"tenant_id is required when what={what!r}")
    if tenant_id != operator.tenant_id and not operator.platform_admin:
        raise ValueError(_OTHER_TENANT)
    return await plan_tenant_switch_on(
        tenant_id=tenant_id,
        connector_id=connector_id,
        op_id=_need(params, "op_id") if what == "tenant_operation" else None,
        group_key=_need(params, "group_key") if what == "tenant_group" else None,
        enabled=params.get("enabled", True),
    )


def _card(operator: Operator, params: dict[str, Any], plan: SwitchOnPlan) -> dict[str, Any]:
    """The approval card: what the switch-on turns on, JSON-shaped."""
    op_ids = [op_id for op_id, _, _ in plan.ops]
    groups = {key for _, key, _ in plan.ops if key} | set(plan.groups_turned_on)
    scope_tenant = plan.scope_tenant_id
    return {
        "what": params["what"],
        "connector_id": params["connector_id"],
        "op_id": params.get("op_id"),
        "group_key": params.get("group_key"),
        "scope": "install" if scope_tenant is None else "tenant",
        "scope_tenant_id": None if scope_tenant is None else str(scope_tenant),
        "same_tenant": scope_tenant == operator.tenant_id,
        "ops_switched_on": len(op_ids),
        "highest_risk_level": plan.highest_risk_level,
        "groups": sorted(groups),
        "groups_turned_on": list(plan.groups_turned_on),
        "op_ids": op_ids,
        "reason": params.get("reason"),
    }


async def check_switch_on(operator: Operator, params: dict[str, Any]) -> dict[str, Any]:
    """Run every check of the switch-on in *params* and write nothing; return its card.

    Raises the errors of the write (connector not found, a built-in row
    without ``platform_admin``, a tenant with its own copy, ...) and
    :class:`ValueError` for params that do not fit together.
    """
    return _card(operator, params, await _plan(operator, params))


def is_person(operator: Operator) -> bool:
    """True only for a person in the web console (caller kind ``person``)."""
    return caller_kind(operator, resolve_actor_sub()) == "person"


def _turns_something_on(card: dict[str, Any]) -> bool:
    return bool(card.get("ops_switched_on") or card.get("groups_turned_on"))


async def switch_on_card(operator: Operator, params: dict[str, Any]) -> dict[str, Any] | None:
    """The card of a switch-on that must wait, or ``None`` when the call runs at once.

    It runs at once for a person in the web console, and when it turns
    nothing on. Raises the errors of :func:`check_switch_on`.
    """
    if is_person(operator):
        return None
    card = await check_switch_on(operator, params)
    return card if _turns_something_on(card) else None


async def ask_switch_on(operator: Operator, params: dict[str, Any]) -> dict[str, Any]:
    """Ask for the switch-on with ``policy.switch_on``; return the call result.

    The request is a call through
    :func:`~meho_backplane.operations.meta_tools.call_operation`, so the
    approval, the stored card and the audit row are those of every call.
    """
    from meho_backplane.operations.meta_tools import call_operation

    return await call_operation(
        operator,
        {
            "connector_id": POLICY_REGISTRY_CONNECTOR_ID,
            "op_id": SWITCH_ON_OP_ID,
            "target": None,
            "params": params,
        },
    )


# ---------------------------------------------------------------------------
# Who approves
# ---------------------------------------------------------------------------


def platform_admin_approves_switch_on(card: dict[str, Any]) -> str | None:
    """Why only a platform admin approves the switch-on of *card*, or ``None``.

    A switch-on for the whole install, or for another tenant than the
    request's. A card that does not say counts as one.
    """
    if card.get("scope") == "tenant" and card.get("same_tenant") is True:
        return None
    return _PLATFORM_ADMIN_APPROVES


def switch_on_approver_sentence(card: dict[str, Any], request_id: Any) -> str:
    """The answer to the caller: the request waits, who approves it, and its id."""
    template = (
        _PLATFORM_ADMIN_SENTENCE if platform_admin_approves_switch_on(card) else _ADMIN_SENTENCE
    )
    return template.format(id=request_id)


# ---------------------------------------------------------------------------
# The card on the request, and the check before it waits
# ---------------------------------------------------------------------------


async def build_switch_on_preview(ctx: PreviewContext) -> dict[str, Any]:
    """The approval card, with the kind of caller who asked, stored when the request is made."""
    card = await check_switch_on(ctx.operator, ctx.params)
    card["requested_by"] = caller_kind(ctx.operator, resolve_actor_sub())
    return card


async def switch_on_park_check(ctx: PreviewContext) -> str | None:
    """Refuse, before it waits, a switch-on that its checks refuse or that turns nothing on."""
    from meho_backplane.operations.ingest.exceptions import (
        BuiltinConnectorWriteForbiddenError,
        ConnectorNotFoundError,
        InvalidStateTransitionError,
        LegacyTenantConnectorCopyError,
    )
    from meho_backplane.operations.tenant_operation_settings import (
        TenantOperationSettingNotFoundError,
        TenantOwnsConnectorError,
    )

    try:
        card = await check_switch_on(ctx.operator, ctx.params)
    except (
        ValueError,
        ConnectorNotFoundError,
        BuiltinConnectorWriteForbiddenError,
        LegacyTenantConnectorCopyError,
        InvalidStateTransitionError,
        TenantOwnsConnectorError,
        TenantOperationSettingNotFoundError,
    ) as exc:
        return str(exc)
    return None if _turns_something_on(card) else _NOTHING_TO_SWITCH_ON


# ---------------------------------------------------------------------------
# The approved run
# ---------------------------------------------------------------------------


def _bound(card: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in card.items() if key not in _NOT_BOUND}


def _approval_request_id() -> str | None:
    value = structlog.contextvars.get_contextvars().get("audit_approval_request_id")
    return None if value is None else str(value)


async def _run(operator: Operator, params: dict[str, Any]) -> None:
    from meho_backplane.operations.ingest.service import ReviewService
    from meho_backplane.operations.tenant_operation_settings import (
        set_group_setting,
        set_operation_setting,
    )

    what = params["what"]
    connector_id = params["connector_id"]
    tenant_id = _uuid_or_none(params.get("tenant_id"))
    if what == "operation":
        await ReviewService(operator).edit_op(
            connector_id,
            params["op_id"],
            tenant_id=tenant_id,
            is_enabled=True,
            reason=params.get("reason"),
        )
    elif what == "connector":
        await ReviewService(operator).enable_connector(connector_id, tenant_id=tenant_id)
    elif what == "tenant_operation" and tenant_id is not None:
        await set_operation_setting(
            operator,
            tenant_id=tenant_id,
            connector_id=connector_id,
            op_id=params["op_id"],
            enabled=params.get("enabled", True),
        )
    elif tenant_id is not None:
        await set_group_setting(
            operator,
            tenant_id=tenant_id,
            connector_id=connector_id,
            group_key=params["group_key"],
            enabled=params.get("enabled", True),
        )


async def policy_switch_on(
    operator: Operator, target: Any, params: dict[str, Any]
) -> dict[str, Any]:
    """Run one approved switch-on.

    Op-id: ``policy.switch_on``. Targetless. It runs only after an
    approval, with *operator* (the person who approved, or the asker on a
    re-run) as the one who switches on. It works the card out again with
    that login's rights and runs only when the card is the approved one.
    """
    del target
    if approved_requester_sub() is None:
        raise ValueError(SWITCH_ON_NEEDS_APPROVAL)
    approved = approved_preview(SWITCH_ON_OP_ID) or {}
    card = await check_switch_on(operator, params)
    if not approved or _bound(card) != _bound(approved):
        raise ValueError(SWITCH_ON_CHANGED)
    requested_by = approved.get("requested_by")
    with approved_switch(
        requested_by if isinstance(requested_by, str) else None, _approval_request_id()
    ):
        await _run(operator, params)
    return {
        "what": params["what"],
        "connector_id": params["connector_id"],
        "ops_switched_on": card["ops_switched_on"],
    }


async def register_switch_on_operation(
    *,
    embedding_service: EmbeddingService | None = None,
) -> None:
    """Upsert the ``policy.switch_on`` operation row. It has no setting."""
    effect: Literal["change"] = "change"
    await register_typed_operation(
        product="policy",
        version="1.x",
        impl_id="policy-registry",
        op_id=SWITCH_ON_OP_ID,
        handler=policy_switch_on,
        group_key=GROUP_KEY,
        when_to_use=GROUP_WHEN_TO_USE,
        summary="Ask to switch on an operation, a group or a connector.",
        description=(
            "Ask to switch on an operation, a group or a whole connector. It waits until "
            "an Admin approves it; a platform admin approves a switch-on for the whole "
            "install. The card shows how many operations go on and their highest risk level."
        ),
        parameter_schema=PARAMETER_SCHEMA,
        response_schema=_RESPONSE_SCHEMA,
        tags=["policy", "write", "rights"],
        safety_level="dangerous",
        requires_approval=True,
        # It switches MEHO's own operations on; it changes no rights in a target system.
        changes_rights=False,
        effect=effect,
        deletes=False,
        cannot_be_undone=False,
        runs_caller_code=False,
        turns_off_safeguard=False,
        interrupts_service=False,
        credential="none",
        caller_address=False,
        llm_instructions=_LLM_INSTRUCTIONS,
        embedding_service=embedding_service,
    )
