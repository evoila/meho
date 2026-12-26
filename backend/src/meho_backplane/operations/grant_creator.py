# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The person who made a standing grant, checked at every call.

A standing grant is a person's approval given ahead of time. So it covers a
call only while that person could approve the call now. The checks are the
ones of a run approval (:mod:`~meho_backplane.operations.run_approval_gate`),
but stricter when the role cannot be read, because a standing grant can last
for ever:

* **At the call** (:func:`creator_at_call`): the person is not blocked, still
  has a role in the tenant, has the role the operation needs, and may approve
  a call at the level in force, under the policy files of this decision.
* **At a block** (:func:`end_for_blocked_creator`): the block revokes every
  standing grant the person made, in the transaction that writes the block.
* **At the create** (:func:`is_creator_blocked_for_create`): a create and a block of
  the same person take turns, so no grant is left over from a create that
  runs at the moment of the block.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Final, cast

import structlog
from sqlalchemy import or_, update
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.auth.operator import Operator
from meho_backplane.auth.principal_block import is_principal_blocked
from meho_backplane.db.models import ServicePrincipalGrant
from meho_backplane.operations.approver_role_now import (
    RoleAtCall,
    admin_client_set_up,
    approver_role_now,
)
from meho_backplane.operations.role_floors import role_floor_denial
from meho_backplane.session_store.audit import add_audit_row
from meho_backplane.settings import get_settings

if TYPE_CHECKING:
    from meho_backplane.operations.approval_queue import ApprovePolicy
    from meho_backplane.policy.approvals_part import Role

__all__ = [
    "BLOCKED_CREATOR_REASON",
    "creator_at_call",
    "creator_wait_note",
    "end_for_blocked_creator",
    "is_creator_blocked_for_create",
    "may_approve_call",
    "no_cover_wait_note",
]

_log = structlog.get_logger(__name__)

#: Why a block revoked a standing grant. It names no admin and no block reason.
BLOCKED_CREATOR_REASON: Final[str] = "The person who made it was blocked."

#: The relation the approve rule reads: the maker is one of the people behind
#: the service login. Grant create asks the rule with the same relation.
_RELATION: Final[str] = "own_agent"


def creator_wait_note(grant_id: uuid.UUID, level: str) -> str:
    """The wait reason's words when the maker's role may not approve the call."""
    return (
        f"standing grant {grant_id} names this call, but the person who made it "
        f"may not approve it at the level {level}"
    )


def no_cover_wait_note(grant_id: uuid.UUID) -> str:
    """The wait reason's words when the grant covers no call at this time.

    It does not say why: only admins see blocks and the state of a login.
    """
    return f"standing grant {grant_id} names this call, but it covers no call at this time"


async def _role_at_call(grant: ServicePrincipalGrant) -> RoleAtCall:
    """The maker's role now, never higher than the role stored at the create.

    The maker has no role here, so the grant covers nothing:

    * when the grant has no stored role (made before migration ``0223``).
      Nobody knows how high the role was, so no role of now can be held to it;
    * when MEHO has a Keycloak admin client and the read failed. An older
      answer and the stored role do not count.

    With no admin client MEHO reads no role at all, and the stored role counts.
    """
    if grant.creator_role is None:
        return RoleAtCall(None, "stored")
    at_call = await approver_role_now(grant.created_by_sub, grant.tenant_id, grant.creator_role)
    if at_call.source == "realm" or not admin_client_set_up(get_settings()):
        return at_call
    return RoleAtCall(None, at_call.source)


def may_approve_call(role: str, level: str, op_id: str, policy: ApprovePolicy) -> bool:
    """The two role checks of grant create, with the role of now."""
    from meho_backplane.operations.approval_queue import tenant_role_of
    from meho_backplane.operations.approved_run_rights import approve_rule_answer

    answer = approve_rule_answer(role, _RELATION, level, op_id, policy)
    if answer is None or not answer[0]:
        return False
    # The approve rule gives no answer for a role it does not know.
    return role_floor_denial(op_id, tenant_role_of(cast("Role", role))) is None


async def creator_at_call(
    grant: ServicePrincipalGrant, *, level: str, policy: ApprovePolicy, refused: list[str]
) -> RoleAtCall | None:
    """The role of the person who made *grant* that lets it cover the call, or ``None``.

    *level* is the level in force the policy gate decided with, and *policy*
    the policy files it decided with. The block list is read from the database
    with no copy, so a block that another process stored counts at once; a
    list that cannot be read raises
    :class:`~meho_backplane.auth.principal_block.PrincipalBlockUnavailableError`.
    The sign-in realm is read only for a maker who is not blocked. When the
    answer is ``None``, the words of the wait reason go into *refused*.
    """
    if await is_principal_blocked(grant.created_by_sub, grant.tenant_id, max_age=0.0):
        refused.append(no_cover_wait_note(grant.id))
        _log.info("service_grant_creator_blocked", grant_id=str(grant.id), op_id=grant.op_id)
        return None
    at_call = await _role_at_call(grant)
    if at_call.role is None:
        refused.append(no_cover_wait_note(grant.id))
        _log.info(
            "service_grant_creator_has_no_role",
            grant_id=str(grant.id),
            op_id=grant.op_id,
            role_source=at_call.source,
            role_stored=grant.creator_role is not None,
        )
        return None
    if not may_approve_call(at_call.role, level, grant.op_id, policy):
        refused.append(creator_wait_note(grant.id, level))
        _log.info(
            "service_grant_creator_may_not_approve",
            grant_id=str(grant.id),
            op_id=grant.op_id,
            level_in_force=level,
        )
        return None
    return at_call


async def is_creator_blocked_for_create(
    session: AsyncSession, tenant_id: uuid.UUID, creator_sub: str
) -> bool:
    """True when the person who makes a grant in *session* is blocked in the tenant.

    It first takes the lock that a block of the same person takes too
    (:func:`~meho_backplane.operations.run_approvals.end_for_blocked_approver`),
    and holds it until *session* commits. So a block that comes first is seen
    here, and a grant that comes first is committed when the block looks for
    the grants to revoke. Raises
    :class:`~meho_backplane.auth.principal_block.PrincipalBlockUnavailableError`
    when the block list cannot be read.
    """
    from meho_backplane.operations.approval_queue import take_approval_lock
    from meho_backplane.operations.run_approvals import APPROVER_LOCK_SCOPE

    await take_approval_lock(session, APPROVER_LOCK_SCOPE, creator_sub)
    return await is_principal_blocked(creator_sub, tenant_id, max_age=0.0)


async def end_for_blocked_creator(
    session: AsyncSession,
    operator: Operator,
    sub: str,
    tenant_id: uuid.UUID | None,
    route: tuple[str, str],
) -> int:
    """Revoke every live standing grant that *sub* made, and return how many.

    The block (:func:`~meho_backplane.auth.principal_block.block_principal`)
    calls it in the transaction that writes the block, so both commit
    together. *tenant_id* is the tenant of the block, ``None`` for a block in
    every tenant. A grant that ended or was revoked before is left alone.
    *operator* (the admin) is the one who revoked, and each revoke gets one
    ``service_grant.revoke`` audit row in the tenant of the grant.
    """
    from meho_backplane.operations._audit import resolve_audit_session_id
    from meho_backplane.operations.approval_queue import take_approval_lock
    from meho_backplane.operations.run_approvals import APPROVER_LOCK_SCOPE

    await take_approval_lock(session, APPROVER_LOCK_SCOPE, sub)
    now = datetime.now(UTC)
    model = ServicePrincipalGrant
    statement = update(model).where(
        model.created_by_sub == sub,
        model.revoked_at.is_(None),
        or_(model.expires_at.is_(None), model.expires_at > now),
    )
    if tenant_id is not None:
        statement = statement.where(model.tenant_id == tenant_id)
    # The update gives back what the audit rows need. A second query with the ids
    # of all grants could pass the database's limit of values, and stop the block.
    revoked = (
        await session.execute(
            statement.values(
                revoked_at=now, revoked_by_sub=operator.sub, revoked_reason=BLOCKED_CREATOR_REASON
            )
            .returning(
                model.id,
                model.tenant_id,
                model.principal_sub,
                model.op_id,
                model.connector_id,
                model.target_id,
            )
            .execution_options(synchronize_session=False)
        )
    ).all()
    for row in revoked:
        add_audit_row(
            session,
            # The row goes into the grant's tenant; the admin who blocked acted.
            operator.model_copy(update={"tenant_id": row.tenant_id}),
            op_id="service_grant.revoke",
            method=route[0],
            path=route[1],
            agent_session_id=resolve_audit_session_id(),
            payload={
                "grant_id": str(row.id),
                "principal_sub": row.principal_sub,
                "granted_op_id": row.op_id,
                "connector_id": row.connector_id,
                "target_id": str(row.target_id) if row.target_id else None,
                "created_by_sub": sub,
                "reason": BLOCKED_CREATOR_REASON,
            },
        )
        _log.info(
            "service_grant_revoked",
            tenant_id=str(row.tenant_id),
            grant_id=str(row.id),
            revoked_by_sub=operator.sub,
            creator_blocked=True,
        )
    return len(revoked)
