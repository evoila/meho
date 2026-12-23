# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Operator-role resolution for memory console routes."""

from __future__ import annotations

from fastapi import Request

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.ui import roles as ui_roles
from meho_backplane.ui.auth.middleware import UISessionContext, require_ui_session

__all__ = ["build_read_operator", "resolve_ui_operator"]


def build_read_operator(session_ctx: UISessionContext) -> Operator:
    """Build a synthesised :class:`Operator` for read-only memory paths."""
    return Operator(
        sub=session_ctx.operator_sub,
        raw_jwt="ui-session",
        tenant_id=session_ctx.tenant_id,
        tenant_role=TenantRole.OPERATOR,
        # The person of the web console session.
        in_code_kind="person",
    )


async def resolve_ui_operator(
    request: Request,
    session_ctx: UISessionContext | None = None,
) -> Operator:
    """FastAPI dependency: lift the full :class:`Operator` from the BFF session."""
    if session_ctx is None:
        session_ctx = await require_ui_session(request)
    return await ui_roles.lift_ui_operator(session_ctx)
