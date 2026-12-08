# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Set the "high risk" mark on a target, and take it off.

Two targetless typed operations of the target registry:

* ``targets.mark_high_risk(target_id)`` stores the mark with the source
  ``admin``.
* ``targets.unmark_high_risk(target_id, reason)`` takes the mark off.

On a high-risk target, a call that changes rights, or that stores or makes
a credential, has the level ``destructive``: it waits for a person and only
an Admin approves it (:func:`~meho_backplane.policy.level.level_in_force`).
So the mark decides who must approve calls on the target.

Both operations are registered ``destructive``. Every call waits for a
person, needs a preview first, and no grant covers it. The preview names
the target, its product and address, and what changes.

Who may ask, and who approves:

* **Set.** A person needs the ``tenant_admin`` role (the role floor). An
  Admin or a Platform Admin approves.
* **Take off.** A person needs to be a Platform Admin
  (:func:`unmark_requester_refusal`), and only a Platform Admin approves
  (:func:`~meho_backplane.operations.grant_approval.register_platform_admin_approves`).
  The take-off is registered as a change of rights, so the approve needs a
  click in the web console; the command line and REST refuse every approver.
* A person below the role is refused. An agent login or a service login
  waits for a person, as for every operation.

What a take-off refuses, for everyone (:func:`take_off_refusal`):

* a mark that MEHO set (source ``meho``), and a target that is one of
  MEHO's own components now
  (:func:`~meho_backplane.targets.high_risk.meho_own_reason`);
* every Keycloak target. A take-off there needs a check of the target's
  login keys, and MEHO cannot read them yet.

The refusal comes before the call waits (the park check), and again when
an approved call runs: the target can change while the call waits.

The target is named by its id, never by name. The approval card holds the
target as it is at the request (:data:`STATE_KEY`): its name, product,
address and stored mark. Right before an approved call runs, MEHO reads the
target again and refuses the run when one of them changed
(:func:`~meho_backplane.operations.approval_state_pin.register_state_pin`).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final

import structlog

from meho_backplane.auth.delegation import resolve_actor_sub
from meho_backplane.auth.operator import TenantRole, is_human_principal
from meho_backplane.connectors.targets.ops import _GROUP_KEY, _GROUP_WHEN_TO_USE, _parse_target_id
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.operations._park_check import register_park_check
from meho_backplane.operations._preview import BLAST_RADIUS_KEY, register_preview_builder
from meho_backplane.operations._validate import params_problem, register_params_check
from meho_backplane.operations.approval_state_pin import register_state_pin
from meho_backplane.operations.change_reason import reason_refusal
from meho_backplane.operations.grant_approval import (
    register_platform_admin_approves,
    register_rights_change_op,
)
from meho_backplane.operations.role_floors import register_requester_check, register_role_floor
from meho_backplane.operations.typed_register import (
    register_typed_op_registrar,
    register_typed_operation,
)
from meho_backplane.targets.high_risk import (
    SOURCE_ADMIN,
    SOURCE_MEHO,
    high_risk_view,
    is_keycloak_target,
    mark_meho_own,
    meho_own_reason,
    read_settings,
)
from meho_backplane.targets.resolver import resolve_target_by_id

if TYPE_CHECKING:
    from meho_backplane.auth.operator import Operator
    from meho_backplane.operations._preview import PreviewContext
    from meho_backplane.retrieval.embedding import EmbeddingService

__all__ = [
    "MARK_CHANGE",
    "ONLY_PLATFORM_ADMIN_APPROVES",
    "STATE_KEY",
    "TARGETS_MARK_HIGH_RISK_OP_ID",
    "TARGETS_UNMARK_HIGH_RISK_OP_ID",
    "UNMARK_CHANGE",
    "build_mark_high_risk_preview",
    "build_unmark_high_risk_preview",
    "register_targets_high_risk_operations",
    "take_off_refusal",
    "targets_mark_high_risk",
    "targets_unmark_high_risk",
    "unmark_requester_refusal",
]

TARGETS_MARK_HIGH_RISK_OP_ID: Final[str] = "targets.mark_high_risk"
TARGETS_UNMARK_HIGH_RISK_OP_ID: Final[str] = "targets.unmark_high_risk"

#: What the preview of each operation says will change.
MARK_CHANGE: Final[str] = (
    "On this target, every call that changes rights, or that stores or makes a "
    "credential, will need an Admin to approve it."
)
UNMARK_CHANGE: Final[str] = (
    "On this target, a call that changes rights, or that stores or makes a "
    "credential, will no longer need an Admin to approve it."
)

#: The card key that holds the target as it is at the request. An approved
#: call runs only while the target still has these values.
STATE_KEY: Final[str] = "target_now"

#: Why only a Platform Admin approves a take-off. The approve refusal says it.
ONLY_PLATFORM_ADMIN_APPROVES: Final[str] = (
    "This request takes the high risk mark off a target. Only a Platform Admin may approve it."
)

_NEEDS_PLATFORM_ADMIN: Final[str] = (
    f"{TARGETS_UNMARK_HIGH_RISK_OP_ID} needs a Platform Admin: only a Platform Admin "
    "may ask to take the high risk mark off a target, and only a Platform Admin approves it"
)
_MEHO_OWN: Final[str] = (
    "this target is one of MEHO's own components, so MEHO keeps its high risk mark. "
    "Nobody can take this mark off; nothing was changed"
)
_KEYCLOAK_KEYS_UNREADABLE: Final[str] = (
    "MEHO cannot read the login keys of a Keycloak target yet, so it cannot check that "
    "this target is not MEHO's own login system. The target stays high risk; nothing was changed"
)
_REASON_MAX_LENGTH: Final[int] = 500

_TARGET_ID_SCHEMA: Final[dict[str, Any]] = {
    "type": "string",
    "format": "uuid",
    "description": (
        "UUID of the target, as `list_targets` returns it in `id`. Never the "
        "name: a name or alias could point at another target. Only targets of "
        "your own tenant are found."
    ),
}

_MARK_PARAMETER_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {"target_id": _TARGET_ID_SCHEMA},
    "required": ["target_id"],
    "additionalProperties": False,
    "examples": [{"target_id": "<target-uuid>"}],
}

_UNMARK_PARAMETER_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {
        "target_id": _TARGET_ID_SCHEMA,
        "reason": {
            "type": "string",
            "minLength": 1,
            "maxLength": _REASON_MAX_LENGTH,
            "description": (
                "Why the mark is taken off, in plain words. The approver reads "
                "it. Never put a secret here."
            ),
        },
    },
    "required": ["target_id", "reason"],
    "additionalProperties": False,
    "examples": [{"target_id": "<target-uuid>", "reason": "<why the mark is not needed>"}],
}

_RESPONSE_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {
        "target_id": {"type": "string", "description": "UUID of the target."},
        "name": {"type": "string", "description": "Name of the target."},
        "product": {"type": "string", "description": "Product of the target."},
        "host": {"type": "string", "description": "Host of the target."},
        "high_risk": {
            "type": "boolean",
            "description": "Whether the target has the stored mark after the call.",
        },
        "high_risk_source": {
            "type": ["string", "null"],
            "description": "Who set the stored mark: `meho` or `admin`. null with no mark.",
        },
        "changed": {
            "type": "boolean",
            "description": "false when the target already was in this state.",
        },
    },
    "required": [
        "target_id",
        "name",
        "product",
        "host",
        "high_risk",
        "high_risk_source",
        "changed",
    ],
}

_OUTPUT_SHAPE: Final[str] = (
    "{'target_id', 'name', 'product', 'host', 'high_risk', 'high_risk_source', 'changed'}"
)

_MARK_LLM_INSTRUCTIONS: Final[dict[str, Any]] = {
    "when_to_call": (
        "A person asks you to mark a target as high risk, for example the "
        "cluster MEHO runs on. After it, calls on the target that change "
        "rights or write a credential need an Admin."
    ),
    "preconditions": (
        "A person needs the `tenant_admin` role; any lower role is refused. "
        "Call preview_operation first and send its `preview_hash`. Each call "
        "waits until an Admin approves it. Get the target's `id` from "
        "list_targets; do not pass a name."
    ),
    "parameter_hints": {"target_id": "Required. The target's UUID from list_targets."},
    "output_shape": _OUTPUT_SHAPE,
    "next_step": "The call waits for approval and then runs with the same params.",
}

_UNMARK_LLM_INSTRUCTIONS: Final[dict[str, Any]] = {
    "when_to_call": (
        "A Platform Admin asks you to take the high risk mark off a target that an admin marked."
    ),
    "preconditions": (
        "A person needs to be a Platform Admin; anyone else is refused. Call "
        "preview_operation first and send its `preview_hash`. Each call waits "
        "until a Platform Admin approves it in the web console. MEHO refuses "
        "the call for one of its own components and for a Keycloak target."
    ),
    "parameter_hints": {
        "target_id": "Required. The target's UUID from list_targets.",
        "reason": "Required. Why the mark is taken off, in plain words. No secret.",
    },
    "output_shape": _OUTPUT_SHAPE,
    "next_step": "The call waits for approval and then runs with the same params.",
}


def unmark_requester_refusal(operator: Operator, params: dict[str, Any]) -> str | None:
    """Why *operator* may not ask for a take-off, or ``None`` when it may.

    A person must be a Platform Admin. An agent login, a service login and
    a hosted agent run are not refused here: such a call waits for a
    person, and only a Platform Admin approves it.
    """
    del params  # every take-off has the same rule
    if not is_human_principal(operator) or resolve_actor_sub() is not None:
        return None
    return None if operator.platform_admin else _NEEDS_PLATFORM_ADMIN


def take_off_refusal(row: Any) -> str | None:
    """Why the mark of the target *row* cannot be taken off, or ``None``.

    Refused for a mark that MEHO set, for a target that is one of MEHO's
    own components now (also when MEHO cannot read its settings), and for
    every Keycloak target.
    """
    if row.high_risk_source == SOURCE_MEHO or meho_own_reason(row, read_settings()) is not None:
        return _MEHO_OWN
    if is_keycloak_target(row):
        return _KEYCLOAK_KEYS_UNREADABLE
    return None


def _unmark_params_problem(params: dict[str, Any]) -> dict[str, Any] | None:
    """Refuse an empty reason, and a reason that looks like a secret, before the call waits."""
    reason = params.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        return params_problem(
            "reason",
            "a reason in plain words",
            "Say why the mark is taken off. Nothing was changed.",
        )
    refusal = reason_refusal(reason)
    if refusal is not None:
        return params_problem("reason", "a reason that holds no secret", refusal)
    return None


def _no_target(target_id: object) -> str:
    return f"no live target with id {target_id} in your tenant; nothing was changed"


def _answer(row: Any, *, changed: bool) -> dict[str, Any]:
    return {
        "target_id": str(row.id),
        "name": row.name,
        "product": row.product,
        "host": row.host,
        "high_risk": bool(row.high_risk),
        "high_risk_source": row.high_risk_source,
        "changed": changed,
    }


async def targets_mark_high_risk(
    operator: Operator, target: Any, params: dict[str, Any]
) -> dict[str, Any]:
    """Store the high risk mark on one target of the operator's tenant.

    Op-id: ``targets.mark_high_risk``. The row is found by id in the
    operator's tenant only and locked until the change commits. A target
    that is one of MEHO's own components gets the source ``meho``; every
    other target gets ``admin``. A stored mark is kept as it is. A missing
    or deleted target is a :class:`ValueError`.
    """
    del target  # targetless: the target is named by target_id
    target_id = _parse_target_id(params)
    async with get_sessionmaker()() as session, session.begin():
        row = await resolve_target_by_id(session, operator.tenant_id, target_id, for_update=True)
        if row is None:
            raise ValueError(_no_target(target_id))
        structlog.contextvars.bind_contextvars(target_id=str(row.id), target_name=row.name)
        before = (row.high_risk, row.high_risk_source)
        mark_meho_own(row)
        if not row.high_risk:
            row.high_risk = True
            row.high_risk_source = SOURCE_ADMIN
        return _answer(row, changed=(row.high_risk, row.high_risk_source) != before)


async def targets_unmark_high_risk(
    operator: Operator, target: Any, params: dict[str, Any]
) -> dict[str, Any]:
    """Take the high risk mark off one target of the operator's tenant.

    Op-id: ``targets.unmark_high_risk``. The row is found by id in the
    operator's tenant only and locked until the change commits. The checks
    of :func:`take_off_refusal` run again on the locked row; a refusal, a
    missing reason and a missing or deleted target are a
    :class:`ValueError`, and nothing is changed then.
    """
    del target  # targetless: the target is named by target_id
    target_id = _parse_target_id(params)
    problem = _unmark_params_problem(params)
    if problem is not None:
        raise ValueError(f"reason: {problem['remediation']}")
    async with get_sessionmaker()() as session, session.begin():
        row = await resolve_target_by_id(session, operator.tenant_id, target_id, for_update=True)
        if row is None:
            raise ValueError(_no_target(target_id))
        structlog.contextvars.bind_contextvars(target_id=str(row.id), target_name=row.name)
        refusal = take_off_refusal(row)
        if refusal is not None:
            raise ValueError(refusal)
        changed = bool(row.high_risk)
        if changed:
            row.high_risk = False
            row.high_risk_source = None
        return _answer(row, changed=changed)


async def _load(ctx: PreviewContext) -> Any:
    target_id = _parse_target_id(ctx.params)
    async with get_sessionmaker()() as session:
        return await resolve_target_by_id(session, ctx.operator.tenant_id, target_id)


async def _park_check(ctx: PreviewContext) -> str | None:
    """Refuse a call that cannot run, before it waits for approval."""
    row = await _load(ctx)
    if row is None:
        # The id is shown as the UUID MEHO read, never as the text that was sent.
        return _no_target(_parse_target_id(ctx.params))
    if ctx.descriptor.op_id == TARGETS_UNMARK_HIGH_RISK_OP_ID:
        return take_off_refusal(row)
    return None


def _preview(op_id: str, row: Any, *, change: str, result_if_run: str) -> dict[str, Any]:
    """The preview of *op_id* for the target *row*, with the "what else is affected" block.

    :data:`STATE_KEY` holds the stored values an approved run compares: the
    name, the product, the address and the stored mark.
    """
    marked, source = high_risk_view(row)
    target = {
        "id": str(row.id),
        "name": row.name,
        "product": row.product,
        "host": row.host,
        "fqdn": row.fqdn,
    }
    return {
        "action": op_id,
        "target": target,
        "high_risk_now": marked,
        "high_risk_source_now": source,
        f"{STATE_KEY}_available": True,
        STATE_KEY: {
            "name": row.name,
            "product": row.product,
            "host": row.host,
            "port": row.port,
            "fqdn": row.fqdn,
            "tls_server_name": row.tls_server_name,
            "high_risk": bool(row.high_risk),
            "high_risk_source": row.high_risk_source,
        },
        "change": change,
        "result_if_run": result_if_run,
        BLAST_RADIUS_KEY: {
            "object": {"kind": "target", **target},
            "children": [],
            "irreversibility": "reversible",
        },
    }


def _missing_target_preview(op_id: str) -> dict[str, Any]:
    return {
        "action": op_id,
        "target": None,
        "result_if_run": "fails",
        "note": "no live target with this id in your tenant",
    }


async def build_mark_high_risk_preview(ctx: PreviewContext) -> dict[str, Any] | None:
    """Name the target ``targets.mark_high_risk`` would mark, and what changes. Reads only."""
    row = await _load(ctx)
    if row is None:
        return _missing_target_preview(TARGETS_MARK_HIGH_RISK_OP_ID)
    return _preview(
        TARGETS_MARK_HIGH_RISK_OP_ID,
        row,
        change=MARK_CHANGE,
        result_if_run="already marked" if row.high_risk else "marked",
    )


async def build_unmark_high_risk_preview(ctx: PreviewContext) -> dict[str, Any] | None:
    """Name the target ``targets.unmark_high_risk`` would change, and what changes. Reads only."""
    row = await _load(ctx)
    if row is None:
        return _missing_target_preview(TARGETS_UNMARK_HIGH_RISK_OP_ID)
    preview = _preview(
        TARGETS_UNMARK_HIGH_RISK_OP_ID,
        row,
        change=UNMARK_CHANGE,
        result_if_run="mark taken off" if row.high_risk else "no mark to take off",
    )
    preview["reason"] = ctx.params.get("reason")
    preview["approver"] = ONLY_PLATFORM_ADMIN_APPROVES
    refusal = take_off_refusal(row)
    if refusal is not None:
        preview["result_if_run"] = "refused"
        preview["note"] = refusal
    return preview


def _platform_admin_approves(card: dict[str, Any]) -> str | None:
    """Every take-off needs a Platform Admin to approve it, whatever its card says."""
    del card
    return ONLY_PLATFORM_ADMIN_APPROVES


async def _register(
    *,
    op_id: str,
    handler: Any,
    parameter_schema: dict[str, Any],
    summary: str,
    description: str,
    llm_instructions: dict[str, Any],
    turns_off_safeguard: bool,
    level_reason: str,
    embedding_service: EmbeddingService | None,
) -> None:
    """Upsert one of the two operations. Both use the ``registry`` group of ``targets.*``."""
    await register_typed_operation(
        product="targets",
        version="1.x",
        impl_id="targets-registry",
        op_id=op_id,
        effect="change",
        deletes=False,
        cannot_be_undone=False,
        runs_caller_code=False,
        turns_off_safeguard=turns_off_safeguard,
        interrupts_service=False,
        credential="none",
        caller_address=False,
        handler=handler,
        group_key=_GROUP_KEY,
        when_to_use=_GROUP_WHEN_TO_USE,
        summary=summary,
        description=description,
        parameter_schema=parameter_schema,
        response_schema=_RESPONSE_SCHEMA,
        tags=["targets", "write", "registry", "high-risk"],
        safety_level="destructive",
        level_reason=level_reason,
        requires_approval=True,
        changes_rights=True,
        llm_instructions=llm_instructions,
        embedding_service=embedding_service,
    )


async def register_targets_high_risk_operations(
    *,
    embedding_service: EmbeddingService | None = None,
) -> None:
    """Upsert the two operations into ``endpoint_descriptor``. Safe to run twice."""
    await _register(
        op_id=TARGETS_MARK_HIGH_RISK_OP_ID,
        handler=targets_mark_high_risk,
        parameter_schema=_MARK_PARAMETER_SCHEMA,
        summary="Mark one target of your tenant as high risk, by its id.",
        description=(
            "Store the high risk mark on one target of your tenant, named by its "
            "UUID. After it, a call on the target that changes rights, or that "
            "stores or makes a credential, needs an Admin. Needs `tenant_admin`; "
            "each call needs a preview first and waits for an Admin's approval."
        ),
        llm_instructions=_MARK_LLM_INSTRUCTIONS,
        turns_off_safeguard=False,
        level_reason=(
            "It decides who must approve calls on the target, so an Admin approves each call."
        ),
        embedding_service=embedding_service,
    )
    await _register(
        op_id=TARGETS_UNMARK_HIGH_RISK_OP_ID,
        handler=targets_unmark_high_risk,
        parameter_schema=_UNMARK_PARAMETER_SCHEMA,
        summary="Take the high risk mark off one target of your tenant, by its id.",
        description=(
            "Take the high risk mark off one target of your tenant, named by its "
            "UUID, with a written reason. Only a Platform Admin may ask, and only "
            "a Platform Admin approves. MEHO refuses it for one of its own "
            "components and for a Keycloak target."
        ),
        llm_instructions=_UNMARK_LLM_INSTRUCTIONS,
        turns_off_safeguard=True,
        level_reason="It takes a safeguard off a target, so a Platform Admin approves each call.",
        embedding_service=embedding_service,
    )


register_typed_op_registrar(register_targets_high_risk_operations)
for _op_id, _builder in (
    (TARGETS_MARK_HIGH_RISK_OP_ID, build_mark_high_risk_preview),
    (TARGETS_UNMARK_HIGH_RISK_OP_ID, build_unmark_high_risk_preview),
):
    # A person below the Admin role is refused; an approver below it too.
    register_role_floor(_op_id, TenantRole.TENANT_ADMIN)
    # A destructive call waits only with a preview that says what else is affected.
    register_preview_builder(_op_id, _builder, blast_radius=True)
    register_park_check(_op_id, _park_check)
    # An approved call runs only on the target the approver saw.
    register_state_pin(_op_id, STATE_KEY)
register_params_check(TARGETS_UNMARK_HIGH_RISK_OP_ID, _unmark_params_problem)
register_requester_check(TARGETS_UNMARK_HIGH_RISK_OP_ID, unmark_requester_refusal)
# A change of rights: only an admin approves it, in the web console. The
# check below then lets only a Platform Admin through.
register_rights_change_op(TARGETS_UNMARK_HIGH_RISK_OP_ID)
register_platform_admin_approves(TARGETS_UNMARK_HIGH_RISK_OP_ID, _platform_admin_approves)
