# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Test helper: let the console ``operator`` role check pass without a real token.

Many console tests seed a session row with a made-up access token and test
page content, not the role check. Pages behind
:func:`~meho_backplane.ui.auth.middleware.require_ui_operator` verify the
role in that token, so those tests call :func:`allow_ui_operator_role` from
an autouse fixture.

Only the ``operator`` minimum is relaxed. The ``tenant_admin`` check
(:func:`~meho_backplane.ui.auth.middleware.require_ui_admin`) still runs for
real, so a test that expects ``403`` on an admin page keeps working. The
role check itself is tested with real tokens in
``test_ui_operator_read_floor.py``.

The topology table, graph and node drawer read the whole login from the same
token, to know which nodes it may see. For them the made-up token counts as a
person with the ``operator`` role. ``test_ui_topology_table_scope.py`` tests
that read with real tokens.
"""

from __future__ import annotations

from typing import Any

import pytest

from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.ui.auth import middleware
from meho_backplane.ui.auth.middleware import UISessionContext
from meho_backplane.ui.routes.topology import read_access


def allow_ui_operator_role(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make ``require_ui_operator`` pass for any session; keep every other role check."""
    real_check = middleware._require_ui_role

    async def _check(
        session: UISessionContext,
        *,
        minimum: TenantRole,
        detail: str,
        log_prefix: str,
        is_change: bool = False,
        **more: Any,
    ) -> UISessionContext:
        if minimum is TenantRole.OPERATOR:
            return session
        return await real_check(
            session,
            minimum=minimum,
            detail=detail,
            log_prefix=log_prefix,
            is_change=is_change,
            **more,
        )

    async def _person(session: UISessionContext) -> Operator:
        return Operator(
            sub=session.operator_sub,
            raw_jwt="made-up-token",
            tenant_id=session.tenant_id,
            tenant_role=TenantRole.OPERATOR,
            principal_kind=PrincipalKind.USER,
        )

    monkeypatch.setattr(middleware, "_require_ui_role", _check)
    monkeypatch.setattr(read_access, "lift_ui_operator", _person)
