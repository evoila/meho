# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``policy.enable_imported_writes``: switching imported write operations on waits for a click.

An imported operation gets its risk level from its HTTP verb and has no
"changes rights" or "hard to undo" mark. So with the ``CUSTOM_POLICY``
switch on, switching imported **write** operations on (a verb other than
``GET`` / ``HEAD``) is a change of the policy, like an edit of a risk
level. ``POST /api/v1/connectors/{id}/enable``, the operation PATCH with
``is_enabled=true`` and the MCP tools ``meho_connector_enable`` /
``meho_connector_edit_op`` ask for it with this operation when the enable
would switch at least one imported write operation on:

* only a person asks: an agent login, a service login and a hosted agent
  run are refused before anything waits;
* the request waits until an admin approves it with a click in the web
  console. Only a platform admin approves one for the whole install;
* the approval card lists the imported write operations that the enable
  switches on. The approved run lists them again and refuses
  (:data:`~meho_backplane.connectors.policy.op_edit.POLICY_CHANGED_REFUSAL`)
  when the list is not the same;
* it runs the enable with the person who clicked as the operator.

Read operations (``enable-reads``) and an enable that switches no
imported write operation on run at once, as before. With the switch off,
every enable runs at once, and the operation does not exist.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final
from uuid import UUID

from meho_backplane.auth.operator import PrincipalKind
from meho_backplane.connectors.policy.classify import (
    GROUP_KEY,
    GROUP_WHEN_TO_USE,
    POLICY_REGISTRY_CONNECTOR_ID,
)
from meho_backplane.connectors.policy.op_edit import (
    OTHER_TENANT_REFUSAL,
    POLICY_CHANGED_REFUSAL,
    SWITCH_OFF_REFUSAL,
    PolicyEditAskRefused,
)
from meho_backplane.operations._preview import approved_preview
from meho_backplane.operations.ingest.import_guard import (
    IMPORT_NEEDS_PERSON,
    import_requester_refusal,
)
from meho_backplane.operations.secondary_target_policy import (
    approved_requester_sub,
    approved_requester_subject,
)
from meho_backplane.operations.typed_register import (
    register_typed_operation,
    remove_built_in_operation_rows,
)
from meho_backplane.policy.switches import custom_policy_on, custom_policy_on_in_environment
from meho_backplane.settings import get_settings

if TYPE_CHECKING:
    from meho_backplane.auth.operator import Operator
    from meho_backplane.operations._preview import PreviewContext
    from meho_backplane.retrieval.embedding import EmbeddingService

__all__ = [
    "ENABLE_NEEDS_APPROVAL",
    "NOTHING_TO_SWITCH_ON",
    "POLICY_ENABLE_WRITES_OP_ID",
    "build_enable_writes_preview",
    "enable_writes_park_check",
    "enable_writes_platform_admin_approves",
    "enable_writes_requester_refusal",
    "imported_writes_waiting",
    "policy_enable_imported_writes",
    "register_policy_enable_writes_operation",
    "request_enable_writes",
]

POLICY_ENABLE_WRITES_OP_ID: Final[str] = "policy.enable_imported_writes"

ENABLE_NEEDS_APPROVAL: Final[str] = (
    "Switching imported write operations on runs only after an admin approves it in the "
    "web console. Send the request again."
)

NOTHING_TO_SWITCH_ON: Final[str] = (
    "This switches no imported write operation on, so nothing waits. Send the request again."
)

_PLATFORM_ADMIN_APPROVES: Final[str] = (
    "This switches imported write operations on for the whole install. Only a platform "
    "admin may approve it."
)

_ADMIN_SENTENCE: Final[str] = (
    "Switching the imported write operations on waits for approval. An Admin approves it "
    "in the web console."
)
_PLATFORM_ADMIN_SENTENCE: Final[str] = (
    "Switching the imported write operations on waits for approval. A platform admin "
    "approves it in the web console."
)

PARAMETER_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["connector_id"],
    "properties": {
        "connector_id": {
            "type": "string",
            "minLength": 1,
            "maxLength": 200,
            "description": "The connector whose imported write operations to switch on.",
        },
        "op_id": {
            "type": "string",
            "minLength": 1,
            "maxLength": 1000,
            "description": "One operation to switch on. Leave it out for the whole connector.",
        },
        "tenant_id": {
            "type": ["string", "null"],
            "format": "uuid",
            "description": "The tenant of the connector. Leave it out for the whole install.",
        },
    },
}

_RESPONSE_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {
        "connector_id": {"type": "string", "description": "The connector."},
        "write_op_ids": {
            "type": "array",
            "items": {"type": "string"},
            "description": "The imported write operations that are switched on now.",
        },
    },
    "required": ["connector_id", "write_op_ids"],
}

_LLM_INSTRUCTIONS: Final[dict[str, Any]] = {
    "when_to_call": "An admin wants to switch imported write operations of a connector on.",
    "preconditions": (
        "Needs the tenant_admin role and a person's own login. The request waits until "
        "an admin approves it in the web console."
    ),
    "output_shape": "{'connector_id', 'write_op_ids'}",
    "next_step": "Ask an admin to approve the request in the web console.",
}


def _uuid_or_none(value: Any) -> UUID | None:
    return None if value is None else UUID(str(value))


def enable_writes_requester_refusal(operator: Operator, params: dict[str, Any]) -> str | None:
    """Why *operator* may not ask, or ``None``. Only a person asks."""
    del params
    return import_requester_refusal(operator)


def enable_writes_platform_admin_approves(card: dict[str, Any]) -> str | None:
    """Only a platform admin approves one for the whole install, or a card that does not say."""
    return None if card.get("scope") == "tenant" else _PLATFORM_ADMIN_APPROVES


def _approver_sentence(card: dict[str, Any]) -> str:
    if enable_writes_platform_admin_approves(card):
        return _PLATFORM_ADMIN_SENTENCE
    return _ADMIN_SENTENCE


async def _listing(operator: Operator, params: dict[str, Any]) -> tuple[UUID | None, list[str]]:
    """The scope tenant and the imported write operations the enable would switch on."""
    from meho_backplane.operations.ingest.service import ReviewService

    scope, ids = await ReviewService(operator).imported_writes_off(
        params["connector_id"],
        tenant_id=_uuid_or_none(params.get("tenant_id")),
        op_id=params.get("op_id"),
    )
    return scope.tenant_id, ids


def _card(params: dict[str, Any], scope_tenant_id: UUID | None, ids: list[str]) -> dict[str, Any]:
    """The approval card: the connector, the scope and every write operation switched on."""
    return {
        "connector_id": params["connector_id"],
        "op_id": params.get("op_id"),
        "scope": "install" if scope_tenant_id is None else "tenant",
        "scope_tenant_id": None if scope_tenant_id is None else str(scope_tenant_id),
        "write_op_ids": ids,
    }


async def imported_writes_waiting(
    operator: Operator, connector_id: str, tenant_id: UUID | None, op_id: str | None = None
) -> bool:
    """True when this enable waits: the switch is on and it switches an imported write on.

    Raises the errors of the enable for an unknown connector or operation.
    """
    if not custom_policy_on(get_settings()):
        return False
    params = {"connector_id": connector_id, "tenant_id": tenant_id, "op_id": op_id}
    _scope_tenant_id, ids = await _listing(operator, params)
    return bool(ids)


async def check_enable_writes(operator: Operator, params: dict[str, Any]) -> dict[str, Any]:
    """Run the checks of the enable in *params* and write nothing; return its approval card."""
    tenant_id = _uuid_or_none(params.get("tenant_id"))
    if tenant_id is not None and tenant_id != operator.tenant_id:
        raise PolicyEditAskRefused(OTHER_TENANT_REFUSAL)
    scope_tenant_id, ids = await _listing(operator, params)
    if not ids:
        raise ValueError(NOTHING_TO_SWITCH_ON)
    return _card(params, scope_tenant_id, ids)


async def build_enable_writes_preview(ctx: PreviewContext) -> dict[str, Any]:
    """The approval card, stored on the request when it is made."""
    refusal = enable_writes_requester_refusal(ctx.operator, ctx.params)
    if refusal is not None:
        raise ValueError(refusal)
    return await check_enable_writes(ctx.operator, ctx.params)


async def enable_writes_park_check(ctx: PreviewContext) -> str | None:
    """Refuse an enable that its checks refuse, before it waits, on every path."""
    from meho_backplane.operations.ingest.exceptions import (
        BuiltinConnectorWriteForbiddenError,
        ConnectorNotFoundError,
        LegacyTenantConnectorCopyError,
    )

    try:
        await check_enable_writes(ctx.operator, ctx.params)
    except (
        PolicyEditAskRefused,
        ValueError,
        ConnectorNotFoundError,
        BuiltinConnectorWriteForbiddenError,
        LegacyTenantConnectorCopyError,
    ) as exc:
        return str(exc)
    return None


async def request_enable_writes(
    operator: Operator, params: dict[str, Any]
) -> tuple[dict[str, Any], str]:
    """Ask for the enable in *params*; return the call result and the sentence of who approves.

    Refuses before anything waits: :class:`PolicyEditAskRefused` for a
    caller who is not a person or names another tenant, and the errors of
    the enable for an unknown connector or operation.
    """
    refusal = enable_writes_requester_refusal(operator, params)
    if refusal is not None:
        raise PolicyEditAskRefused(refusal)
    card = await check_enable_writes(operator, params)
    from meho_backplane.operations.meta_tools import call_operation

    result = await call_operation(
        operator,
        {
            "connector_id": POLICY_REGISTRY_CONNECTOR_ID,
            "op_id": POLICY_ENABLE_WRITES_OP_ID,
            "target": None,
            "params": params,
        },
    )
    status = str(result.get("status"))
    message = (
        _approver_sentence(card)
        if status == "awaiting_approval"
        else str(result.get("error") or "The operations are switched on.")
    )
    return result, message


def _requester_refusal_at_run() -> str | None:
    """Check the card's record of who asked again; no record is a refusal."""
    requester = approved_requester_subject()
    if (
        requester is None
        or requester.get("principal_kind") != PrincipalKind.USER.value
        or requester.get("act") is not None
    ):
        return IMPORT_NEEDS_PERSON
    return None


def _check_who_runs(operator: Operator, params: dict[str, Any]) -> dict[str, Any]:
    """Refuse a run that is not allowed; return the approval card (empty in the console)."""
    if not custom_policy_on(get_settings()):
        raise ValueError(SWITCH_OFF_REFUSAL)
    requester = approved_requester_sub()
    refusal = None if requester is None else _requester_refusal_at_run()
    if requester is None or requester == operator.sub:
        if not (operator.web_session and operator.may_approve_rights_change()):
            raise ValueError(ENABLE_NEEDS_APPROVAL)
        refusal = refusal or enable_writes_requester_refusal(operator, params)
    if refusal is not None:
        raise ValueError(IMPORT_NEEDS_PERSON)
    return approved_preview(POLICY_ENABLE_WRITES_OP_ID) or {}


async def policy_enable_imported_writes(
    operator: Operator, target: Any, params: dict[str, Any]
) -> dict[str, Any]:
    """Run one approved enable of imported write operations.

    Op-id: ``policy.enable_imported_writes``. Targetless. *operator* is the
    person who clicked. After an approval the list of write operations is
    built again; when it is not the card's list, nothing is written and the
    answer is :data:`~meho_backplane.connectors.policy.op_edit.POLICY_CHANGED_REFUSAL`.
    """
    del target
    from meho_backplane.operations.ingest.service import ReviewService

    card = _check_who_runs(operator, params)
    scope_tenant_id, ids = await _listing(operator, params)
    if approved_requester_sub() is not None and _card(params, scope_tenant_id, ids) != card:
        raise ValueError(POLICY_CHANGED_REFUSAL)
    service = ReviewService(operator)
    tenant_id = _uuid_or_none(params.get("tenant_id"))
    op_id = params.get("op_id")
    if op_id is None:
        await service.enable_connector(params["connector_id"], tenant_id=tenant_id)
    else:
        await service.edit_op(
            params["connector_id"], op_id, tenant_id=tenant_id, is_enabled=True, person_present=True
        )
    return {"connector_id": params["connector_id"], "write_op_ids": ids}


async def register_policy_enable_writes_operation(
    *,
    embedding_service: EmbeddingService | None = None,
) -> None:
    """Upsert the operation; delete its row while ``CUSTOM_POLICY`` is off."""
    if not custom_policy_on_in_environment():
        await remove_built_in_operation_rows(
            product="policy",
            version="1.x",
            impl_id="policy-registry",
            op_ids=(POLICY_ENABLE_WRITES_OP_ID,),
        )
        return
    # Same shape as the registrar of ``policy.op_edit``: one row per entry.
    rows = (
        (
            POLICY_ENABLE_WRITES_OP_ID,
            policy_enable_imported_writes,
            "Switch imported write operations of a connector on.",
        ),
    )
    for op_id, handler, summary in rows:
        await register_typed_operation(
            product="policy",
            version="1.x",
            impl_id="policy-registry",
            op_id=op_id,
            handler=handler,
            group_key=GROUP_KEY,
            when_to_use=GROUP_WHEN_TO_USE,
            summary=summary,
            description=(
                f"{summary} A change of the policy: it waits until an admin approves it "
                "in the web console. Only a person asks for it."
            ),
            parameter_schema=PARAMETER_SCHEMA,
            response_schema=_RESPONSE_SCHEMA,
            tags=["policy", "write", "rights"],
            safety_level="dangerous",
            requires_approval=True,
            changes_rights=True,
            llm_instructions=_LLM_INSTRUCTIONS,
            embedding_service=embedding_service,
        )
