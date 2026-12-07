# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The passkey touch of a console approve (#6215).

With ``APPROVAL_PRESENCE_TOUCH=observe``, a console approve of a
``dangerous`` or ``destructive`` request runs a passkey touch next to the
sign-in check of today. The sign-in check still decides. The touch is only
recorded: a failed touch never blocks the approval, and the audit row of
the approval says why it failed.

The steps:

* ``GET /ui/approvals/{id}/touch`` from the approval window (an htmx
  request) makes the touch challenge of the request
  (:func:`~meho_backplane.operations.approval_presence.start_touch`) and
  shows the touch card: the request, the 6-character match code and the
  "Touch to approve" button. A normal page load of the same address shows
  the result page and makes no challenge.
* ``POST /ui/approvals/{id}/touch/start`` (session and CSRF checked, like
  every console POST) sends the browser to Keycloak with the console
  client: ``acr_values=meho-touch`` and ``nonce`` = the binding hash of
  the challenge. It does not send ``max_age=0``: that asks for the
  password again, not for the passkey.
* Keycloak sends the browser back to ``/ui/auth/callback``, the one return
  address the console client has. That route sees that the flow is a touch
  and calls :func:`handle_touch_callback`. It swaps the code for the ID
  token, checks it (:mod:`meho_backplane.ui.auth.touch_token`), marks the
  challenge used, and approves with the sign-in check of today. The audit
  row of the approval gets ``approval_auth.presence_observe``:
  ``{"result": "ok" or the reason, "challenge_id": ...}``.

The callback never makes or replaces a console session, and it stores no
token of the touch. It acts for the console session that started the
touch: the flow keeps that session's id, because a browser leaves the
``SameSite=Strict`` session cookie out when Keycloak sends it back. A
callback that carries the cookie of another console session is refused.

Both routes and the way back need the ``operator`` role
(:func:`~meho_backplane.ui.auth.middleware.require_ui_operator`). A
``read_only`` session gets ``403`` before anything is read or made.
"""

from __future__ import annotations

import uuid
from dataclasses import replace
from typing import Annotated, Final
from urllib.parse import urlencode

import httpx
import structlog
from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request, Response, status
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.auth.approval_sign_in import TOUCH_LEVEL_ACR, ApprovalAuth
from meho_backplane.auth.operator import Operator
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import ApprovalPresenceChallenge, ApprovalRequest
from meho_backplane.db.timestamps import as_utc
from meho_backplane.operations.approval_presence import (
    TouchChallengeError,
    open_touch,
    start_touch,
    touch_applies,
    use_touch,
)
from meho_backplane.operations.approval_queue import (
    MAX_REASON_LENGTH,
    ApprovalNotFoundError,
    ApprovalRequestAlreadyDecidedError,
    approval_risk_level,
)
from meho_backplane.operations.approval_rights import approve_right
from meho_backplane.policy.routing_floor import current_install_floor
from meho_backplane.settings import get_settings
from meho_backplane.ui.auth.flow import (
    OAuthFlowConfigurationError,
    OAuthFlowError,
    _verify_browser_binding,
    build_authorization_request,
    get_verifier_store,
)
from meho_backplane.ui.auth.middleware import UISessionContext, require_ui_operator
from meho_backplane.ui.auth.refresh import load_fresh_session
from meho_backplane.ui.auth.routes import (
    AUTHORIZATION_STATE_EXPIRED_DETAIL,
    clear_login_binding_cookie,
    compute_redirect_uri,
    login_binding_cookie_name,
    login_location,
    set_login_binding_cookie,
)
from meho_backplane.ui.auth.session_cookie import read_session_cookie
from meho_backplane.ui.auth.session_ref import session_ref
from meho_backplane.ui.auth.touch_token import (
    TOUCH_OK,
    TouchTokenError,
    check_touch_claims,
    fetch_touch_id_token,
    read_touch_id_token,
)
from meho_backplane.ui.auth.verifier_store import PendingFlow, TouchFlow
from meho_backplane.ui.csrf import mint_csrf_token
from meho_backplane.ui.routes.approvals import routes as _routes
from meho_backplane.ui.routes.approvals.render import set_csrf_cookie
from meho_backplane.ui.routes.approvals.run_watch import start_approved_run
from meho_backplane.ui.routes.approvals.sign_in import approve_sign_in_state
from meho_backplane.ui.templating import get_templates

__all__ = ["TOUCH_RESULT_TEXT", "build_touch_router", "handle_touch_callback", "touch_page"]

log = structlog.get_logger(__name__)

#: The role check of every touch route: ``read_only`` gets ``403``.
_require_operator = Depends(require_ui_operator)

#: What kind of session started a touch in the console (the challenge row's ``session_kind``).
_SESSION_KIND: Final[str] = "console"

#: The answer when the callback carries the cookie of another console session.
_OTHER_SESSION_DETAIL: Final[str] = (
    "approval_touch_other_session: this passkey touch was started in another "
    "console session. Open the request again and click Approve."
)

#: One plain sentence for each result of a touch, for the result page.
TOUCH_RESULT_TEXT: Final[dict[str, str]] = {
    TOUCH_OK: "Keycloak confirmed your passkey touch.",
    "keycloak_refused": "Keycloak did not finish the passkey touch.",
    "code_exchange_failed": "MEHO could not get the result of the passkey touch from Keycloak.",
    "keycloak_unreachable": "MEHO could not reach Keycloak to check the passkey touch.",
    "id_token_missing": "Keycloak sent no proof of the passkey touch.",
    "keys_unavailable": "MEHO could not load the keys of Keycloak to check the passkey touch.",
    "id_token_invalid": "MEHO could not check the proof of the passkey touch.",
    "other_person": "Another person made the passkey touch.",
    "nonce_mismatch": "The passkey touch was made for another approval.",
    "auth_time_before_challenge": "The passkey touch is older than this approval step.",
    "acr_not_touch_level": "The sign-in did not reach the passkey touch level.",
    "amr_without_passkey": "Keycloak did not name a passkey as the method of the touch.",
    "not_found": "MEHO does not know this passkey touch.",
    "used": "This passkey touch was already used.",
    "expired": "The passkey touch took too long.",
    "request_changed": "The request changed after the passkey touch was started.",
}

#: One plain sentence for each HTTP status of a refused approve, for the result page.
_REFUSED_TEXT: Final[dict[str, str]] = {
    "401": "MEHO did not approve the request: your sign-in is too old for an approval.",
    "403": "MEHO did not approve the request: you may not approve it.",
    "409": "MEHO did not approve the request: it was already decided, or its time has passed.",
}
_REFUSED_DEFAULT_TEXT: Final[str] = "MEHO did not approve the request."


def touch_page(request_id: uuid.UUID, **query: str) -> str:
    """The address of the touch page of *request_id*, with *query* when given."""
    path = f"/ui/approvals/{request_id}/touch"
    return f"{path}?{urlencode(query)}" if query else path


def _account_url() -> str:
    """The person's own account page in Keycloak, where a passkey is added."""
    return f"{str(get_settings().keycloak_issuer_url).rstrip('/')}/account/"


async def _make_challenge(
    operator: Operator, request_id: uuid.UUID
) -> ApprovalPresenceChallenge | None:
    """Make the touch challenge of *request_id*; ``None`` when the request is no longer pending."""
    async with get_sessionmaker()() as db_session:
        try:
            challenge = await start_touch(
                db_session,
                operator=operator,
                request_ids=[request_id],
                channel="web",
                session_kind=_SESSION_KIND,
            )
        except ApprovalRequestAlreadyDecidedError:
            return None
        except ApprovalNotFoundError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="approval_request_not_found"
            ) from exc
        await db_session.commit()
        return challenge


async def _render_card(
    request: Request,
    session: UISessionContext,
    request_id: uuid.UUID,
    *,
    reason: str,
    notice: str | None = None,
) -> HTMLResponse:
    """Make a touch challenge and render the touch card into the approval window.

    The card is for a person who can approve the request now. Everyone
    else gets the normal approval window, which says why not: the switch
    is off, the request is not ``dangerous`` or ``destructive``, it was
    decided in the meantime, the person may not approve it, or the sign-in
    is too old.
    """
    operator = await _routes._resolve_operator(session)
    (
        approval,
        reviewer_context,
        _delegation,
        _chain,
        _blocked,
    ) = await _routes._get_request_with_context_or_404(session, request_id)
    if not touch_applies(approval):
        return await _routes._render_detail_modal(request, session, request_id)
    right = approve_right(operator, approval, floor=await current_install_floor())
    needs_sign_in, _sign_in_url = await approve_sign_in_state(
        operator, session.session_id, _routes._APPROVALS_PATH
    )
    if not right.may_approve or needs_sign_in:
        return await _routes._render_detail_modal(request, session, request_id)
    challenge = await _make_challenge(operator, request_id)
    if challenge is None:
        return await _routes._render_detail_modal(request, session, request_id)
    csrf_token = mint_csrf_token(str(session.session_id))
    context: dict[str, object] = {
        "approval": approval,
        "risk_level": approval_risk_level(approval),
        "target_name": reviewer_context.target_name,
        "match_code": challenge.match_code,
        "challenge_id": str(challenge.id),
        "valid_seconds": get_settings().approval_presence_touch_valid_seconds,
        "reason": reason,
        "notice": notice,
        "account_url": _account_url(),
        "csrf_token": csrf_token,
    }
    response = get_templates().TemplateResponse(request, "approvals/_touch.html", context)
    set_csrf_cookie(response, csrf_token)
    return response


async def _render_page(
    request: Request,
    session: UISessionContext,
    request_id: uuid.UUID,
    *,
    touch: str,
    refused: str,
) -> HTMLResponse:
    """Render the result page: where the request is now, and how the touch went."""
    approval = await _routes._get_request_or_404(session, request_id)
    context: dict[str, object] = {
        "approval": approval,
        "touch_text": TOUCH_RESULT_TEXT.get(touch),
        "touch_ok": touch == TOUCH_OK,
        "refused_text": (_REFUSED_TEXT.get(refused, _REFUSED_DEFAULT_TEXT) if refused else None),
        "active_surface": "approvals",
        "page_title": "Passkey touch",
    }
    return get_templates().TemplateResponse(request, "approvals/touch.html", context)


async def _start(
    request: Request,
    session: UISessionContext,
    request_id: uuid.UUID,
    *,
    challenge_id: uuid.UUID,
    reason: str,
) -> Response:
    """Send the browser to Keycloak for the touch of *challenge_id*.

    A challenge that can no longer be used (it ended while the person read
    the card, or it is not this person's) gets a new card with a new match
    code. When MEHO cannot build the request to Keycloak, the card comes
    back with one sentence: the person can still approve without the
    touch, as before.
    """
    operator = await _routes._resolve_operator(session)
    async with get_sessionmaker()() as db_session:
        challenge = await open_touch(
            db_session, challenge_id, operator=operator, request_id=request_id
        )
    if challenge is None:
        return await _render_card(
            request,
            session,
            request_id,
            reason=reason,
            notice="That took too long. Here is a new match code.",
        )
    try:
        url, state, browser_binding = await build_authorization_request(
            redirect_uri=compute_redirect_uri(),
            return_to=touch_page(request_id),
            acr_values=TOUCH_LEVEL_ACR,
            nonce=challenge.binding_hash,
            session_id=session.session_id,
            touch=TouchFlow(
                challenge_id=challenge.id,
                request_id=request_id,
                tenant_id=session.tenant_id,
                reason=reason,
            ),
        )
    except (OAuthFlowConfigurationError, httpx.HTTPError) as exc:
        log.warning("ui_approval_touch_start_failed", error_class=type(exc).__name__)
        return await _render_card(
            request,
            session,
            request_id,
            reason=reason,
            notice=(
                "MEHO could not reach Keycloak for the passkey touch. "
                "You can approve without it below."
            ),
        )
    log.info(
        "ui_approval_touch_redirect",
        state=state,
        challenge_id=str(challenge.id),
        approval_request_id=str(request_id),
        session_ref=session_ref(session.session_id),
    )
    response: Response
    if _routes._is_htmx(request):
        # htmx would swap a plain redirect into the page; this header makes
        # it load the Keycloak page as a full page.
        response = Response(
            status_code=status.HTTP_204_NO_CONTENT,
            headers={"HX-Redirect": url, "cache-control": "no-store"},
        )
    else:
        response = RedirectResponse(url=url, status_code=status.HTTP_303_SEE_OTHER)
    set_login_binding_cookie(response, state, browser_binding)
    return response


def build_touch_router() -> APIRouter:
    """The two touch routes of the console: the card and the start."""
    router = APIRouter(tags=["ui-approvals"])

    @router.get("/ui/approvals/{request_id}/touch", response_class=HTMLResponse)
    async def approval_touch(
        request: Request,
        request_id: uuid.UUID,
        session: UISessionContext = _require_operator,
        reason: Annotated[str, Query(max_length=MAX_REASON_LENGTH)] = "",
        touch: Annotated[str, Query(max_length=40)] = "",
        refused: Annotated[str, Query(max_length=3)] = "",
    ) -> HTMLResponse:
        """The touch card (an htmx request), or the result page (a page load)."""
        if _routes._is_htmx(request):
            return await _render_card(request, session, request_id, reason=reason)
        return await _render_page(request, session, request_id, touch=touch, refused=refused)

    @router.post("/ui/approvals/{request_id}/touch/start")
    async def approval_touch_start(
        request: Request,
        request_id: uuid.UUID,
        challenge_id: Annotated[uuid.UUID, Form()],
        session: UISessionContext = _require_operator,
        reason: Annotated[str, Form(max_length=MAX_REASON_LENGTH)] = "",
    ) -> Response:
        """Send the browser to Keycloak for the passkey touch (delegates below)."""
        return await _start(request, session, request_id, challenge_id=challenge_id, reason=reason)

    return router


# ---------------------------------------------------------------------------
# The way back from Keycloak
# ---------------------------------------------------------------------------


async def _load_challenge(challenge_id: uuid.UUID) -> ApprovalPresenceChallenge | None:
    async with get_sessionmaker()() as db_session:
        return await db_session.get(ApprovalPresenceChallenge, challenge_id)


async def _touch_result(
    request: Request, *, pending: PendingFlow, state: str, idp_error: str | None, operator: Operator
) -> tuple[str, str]:
    """Check the touch: ``(the result, the nonce of the ID token)``.

    The result is ``ok`` or the reason the touch fails. Nothing here
    raises: in ``observe`` a failed touch is only recorded.
    """
    touch = pending.touch
    assert touch is not None
    if idp_error:
        return "keycloak_refused", ""
    try:
        id_token = await fetch_touch_id_token(
            pending=pending,
            state=state,
            authorization_response=str(request.url),
            redirect_uri=compute_redirect_uri(),
        )
        claims = await read_touch_id_token(id_token)
    except TouchTokenError as exc:
        return exc.reason, ""
    challenge = await _load_challenge(touch.challenge_id)
    if challenge is None:
        return "not_found", ""
    result = check_touch_claims(
        claims,
        sub=operator.sub,
        binding_hash=challenge.binding_hash,
        challenge_created_at=as_utc(challenge.created_at),
        leeway_seconds=get_settings().keycloak_jwt_leeway_seconds,
    )
    nonce = claims.get("nonce")
    return result, nonce if isinstance(nonce, str) else ""


async def _flow_of(request: Request, state: str) -> PendingFlow:
    """Take the touch flow of *state* from the store and check the browser that carries it.

    The same recoverable ``400`` as the login callback for an unknown or
    ended ``state`` and for a browser that did not start the flow.
    """
    pending = await get_verifier_store().pop(state)
    try:
        if pending is None or pending.touch is None or pending.session_id is None:
            raise OAuthFlowError("unknown_or_expired_state")
        _verify_browser_binding(pending, request.cookies.get(login_binding_cookie_name(state)))
    except OAuthFlowError as exc:
        log.warning("ui_approval_touch_callback_rejected", error=str(exc), state=state)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=AUTHORIZATION_STATE_EXPIRED_DETAIL
        ) from exc
    return pending


async def _session_of(request: Request, pending: PendingFlow) -> UISessionContext | None:
    """The console session that started the touch, or ``None`` when it has ended.

    A callback that carries the cookie of another console session is
    refused with ``403``: the touch belongs to the session that started it.
    """
    touch, session_id = pending.touch, pending.session_id
    assert touch is not None and session_id is not None
    cookie = read_session_cookie(request.scope)
    if cookie and cookie != str(session_id):
        log.warning("ui_approval_touch_other_session", session_ref=session_ref(session_id))
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=_OTHER_SESSION_DETAIL)
    decrypted = await load_fresh_session(session_id)
    if decrypted is None:
        return None
    return UISessionContext(
        session_id=session_id, operator_sub=decrypted.operator_sub, tenant_id=touch.tenant_id
    )


async def handle_touch_callback(
    request: Request, *, state: str, idp_error: str | None
) -> RedirectResponse:
    """Finish the passkey touch of a console approve, then approve as today.

    Called by ``/ui/auth/callback`` for a ``state`` whose flow is a touch.
    The order:

    1. Take the flow from the store and check the browser binding, as the
       login callback does. A failure is a ``400`` and nothing is approved.
    2. Find the console session that started the touch. An ended session
       goes to the login; the cookie of another session is a ``403``.
       Nothing is approved in either case.
    3. Check the role of that session, as the touch routes do. A
       ``read_only`` session is a ``403`` and nothing is approved.
    4. Check the touch. The result is ``ok`` or a reason.
    5. Approve with the sign-in check of today, in one transaction with
       the mark on the challenge. The result of the touch goes on the audit
       row. A failed touch does not stop the approve.
    6. Send the browser to the result page.
    """
    pending = await _flow_of(request, state)
    touch = pending.touch
    assert touch is not None and pending.session_id is not None
    session = await _session_of(request, pending)
    if session is None:
        return RedirectResponse(
            url=login_location(touch_page(touch.request_id)), status_code=status.HTTP_302_FOUND
        )
    await require_ui_operator(request, session)
    operator = await _routes._resolve_operator(session)
    result, nonce = await _touch_result(
        request, pending=pending, state=state, idp_error=idp_error, operator=operator
    )
    recorded = [result]

    async def _record(db_session: AsyncSession, auth: ApprovalAuth) -> ApprovalAuth:
        if recorded[0] == TOUCH_OK:
            try:
                await use_touch(db_session, touch.challenge_id, operator=operator, nonce=nonce)
            except TouchChallengeError as exc:
                recorded[0] = exc.reason
        return replace(
            auth,
            presence_observe={"result": recorded[0], "challenge_id": str(touch.challenge_id)},
        )

    query: dict[str, str] = {}
    approval: ApprovalRequest | None = None
    try:
        approval = await _routes._commit_decision(
            operator=operator,
            request_id=touch.request_id,
            decision="approved",
            reason=touch.reason,
            session_id=pending.session_id,
            amend_auth=_record,
        )
    except HTTPException as exc:
        if exc.status_code == status.HTTP_404_NOT_FOUND:
            raise
        # The answer is a redirect, so the audit row of this request says
        # that MEHO refused the approve.
        structlog.contextvars.bind_contextvars(
            audit_outcome="refused",
            audit_error={"error_code": _routes._refusal_code(exc.detail)},
        )
        query["refused"] = str(exc.status_code)
    query["touch"] = recorded[0]
    log.info(
        "ui_approval_touch_done",
        approval_request_id=str(touch.request_id),
        challenge_id=str(touch.challenge_id),
        touch_result=recorded[0],
        approved=approval is not None,
        operator_sub=operator.sub,
        session_ref=session_ref(pending.session_id),
    )
    if approval is not None:
        # The approval is saved. The run goes to the background, as after
        # a normal console approve (#5110).
        await start_approved_run(operator, approval)
    response = RedirectResponse(
        url=touch_page(touch.request_id, **query), status_code=status.HTTP_302_FOUND
    )
    clear_login_binding_cookie(response, state)
    return response
