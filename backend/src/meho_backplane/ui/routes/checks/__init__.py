# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Health & Sensors: the check dashboards and the Sensors of a tenant.

* :mod:`~meho_backplane.ui.routes.checks.list_view` -- ``GET /ui/checks``: one
  page with a count for each state, the dashboards and every Sensor, also those
  on no dashboard. The old address ``/ui/sensors`` leads to it.
* :mod:`~meho_backplane.ui.routes.checks.detail` -- ``GET
  /ui/checks/{dashboard_id}``: one dashboard with its members. An id of another
  tenant is 404.
* :mod:`~meho_backplane.ui.routes.checks.views` -- the rows and the words for the
  states, shared by both.

The pages read with the services of the REST routes: a browser has only the
session cookie, and the REST routes want a token. They need the ``operator`` role.
They change nothing: ``meho sensor`` and ``meho dashboard`` create and delete.
"""

from __future__ import annotations

from fastapi import APIRouter

from meho_backplane.ui.routes.checks.detail import build_detail_router
from meho_backplane.ui.routes.checks.list_view import build_list_router

__all__ = ["build_checks_router"]


def build_checks_router() -> APIRouter:
    """Aggregate the checks UI routes into one ``/ui/checks*`` router.

    Factory function (not a module-level constant) so a test app can construct
    parallel routers without sharing route state -- the chassis convention
    every surface router follows. The literal ``GET /ui/checks`` list route is
    registered before the parametrised ``GET /ui/checks/{dashboard_id}``
    detail route so a first-match-wins lookup never shadows the list path.
    """
    router = APIRouter()
    router.include_router(build_list_router())
    router.include_router(build_detail_router())
    return router
