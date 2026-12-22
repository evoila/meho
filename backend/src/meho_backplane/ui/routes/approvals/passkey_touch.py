# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The passkey touch right on the approvals page, with no trip to Keycloak.

A person who added a passkey on the account page (``/ui/account``) clicks
**Approve** in the approval window. The browser asks for the passkey
(Touch ID, Face ID, Windows Hello or a security key) at once, on the same
page, and the approval window shows the result in place. The page of a
command-line link does the same from its touch card, where the person
first compares the match code.

* ``POST /ui/approvals/{id}/passkey/begin`` answers the options for
  ``navigator.credentials.get()`` as JSON. The options ask for user
  verification and allow only the person's passkeys in this tenant. The
  touch card sends ``challenge_id``, its touch challenge. The approval
  window sends ``card_hash``, the hash of the request as the window showed
  it: MEHO makes the touch challenge and refuses when the hash is not the
  one of the stored request. The header :data:`TOUCH_CHALLENGE_HEADER`
  names the touch challenge.
* ``POST /ui/approvals/{id}/passkey/finish`` (form fields
  ``challenge_id``, ``credential``: the browser's answer as JSON text, and
  ``reason``) checks the touch and approves. The answer is the outcome
  card, swapped into the approval window.

The passkey challenge carries :func:`passkey_binding`: a hash of the touch
challenge, the request, the tenant, the person, the binding hash and the
card hash. So a touch counts only for the card the person saw, in this
tenant, once, and only until the touch challenge ends. The approve then
marks the touch challenge used in the same transaction
(:func:`~meho_backplane.operations.approval_presence.use_touch`), which
refuses it when the request changed after the card was shown.

Every failure approves nothing, with ``APPROVAL_PRESENCE_TOUCH=observe``
too: a passkey answer MEHO did not accept, a used or old challenge, a
changed request. The touch card comes back with one sentence and a new
match code, with status 400, 409 or 503 and the header
:data:`PASSKEY_REFUSED_HEADER` (``approval-passkey-touch.js`` swaps it in).

The audit row of the approve names the touch: ``touch_method``
``webauthn`` and MEHO's id of the passkey (never the credential id of the
device). With ``required`` it is the ``presence`` block of a
``passkey_touch`` approve; with ``observe`` it is ``presence_observe``.

Both routes need the ``operator`` role, the CSRF token, and a person: the
robot login of test mode or a machine login gets ``403``. With the switch
``off`` no touch starts. Both stay out of the OpenAPI document.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
import uuid
from dataclasses import replace
from typing import Annotated, Final

import structlog
from fastapi import APIRouter, Depends, Form, HTTPException, Request, status
from fastapi.responses import PlainTextResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.auth.approval_sign_in import TOUCH_AMR, ApprovalAuth, TouchPresence
from meho_backplane.auth.operator import Operator, PrincipalKind
from meho_backplane.auth.webauthn_service import (
    PasskeyError,
    PasskeyRefusedError,
    begin_assertion,
    verify_assertion,
)
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import ApprovalPresenceChallenge
from meho_backplane.operations.approval_context import (
    CompositeRiskLookupError,
    resolve_composite_context,
)
from meho_backplane.operations.approval_presence import (
    TouchChallengeError,
    open_touch,
    start_touch,
    touch_binding,
    use_touch,
)
from meho_backplane.operations.approval_queue import (
    MAX_REASON_LENGTH,
    ApprovalNotFoundError,
    ApprovalRequestAlreadyDecidedError,
    get_request,
)
from meho_backplane.settings import get_settings
from meho_backplane.ui import roles as ui_roles
from meho_backplane.ui.auth.middleware import UISessionContext, require_ui_operator
from meho_backplane.ui.auth.session_ref import session_ref
from meho_backplane.ui.auth.touch_token import TOUCH_OK
from meho_backplane.ui.routes.approvals import routes as _routes
from meho_backplane.ui.routes.approvals import touch as _touch
from meho_backplane.ui.routes.approvals.step_limit import mark_refused, refuse_touch_start
from meho_backplane.yolo_mode import is_test_mode_robot

__all__ = [
    "PASSKEY_BINDING_ALGORITHM",
    "PASSKEY_REFUSED_HEADER",
    "TOUCH_CHALLENGE_HEADER",
    "build_passkey_touch_router",
    "passkey_binding",
]

log = structlog.get_logger(__name__)

_require_operator = Depends(require_ui_operator)

#: The name and version of :func:`passkey_binding`.
PASSKEY_BINDING_ALGORITHM: Final[str] = "sha256/meho-passkey-approve-v1"

#: The header of a refused touch, so the console script swaps the card in.
PASSKEY_REFUSED_HEADER: Final[str] = "Meho-Passkey-Touch-Refused"

#: The header with the touch challenge the options are for. The console
#: script sends it back with the browser's answer.
TOUCH_CHALLENGE_HEADER: Final[str] = "Meho-Touch-Challenge"

#: The ``touch_method`` of a touch MEHO checked itself.
TOUCH_METHOD_WEBAUTHN: Final[str] = "webauthn"

#: The largest browser answer MEHO reads. A real one is a few KiB.
_MAX_CREDENTIAL_LENGTH: Final[int] = 64 * 1024

_OFF = "The passkey touch is off on this MEHO. Open the request again."
_CARD_GONE = "This passkey step is not valid any more. Here is a new match code."
_NOT_NOW = "You cannot approve this request with a passkey now. Open it again to see why."
_WINDOW_OLD = "This request changed after you opened it. Open it again and check it."
_NOT_A_PERSON = "Only a person can approve with a passkey."


def passkey_binding(challenge: ApprovalPresenceChallenge, request_id: uuid.UUID) -> str:
    """The binding hash of the passkey challenge of one touch card.

    SHA-256 over one fixed JSON text of the algorithm name, the touch
    challenge id, *request_id*, the tenant, the person, and the binding
    hash and card hash of the touch challenge. The binding hash already
    names each request's parameters and preview, so a change of any of
    them gives another hash.
    """
    encoding = {
        "algorithm": PASSKEY_BINDING_ALGORITHM,
        "challenge_id": str(challenge.id),
        "request_id": str(request_id),
        "tenant_id": str(challenge.tenant_id),
        "approver_sub": challenge.approver_sub,
        "binding_hash": challenge.binding_hash,
        "card_hash": challenge.card_hash,
    }
    text = json.dumps(encoding, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


async def _person(session: UISessionContext) -> Operator:
    """The operator of the session; ``403`` when it is not a person."""
    operator = await ui_roles.lift_ui_operator(session)
    if operator.principal_kind != PrincipalKind.USER or is_test_mode_robot(operator):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=_NOT_A_PERSON)
    return operator


async def _open(
    operator: Operator, challenge_id: uuid.UUID, request_id: uuid.UUID
) -> ApprovalPresenceChallenge | None:
    async with get_sessionmaker()() as db_session:
        return await open_touch(db_session, challenge_id, operator=operator, request_id=request_id)


def _refusal_status(exc: PasskeyError) -> int:
    if isinstance(exc, PasskeyRefusedError):
        return status.HTTP_400_BAD_REQUEST
    return status.HTTP_503_SERVICE_UNAVAILABLE


async def _may_start(session: UISessionContext, operator: Operator, request_id: uuid.UUID) -> bool:
    """Whether *operator* can approve *request_id* with a touch now; ``404`` in another tenant."""
    approval = await _routes._get_request_or_404(session, request_id)
    return await _touch.may_start_touch(operator, approval)


async def _check_composite_risk(
    session: UISessionContext,
    request_id: uuid.UUID,
) -> PlainTextResponse | None:
    """Fail closed with 503 if MEHO cannot check the composite's risk level."""
    async with get_sessionmaker()() as db_session:
        try:
            approval = await get_request(
                db_session, tenant_id=session.tenant_id, request_id=request_id
            )
        except ApprovalNotFoundError:
            return None
        try:
            await resolve_composite_context(db_session, approval)
        except CompositeRiskLookupError as exc:
            return PlainTextResponse(str(exc), status_code=status.HTTP_503_SERVICE_UNAVAILABLE)
    return None


async def _make_matching_challenge(
    operator: Operator,
    request_id: uuid.UUID,
    card_hash: str,
) -> ApprovalPresenceChallenge | None:
    """Make and commit a touch challenge only when its card hash matches *card_hash*."""
    async with get_sessionmaker()() as db_session:
        try:
            challenge = await start_touch(
                db_session,
                operator=operator,
                request_ids=[request_id],
                channel="web",
                session_kind=_touch._SESSION_KIND,
            )
        except ApprovalRequestAlreadyDecidedError:
            return None
        except ApprovalNotFoundError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="approval_request_not_found"
            ) from exc
        if not hmac.compare_digest(challenge.card_hash, card_hash):
            await db_session.rollback()
            return None
        await db_session.commit()
        return challenge


async def _begin(
    session: UISessionContext,
    request_id: uuid.UUID,
    challenge_id: uuid.UUID | None,
    card_hash: str,
) -> Response:
    """The options of the browser's passkey prompt.

    With *challenge_id* the prompt is for that touch card. Without one it
    is for the approval window: MEHO makes the touch challenge now, and
    *card_hash* (what the window showed) must still be the hash of the
    stored request.
    """
    if get_settings().approval_presence_touch == "off":
        return PlainTextResponse(_OFF, status_code=status.HTTP_409_CONFLICT)
    operator = await _person(session)
    challenge: ApprovalPresenceChallenge | None = None
    if challenge_id is not None:
        challenge = await _open(operator, challenge_id, request_id)
        if challenge is None:
            return PlainTextResponse(_CARD_GONE, status_code=status.HTTP_409_CONFLICT)
    elif not await _may_start(session, operator, request_id):
        return PlainTextResponse(_NOT_NOW, status_code=status.HTTP_409_CONFLICT)
    unavailable = await _check_composite_risk(session, request_id)
    if unavailable is not None:
        return unavailable
    # Each prompt counts as a touch start for the person, as on the way
    # through Keycloak.
    refusal = await refuse_touch_start(operator)
    if refusal is not None:
        return mark_refused(PlainTextResponse(refusal.text), refusal)
    if challenge is None:
        challenge = await _make_matching_challenge(operator, request_id, card_hash)
        if challenge is None:
            return PlainTextResponse(_WINDOW_OLD, status_code=status.HTTP_409_CONFLICT)
    try:
        async with get_sessionmaker()() as db_session:
            options = await begin_assertion(
                db_session,
                tenant_id=operator.tenant_id,
                user_sub=operator.sub,
                binding_hash=passkey_binding(challenge, request_id),
            )
    except PasskeyError as exc:
        return PlainTextResponse(exc.message, status_code=_refusal_status(exc))
    return Response(
        content=options,
        media_type="application/json",
        headers={"Cache-Control": "no-store", TOUCH_CHALLENGE_HEADER: str(challenge.id)},
    )


async def _refused(
    request: Request,
    session: UISessionContext,
    request_id: uuid.UUID,
    *,
    reason: str,
    text: str,
    status_code: int,
) -> Response:
    """The touch card again, with *text* and a new match code; nothing is approved."""
    card = await _touch._render_card(request, session, request_id, reason=reason, notice=text)
    # A card that failed closed itself (503: MEHO cannot tell about
    # passkeys) keeps its status.
    if card.status_code < status.HTTP_400_BAD_REQUEST:
        card.status_code = status_code
    card.headers[PASSKEY_REFUSED_HEADER] = "1"
    card.headers["cache-control"] = "no-store"
    return card


async def _finish(
    request: Request,
    session: UISessionContext,
    request_id: uuid.UUID,
    *,
    challenge_id: uuid.UUID,
    credential: str,
    reason: str,
) -> Response:
    """Check the touch of the card *challenge_id* and approve *request_id*."""
    if get_settings().approval_presence_touch == "off":
        return await _routes._render_detail_modal(request, session, request_id)
    operator = await _person(session)
    challenge = await _open(operator, challenge_id, request_id)
    if challenge is None:
        return await _refused(
            request, session, request_id, reason=reason, text=_CARD_GONE, status_code=409
        )
    try:
        async with get_sessionmaker()() as db_session:
            passkey = await verify_assertion(
                db_session,
                tenant_id=operator.tenant_id,
                user_sub=operator.sub,
                credential_json=credential,
                binding_hash=passkey_binding(challenge, request_id),
            )
    except PasskeyError as exc:
        return await _refused(
            request,
            session,
            request_id,
            reason=reason,
            text=exc.message,
            status_code=_refusal_status(exc),
        )
    presence = TouchPresence(
        acr=TOUCH_METHOD_WEBAUTHN,
        amr=(TOUCH_AMR,),
        auth_time=int(time.time()),
        touch_method=TOUCH_METHOD_WEBAUTHN,
        passkey_id=str(passkey.id),
    )

    async def _record(db_session: AsyncSession, auth: ApprovalAuth) -> ApprovalAuth:
        # Raises when the request changed since the card was shown, or the
        # touch challenge was used: the approve rolls back.
        used = await use_touch(
            db_session, challenge.id, operator=operator, nonce=challenge.binding_hash
        )
        if get_settings().approval_presence_touch == "required":
            return replace(
                auth, method="passkey_touch", presence=presence, binding=touch_binding(used)
            )
        return replace(
            auth,
            presence_observe={
                "result": TOUCH_OK,
                "challenge_id": str(challenge.id),
                "touch_method": TOUCH_METHOD_WEBAUTHN,
                "passkey_id": str(passkey.id),
            },
        )

    try:
        answer = await _routes._decide(
            request, session, request_id, decision="approved", reason=reason, amend_auth=_record
        )
    except TouchChallengeError as exc:
        return await _refused(
            request, session, request_id, reason=reason, text=str(exc), status_code=409
        )
    # A refused approve answers the detail card; only a saved decision
    # carries the trigger of the outcome card.
    if answer.headers.get("HX-Trigger") == "meho:approval-decided":
        log.info(
            "ui_approval_passkey_touch_done",
            approval_request_id=str(request_id),
            challenge_id=str(challenge.id),
            passkey_id=str(passkey.id),
            operator_sub=operator.sub,
            session_ref=session_ref(session.session_id),
        )
    return answer


def build_passkey_touch_router() -> APIRouter:
    """The two routes of the passkey touch on the approvals page."""
    router = APIRouter(tags=["ui-approvals"], include_in_schema=False)

    @router.post("/ui/approvals/{request_id}/passkey/begin")
    async def approval_passkey_begin(
        request_id: uuid.UUID,
        session: UISessionContext = _require_operator,
        challenge_id: Annotated[uuid.UUID | None, Form()] = None,
        card_hash: Annotated[str, Form(max_length=64)] = "",
    ) -> Response:
        """The options of the browser's passkey prompt, as JSON."""
        return await _begin(session, request_id, challenge_id, card_hash)

    @router.post("/ui/approvals/{request_id}/passkey/finish")
    async def approval_passkey_finish(
        request: Request,
        request_id: uuid.UUID,
        challenge_id: Annotated[uuid.UUID, Form()],
        session: UISessionContext = _require_operator,
        credential: Annotated[str, Form(max_length=_MAX_CREDENTIAL_LENGTH)] = "",
        reason: Annotated[str, Form(max_length=MAX_REASON_LENGTH)] = "",
    ) -> Response:
        """Check the touch and approve; the outcome card or the touch card again."""
        return await _finish(
            request,
            session,
            request_id,
            challenge_id=challenge_id,
            credential=credential,
            reason=reason,
        )

    return router
