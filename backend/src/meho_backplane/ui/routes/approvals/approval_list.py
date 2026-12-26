# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""One passkey touch approves a shown list of one change, in the console.

* ``GET /ui/approvals/lists?work_ref=REF`` opens the list window: the
  number of steps that delete something, the summary, the match code, and
  every waiting step of the change with a box. The steps that may not be in
  a list come first, with the reason and no box. When the change has more
  steps than one touch may approve, the first ones are ticked.
* ``POST /ui/approvals/lists`` (form: ``work_ref``, ``line_id`` per ticked
  step, ``replaces``, ``reason``) shows the list again after the person
  ticked or unticked a box: a new list, a new hash, a new match code. The
  touch of the list before (``replaces``) ends, so a touch can never approve
  a step the person took out.
* ``GET /ui/approvals/lists/{id}`` is the page of one list: the link of the
  command line, and the run of a list after its touch.
* ``POST /ui/approvals/lists/{id}/passkey/begin`` and ``.../finish`` ask for
  the passkey and approve, like the two routes of one request
  (:mod:`.passkey_touch`). They post the id of the list, never its steps.
* ``GET /ui/approvals/lists/{id}/run`` is the part of the window that shows
  how each step goes.

**The run** (:func:`_run_list`) goes on in the background. Each step is
approved only when its turn comes, with the code of "Approve group in
order" (:mod:`.in_order`), the proof of the touch, and a new check of the
person's sign-in and of the step's hashes. When a step does not end OK, the
later steps are never approved. They still wait for a decision.

Lists work only with ``APPROVAL_PRESENCE_TOUCH=required``.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
import uuid
from collections.abc import AsyncIterator, Collection, Coroutine
from typing import Annotated, Any, Final

import structlog
from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse, PlainTextResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.auth.approval_sign_in import TOUCH_AMR, ApprovalAuth, TouchPresence
from meho_backplane.auth.operator import Operator
from meho_backplane.auth.webauthn_service import PasskeyError, begin_assertion, verify_assertion
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import (
    ApprovalPresenceChallenge,
    ApprovalRequest,
    ApprovalRequestStatus,
)
from meho_backplane.operations.approval_context import (
    CompositeRiskLookupError,
    resolve_reviewer_context,
)
from meho_backplane.operations.approval_lists import (
    LIST_INTERRUPTED,
    ApprovalList,
    ApprovalListError,
    LeftOut,
    ListProof,
    build_list,
    check_session,
    end_list_touch,
    list_lines,
    list_run,
    lists_on,
    open_list_touch,
    own_list_touch,
    pending_of_change,
    start_list_touch,
    store_progress,
    unchanged_lines,
    use_list_touch,
)
from meho_backplane.operations.approval_presence import TouchChallengeError
from meho_backplane.operations.approval_queue import MAX_REASON_LENGTH, approval_risk_level
from meho_backplane.operations.shutdown_drain import is_draining
from meho_backplane.settings import get_settings
from meho_backplane.ui.auth.middleware import UISessionContext, require_ui_operator
from meho_backplane.ui.auth.session_kind import on_phone
from meho_backplane.ui.csrf import mint_csrf_token, set_csrf_cookie
from meho_backplane.ui.routes.account_passkeys import passkeys_ready
from meho_backplane.ui.routes.approvals import in_order as _in_order
from meho_backplane.ui.routes.approvals import passkey_touch as _passkey
from meho_backplane.ui.routes.approvals import touch as _touch
from meho_backplane.ui.routes.approvals.render import (
    RESULT_STATE_PILL,
    asked_by_name,
    project_request_to_view,
)
from meho_backplane.ui.routes.approvals.run_watch import POLL_SECONDS, live_runs_for
from meho_backplane.ui.routes.approvals.step_limit import (
    StepRefusal,
    mark_refused,
    refuse_touch_start,
    refused_step_page,
    refused_step_window,
)
from meho_backplane.ui.templating import get_templates

__all__ = ["build_approval_list_router"]

_require_operator = Depends(require_ui_operator)

#: How long a list waits for a step that the waiting requester runs.
_RESULT_WAIT_SECONDS: Final[float] = 600.0

#: How often the run renews its note, so nobody reads it as stopped.
_BEAT_SECONDS: Final[float] = 30.0

_OFF: Final[str] = "One touch for a list needs APPROVAL_PRESENCE_TOUCH=required on this MEHO."
_GONE: Final[str] = (
    "This list is not valid any more: it ended, or it is not yours. Open the change again."
)
_CHANGED: Final[str] = (
    "Steps of this list changed or do not wait any more, so they fell out and nothing was "
    "approved. Check the list below. It has a new match code."
)
_NEW_CODE: Final[str] = "Nothing was approved. Here is a new match code."
_NOT_OK: Final[str] = (
    "This step was approved, but MEHO did not see its run end OK. Open the step to see what "
    "happened, and check the target first."
)
_NO_RIGHT_NOW: Final[str] = (
    "Your sign-in ended or your role changed while the list ran, so MEHO approved no more steps."
)
_CANNOT_GO_ON: Final[str] = "MEHO could not go on with this step. It was not run by this list."
_NOT_KNOWN: Final[str] = (
    "MEHO could not go on with this step and does not know whether it ran. Open the step to see "
    "what happened, and check the target first."
)
_CANNOT_CHECK: Final[str] = (
    "MEHO could not check the risk level of a step just now. Try again in a moment."
)

#: The runs of this process. A task that nobody holds could be dropped.
_running: set[asyncio.Task[None]] = set()


def _is_phone(request: Request, session: UISessionContext) -> bool:
    return on_phone(session.session_kind, request.headers.get("user-agent"))


def _refusal(
    request: Request, code: int, text: str, *, as_page: bool, reason: str = ""
) -> HTMLResponse:
    refusal = StepRefusal(status_code=code, text=text)
    if as_page:
        return refused_step_page(request, refusal, reason=reason)
    return refused_step_window(request, refusal, reason=reason)


async def _line_view(
    db_session: AsyncSession, operator: Operator, row: ApprovalRequest, *, details: bool
) -> dict[str, Any]:
    """One step as the window shows it; *details* adds what it does."""
    view: dict[str, Any] = {
        "id": str(row.id),
        "op_id": row.op_id,
        "connector_id": row.connector_id,
        "risk_level": approval_risk_level(row),
        "asked_by": asked_by_name(row),
        "what": None,
        "effect": None,
    }
    if details:
        view["what"] = (await resolve_reviewer_context(db_session, row)).summary
        view["effect"] = project_request_to_view(row, reader=operator)["proposed_effect"]
    return view


async def _has_passkey(session: UISessionContext) -> bool:
    return passkeys_ready() and await _touch._has_passkey(session)


def _older_steps_warning(
    may: list[ApprovalRequest], left_out: list[LeftOut], ticked: set[uuid.UUID]
) -> list[str]:
    """Say when a step that cannot be in the list is older than a step of the list."""
    newest = max((row.created_at for row in may if row.id in ticked), default=None)
    older = sum(newest is not None and out.request.created_at < newest for out in left_out)
    if not older:
        return []
    return [
        f"{older} step{'s' if older > 1 else ''} not in the list {'are' if older > 1 else 'is'} "
        "older than a step of the list. If the order matters, approve the steps one by one."
    ]


async def _show(
    request: Request,
    session: UISessionContext,
    operator: Operator,
    work_ref: str,
    *,
    picked: Collection[uuid.UUID] | None = None,
    link: ApprovalPresenceChallenge | None = None,
    replaces: uuid.UUID | None = None,
    reason: str = "",
    notice: str | None = None,
) -> HTMLResponse:
    """The list window of the change *work_ref* with a new touch, or the page of *link*.

    *picked* are the ticked steps; ``None`` ticks the first ones that fit.
    A ticked step that may not be in a list any more falls out.
    """
    limit = get_settings().approval_batch_max_lines
    shown: ApprovalList | None = None
    challenge = link
    problem: str | None = None
    async with get_sessionmaker()() as db_session:
        may, left_out = await pending_of_change(db_session, operator, work_ref)
        ids = [r.id for r in may if picked is None or r.id in picked]
        ticked = set(ids[:limit] if picked is None else ids)
        try:
            shown = await build_list(db_session, operator, ticked)
        except ApprovalListError as exc:
            problem, challenge = str(exc), None
        if shown is not None and link is not None and shown.list_hash != link.card_hash:
            # The steps are not as the link was made for: a new list, a new code.
            challenge, notice, replaces = None, _CHANGED, link.id
        if shown is not None and challenge is None:
            challenge = await start_list_touch(
                db_session,
                shown,
                operator=operator,
                channel="web",
                session_kind=session.session_kind,
            )
        if replaces is not None:
            await end_list_touch(
                db_session,
                replaces,
                operator=operator,
                replaced_by=challenge.id if challenge is not None else None,
            )
        await db_session.commit()
        lines = [
            {
                **await _line_view(db_session, operator, row, details=row.id in ticked),
                "ticked": row.id in ticked,
            }
            for row in may
        ]
        refused = [
            {**await _line_view(db_session, operator, out.request, details=False), "why": out.why}
            for out in left_out
        ]
    csrf_token = mint_csrf_token(str(session.session_id))
    context: dict[str, object] = {
        "work_ref": work_ref,
        "shown": shown,
        "challenge": challenge if shown is not None else None,
        "lines": lines,
        "left_out": refused,
        "limit": limit,
        "warnings": _older_steps_warning(may, left_out, ticked)
        + _in_order.group_warnings([r for r in may if r.id in ticked]),
        "problem": problem,
        "notice": notice,
        "reason": reason,
        "phone_only": bool(shown and shown.destructive and not _is_phone(request, session)),
        "has_passkey": await _has_passkey(session),
        "valid_seconds": get_settings().approval_presence_touch_valid_seconds,
        "csrf_token": csrf_token,
        "as_page": link is not None,
        "run": None,
        "active_surface": "approvals",
    }
    template = "approvals/list.html" if link is not None else "approvals/_list.html"
    response = get_templates().TemplateResponse(request, template, context)
    set_csrf_cookie(response, csrf_token)
    response.headers["cache-control"] = "no-store"
    return response


async def _run_context(challenge: ApprovalPresenceChallenge) -> dict[str, object]:
    """How the run of a used list stands now, step by step."""
    async with get_sessionmaker()() as db_session:
        rows = await list_lines(db_session, challenge)
    run = list_run(challenge)
    live = await live_runs_for(challenge.tenant_id, rows)
    steps = []
    for position, row in enumerate(rows, start=1):
        state = live.get(row.id)
        if state is not None:
            label = str(state["result_state"])
        elif row.status != ApprovalRequestStatus.PENDING.value:
            label = row.status
        else:
            label = "waits" if run.state == "running" else "not_approved"
        steps.append(
            {
                "position": position,
                "id": str(row.id),
                "op_id": row.op_id,
                "risk_level": approval_risk_level(row),
                "label": label,
            }
        )
    return {
        "run": run,
        "steps": steps,
        "list_id": str(challenge.id),
        "match_code": challenge.match_code,
        "poll_seconds": POLL_SECONDS,
        "result_state_pill": RESULT_STATE_PILL,
    }


async def _render_run(
    request: Request, challenge: ApprovalPresenceChallenge, template: str
) -> HTMLResponse:
    context = {
        **await _run_context(challenge),
        "work_ref": None,
        "as_page": template == "approvals/list.html",
        "active_surface": "approvals",
    }
    response = get_templates().TemplateResponse(request, template, context)
    response.headers["cache-control"] = "no-store"
    return response


async def _own(operator: Operator, list_id: uuid.UUID) -> ApprovalPresenceChallenge | None:
    async with get_sessionmaker()() as db_session:
        return await own_list_touch(db_session, list_id, operator=operator)


async def _change_of(challenge: ApprovalPresenceChallenge) -> tuple[str | None, list[uuid.UUID]]:
    """The change of the list, and its steps that are still as the person saw them."""
    async with get_sessionmaker()() as db_session:
        rows = await list_lines(db_session, challenge)
    work_ref = next((row.work_ref for row in rows if row.work_ref), None)
    return work_ref, unchanged_lines(challenge, rows)


async def _page(request: Request, session: UISessionContext, list_id: uuid.UUID) -> HTMLResponse:
    operator = await _passkey._person(session)
    challenge = await _own(operator, list_id)
    if challenge is None:
        return _refusal(request, status.HTTP_404_NOT_FOUND, _GONE, as_page=True)
    if challenge.used_at is not None:
        return await _render_run(request, challenge, "approvals/list.html")
    if not lists_on():
        return _refusal(request, status.HTTP_409_CONFLICT, _OFF, as_page=True)
    work_ref, picked = await _change_of(challenge)
    if work_ref is None or list_run(challenge).state == "ended":
        return _refusal(request, status.HTTP_409_CONFLICT, _GONE, as_page=True)
    return await _show(request, session, operator, work_ref, picked=picked, link=challenge)


async def _begin(request: Request, session: UISessionContext, list_id: uuid.UUID) -> Response:
    """The options of the browser's passkey prompt for one list."""
    if not lists_on():
        return PlainTextResponse(_OFF, status_code=status.HTTP_409_CONFLICT)
    operator = await _passkey._person(session)
    try:
        async with get_sessionmaker()() as db_session:
            challenge = await open_list_touch(db_session, list_id, operator=operator)
            if challenge is None:
                return PlainTextResponse(_GONE, status_code=status.HTTP_409_CONFLICT)
            rows = await list_lines(db_session, challenge)
            shown = await build_list(db_session, operator, [row.id for row in rows])
            check_session(shown, on_phone=_is_phone(request, session))
    except ApprovalListError as exc:
        return PlainTextResponse(exc.message, status_code=status.HTTP_409_CONFLICT)
    except CompositeRiskLookupError:
        return PlainTextResponse(_CANNOT_CHECK, status_code=status.HTTP_503_SERVICE_UNAVAILABLE)
    refusal = await refuse_touch_start(operator)
    if refusal is not None:
        return mark_refused(PlainTextResponse(refusal.text), refusal)
    try:
        async with get_sessionmaker()() as db_session:
            options = await begin_assertion(
                db_session,
                tenant_id=operator.tenant_id,
                user_sub=operator.sub,
                binding_hash=_passkey.passkey_binding(challenge, challenge.id),
            )
    except PasskeyError as exc:
        return PlainTextResponse(exc.message, status_code=_passkey._refusal_status(exc))
    return Response(
        content=options,
        media_type="application/json",
        headers={
            "Cache-Control": "no-store",
            _passkey.TOUCH_CHALLENGE_HEADER: str(challenge.id),
        },
    )


async def _refused(
    request: Request,
    session: UISessionContext,
    operator: Operator,
    challenge: ApprovalPresenceChallenge,
    *,
    reason: str,
    text: str,
    status_code: int,
) -> HTMLResponse:
    """The list again with *text* and a new match code; nothing is approved."""
    work_ref, picked = await _change_of(challenge)
    if work_ref is None:
        answer = _refusal(request, status_code, text, as_page=False, reason=reason)
    else:
        answer = await _show(
            request,
            session,
            operator,
            work_ref,
            picked=picked,
            replaces=challenge.id,
            reason=reason,
            notice=text,
        )
    answer.status_code = status_code
    answer.headers[_passkey.PASSKEY_REFUSED_HEADER] = "1"
    return answer


async def _finish(
    request: Request,
    session: UISessionContext,
    list_id: uuid.UUID,
    *,
    credential: str,
    reason: str,
) -> Response:
    """Check the touch of the list, start its run and show it."""
    operator = await _passkey._person(session)
    challenge = await _own(operator, list_id)
    if challenge is None or challenge.used_at is not None or not lists_on():
        answer = _refusal(
            request,
            status.HTTP_409_CONFLICT,
            _GONE if lists_on() else _OFF,
            as_page=False,
            reason=reason,
        )
        answer.headers[_passkey.PASSKEY_REFUSED_HEADER] = "1"
        return answer
    try:
        async with get_sessionmaker()() as db_session:
            passkey = await verify_assertion(
                db_session,
                tenant_id=operator.tenant_id,
                user_sub=operator.sub,
                credential_json=credential,
                binding_hash=_passkey.passkey_binding(challenge, challenge.id),
            )
        async with get_sessionmaker()() as db_session:
            proof = await use_list_touch(
                db_session,
                challenge.id,
                operator=operator,
                nonce=challenge.binding_hash,
                on_phone=_is_phone(request, session),
            )
            await store_progress(db_session, challenge.id, step=1)
            await db_session.commit()
    except PasskeyError as exc:
        text, code = f"{exc.message} {_NEW_CODE}", _passkey._refusal_status(exc)
    except TouchChallengeError as exc:
        text = _CHANGED if exc.reason == "request_changed" else f"{exc} {_NEW_CODE}"
        code = status.HTTP_409_CONFLICT
    except ApprovalListError as exc:
        text, code = str(exc), status.HTTP_409_CONFLICT
    else:
        presence = TouchPresence(
            acr=_passkey.TOUCH_METHOD_WEBAUTHN,
            amr=(TOUCH_AMR,),
            auth_time=int(time.time()),
            touch_method=_passkey.TOUCH_METHOD_WEBAUTHN,
            passkey_id=str(passkey.id),
        )
        _log().info(
            "ui_approval_list_touch_done",
            challenge_id=str(challenge.id),
            lines=len(proof.lines),
            passkey_id=str(passkey.id),
            operator_sub=operator.sub,
        )
        _in_background(_run_list(session, challenge.id, proof, presence, reason=reason))
        used = await _own(operator, challenge.id)
        answer = await _render_run(request, used or challenge, "approvals/_list.html")
        answer.headers["HX-Trigger"] = "meho:approval-bump"
        return answer
    return await _refused(
        request, session, operator, challenge, reason=reason, text=text, status_code=code
    )


def _in_background(work: Coroutine[Any, Any, None]) -> None:
    task = asyncio.create_task(work)
    _running.add(task)
    task.add_done_callback(_running.discard)


async def _note(list_id: uuid.UUID, step: int, state: str, detail: str | None = None) -> None:
    async with get_sessionmaker()() as db_session:
        await store_progress(db_session, list_id, step=step, state=state, detail=detail)
        await db_session.commit()


def _log() -> Any:
    # Resolved per call: a logger that is kept from its first use goes on writing
    # to the log setup of that moment.
    return structlog.get_logger(__name__)


def _log_failure(event: str, exc: Exception, *, list_id: uuid.UUID, step: int) -> None:
    """Log an unexpected error by its class only: its text can hold a secret or SQL values."""
    _log().warning(event, list_id=str(list_id), step=step, error_class=type(exc).__name__)


@contextlib.asynccontextmanager
async def _beating(list_id: uuid.UUID, step: int) -> AsyncIterator[None]:
    """Note the step now, and renew the note until the step has ended."""

    async def _beat() -> None:
        while True:
            await asyncio.sleep(_BEAT_SECONDS)
            try:
                await _note(list_id, step, "running")
            except Exception as exc:
                _log_failure("approval_list_note_failed", exc, list_id=list_id, step=step)

    await _note(list_id, step, "running")
    beat = asyncio.create_task(_beat())
    try:
        yield
    finally:
        beat.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await beat


async def _run_one(
    session: UISessionContext,
    proof: ListProof,
    row: ApprovalRequest,
    presence: TouchPresence,
    *,
    position: int,
    reason: str,
) -> str | None:
    """Approve and run one step; ``None`` when it ran OK, else why the list stops.

    The sentence never holds the error text of the run: that can carry
    values of the target. The step itself shows it, with the secrets hidden.
    """
    if is_draining():
        return LIST_INTERRUPTED

    async def _amend(db_session: AsyncSession, auth: ApprovalAuth) -> ApprovalAuth:
        await proof.check_line(db_session, operator, row.id)
        return proof.amend(auth, row.id, presence)

    try:
        # The role and the sign-in of the person as they are now.
        operator = await _passkey._person(session)
    except HTTPException:
        return _NO_RIGHT_NOW
    step = _in_order._Step(step=position, row=row)
    try:
        await _in_order._run_step(
            operator,
            step,
            reason=reason,
            confirmed=row.id,
            session_id=session.session_id,
            amend_auth=_amend,
            result_wait_seconds=_RESULT_WAIT_SECONDS,
        )
    except TouchChallengeError:
        return "This step changed after you saw the list, so MEHO did not approve it."
    except (ApprovalListError, CompositeRiskLookupError) as exc:
        return str(exc)
    if step.outcome == "approved":
        return None
    if step.row.status == ApprovalRequestStatus.APPROVED.value:
        return _NOT_OK
    return step.detail or _CANNOT_GO_ON


async def _run_list(
    session: UISessionContext,
    list_id: uuid.UUID,
    proof: ListProof,
    presence: TouchPresence,
    *,
    reason: str,
) -> None:
    """Approve and run the steps one after the other; stop at the first that is not OK."""
    position = 1
    try:
        for position, row in enumerate(proof.lines, start=1):
            async with _beating(list_id, position):
                why = await _run_one(
                    session, proof, row, presence, position=position, reason=reason
                )
            if why is not None:
                await _note(list_id, position, "stopped", why)
                _log().info("approval_list_stopped", list_id=str(list_id), step=position)
                return
        await _note(list_id, position, "done")
        _log().info("approval_list_done", list_id=str(list_id), lines=len(proof.lines))
    except Exception as exc:
        _log_failure("approval_list_failed", exc, list_id=list_id, step=position)
        # When this note fails too, the old note tells the page that the list stopped.
        with contextlib.suppress(Exception):
            await _note(list_id, position, "stopped", _NOT_KNOWN)


async def _open_window(
    request: Request,
    session: UISessionContext,
    raw_work_ref: str,
    *,
    picked: Collection[uuid.UUID] | None = None,
    replaces: uuid.UUID | None = None,
    reason: str = "",
) -> HTMLResponse:
    work_ref, refused = _in_order._ticket(raw_work_ref)
    if refused is not None:
        return _in_order._render_refused(request, refused)
    if not lists_on():
        return _refusal(request, status.HTTP_409_CONFLICT, _OFF, as_page=False, reason=reason)
    operator = await _passkey._person(session)
    return await _show(
        request, session, operator, work_ref, picked=picked, replaces=replaces, reason=reason
    )


async def _or_unavailable(request: Request, answer: Any, *, as_page: bool = False) -> Any:
    """*answer*, or 503 when MEHO cannot check a risk level, the passkeys or a step of the list."""
    try:
        return await answer
    except CompositeRiskLookupError as exc:
        text = str(exc)
    except (PasskeyError, ApprovalListError) as exc:
        text = exc.message
    return _refusal(request, status.HTTP_503_SERVICE_UNAVAILABLE, text, as_page=as_page)


def build_approval_list_router() -> APIRouter:
    """The ``/ui/approvals/lists`` routes. Goes before the ``/ui/approvals/{request_id}`` route."""
    router = APIRouter(tags=["ui-approvals"], include_in_schema=False)

    @router.get("/ui/approvals/lists", response_class=HTMLResponse)
    async def approval_list_window(
        request: Request,
        session: UISessionContext = _require_operator,
        work_ref: str = Query(),
    ) -> Any:
        """The list window of one change."""
        return await _or_unavailable(request, _open_window(request, session, work_ref))

    @router.post("/ui/approvals/lists", response_class=HTMLResponse)
    async def approval_list_again(
        request: Request,
        work_ref: Annotated[str, Form()],
        session: UISessionContext = _require_operator,
        line_id: Annotated[list[uuid.UUID] | None, Form()] = None,
        replaces: Annotated[uuid.UUID | None, Form()] = None,
        reason: Annotated[str, Form(max_length=MAX_REASON_LENGTH)] = "",
    ) -> Any:
        """The list of the ticked steps, with a new match code."""
        return await _or_unavailable(
            request,
            _open_window(
                request,
                session,
                work_ref,
                picked=set(line_id or ()),
                replaces=replaces,
                reason=reason,
            ),
        )

    @router.get("/ui/approvals/lists/{list_id}", response_class=HTMLResponse)
    async def approval_list_page(
        request: Request, list_id: uuid.UUID, session: UISessionContext = _require_operator
    ) -> Any:
        """The page of one list: before its touch, or how its steps go."""
        return await _or_unavailable(request, _page(request, session, list_id), as_page=True)

    @router.get("/ui/approvals/lists/{list_id}/run", response_class=HTMLResponse)
    async def approval_list_run(
        request: Request, list_id: uuid.UUID, session: UISessionContext = _require_operator
    ) -> Any:
        """How the steps of the list go now."""
        challenge = await _own(await _passkey._person(session), list_id)
        if challenge is None or challenge.used_at is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="list_not_found")
        return await _or_unavailable(
            request, _render_run(request, challenge, "approvals/_list_run.html")
        )

    @router.post("/ui/approvals/lists/{list_id}/passkey/begin")
    async def approval_list_passkey_begin(
        request: Request, list_id: uuid.UUID, session: UISessionContext = _require_operator
    ) -> Response:
        """The options of the browser's passkey prompt, as JSON."""
        return await _begin(request, session, list_id)

    @router.post("/ui/approvals/lists/{list_id}/passkey/finish")
    async def approval_list_passkey_finish(
        request: Request,
        list_id: uuid.UUID,
        session: UISessionContext = _require_operator,
        credential: Annotated[str, Form(max_length=_passkey._MAX_CREDENTIAL_LENGTH)] = "",
        reason: Annotated[str, Form(max_length=MAX_REASON_LENGTH)] = "",
    ) -> Any:
        """Check the touch, start the run, and show it in the window."""
        return await _or_unavailable(
            request, _finish(request, session, list_id, credential=credential, reason=reason)
        )

    return router
