# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The short list of REST routes a token of the approval client reaches.

``meho approvals approve`` signs the person in again in the browser and gets a
token of the approval client
(:attr:`~meho_backplane.settings.Settings.keycloak_cli_approve_client_id`,
default ``meho-cli-approve``). Only this token approves on the command line and
REST, so it must not be good for anything else: whoever gets hold of one could
otherwise start a change with it and approve that change too.

:data:`APPROVAL_TOKEN_ROUTES` holds the decisions, the reads a person needs to
decide, the ways to take a request or an approval back, and the two other calls
for which the command line opens the same sign-in: ``meho principal unblock`` on
the person's own login and ``meho connector confirm-group``. Every other route,
and ``/mcp``, answers 403 ``approval_token_route_closed``. The list is default-deny: a new route is
closed to this token until someone puts it on the list.

The console's approval client
(:attr:`~meho_backplane.settings.Settings.ui_keycloak_approve_client_id`,
default ``meho-web-approve``) signs a person in for the console only, which
keeps the token on the session. As a bearer token it opens nothing: every REST
route and ``/mcp`` answer 403 ``console_approval_token_refused``.

An install that names one client for both ``meho login`` and approvals gets no
limit: there every stored login already approves, and the limit would close the
whole command line.
"""

from __future__ import annotations

from typing import Final

import structlog
from fastapi import HTTPException, Request, status

from meho_backplane.auth.operator import Operator
from meho_backplane.settings import get_settings

__all__ = [
    "APPROVAL_TOKEN_CLOSED",
    "APPROVAL_TOKEN_ROUTES",
    "CONSOLE_APPROVAL_TOKEN_REFUSED",
    "reject_approval_token_off_its_routes",
    "reject_approval_token_on_mcp",
]

#: Routes a token of the approval client reaches, as (method, route path).
APPROVAL_TOKEN_ROUTES: Final[frozenset[tuple[str, str]]] = frozenset(
    {
        ("GET", "/api/v1/approvals"),
        ("GET", "/api/v1/approvals/{request_id}"),
        ("GET", "/api/v1/approvals/{request_id}/script"),
        ("POST", "/api/v1/approvals/{request_id}/approve"),
        ("POST", "/api/v1/approvals/{request_id}/decide"),
        ("POST", "/api/v1/approvals/{request_id}/reject"),
        ("POST", "/api/v1/approvals/{request_id}/touch-link"),
        # Not ``/rerun``: it starts a change.
        ("GET", "/api/v1/approvals/{request_id}/result"),
        ("POST", "/api/v1/approvals/{request_id}/outcome-check"),
        ("POST", "/api/v1/approvals/{request_id}/withdraw"),
        ("POST", "/api/v1/approvals/lists"),
        ("GET", "/api/v1/approvals/lists/{list_id}"),
        ("GET", "/api/v1/service-principals/run-approvals"),
        ("GET", "/api/v1/service-principals/run-approvals/{run_approval_id}"),
        ("POST", "/api/v1/service-principals/run-approvals/{run_approval_id}/approve"),
        ("POST", "/api/v1/service-principals/run-approvals/{run_approval_id}/touch-link"),
        ("POST", "/api/v1/service-principals/run-approvals/{run_approval_id}/revoke"),
        # ``meho principal unblock`` and ``meho connector confirm-group``.
        ("DELETE", "/api/v1/principals/blocked/{sub}"),
        (
            "POST",
            "/api/v1/connectors/{connector_id}/groups/{group_key}/confirm-attributes",
        ),
    }
)

#: The ``detail`` of the refusal. It starts with a code a client can match.
APPROVAL_TOKEN_CLOSED: Final[str] = (
    "approval_token_route_closed: the token of an approval sign-in is only for approvals. "
    "Use the token of `meho login` for everything else."
)

#: The ``detail`` for the token of the console's approval sign-in.
CONSOLE_APPROVAL_TOKEN_REFUSED: Final[str] = (
    "console_approval_token_refused: the token of the web console's approval sign-in is only "
    "for the console. Use the token of `meho login`."
)


def _is_approval_token(operator: Operator) -> bool:
    settings = get_settings()
    client_id = settings.keycloak_cli_approve_client_id
    return (
        bool(client_id)
        and client_id != settings.keycloak_cli_client_id
        and operator.azp == client_id
    )


def _is_console_approval_token(operator: Operator) -> bool:
    """Whether the token is of the console's approval client, used for nothing else."""
    settings = get_settings()
    client_id = settings.ui_keycloak_approve_client_id
    others = (
        settings.keycloak_cli_client_id,
        settings.keycloak_cli_approve_client_id,
        settings.ui_keycloak_client_id,
    )
    return bool(client_id) and client_id not in others and operator.azp == client_id


def _refuse(
    operator: Operator, method: str, path: str, detail: str = APPROVAL_TOKEN_CLOSED
) -> HTTPException:
    structlog.get_logger(__name__).warning(
        "approval_token_route_refused", operator_sub=operator.sub, method=method, path=path
    )
    return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail)


def reject_approval_token_off_its_routes(operator: Operator, request: Request) -> None:
    """Refuse a token of the approval client on every route that is not on its list.

    The token of the console's approval client is refused on every route.
    """
    route = (request.method.upper(), getattr(request.scope.get("route"), "path", ""))
    if _is_console_approval_token(operator):
        raise _refuse(operator, *route, CONSOLE_APPROVAL_TOKEN_REFUSED)
    if not _is_approval_token(operator):
        return
    if route not in APPROVAL_TOKEN_ROUTES:
        raise _refuse(operator, *route)


def reject_approval_token_on_mcp(operator: Operator) -> None:
    """Refuse a token of either approval client on ``/mcp``."""
    if _is_console_approval_token(operator):
        raise _refuse(operator, "POST", "/mcp", CONSOLE_APPROVAL_TOKEN_REFUSED)
    if _is_approval_token(operator):
        raise _refuse(operator, "POST", "/mcp")
