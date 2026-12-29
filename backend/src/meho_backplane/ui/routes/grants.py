# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Unified operator-console surface for agent and service-principal grants.

The existing ``/ui/agents/grants`` surface remains the detailed, all-admin
agent-grant console.  This page is its governance-plane sibling: operators
can inspect service grants, while tenant administrators can additionally
inspect agent grants and create, elevate, or revoke either kind.  The split is
deliberate: agent-grant reads are tenant-admin-only at their backing service.

With ``APPROVAL_PRESENCE_TOUCH=required`` (#6220) issuing or revoking a
grant here shows the passkey touch card first, and the change is made only
after a good touch for exactly that change (:mod:`.grant_touch`).
"""

from __future__ import annotations

import hmac
from datetime import UTC, datetime
from typing import Any, Final, Literal
from uuid import UUID

import structlog
from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse
from pydantic import ValidationError

from meho_backplane.agents.grant_schemas import (
    AgentGrantCreate,
    AgentGrantRead,
    GrantVerdict,
)
from meho_backplane.agents.grants import AgentGrantService, validate_target_scope
from meho_backplane.agents.grants import GrantValidationError as AgentGrantValidationError
from meho_backplane.auth.operator import Operator, TenantRole, is_human_principal
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.timestamps import as_utc
from meho_backplane.operations.grant_touch import (
    GrantKind,
    grant_card,
    grant_touch_required,
    read_grant_card,
)
from meho_backplane.operations.service_grant_schemas import (
    ServiceGrantCreate,
    ServiceGrantRead,
)
from meho_backplane.operations.service_grants import (
    GrantValidationError as ServiceGrantValidationError,
)
from meho_backplane.operations.service_grants import ServicePrincipalGrantService
from meho_backplane.targets.resolver import resolve_target_by_id
from meho_backplane.ui import roles as ui_roles
from meho_backplane.ui.auth.middleware import UISessionContext, require_ui_session
from meho_backplane.ui.csrf import mint_csrf_token, set_csrf_cookie
from meho_backplane.ui.references import subject_ref
from meho_backplane.ui.routes.agents.grants.forms import (
    _service_error_to_field,
    _validation_errors_by_field,
)
from meho_backplane.ui.routes.grant_touch import (
    GrantChangeError,
    add_grant_touch_routes,
    render_grant_touch_card,
)
from meho_backplane.ui.templating import get_templates

__all__ = ["build_grants_router"]

_session = Depends(require_ui_session)

# The last grant a page may start after. The list of both kinds reads every row before it.
_MAX_OFFSET: Final = 10_000


async def _operator(session: UISessionContext = _session) -> Operator:
    operator = await ui_roles.lift_ui_operator(session)
    if operator.effective_tenant_role not in (TenantRole.OPERATOR, TenantRole.TENANT_ADMIN):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="grants_require_operator",
        )
    return operator


async def _admin(session: UISessionContext = _session) -> Operator:
    operator = await _operator(session)
    if operator.effective_tenant_role != TenantRole.TENANT_ADMIN:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="grants_require_tenant_admin",
        )
    return operator


async def _human_admin(session: UISessionContext = _session) -> Operator:
    """A tenant admin who is a person: a machine login never makes or revokes a grant here.

    The console session carries the access token of its login. An agent,
    service or runner token with the tenant-admin role still gets 403, as
    on the REST routes (#4619).
    """
    operator = await _admin(session)
    if not is_human_principal(operator):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="human_principal_required",
        )
    return operator


def _csrf(response: HTMLResponse, session: UISessionContext) -> str:
    token = mint_csrf_token(str(session.session_id))
    set_csrf_cookie(response, token)
    return token


# Fields of the "Issue grant" form that have their own place for an error
# message. The schemas name the operation op_id / op_pattern; the form calls it op.
_CREATE_FORM_FIELDS = frozenset(
    {
        "principal_sub",
        "op",
        "connector_id",
        "target_ids",
        "target_scope",
        "reason",
        "verdict",
        "expires_at",
    }
)
_SCHEMA_TO_FORM_FIELD = {"op_id": "op", "op_pattern": "op"}


# The target fields of older releases. A standing grant now names its targets in ``target_ids``.
_REMOVED_TARGET_FIELDS = ("target_id", "target_product", "target_name_pattern")
# Enough for the most targets one grant takes (50 UUIDs) with any separators.
_TARGET_IDS_TEXT_MAX = 4096


def _create_form_errors(exc: Exception) -> dict[str, str]:
    """Map a refused create to form field -> message.

    An error with no field on the form goes to ``__root__`` (the top of the
    form), so a refused form never shows no message at all. The agent grant
    service names the field in its message, so that message goes next to
    the field; the service grant errors stay at the top.
    """
    if isinstance(exc, AgentGrantValidationError):
        return {
            _SCHEMA_TO_FORM_FIELD.get(key, key): message
            for key, message in _service_error_to_field(exc.message).items()
        }
    if not isinstance(exc, ValidationError):
        return {"__root__": str(exc)}
    errors: dict[str, str] = {}
    unplaced: list[str] = []
    for key, message in _validation_errors_by_field(exc).items():
        field = _SCHEMA_TO_FORM_FIELD.get(key, key)
        if field in _CREATE_FORM_FIELDS:
            errors.setdefault(field, message)
        elif field == "__root__":
            unplaced.append(message)
        else:
            unplaced.append(f"{field}: {message}")
    if unplaced:
        errors["__root__"] = " ".join(unplaced)
    return errors


def _iso(raw: str | None) -> datetime | str | None:
    if raw is None or not raw.strip():
        return None
    try:
        return datetime.fromisoformat(raw.strip())
    except ValueError:
        return raw.strip()


async def _target_label(target_id: UUID, tenant_id: UUID) -> str:
    """Resolve a concrete target through the tenant-scoped resolver."""
    async with get_sessionmaker()() as db_session:
        target = await resolve_target_by_id(db_session, tenant_id, target_id)
    return target.name if target else str(target_id)


async def _agent_row(grant: AgentGrantRead, tenant_id: UUID) -> dict[str, object]:
    target_scope = None if grant.target_scope == "*" else grant.target_scope
    try:
        target = await _target_label(UUID(target_scope), tenant_id) if target_scope else None
    except ValueError:
        target = target_scope
    return {
        "id": str(grant.id),
        "kind": "agent",
        "subject": subject_ref(grant.principal_sub, grant.principal_name),
        "op": grant.op_pattern,
        "connector": None,
        "target": target or "any target",
        "allows": grant.verdict,
        "effect": "expired" if _is_past(grant.expires_at) else "active",
        "remediation": None,
        "created_by": grant.created_by_sub,
        "created_at": grant.created_at,
        "expires_at": grant.expires_at,
    }


def _is_past(at: datetime | None) -> bool:
    # SQLite returns a naive datetime for a timezone-aware column; treat it
    # as UTC so the expiry comparison works on every database.
    until = as_utc(at)
    return until is not None and until <= datetime.now(UTC)


async def _service_row(grant: ServiceGrantRead, tenant_id: UUID) -> dict[str, object]:
    effect = "active"
    if grant.revoked_at is not None:
        effect = "revoked"
    elif _is_past(grant.expires_at):
        effect = "expired"
    elif grant.orphaned:
        effect = "orphaned"
    return {
        "id": str(grant.id),
        "kind": "service",
        "subject": subject_ref(grant.principal_sub, None),
        "op": grant.op_id,
        "connector": grant.connector_id,
        "target": (
            await _target_label(grant.target_id, tenant_id) if grant.target_id else "targetless"
        ),
        "allows": GrantVerdict.AUTO_EXECUTE.value,
        "effect": effect,
        "remediation": grant.orphan_remediation,
        "created_by": grant.created_by_sub,
        "created_at": grant.created_at,
        "expires_at": grant.expires_at,
    }


async def _grant_rows(
    operator: Operator,
    tenant_id: UUID,
    *,
    kind: str,
    principal: str | None,
    include_expired: bool,
    include_revoked: bool,
    offset: int,
    limit: int,
) -> tuple[list[dict[str, object]], bool]:
    """One page of the grants of both kinds, newest first, and whether more follow.

    Only a tenant admin gets agent grants. The database cuts the page of a
    single kind. For both kinds together, each one gives its newest rows up to
    the end of the page, so no grant is missing between two pages.
    """
    services = kind != "agent"
    agents = kind != "service" and operator.effective_tenant_role == TenantRole.TENANT_ADMIN
    skipped = 0 if services and agents else offset
    start = offset - skipped
    window: dict[str, Any] = {
        "principal_sub": principal,
        "include_expired": include_expired,
        "offset": skipped,
        "limit": start + limit + 1,
    }
    found: list[AgentGrantRead | ServiceGrantRead] = []
    if services:
        found += await ServicePrincipalGrantService().list_(
            tenant_id, include_revoked=include_revoked, **window
        )
    if agents:
        found += await AgentGrantService().list_(tenant_id, **window)
    # The order of both queries, with the id for grants of the same moment.
    found.sort(key=lambda grant: (as_utc(grant.created_at), grant.id.hex), reverse=True)
    rows = [
        await _agent_row(grant, tenant_id)
        if isinstance(grant, AgentGrantRead)
        else await _service_row(grant, tenant_id)
        for grant in found[start : start + limit]
    ]
    return rows, len(found) > start + limit


async def _index(
    request: Request,
    kind: Literal["", "agent", "service"] = Query(default=""),
    principal: str | None = Query(default=None, max_length=512),
    include_expired: bool = Query(default=False),
    include_revoked: bool = Query(default=False),
    offset: int = Query(default=0, ge=0, le=_MAX_OFFSET),
    limit: int = Query(default=100, ge=1, le=500),
    session: UISessionContext = _session,
    operator: Operator = Depends(_operator),
) -> HTMLResponse:
    principal = (principal or "").strip()
    rows, has_next = await _grant_rows(
        operator,
        session.tenant_id,
        kind=kind,
        principal=principal or None,
        include_expired=include_expired,
        include_revoked=include_revoked,
        offset=offset,
        limit=limit,
    )
    csrf_token = mint_csrf_token(str(session.session_id))
    context = {
        "page_title": "Permission grants",
        "active_surface": "grants",
        "can_write": operator.effective_tenant_role == TenantRole.TENANT_ADMIN,
        "rows": rows,
        "kind": kind,
        "principal": principal,
        "include_expired": include_expired,
        "include_revoked": include_revoked,
        "offset": offset,
        "limit": limit,
        "has_next": has_next,
        "next_page": has_next and offset + limit <= _MAX_OFFSET,
        "csrf_token": csrf_token,
    }
    response = get_templates().TemplateResponse(request, "grants/index.html", context)
    set_csrf_cookie(response, csrf_token)
    return response


def _modal_context(session: UISessionContext) -> dict[str, object]:
    return {
        "csrf_token": mint_csrf_token(str(session.session_id)),
        "verdicts": [v.value for v in GrantVerdict],
    }


async def _create_modal(request: Request, session: UISessionContext = _session) -> HTMLResponse:
    response = get_templates().TemplateResponse(
        request, "grants/_create.html", _modal_context(session)
    )
    _csrf(response, session)
    return response


async def _create(
    request: Request,
    kind: str = Form(default=""),
    principal_sub: str = Form(default=""),
    op: str = Form(default=""),
    connector_id: str = Form(default=""),
    target_ids: str | None = Form(default=None),
    target_scope: str | None = Form(default=None),
    reason: str | None = Form(default=None),
    verdict: str = Form(default="deny"),
    expires_at: str | None = Form(default=None),
    session: UISessionContext = _session,
    operator: Operator = Depends(_human_admin),
) -> HTMLResponse:
    try:
        payload: AgentGrantCreate | ServiceGrantCreate
        if kind == "agent":
            payload = AgentGrantCreate.model_validate(
                {
                    "principal_sub": principal_sub,
                    "op_pattern": op,
                    "target_scope": target_scope or None,
                    "verdict": verdict,
                    "expires_at": _iso(expires_at),
                }
            )
            # Before the touch card, so a target the grant service refuses makes no challenge row.
            validate_target_scope(payload.target_scope)
        elif kind == "service":
            if len(target_ids or "") > _TARGET_IDS_TEXT_MAX:
                raise ValueError(
                    f"The targets box takes at most {_TARGET_IDS_TEXT_MAX} characters."
                )
            # A form of an older page can still send a removed target field. Refuse it, so the
            # form never makes a grant with no target in its place.
            form = await request.form()
            removed = [key for key in _REMOVED_TARGET_FIELDS if key in form]
            if removed:
                raise ValueError(
                    f"This form is from an older page and sends {', '.join(removed)}. Reload the "
                    "page. A grant names each target by its UUID in the Targets box."
                )
            payload = ServiceGrantCreate.model_validate(
                {
                    "principal_sub": principal_sub,
                    "op_id": op,
                    "connector_id": connector_id,
                    "target_ids": (target_ids or "").replace(",", " ").split(),
                    "reason": reason or "",
                    "expires_at": _iso(expires_at),
                }
            )
        else:
            raise ValueError("choose agent or service grant")
        if grant_touch_required():
            # The grant is made after a good passkey touch for exactly these fields.
            grant_kind: GrantKind = "agent" if kind == "agent" else "service"
            card = _card_of(grant_kind, payload)
            return await render_grant_touch_card(request, session, operator, card)
        await _write_create(kind, payload, session, operator)
    except (
        ValidationError,
        AgentGrantValidationError,
        ServiceGrantValidationError,
        ValueError,
    ) as exc:
        form_kind = kind if kind in {"agent", "service"} else "agent"
        errors = _create_form_errors(exc)
        response = get_templates().TemplateResponse(
            request,
            "grants/_create.html",
            {
                **_modal_context(session),
                "errors": errors,
                "values": {
                    "kind": form_kind,
                    "principal_sub": principal_sub,
                    "op": op,
                    "connector_id": connector_id,
                    "target_ids": target_ids or "",
                    "target_scope": target_scope or "",
                    "reason": reason or "",
                    "verdict": verdict,
                    "expires_at": expires_at or "",
                },
            },
            status_code=422,
        )
        _csrf(response, session)
        return response
    return HTMLResponse(status_code=204, headers={"HX-Redirect": "/ui/grants"})


async def _write_create(
    kind: str,
    payload: AgentGrantCreate | ServiceGrantCreate,
    session: UISessionContext,
    operator: Operator,
) -> None:
    """Make the grant of a checked create form."""
    if kind == "agent" and isinstance(payload, AgentGrantCreate):
        await AgentGrantService().grant(session.tenant_id, session.operator_sub, payload)
    elif kind == "service" and isinstance(payload, ServiceGrantCreate):
        structlog.contextvars.bind_contextvars(
            audit_op_id="service_grant.create",
            audit_op_class="write",
            row_is_audit_query=False,
            audit_agent_name=payload.principal_sub,
            audit_created_via="console",
        )
        await ServicePrincipalGrantService().create(
            session.tenant_id,
            session.operator_sub,
            payload,
            from_console=True,
            creator_role=operator.effective_tenant_role,
            creator_platform_admin=operator.platform_admin,
        )
    else:
        raise ValueError("choose agent or service grant")


async def _write_revoke(kind: str, grant_id: UUID, session: UISessionContext) -> bool:
    """Revoke one grant of the session's tenant; ``False`` when there is none."""
    if kind == "agent":
        return await AgentGrantService().revoke(session.tenant_id, grant_id)
    if kind == "service":
        structlog.contextvars.bind_contextvars(
            audit_op_id="service_grant.revoke",
            audit_op_class="write",
            row_is_audit_query=False,
        )
        return await ServicePrincipalGrantService().revoke(
            session.tenant_id, grant_id, session.operator_sub
        )
    return False


async def _grant_exists(kind: str, grant_id: UUID, tenant_id: UUID) -> bool:
    """Whether the tenant has a grant of *kind* with *grant_id* to revoke."""
    if kind == "agent":
        return await AgentGrantService().get(tenant_id, grant_id) is not None
    if kind == "service":
        found = await ServicePrincipalGrantService().get(tenant_id, grant_id)
        return found is not None and found.revoked_at is None
    return False


async def _revoke(
    request: Request,
    kind: str,
    grant_id: UUID,
    session: UISessionContext = _session,
    operator: Operator = Depends(_human_admin),
) -> HTMLResponse:
    if grant_touch_required():
        # The grant is revoked after a good passkey touch for this grant id.
        if kind not in ("agent", "service") or not await _grant_exists(
            kind, grant_id, session.tenant_id
        ):
            raise HTTPException(status_code=404, detail="grant_not_found")
        revoke_kind: GrantKind = "agent" if kind == "agent" else "service"
        card = _card_of(revoke_kind, grant_id)
        return await render_grant_touch_card(request, session, operator, card)
    if not await _write_revoke(kind, grant_id, session):
        raise HTTPException(status_code=404, detail="grant_not_found")
    return HTMLResponse(status_code=204, headers={"HX-Redirect": "/ui/grants"})


#: The keys of a grant card, by its action (:func:`grant_card`).
_CARD_KEYS: Final[dict[str, frozenset[str]]] = {
    "create": frozenset({"kind", "action", "grant"}),
    "revoke": frozenset({"kind", "action", "grant_id"}),
}

_CARD_INVALID: Final[str] = "MEHO did not make the grant change: it is not a valid grant change."


def _read_change(
    change: dict[str, object],
) -> tuple[GrantKind, AgentGrantCreate | ServiceGrantCreate | UUID]:
    """The kind and the checked content of a grant card's change.

    A create gives its checked create fields, a revoke its grant id. A
    change that MEHO does not make (another kind or action, other keys,
    fields the create form refuses, an agent target that is neither ``*``
    nor a UUID, a grant id that is no UUID) raises
    :class:`GrantChangeError` 422.
    """
    kind = change.get("kind")
    action = change.get("action")
    keys = _CARD_KEYS.get(action) if isinstance(action, str) else None
    if kind not in ("agent", "service") or keys is None or set(change) != keys:
        raise GrantChangeError(422, _CARD_INVALID)
    grant_kind: GrantKind = "agent" if kind == "agent" else "service"
    try:
        if action == "revoke":
            return grant_kind, UUID(str(change["grant_id"]))
        if grant_kind == "service":
            return grant_kind, ServiceGrantCreate.model_validate(change["grant"])
        agent_fields = AgentGrantCreate.model_validate(change["grant"])
        validate_target_scope(agent_fields.target_scope)
        return grant_kind, agent_fields
    except (ValidationError, ValueError, AgentGrantValidationError) as exc:
        raise GrantChangeError(422, _CARD_INVALID) from exc


def _card_of(kind: GrantKind, change: AgentGrantCreate | ServiceGrantCreate | UUID) -> str:
    """The canonical card of a checked grant change (:func:`grant_card`)."""
    if isinstance(change, UUID):
        return grant_card(kind, "revoke", grant_id=change)
    return grant_card(kind, "create", fields=change.model_dump(mode="json"))


async def _check_card(session: UISessionContext, card: str) -> None:
    """Check a grant card the browser sent back, before a touch starts.

    The card must be one MEHO makes: a valid change (:func:`_read_change`)
    whose canonical text is exactly *card*, so the person saw what is
    checked. A revoke must name a grant of the session's tenant. Else
    :class:`GrantChangeError`: 422 for a card MEHO did not make, 404 for a
    grant that is not there.
    """
    try:
        change = read_grant_card(card)
    except ValueError as exc:
        raise GrantChangeError(422, _CARD_INVALID) from exc
    kind, checked = _read_change(change)
    if not hmac.compare_digest(_card_of(kind, checked).encode(), card.encode()):
        raise GrantChangeError(422, _CARD_INVALID)
    if isinstance(checked, UUID) and not await _grant_exists(kind, checked, session.tenant_id):
        raise GrantChangeError(404, "MEHO did not revoke the grant: it is not there.")


async def _apply_change(
    session: UISessionContext, operator: Operator, change: dict[str, object]
) -> None:
    """Make the grant change of a good passkey touch (:mod:`.grant_touch`).

    The change is the one the person saw on the touch card, checked
    against the hash of the touch. A refused change raises
    :class:`~meho_backplane.ui.routes.grant_touch.GrantChangeError`: 422
    for a change MEHO does not make, 404 for a grant that is gone.
    """
    kind, checked = _read_change(change)
    if isinstance(checked, UUID):
        bind_op = "agent.grant.revoke" if kind == "agent" else "service_grant.revoke"
        structlog.contextvars.bind_contextvars(
            audit_op_id=bind_op, audit_op_class="write", row_is_audit_query=False
        )
        if not await _write_revoke(kind, checked, session):
            raise GrantChangeError(404, "MEHO did not revoke the grant: it is not there anymore.")
        return
    if kind == "agent":
        structlog.contextvars.bind_contextvars(
            audit_op_id="agent.grant.create", audit_op_class="write", row_is_audit_query=False
        )
    try:
        await _write_create(kind, checked, session, operator)
    except (AgentGrantValidationError, ServiceGrantValidationError, ValueError) as exc:
        message = getattr(exc, "message", None) or str(exc)
        raise GrantChangeError(422, f"MEHO did not make the grant: {message}") from exc


def build_grants_router() -> APIRouter:
    router = APIRouter(tags=["ui-grants"])
    router.add_api_route("/ui/grants", _index, methods=["GET"], response_class=HTMLResponse)
    router.add_api_route(
        "/ui/grants/create",
        _create_modal,
        methods=["GET"],
        response_class=HTMLResponse,
        dependencies=[Depends(_admin)],
    )
    router.add_api_route(
        "/ui/grants/create", _create, methods=["POST"], response_class=HTMLResponse
    )
    router.add_api_route(
        "/ui/grants/{kind}/{grant_id}/revoke",
        _revoke,
        methods=["POST"],
        response_class=HTMLResponse,
    )
    add_grant_touch_routes(
        router, human_admin=_human_admin, check_card=_check_card, apply_change=_apply_change
    )
    return router
