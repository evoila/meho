# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Operator-role lift and role gates for the agents console surface."""

from __future__ import annotations

from fastapi import HTTPException, Request, status

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.ui import roles as ui_roles
from meho_backplane.ui.auth.human import ensure_ui_human
from meho_backplane.ui.auth.middleware import UISessionContext, require_ui_session
from meho_backplane.ui.roles import OperatorRoleProbe, role_probe

__all__ = [
    "OperatorRoleProbe",
    "ensure_ui_human",
    "resolve_human_admin_or_403",
    "resolve_operator_or_403",
    "resolve_role_probe",
    "resolve_run_operator_or_403",
]


async def resolve_role_probe(
    request: Request,
    session_ctx: UISessionContext | None = None,
) -> OperatorRoleProbe:
    """FastAPI dependency: project the session's operator role into booleans."""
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
            detail="agent_write_requires_tenant_admin",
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


async def resolve_run_operator_or_403(
    request: Request,
    session_ctx: UISessionContext | None = None,
) -> Operator:
    """FastAPI dependency: lift the operator and gate to operator-or-above."""
    if session_ctx is None:
        session_ctx = await require_ui_session(request)
    operator = await ui_roles.lift_ui_operator(session_ctx)
    if operator.effective_tenant_role not in (TenantRole.OPERATOR, TenantRole.TENANT_ADMIN):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="agent_run_requires_operator",
        )
    return operator
