# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Shared BFF session-to-operator lift and role probe for ``/ui/*`` surfaces.

:class:`~meho_backplane.ui.auth.middleware.UISessionContext` carries only
``operator_sub`` + ``tenant_id``; Console pages and write handlers that need
the full :class:`~meho_backplane.auth.operator.Operator` (or its role) lift
it through one shared path here:

* :func:`lift_ui_operator` -- strict lift used by write gates and handlers
  that need an authenticated :class:`Operator`. Decrypts the session row,
  re-verifies the access token through the chassis JWT chain (silently
  refreshing once on expiry), and checks that the token's ``sub`` and
  ``tenant_id`` still match the session row. Raises HTTP 401 on a gone
  session (``ui_session_required``), a dead session (``session_expired``),
  a token belonging to another person or tenant
  (``ui_session_identity_mismatch``), or any other token-check failure.
* :func:`resolve_ui_operator` -- soft lift for read-only UX affordances.
  Delegates to :func:`lift_ui_operator` and returns ``None`` only on a
  transient token-check error (such as an unreachable key server). Always
  propagates tenant switches/removals and terminal session/identity errors
  (``session_expired``, ``ui_session_required``,
  ``ui_session_identity_mismatch``) so a dead, gone, or swapped session
  never renders as an unprivileged viewer.
* :class:`OperatorRoleProbe` + :func:`role_probe` -- projects an
  :class:`Operator` (or ``None``) into the two role booleans templates read.
"""

from __future__ import annotations

from dataclasses import dataclass

import structlog
from fastapi import HTTPException, status

from meho_backplane.auth.operator import Operator, TenantRole, is_admin_person
from meho_backplane.settings import get_settings
from meho_backplane.ui.auth.middleware import UISessionContext
from meho_backplane.ui.auth.refresh import (
    SESSION_EXPIRED_DETAIL,
    load_fresh_session,
    verify_access_token_with_refresh,
)
from meho_backplane.ui.auth.session_ref import session_ref
from meho_backplane.ui.auth.tenant import TenantChangedError, TenantRemovedError

__all__ = [
    "OperatorRoleProbe",
    "is_ui_admin_person",
    "is_ui_operator",
    "is_ui_tenant_admin",
    "lift_ui_operator",
    "resolve_ui_operator",
    "role_probe",
]

log = structlog.get_logger(__name__)

#: HTTP 401 details that represent a terminal or security-critical session
#: state and must never be downgraded by :func:`resolve_ui_operator`.
_PASSTHROUGH_401_DETAILS: frozenset[str] = frozenset(
    {
        SESSION_EXPIRED_DETAIL,
        "ui_session_required",
        "ui_session_identity_mismatch",
    }
)


@dataclass(frozen=True)
class OperatorRoleProbe:
    """Tiny shape carrying the role booleans console read templates read."""

    is_tenant_admin: bool
    is_operator: bool


def role_probe(operator: Operator | None) -> OperatorRoleProbe:
    """Project an :class:`Operator` (or ``None``) into template role flags."""
    if operator is None:
        return OperatorRoleProbe(is_tenant_admin=False, is_operator=False)
    return OperatorRoleProbe(
        is_tenant_admin=operator.effective_tenant_role is TenantRole.TENANT_ADMIN,
        is_operator=operator.effective_tenant_role
        in (TenantRole.OPERATOR, TenantRole.TENANT_ADMIN),
    )


def _assert_identity_matches(operator: Operator, session_ctx: UISessionContext) -> None:
    """Reject a token whose ``sub`` or ``tenant_id`` diverges from the session row."""
    if operator.sub != session_ctx.operator_sub or operator.tenant_id != session_ctx.tenant_id:
        log.warning(
            "ui_session_identity_mismatch",
            session_sub=session_ctx.operator_sub,
            session_tenant_id=str(session_ctx.tenant_id),
            token_sub=operator.sub,
            token_tenant_id=str(operator.tenant_id),
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="ui_session_identity_mismatch",
        )


async def lift_ui_operator(session_ctx: UISessionContext) -> Operator:
    """Strictly lift the full :class:`Operator` from the BFF session row.

    Raises HTTP 401 when the session row is gone (``ui_session_required``),
    when token verification/refresh fails (including ``session_expired``),
    or when the verified token's ``sub`` or ``tenant_id`` does not match
    *session_ctx* (``ui_session_identity_mismatch``).
    """
    decrypted = await load_fresh_session(session_ctx.session_id)
    if decrypted is None:
        log.info("ui_session_gone", session_ref=session_ref(session_ctx.session_id))
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="ui_session_required",
        )
    settings = get_settings()
    _refreshed, operator = await verify_access_token_with_refresh(
        decrypted,
        expected_audience=settings.keycloak_audience,
        request_tenant=session_ctx.tenant_id,
    )
    _assert_identity_matches(operator, session_ctx)
    return operator


async def resolve_ui_operator(session_ctx: UISessionContext) -> Operator | None:
    """Re-verify the session's access token to lift the operator's role.

    Delegates to :func:`lift_ui_operator` and fails soft to ``None`` only on
    a transient verification hiccup (such as an unreachable JWKS endpoint).
    Tenant changes/removals and terminal session or identity errors
    (``session_expired``, ``ui_session_required``,
    ``ui_session_identity_mismatch``) are always re-raised.
    """
    try:
        return await lift_ui_operator(session_ctx)
    except (TenantChangedError, TenantRemovedError):
        raise
    except HTTPException as exc:
        if exc.status_code == status.HTTP_403_FORBIDDEN or (
            isinstance(exc.detail, str) and exc.detail in _PASSTHROUGH_401_DETAILS
        ):
            raise
        log.info(
            "ui_role_lift_unavailable",
            session_ref=session_ref(session_ctx.session_id),
            reason=type(exc).__name__,
        )
        return None
    except Exception as exc:
        log.info(
            "ui_role_lift_unavailable",
            session_ref=session_ref(session_ctx.session_id),
            reason=type(exc).__name__,
        )
        return None


async def is_ui_tenant_admin(session_ctx: UISessionContext) -> bool:
    """Resolve whether the session's operator is a ``tenant_admin``.

    Thin wrapper over :func:`resolve_ui_operator` returning just the admin
    verdict. Fails soft to ``False`` (operator privileges) so a gated
    affordance is disabled whenever the role lift can't complete; the
    write/replay surfaces re-check server-side, so a forged-enabled
    affordance still 403s there.
    """
    operator = await resolve_ui_operator(session_ctx)
    return operator is not None and operator.effective_tenant_role is TenantRole.TENANT_ADMIN


async def is_ui_admin_person(session_ctx: UISessionContext) -> bool:
    """Resolve whether the session's login is a person who is a tenant admin.

    The console twin of :func:`~meho_backplane.auth.operator.is_admin_person`,
    for the runbook pages that show or end the runs of other people. Fails
    soft to ``False``: a machine login, or a role lift that cannot complete,
    gets what an operator gets.
    """
    operator = await resolve_ui_operator(session_ctx)
    return operator is not None and is_admin_person(operator)


async def is_ui_operator(session_ctx: UISessionContext) -> bool:
    """Resolve whether the session's operator holds ``operator`` or higher.

    The audit API serves its rows to ``operator`` and ``tenant_admin``
    only (``require_role(TenantRole.OPERATOR)`` in ``api/v1/audit.py``).
    Console surfaces that show audit rows (#3758: the dashboard tray and
    the connector recent-operations card) use this helper to apply the
    same minimum. Fails soft to ``False``: a ``read_only`` session, or a
    role lift that cannot complete, sees no audit rows. Denying on a
    failed lift is deliberate here, unlike :func:`is_ui_tenant_admin`
    which only hides an affordance -- these surfaces return the data
    itself.
    """
    operator = await resolve_ui_operator(session_ctx)
    return operator is not None and operator.effective_tenant_role in (
        TenantRole.OPERATOR,
        TenantRole.TENANT_ADMIN,
    )
