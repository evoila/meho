# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Register the seven ``spaces.*`` typed operations.

Natural key ``(product="spaces", version="1.x", impl_id="spaces-records")``,
so the wire connector id is ``spaces-records-1.x``.

Risk levels: ``spaces.assign`` is ``caution`` and the four other writes are
``dangerous``; all five need approval; the overview
is ``safe``. The five writes have a ``tenant_admin`` role floor
(``operations/role_floors.py``): a person below it is refused on every path,
and only a ``tenant_admin`` can approve a waiting call. An agent's call runs
under the agent's own login once a ``tenant_admin`` approved it.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any, Literal

from meho_backplane.auth.operator import TenantRole
from meho_backplane.connectors.spaces import drift_schemas as ds
from meho_backplane.connectors.spaces import import_op
from meho_backplane.connectors.spaces import schemas as s
from meho_backplane.connectors.spaces.drift import spaces_drift
from meho_backplane.connectors.spaces.overview import spaces_overview
from meho_backplane.connectors.spaces.writes import (
    spaces_assign,
    spaces_member_disable,
    spaces_reassign,
    spaces_unassign,
)
from meho_backplane.operations._preview import register_preview_builder
from meho_backplane.operations.attribute_rules import Credential
from meho_backplane.operations.role_floors import register_role_floor
from meho_backplane.operations.typed_register import register_typed_operation

if TYPE_CHECKING:
    from meho_backplane.retrieval.embedding import EmbeddingService

__all__ = ["register_spaces_operations"]

_Spec = tuple[
    str,  # op id
    Callable[..., Any],  # handler
    str,  # summary
    str,  # description
    dict[str, Any],  # parameters
    dict[str, Any],  # response
    dict[str, Any],  # guidance
    list[str],  # tags
    Literal["safe", "caution", "dangerous", "destructive"],  # safety level
    Literal["deletes", "stops", "overwrites"] | None,  # hard to undo
    bool,  # changes rights
    Literal["read", "change"],  # effect
    bool,  # deletes
    bool,  # cannot be undone
    bool,  # runs caller code
    bool,  # turns off a safeguard
    bool,  # interrupts service
    Credential,  # credential
    bool,  # address from the caller
]

_WRITE_TAGS = ["spaces", "write", "ownership"]

_SPECS: tuple[_Spec, ...] = (
    (
        "spaces.assign",
        spaces_assign,
        "Assign a target, machine, service or fact to a space.",
        "Gives one system to a space of your tenant, with a reason. Needs the "
        "tenant_admin role. The same system twice in one space changes nothing.",
        s.ASSIGN_PARAMETERS,
        s.ASSIGN_RESPONSE,
        s.ASSIGN_GUIDANCE,
        _WRITE_TAGS,
        "caution",
        None,
        False,
        "change",
        False,
        False,
        False,
        False,
        False,
        "none",
        False,
    ),
    (
        "spaces.unassign",
        spaces_unassign,
        "End the assignment of a system to a space.",
        "Ends one current assignment with a reason. The row stays, with an end "
        "time. Needs the tenant_admin role.",
        s.UNASSIGN_PARAMETERS,
        s.UNASSIGN_RESPONSE,
        s.UNASSIGN_GUIDANCE,
        _WRITE_TAGS,
        "dangerous",
        None,
        False,
        "change",
        True,
        False,
        False,
        False,
        False,
        "none",
        False,
    ),
    (
        "spaces.reassign",
        spaces_reassign,
        "Move an assignment to another space in one step.",
        "Ends the current assignment and starts a new one in another space of "
        "your tenant, with a reason. Needs the tenant_admin role.",
        s.REASSIGN_PARAMETERS,
        s.REASSIGN_RESPONSE,
        s.REASSIGN_GUIDANCE,
        _WRITE_TAGS,
        "dangerous",
        None,
        False,
        "change",
        True,
        False,
        False,
        False,
        False,
        "none",
        False,
    ),
    (
        "spaces.member.disable",
        spaces_member_disable,
        "End one person's membership in one space (leave a lab).",
        "Ends the membership: the person stays listed in the space with state "
        "disabled, and the ended row stays as history. When no active owner is "
        "left, lists the assignments that wait for a new owner. Never changes "
        "the person's company account. "
        "Needs the tenant_admin role.",
        s.DISABLE_PARAMETERS,
        s.DISABLE_RESPONSE,
        s.DISABLE_GUIDANCE,
        _WRITE_TAGS,
        "dangerous",
        "deletes",
        False,
        "change",
        True,
        True,
        False,
        False,
        False,
        "none",
        False,
    ),
    (
        import_op.IMPORT_OP_ID,
        import_op.spaces_import,
        "Import a site's ownership records (labs, owners, targets) into spaces.",
        "Reads a manifest and creates the spaces, members and assignments it lists, "
        "one lab at a time, with a reason. `only` imports some labs. The approval "
        "card shows what would change and every row that cannot be imported. A second "
        "run changes nothing. Needs the tenant_admin role.",
        import_op.IMPORT_PARAMETERS,
        import_op.IMPORT_RESPONSE,
        import_op.IMPORT_GUIDANCE,
        _WRITE_TAGS,
        "dangerous",
        "overwrites",
        False,
        "change",
        False,
        True,
        False,
        False,
        False,
        "none",
        False,
    ),
    (
        "spaces.overview",
        spaces_overview,
        "Show spaces with owners, members, product versions and health.",
        "Reads stored data only. Per space: owner, members, assigned systems; "
        "per target its detected product and version and its health with the "
        "check time. Makes no vendor call.",
        s.OVERVIEW_PARAMETERS,
        s.OVERVIEW_RESPONSE,
        s.OVERVIEW_GUIDANCE,
        ["spaces", "read", "ownership", "health"],
        "safe",
        None,
        False,
        "read",
        False,
        False,
        False,
        False,
        False,
        "none",
        False,
    ),
    (
        "spaces.drift",
        spaces_drift,
        "List where the ownership record and the live targets disagree.",
        "Reads stored data only: targets, their last probe, the topology and the "
        "current assignments. Lists unassigned, missing and unreachable targets, "
        "missing machines and state mismatches. Makes no vendor call and repairs "
        "nothing.",
        ds.DRIFT_PARAMETERS,
        ds.DRIFT_RESPONSE,
        ds.DRIFT_GUIDANCE,
        ["spaces", "read", "ownership", "health"],
        "safe",
        None,
        False,
        "read",
        False,
        False,
        False,
        False,
        False,
        "none",
        False,
    ),
)

# Every change of a Space needs the tenant_admin role from a person, at any
# risk level. The role hangs on what the operation does, never on its level.
for _spec in _SPECS:
    if _spec[11] == "change":
        register_role_floor(_spec[0], TenantRole.TENANT_ADMIN)

register_preview_builder(import_op.IMPORT_OP_ID, import_op.build_import_preview)


async def register_spaces_operations(
    *,
    embedding_service: EmbeddingService | None = None,
) -> None:
    """Upsert the seven ``spaces.*`` typed operations. Safe to run twice."""
    for (
        op_id,
        handler,
        summary,
        description,
        params,
        response,
        guidance,
        tags,
        safety,
        hard_to_undo,
        changes_rights,
        effect,
        deletes,
        cannot_be_undone,
        runs_caller_code,
        turns_off_safeguard,
        interrupts_service,
        credential,
        caller_address,
    ) in _SPECS:
        await register_typed_operation(
            product="spaces",
            version="1.x",
            impl_id="spaces-records",
            op_id=op_id,
            handler=handler,
            group_key=s.GROUP_KEY,
            when_to_use=s.GROUP_WHEN_TO_USE,
            summary=summary,
            description=description,
            parameter_schema=params,
            response_schema=response,
            tags=tags,
            safety_level=safety,
            requires_approval=safety != "safe",
            hard_to_undo=hard_to_undo,
            changes_rights=changes_rights,
            effect=effect,
            deletes=deletes,
            cannot_be_undone=cannot_be_undone,
            runs_caller_code=runs_caller_code,
            turns_off_safeguard=turns_off_safeguard,
            interrupts_service=interrupts_service,
            credential=credential,
            caller_address=caller_address,
            llm_instructions=guidance,
            embedding_service=embedding_service,
        )
