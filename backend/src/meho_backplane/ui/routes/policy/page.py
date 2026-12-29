# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``GET /ui/policy`` -- the tenant's policy, and the forms that change it.

``GET /ui/policy/risk-levels`` shows, with the same checks, what a call at each
risk level does and who approves it, and the risk-level edits of the install and
of this tenant, for a Platform Admin too. The rows are those of the override report
(:func:`~meho_backplane.api.v1.operation_overrides.load_override_rows`,
which calls :func:`~meho_backplane.operations.op_policy.list_overrides`).

The policy page shows:

* the agent grid: for personal agents and service agents, whether a
  ``caution`` and a ``dangerous`` call runs or waits, the outer limit of the
  install, and the stricter approvals by risk level
  (:func:`~meho_backplane.policy.model.cells_of`). A rule above the outer
  limit shows "wait", as for a real call
  (:func:`~meho_backplane.policy.model.decide`);
* the agent rules of the tenant's file, with their roles and connectors
  (:func:`~meho_backplane.policy.agent_rules.rules_from_document`);
* the imported files of the tenant, newest first
  (:func:`~meho_backplane.policy.service.list_history`);
* the file form (preview, then ask to import) and the explain form
  (:mod:`meho_backplane.ui.routes.policy.edit`);
* the outer limits of the install. Only a Platform Admin gets the form that
  changes them (:mod:`meho_backplane.ui.routes.policy.limits_edit`);
* the stricter approvals of the tenant's file, by risk level and by operation.
  A person who may edit gets forms for them and for one agent rule at a time
  (:mod:`meho_backplane.ui.routes.policy.tenant_edit`);
* where each setting lives: this page, the grants page and the connector pages;
* the fixed rules (:data:`~meho_backplane.policy.fixed_rules.FIXED_RULES`),
  each with its id ``floor:<id>`` and its sentence. They hold whatever the
  policy says.

The page itself changes nothing: an import waits for approval. When a
stored part of the policy cannot be read, the page says so first: every
call waits, only a Platform Admin may approve, and a Platform Admin must
store the policy again.

The checks, in this order:

1. the read floor of every console page
   (:func:`~meho_backplane.ui.auth.middleware.require_ui_operator`): a
   ``read_only`` session gets ``403 operator_required``;
2. the check of the override report
   (:func:`~meho_backplane.ui.routes.connectors.operator.resolve_operator_or_403`,
   ``tenant_admin``, a Platform Admin counts as one): anyone else gets
   ``403``. The forms ask the same two checks.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse

from meho_backplane.api.v1.operation_overrides import load_override_rows
from meho_backplane.auth.operator import Operator, is_human_principal
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import TenantPolicy
from meho_backplane.operations.approval_queue import load_approve_policy
from meho_backplane.operations.attribute_rules import LEVELS
from meho_backplane.policy import fixed_rules
from meho_backplane.policy.agent_rules import read_rules_from_document
from meho_backplane.policy.approvals_part import APPROVER_ROLES
from meho_backplane.policy.approve_rule import roles_that_may_approve
from meho_backplane.policy.document import canonical_sha256
from meho_backplane.policy.install_limits import (
    InstallPolicyNotReadableError,
    readable_install_document,
)
from meho_backplane.policy.limits import LIMIT_LEVELS
from meho_backplane.policy.model import (
    AGENT_COLUMNS,
    CELL_LEVELS,
    AgentColumn,
    AgentLimits,
    Cell,
    PolicyCells,
    cells_of,
    decide,
)
from meho_backplane.policy.service import KEEP_REVISIONS, builtin_install_document, list_history
from meho_backplane.policy.store import _documents
from meho_backplane.policy.tenant_edit import (
    TenantPolicyNotReadableError,
    readable_tenant_document,
)
from meho_backplane.ui.auth.middleware import UISessionContext, require_ui_operator
from meho_backplane.ui.csrf import mint_csrf_token, set_csrf_cookie
from meho_backplane.ui.routes.policy.edit import (
    POLICY_NEEDS_ADMIN,
    explain_form,
    explain_logins,
    import_file,
    preview_file,
    resolve_policy_admin,
)
from meho_backplane.ui.routes.policy.limits_edit import ask_limits, preview_limits
from meho_backplane.ui.routes.policy.tenant_edit import (
    approver_choices,
    preview_approvals,
    preview_rule,
    rule_form,
)
from meho_backplane.ui.templating import get_templates

__all__ = ["POLICY_NEEDS_ADMIN", "build_policy_router"]

_require_operator_dep = Depends(require_ui_operator)


async def _policy_page(
    request: Request,
    session_ctx: UISessionContext = _require_operator_dep,
) -> HTMLResponse:
    """Render the page, after the checks of the module docstring."""
    operator = await resolve_policy_admin(request, session_ctx)
    # A stored part that cannot be read: the place in words, else "".
    not_readable = (await load_approve_policy(operator.tenant_id)).not_readable_in()
    csrf_token = mint_csrf_token(str(session_ctx.session_id))
    response = get_templates().TemplateResponse(
        request,
        "policy/index.html",
        {
            **await _stored_policy(operator),
            "csrf_token": csrf_token,
            "active_surface": "policy",
            "fixed_rules": [
                (f"floor:{rule_id}", sentence)
                for rule_id, sentence in fixed_rules.FIXED_RULES.items()
            ],
            "policy_not_readable": not_readable,
            "may_edit": is_human_principal(operator),
            "may_edit_limits": operator.platform_admin and is_human_principal(operator),
        },
    )
    set_csrf_cookie(response, csrf_token)
    return response


async def _risk_levels_page(
    request: Request,
    session_ctx: UISessionContext = _require_operator_dep,
) -> HTMLResponse:
    """Render what each risk level means here, and the risk-level edits."""
    operator = await resolve_policy_admin(request, session_ctx)
    # The files the approve rule itself reads, so a mistake in another part of
    # the policy never shows a lower role than the one MEHO asks for.
    policy = await load_approve_policy(operator.tenant_id)
    stricter = policy.stricter("")
    return get_templates().TemplateResponse(
        request,
        "policy/risk_levels.html",
        {
            **await _stored_policy(operator),
            "active_surface": "risk-levels",
            "approvers": {
                level: roles_that_may_approve(level, relation="other_person", stricter=stricter)[0]
                for level in LEVELS
            },
            "rows": await load_override_rows(
                operator, reduced_approval=False, this_tenant_only=True
            ),
            "policy_not_readable": policy.not_readable_in(),
        },
    )


async def _stored_policy(operator: Operator) -> dict[str, Any]:
    """The agent grid, the agent rules and the imported files of the tenant."""
    async with get_sessionmaker()() as session:
        install, tenant = await _documents(session, operator.tenant_id)
        history = await list_history(
            session, scope="tenant", tenant_id=operator.tenant_id, limit=KEEP_REVISIONS
        )
    install_document = install.document if install is not None else builtin_install_document()
    tenant_document = tenant.document if tenant is not None else None
    cells, limits, stricter = cells_of(install_document, tenant_document)
    agent_rules, agent_rules_mistakes = read_rules_from_document(tenant_document)
    if stricter.not_readable:
        cells, _, _ = cells_of(builtin_install_document(), None)
    return {
        **_tenant_edit(install_document, tenant),
        "grid": [
            (
                column,
                [_runs_or_waits(level, column, cells, limits) for level in CELL_LEVELS],
                getattr(limits, column),
            )
            for column in AGENT_COLUMNS
        ],
        "grid_levels": CELL_LEVELS,
        "limit_levels": LIMIT_LEVELS,
        "install_limits_error": _install_limits_error(install_document),
        "stricter_levels": dict(stricter.levels),
        "agent_rules": agent_rules,
        "agent_rules_error": (
            "The stored rules for agents cannot be read, so no agent rule applies. "
            "Import a readable tenant policy file again."
            if agent_rules_mistakes
            else ""
        ),
        "history": history,
    }


def _runs_or_waits(
    level: str, column: AgentColumn, cells: PolicyCells, limits: AgentLimits
) -> Cell:
    """What a call does with the rules inside the outer limit, as the dispatcher decides it.

    A rule can stand above the limit: the limit was lowered later, or it cannot
    be read and counts as ``safe``. ``Admin`` has the highest role limit, so
    only the rules and the outer limit can make the call wait here.
    """
    return decide(level, column, "Admin", cells, limits, None, None, always_waits=False).answer


def _tenant_edit(install_document: Any, tenant: TenantPolicy | None) -> dict[str, Any]:
    """What the forms of the tenant's policy show, or why they cannot change it."""
    try:
        document, error = readable_tenant_document(tenant), ""
    except TenantPolicyNotReadableError as exc:
        document, error = {}, str(exc)
    return {
        "tenant_edit_error": error,
        "tenant_based_on": canonical_sha256(document, scope="tenant"),
        "approver_choices": approver_choices(install_document, document),
        "approver_roles": APPROVER_ROLES,
        "operation_rules": (document.get("approvals") or {}).get("operations") or [],
    }


def _install_limits_error(install_document: Any) -> str:
    """Why the limits form cannot change the stored policy of the install, or ``""``."""
    try:
        readable_install_document(install_document)
    except InstallPolicyNotReadableError as exc:
        return str(exc)
    return ""


def build_policy_router() -> APIRouter:
    """Construct the policy page router (a factory, like its siblings)."""
    router = APIRouter(tags=["ui-policy"])
    routes: list[tuple[str, Any, str]] = [
        ("/ui/policy", _policy_page, "GET"),
        ("/ui/policy/risk-levels", _risk_levels_page, "GET"),
        ("/ui/policy/file/preview", preview_file, "POST"),
        ("/ui/policy/file/import", import_file, "POST"),
        ("/ui/policy/limits/preview", preview_limits, "POST"),
        ("/ui/policy/limits/request", ask_limits, "POST"),
        ("/ui/policy/agents/form", rule_form, "GET"),
        ("/ui/policy/agents/preview", preview_rule, "POST"),
        ("/ui/policy/approvals/preview", preview_approvals, "POST"),
        ("/ui/policy/explain", explain_form, "POST"),
        ("/ui/policy/explain/logins", explain_logins, "GET"),
    ]
    for path, endpoint, method in routes:
        router.add_api_route(
            path,
            endpoint,
            methods=[method],
            response_class=HTMLResponse,
            # HTML for the browser; it stays out of the API file and the Go client.
            include_in_schema=False,
        )
    return router
