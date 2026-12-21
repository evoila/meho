# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Stub routes for the role tests. They live in the tests, not in MEHO.

Two GET routes that check :func:`~meho_backplane.auth.rbac.require_role`
end to end through the FastAPI dependency graph: a 200 path, a 403 path
and the ``insufficient_role`` log line. A test app mounts them itself
(``tests/test_auth_rbac.py`` and ``tests/integration/conftest.py``). The
shipped app has no ``/api/v1/rbac-test`` route and no setting that adds
one (#8056).

The answer carries the operator ``sub`` and tenant id, so a test can
check that the dependency passed the right :class:`Operator` through,
not just "some 200".
"""

from __future__ import annotations

from fastapi import APIRouter, Depends

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.auth.rbac import require_role

__all__ = ["router"]

router = APIRouter(prefix="/api/v1/rbac-test", tags=["rbac-test"])

# Module-level dependency singletons.
#
# ``require_role`` is a function factory: every call builds a fresh
# closure. Calling it inside a parameter default
# (``operator: Operator = Depends(require_role(...))``) trips ruff's
# B008 because the call would happen at every route-function definition
# evaluation. Building the closure once at module import gives FastAPI
# a stable reference to ``Depends`` against, matches the standard
# FastAPI pattern for parameterised dependencies, and lets B008 stay
# strict for genuine accidental-call defaults.
_require_admin = Depends(require_role(TenantRole.TENANT_ADMIN))
_require_operator = Depends(require_role(TenantRole.OPERATOR))


@router.get("/admin")
async def admin_only(operator: Operator = _require_admin) -> dict[str, str]:
    """Stub route — passes only for ``tenant_admin``.

    Used to verify that ``require_role(TENANT_ADMIN)`` rejects
    ``operator`` and ``read_only`` with HTTP 403 + the
    ``insufficient_role`` log line.
    """
    return {
        "ok": "true",
        "operator_sub": operator.sub,
        "tenant_id": str(operator.tenant_id),
    }


@router.get("/operator")
async def operator_or_admin(operator: Operator = _require_operator) -> dict[str, str]:
    """Stub route — passes for ``operator`` and ``tenant_admin``.

    Used to verify the linear-ordering rule: ``operator`` passes the
    operator-or-higher gate, ``tenant_admin`` also passes (admin >=
    operator), ``read_only`` is rejected with 403.
    """
    return {
        "ok": "true",
        "operator_sub": operator.sub,
        "tenant_id": str(operator.tenant_id),
    }
