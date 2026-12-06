# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``policy.switch_on``: a switch-on that waits for an Admin's approval.

Only a person in the web console (caller kind ``person``,
:func:`~meho_backplane.auth.caller_kind.caller_kind`) switches an
operation, a group or a connector on at once. Every other caller that
may switch on asks for the switch-on with this operation, and it waits:
a person's token used by a tool (MCP, the CLI, REST), an agent login, a
service login and a hosted agent run. A runner login gets ``403`` on the
REST routes and on MCP. The operation only switches on;
switching off stays on the routes that have it.

One operation covers four kinds of switch-on (``what``):

* ``operation`` -- one operation of an import (``PATCH .../operations/{op}``
  with ``is_enabled=true``, MCP ``meho_connector_edit_op``);
* ``connector`` -- every group of a connector (``POST .../enable``, MCP
  ``meho_connector_enable``);
* ``tenant_operation`` / ``tenant_group`` -- a tenant's own setting for one
  built-in operation or group (``PUT .../tenant-settings/...``).

The rules:

* a switch-on is for the caller's own tenant or for the whole install. A
  request that names another tenant is refused; the tenant check is the
  one of the tenant settings routes
  (:func:`~meho_backplane.auth.rbac.authorize_tenant_scope`);
* the reason is checked for a secret before anything is stored;
* every check of the write runs before the request waits. A call that
  names only things that are on, or that would switch something off, is
  refused before a request is stored (:func:`switch_on_park_check`). The
  REST routes and the MCP tools write such a call themselves;
* the approval card names the connector, the group or the operation, how
  many operations go from off to on, their highest risk level in force
  for the tenant, at most the first 50 names in at most 4,000 bytes, and
  the kind of caller who asked (:func:`check_switch_on`). A digest covers
  the whole set;
* an Admin of the tenant approves a switch-on for the tenant. A platform
  admin approves one for the whole install (an install import, a
  built-in connector) (:func:`platform_admin_approves_switch_on`). An
  agent never approves;
* the write works out what it switches on again inside its own
  transaction, from its locked rows, with the risk level in force read
  again there. It writes exactly that set, and only when the result is
  the approved card (:data:`SWITCH_ON_CHANGED`). A REST or MCP write of a
  caller who is not a person writes only when it turns nothing on
  (:data:`SWITCH_ON_NEEDS_APPROVAL`). Its audit rows name the kind of
  caller who asked and the approval request
  (:mod:`meho_backplane.operations.switch_record`).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, Final, Literal
from uuid import UUID

from fastapi import HTTPException

from meho_backplane.auth.caller_kind import caller_kind
from meho_backplane.auth.delegation import resolve_actor_sub
from meho_backplane.auth.rbac import authorize_tenant_scope
from meho_backplane.connectors.policy.classify import (
    GROUP_KEY,
    GROUP_WHEN_TO_USE,
    POLICY_REGISTRY_CONNECTOR_ID,
)
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.operations._preview import approved_preview
from meho_backplane.operations.change_reason import reason_refusal
from meho_backplane.operations.switch_record import (
    REQUESTED_BY_KEY,
    SWITCH_ON_CHANGED,
    SwitchGuard,
    SwitchOnChangedError,
    switch_guard,
)
from meho_backplane.operations.typed_register import register_typed_operation

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from meho_backplane.auth.operator import Operator
    from meho_backplane.operations._preview import PreviewContext
    from meho_backplane.operations.ingest.switch_plan import SwitchOnPlan
    from meho_backplane.retrieval.embedding import EmbeddingService

__all__ = [
    "CARD_NAMES_BYTES",
    "CARD_NAMES_SHOWN",
    "SWITCH_ON_CHANGED",
    "SWITCH_ON_NEEDS_APPROVAL",
    "SWITCH_ON_OP_ID",
    "SwitchOnChangedError",
    "SwitchOnOtherTenantError",
    "ask_switch_on",
    "build_switch_on_preview",
    "check_switch_on",
    "is_web_console_person",
    "nothing_turns_on",
    "platform_admin_approves_switch_on",
    "policy_switch_on",
    "register_switch_on_operation",
    "switch_on_approver_sentence",
    "switch_on_card",
    "switch_on_park_check",
    "switch_on_refusals",
]

SWITCH_ON_OP_ID: Final[str] = "policy.switch_on"

#: How many operation and group names the card and every answer show.
CARD_NAMES_SHOWN: Final[int] = 50
#: How many bytes the names on the card take together, at most.
CARD_NAMES_BYTES: Final[int] = 4000

SWITCH_ON_NEEDS_APPROVAL: Final[str] = (
    "This call turns something on, so it waits for an Admin's approval. Nothing was "
    "switched on. Send it again."
)

_ONLY_AFTER_APPROVAL: Final[str] = (
    "policy.switch_on writes only after an Admin approved the request. Nothing was switched on."
)

_ALL_ON: Final[str] = (
    "Everything this call names is on, so there is nothing to switch on. No request was made."
)

_SWITCHES_OFF: Final[str] = (
    "policy.switch_on only switches on, and this call would switch an operation off "
    "({names}). Switch it off with the tenant settings route, in a call of its own."
)

_OTHER_TENANT: Final[str] = (
    "A switch-on asked with a token is for your own tenant or for the whole install. "
    "Make a change for another tenant in the web console."
)

_PLATFORM_ADMIN_APPROVES: Final[str] = (
    "This switch-on is for the whole install. Only a platform admin may approve it."
)

_ADMIN_SENTENCE: Final[str] = (
    "The switch-on waits for approval (request {id}). An Admin of the tenant approves it "
    "in the web console or with `meho approvals approve {id}`."
)
_PLATFORM_ADMIN_SENTENCE: Final[str] = (
    "The switch-on is for the whole install and waits for approval (request {id}). A "
    "platform admin approves it in the web console or with `meho approvals approve {id}`."
)

#: Card keys that are not part of what the run switches on.
_NOT_BOUND: Final[frozenset[str]] = frozenset({REQUESTED_BY_KEY, "reason"})

_TENANT_WHATS: Final[tuple[str, ...]] = ("tenant_operation", "tenant_group")
_WHATS: Final[tuple[str, ...]] = ("operation", "connector", *_TENANT_WHATS)


class SwitchOnOtherTenantError(ValueError):
    """The switch-on names another tenant than the caller's."""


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
                "tenant_operation / tenant_group: your tenant's own setting for one "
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
                "Your own tenant. operation / connector: your tenant's import; null or "
                "left out for the install. tenant_operation / tenant_group: left out means "
                "your own tenant. Another tenant is refused: make that change in the web "
                "console."
            ),
        },
        "enabled": {
            "enum": [True, None],
            "description": (
                "tenant_operation / tenant_group only: true (default) turns on, null goes "
                "back to the install default when that turns operations on and none off."
            ),
        },
        "reason": {
            "type": "string",
            "minLength": 1,
            "maxLength": 1024,
            "description": "Why you switch it on; written to the audit row. No secrets.",
        },
    },
    "examples": [
        {
            "what": "tenant_group",
            "connector_id": POLICY_REGISTRY_CONNECTOR_ID,
            "group_key": GROUP_KEY,
            "reason": "The agent sets up the policy tools for this tenant.",
        },
        {
            "what": "connector",
            "connector_id": "<connector-id>",
            "tenant_id": None,
            "reason": "<why>",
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

_WHEN_TO_USE: Final[str] = (
    "Use it when you set up a connector and need an operation, a group or the whole "
    "connector switched on, and you are not a person in the web console."
)

_LLM_INSTRUCTIONS: Final[dict[str, Any]] = {
    "when_to_call": _WHEN_TO_USE,
    "preconditions": (
        "The connector is imported and what you name is off. The request is for your own "
        "tenant or for the whole install. It waits until an Admin of the tenant approves "
        "it; a platform admin approves a switch-on for the whole install. A call that "
        "names only things that are on is refused."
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


def _tenant(operator: Operator, params: dict[str, Any]) -> UUID | None:
    """The tenant of the switch-on: the caller's own, or ``None`` for the install.

    A tenant that is named goes through the shared tenant check; it must be
    the caller's own tenant.
    """
    named = _uuid_or_none(params.get("tenant_id"))
    if named is None:
        return operator.tenant_id if params.get("what") in _TENANT_WHATS else None
    try:
        resolved = authorize_tenant_scope(operator, named)
    except HTTPException as exc:
        raise SwitchOnOtherTenantError(f"{exc.detail} {_OTHER_TENANT}") from exc
    if resolved != operator.tenant_id:
        raise SwitchOnOtherTenantError(_OTHER_TENANT)
    return resolved


async def _plan(
    operator: Operator, params: dict[str, Any], session: AsyncSession, *, lock: bool = False
) -> SwitchOnPlan:
    """Work out what the switch-on in *params* turns on, with *operator*'s rights."""
    from meho_backplane.operations.ingest.service import ReviewService
    from meho_backplane.operations.ingest.switch_plan import (
        plan_connector_switch_on,
        plan_op_switch_on,
        plan_tenant_switch_on,
    )

    what = params.get("what")
    if what not in _WHATS:
        raise ValueError(f"what must be one of {', '.join(_WHATS)}")
    if params.get("enabled", True) is False:
        raise ValueError(_SWITCHES_OFF.format(names="enabled=false"))
    connector_id = params["connector_id"]
    tenant_id = _tenant(operator, params)
    service = ReviewService(operator)
    if what == "operation":
        return await plan_op_switch_on(
            service,
            session,
            connector_id=connector_id,
            op_id=_need(params, "op_id"),
            tenant_id=tenant_id,
            policy_tenant_id=operator.tenant_id,
            lock=lock,
        )
    if what == "connector":
        return await plan_connector_switch_on(
            service,
            session,
            connector_id=connector_id,
            tenant_id=tenant_id,
            policy_tenant_id=operator.tenant_id,
            lock=lock,
        )
    return await plan_tenant_switch_on(
        session,
        tenant_id=tenant_id or operator.tenant_id,
        connector_id=connector_id,
        op_id=_need(params, "op_id") if what == "tenant_operation" else None,
        group_key=_need(params, "group_key") if what == "tenant_group" else None,
        enabled=params.get("enabled", True),
    )


def _digest(plan: SwitchOnPlan) -> str:
    whole = {"ops": plan.ops, "groups_turned_on": plan.groups_turned_on}
    return hashlib.sha256(json.dumps(whole, sort_keys=True).encode("utf-8")).hexdigest()


class _Names:
    """The names a card shows: at most 50 and at most 4,000 bytes, across its lists."""

    def __init__(self) -> None:
        self.count = 0
        self.size = 0

    def first(self, names: list[str] | tuple[str, ...]) -> list[str]:
        shown: list[str] = []
        for name in names:
            size = len(name.encode("utf-8"))
            if self.count >= CARD_NAMES_SHOWN or self.size + size > CARD_NAMES_BYTES:
                break
            shown.append(name)
            self.count += 1
            self.size += size
        return shown


def _card(params: dict[str, Any], plan: SwitchOnPlan) -> dict[str, Any]:
    """The approval card: what the switch-on turns on, JSON-shaped and small.

    The count and the highest level cover every operation. The names are
    the first ones, within the limits of :class:`_Names`.
    """
    op_ids = [op_id for op_id, _, _ in plan.ops]
    groups = sorted({key for _, key, _ in plan.ops if key} | set(plan.groups_turned_on))
    scope_tenant = plan.scope_tenant_id
    names = _Names()
    groups_turned_on = names.first(plan.groups_turned_on)
    groups_shown = names.first(groups)
    op_ids_shown = names.first(op_ids)
    return {
        "what": params["what"],
        "connector_id": params["connector_id"],
        "op_id": params.get("op_id"),
        "group_key": params.get("group_key"),
        "scope": "install" if scope_tenant is None else "tenant",
        "scope_tenant_id": None if scope_tenant is None else str(scope_tenant),
        "ops_switched_on": len(op_ids),
        "highest_risk_level": plan.highest_risk_level,
        "groups": groups_shown,
        "groups_turned_on": groups_turned_on,
        "op_ids": op_ids_shown,
        "names_shown": len(op_ids_shown),
        "ops_digest": _digest(plan),
        "reason": params.get("reason"),
    }


async def check_switch_on(operator: Operator, params: dict[str, Any]) -> dict[str, Any]:
    """Run every check of the switch-on in *params* and write nothing; return its card.

    The reason is checked for a secret first. Raises the errors of the
    write (connector not found, a built-in row without ``platform_admin``,
    a tenant with its own copy, ...), :class:`SwitchOnOtherTenantError` and
    :class:`ValueError` for params that do not fit together.
    """
    if (refusal := reason_refusal(params.get("reason"))) is not None:
        raise ValueError(refusal)
    async with get_sessionmaker()() as session:
        plan = await _plan(operator, params, session)
    if plan.ops_turned_off and plan.turns_something_on:
        raise ValueError(_SWITCHES_OFF.format(names=", ".join(plan.ops_turned_off[:5])))
    return _card(params, plan)


async def _request_card(operator: Operator, params: dict[str, Any]) -> dict[str, Any]:
    """The card of a ``policy.switch_on`` request; refuse a call that switches nothing on.

    A call that would switch something off, or that names only things that
    are on, is refused before a request is stored.
    """
    card = await check_switch_on(operator, params)
    if not _turns_something_on(card):
        async with get_sessionmaker()() as session:
            plan = await _plan(operator, params, session)
        if plan.ops_turned_off:
            raise ValueError(_SWITCHES_OFF.format(names=", ".join(plan.ops_turned_off[:5])))
        raise ValueError(_ALL_ON)
    return card


def is_web_console_person(operator: Operator) -> bool:
    """True only for a person in the web console (caller kind ``person``)."""
    return caller_kind(operator, resolve_actor_sub()) == "person"


def _turns_something_on(card: dict[str, Any]) -> bool:
    return bool(card.get("ops_switched_on") or card.get("groups_turned_on"))


async def switch_on_card(operator: Operator, params: dict[str, Any]) -> dict[str, Any] | None:
    """The card of a switch-on that must wait, or ``None`` when it needs no request.

    ``None`` for a person in the web console, and for a call that turns
    nothing on: the route or the tool writes it itself. Raises the errors
    of :func:`check_switch_on`.
    """
    if is_web_console_person(operator):
        return None
    card = await check_switch_on(operator, params)
    return card if _turns_something_on(card) else None


def _guard(
    operator: Operator, params: dict[str, Any], approved: dict[str, Any] | None
) -> SwitchGuard:
    """The check inside the write: the plan equals *approved*, or turns nothing on.

    The plan is worked out from the rows the write locked, with the risk
    level in force read in the write's transaction. When the write names
    what it turns on, that set must be the plan's.
    """

    async def check(session: AsyncSession, turning_on: frozenset[str] | None) -> frozenset[str]:
        plan = await _plan(operator, params, session, lock=True)
        planned = frozenset(op_id for op_id, _, _ in plan.ops)
        if approved is None:
            if plan.turns_something_on or turning_on:
                raise SwitchOnChangedError(SWITCH_ON_NEEDS_APPROVAL)
        elif _bound(_card(params, plan)) != _bound(approved) or (
            turning_on is not None and turning_on != planned
        ):
            raise SwitchOnChangedError(SWITCH_ON_CHANGED)
        return planned

    return check


@contextmanager
def nothing_turns_on(operator: Operator, params: dict[str, Any]) -> Iterator[None]:
    """Around a REST or MCP write with no request: from a caller not a person, it turns nothing on.

    The write checks it inside its own transaction and raises
    :class:`SwitchOnChangedError` when it would turn something on.
    """
    if is_web_console_person(operator):
        yield
        return
    with switch_guard(_guard(operator, params, None)):
        yield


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

    A switch-on for the whole install. A card that does not say counts as one.
    """
    return None if card.get("scope") == "tenant" else _PLATFORM_ADMIN_APPROVES


def switch_on_approver_sentence(card: dict[str, Any], request_id: Any) -> str:
    """The answer to the caller: the request waits, who approves it, and its id."""
    template = (
        _PLATFORM_ADMIN_SENTENCE if platform_admin_approves_switch_on(card) else _ADMIN_SENTENCE
    )
    return template.format(id=request_id)


# ---------------------------------------------------------------------------
# The card on the request, the check before it waits, and the call at once
# ---------------------------------------------------------------------------


def switch_on_refusals() -> tuple[type[Exception], ...]:
    """The errors with which the checks of a switch-on refuse a call."""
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

    return (
        ValueError,
        ConnectorNotFoundError,
        BuiltinConnectorWriteForbiddenError,
        LegacyTenantConnectorCopyError,
        InvalidStateTransitionError,
        TenantOwnsConnectorError,
        TenantOperationSettingNotFoundError,
    )


async def build_switch_on_preview(ctx: PreviewContext) -> dict[str, Any]:
    """The approval card, with the kind of caller who asked, stored when the request is made."""
    card = await _request_card(ctx.operator, ctx.params)
    card[REQUESTED_BY_KEY] = caller_kind(ctx.operator, resolve_actor_sub())
    return card


async def switch_on_park_check(ctx: PreviewContext) -> str | None:
    """Refuse, before it waits, a switch-on that its checks refuse.

    The preview of a call runs the same check, so the preview and the call
    give the same decision.
    """
    try:
        await _request_card(ctx.operator, ctx.params)
    except switch_on_refusals() as exc:
        return str(exc)
    return None


# ---------------------------------------------------------------------------
# The run
# ---------------------------------------------------------------------------


def _bound(card: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in card.items() if key not in _NOT_BOUND}


async def _run(operator: Operator, params: dict[str, Any]) -> None:
    from meho_backplane.operations.ingest.service import ReviewService
    from meho_backplane.operations.tenant_operation_settings import (
        set_group_setting,
        set_operation_setting,
    )

    what = params["what"]
    connector_id = params["connector_id"]
    tenant_id = _tenant(operator, params)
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
    elif what == "tenant_operation":
        await set_operation_setting(
            operator,
            tenant_id=tenant_id or operator.tenant_id,
            connector_id=connector_id,
            op_id=params["op_id"],
            enabled=params.get("enabled", True),
        )
    else:
        await set_group_setting(
            operator,
            tenant_id=tenant_id or operator.tenant_id,
            connector_id=connector_id,
            group_key=params["group_key"],
            enabled=params.get("enabled", True),
        )


async def policy_switch_on(
    operator: Operator, target: Any, params: dict[str, Any]
) -> dict[str, Any]:
    """Run one switch-on.

    Op-id: ``policy.switch_on``. Targetless. It writes only after an
    approval, with *operator* (the person who approved, or the asker on a
    re-run), and only when what it turns on is the approved card. The
    check runs inside the write's transaction, with its rows locked.
    """
    del target
    approved = approved_preview(SWITCH_ON_OP_ID)
    if approved is None:
        raise SwitchOnChangedError(_ONLY_AFTER_APPROVAL)
    if not approved:
        raise SwitchOnChangedError(SWITCH_ON_CHANGED)
    with switch_guard(_guard(operator, params, approved)):
        await _run(operator, params)
    return {
        "what": params["what"],
        "connector_id": params["connector_id"],
        "ops_switched_on": int(approved["ops_switched_on"]),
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
            "Ask to switch on an operation, a group or a connector. Use it when you set up a "
            "connector and are not a person in the web console. It waits for an Admin's "
            "approval. A call that names only things that are on is refused."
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
