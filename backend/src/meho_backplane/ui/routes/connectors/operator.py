# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Operator-role lift and admin gates for the connectors console routes."""

from __future__ import annotations

from fastapi import Depends, HTTPException, Request, status

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.ui import roles as ui_roles
from meho_backplane.ui.auth.human import ensure_ui_human
from meho_backplane.ui.auth.middleware import UISessionContext, require_ui_session
from meho_backplane.ui.roles import OperatorRoleProbe, role_probe

__all__ = [
    "OperatorRoleProbe",
    "lift_person_admin",
    "resolve_human_admin_or_403",
    "resolve_operator_or_403",
    "resolve_person_admin_or_403",
    "resolve_role_probe",
]


async def resolve_role_probe(
    request: Request,
    session_ctx: UISessionContext | None = None,
) -> OperatorRoleProbe:
    """FastAPI dependency: project the BFF session's operator role into booleans.

    Delegates to :func:`meho_backplane.ui.roles.resolve_ui_operator`: transient
    token-check failures project to an unprivileged probe, while tenant changes
    and terminal session or identity errors propagate.
    """
    if session_ctx is None:
        session_ctx = await require_ui_session(request)
    return role_probe(await ui_roles.resolve_ui_operator(session_ctx))


async def resolve_operator_or_403(
    request: Request,
    session_ctx: UISessionContext | None = None,
) -> Operator:
    """FastAPI dependency: lift the operator and gate to ``tenant_admin``."""
    if session_ctx is None:
        session_ctx = await require_ui_session(request)
    operator = await ui_roles.lift_ui_operator(session_ctx)
    if operator.effective_tenant_role != TenantRole.TENANT_ADMIN:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="re-probe requires tenant_admin",
        )
    return operator


async def resolve_human_admin_or_403(
    request: Request,
    session_ctx: UISessionContext | None = None,
) -> Operator:
    """FastAPI dependency: a tenant admin who is a person."""
    operator = await resolve_operator_or_403(request, session_ctx)
    ensure_ui_human(operator)
    return operator


async def lift_person_admin(session_ctx: UISessionContext) -> Operator:
    """Lift the operator; 403 unless it is a person, then unless it is a tenant admin.

    The person check comes first, so an agent login (MEHO caps its role
    below ``tenant_admin``) also learns the real reason: 403
    ``human_principal_required``.
    """
    operator = await ui_roles.lift_ui_operator(session_ctx)
    ensure_ui_human(operator)
    if operator.effective_tenant_role != TenantRole.TENANT_ADMIN:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="re-probe requires tenant_admin",
        )
    return operator


_session_dep = Depends(require_ui_session)


async def resolve_person_admin_or_403(
    session_ctx: UISessionContext = _session_dep,
) -> Operator:
    """FastAPI dependency: a person, then a tenant admin (:func:`lift_person_admin`)."""
    return await lift_person_admin(session_ctx)
