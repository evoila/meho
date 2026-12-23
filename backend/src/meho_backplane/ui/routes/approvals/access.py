# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The checks of the console approval pages: the same checks as REST ``/api/v1/approvals``.

Every ``/ui/approvals*`` page and decision POST asks
:func:`require_ui_approvals_access`. It runs
:func:`~meho_backplane.auth.rbac.require_approvals_access` on the checked
login of the session, so a login that REST refuses (below the ``operator``
role and with no ``approver`` capability: a Reader) gets the same ``403
insufficient_role`` here, before the page reads any request. A decide
click of such a login gets that refusal too, not the dialog again.

The bell badge is the one route that does not ask it: every console page
loads the badge, so it shows no count to such a login instead.

The chat channel page asks :func:`require_ui_channel_admin`, the check of
REST ``/api/v1/approvals/chatops-channels``: a person with ``tenant_admin``.
"""

from __future__ import annotations

from fastapi import Depends

from meho_backplane.auth.operator import Operator
from meho_backplane.auth.rbac import require_approvals_access, require_human_admin
from meho_backplane.ui import roles as ui_roles
from meho_backplane.ui.auth.middleware import UISessionContext, require_ui_session

__all__ = ["require_ui_approvals_access", "require_ui_channel_admin"]


async def require_ui_approvals_access(
    session: UISessionContext = Depends(require_ui_session),
) -> UISessionContext:
    """Refuse a login that may not read approval requests, as REST does."""
    # Imported here: the routes module includes the routers that use this check.

    require_approvals_access(await ui_roles.lift_ui_operator(session))
    return session


async def require_ui_channel_admin(
    session: UISessionContext = Depends(require_ui_session),
) -> Operator:
    """The person of the session, only with ``tenant_admin``. Refuses a machine login first."""
    return require_human_admin(await ui_roles.lift_ui_operator(session))
