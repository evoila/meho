# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""History, compare, restore and edit of one knowledge entry in the console.

* ``GET /ui/kb/{slug}/history`` -- the revisions, newest first, paged.
* ``GET /ui/kb/{slug}/history/{revision_id}`` -- one revision, and what
  changed from it to the current text.
* ``POST /ui/kb/{slug}/restore`` -- write an old revision as a new one.
* ``GET /ui/kb/{slug}/edit`` and ``POST /ui/kb/{slug}/edit`` -- the edit page.

Reading needs ``operator``; the edit page and both writes need a person with
``tenant_admin``, like the editor that creates entries.

A refused save or restore answers **200** with only the notice
(``kb/_change_refused.html``), because HTMX does not swap a non-2xx answer.
The notice replaces ``#kb-change-notice`` and never the text field, so the
person's text stays in the page as it is and is never sent back to them.
"""

from __future__ import annotations

import uuid
from typing import Final

import structlog
from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, Response

from meho_backplane.kb import KbEntry, KbService
from meho_backplane.kb.history import (
    MAX_REVISION_NUMBER,
    KbNothingToRestoreError,
    compare_revisions,
    list_revisions,
    read_revision,
    restore_revision,
)
from meho_backplane.kb.schemas import KbSharedNotAllowedError, KbSharedSlugError
from meho_backplane.kb.secret_check import (
    KbSecretDetectedError,
    audit_kb_secret_refusal,
    safe_kb_refusal_label,
)
from meho_backplane.kb.stale_revision import KbStaleRevisionDetail, KbStaleRevisionError
from meho_backplane.lesson_header import LessonHeaderError
from meho_backplane.ui.auth.middleware import UISessionContext, require_ui_operator
from meho_backplane.ui.csrf import mint_csrf_token, set_csrf_cookie
from meho_backplane.ui.routes.kb.routes import _person_admin_session
from meho_backplane.ui.templating import get_templates

__all__ = ["build_kb_history_router"]

#: Longest text the edit page saves: the size limit of an uploaded file.
_MAX_EDIT_CHARS: Final[int] = 512 * 1024

_require_operator = Depends(require_ui_operator)
_require_person_admin = Depends(_person_admin_session)


def _not_found() -> HTTPException:
    return HTTPException(status_code=404, detail="kb_entry_not_found")


async def _own_entry(session: UISessionContext, slug: str) -> KbEntry:
    """Return the entry; 404 when it is missing or belongs to another tenant."""
    entry = await KbService().get_entry(session.tenant_id, slug)
    if entry is None or entry.tenant_id != session.tenant_id:
        raise _not_found()
    return entry


def _saved(slug: str) -> Response:
    return Response(status_code=204, headers={"HX-Redirect": f"/ui/kb/{slug}"})


def _refused(
    request: Request, message: str, stale: KbStaleRevisionDetail | None = None, *, edit: bool
) -> HTMLResponse:
    return get_templates().TemplateResponse(
        request, "kb/_change_refused.html", {"message": message, "stale": stale, "edit": edit}
    )


def _bind_write(op_id: str, slug: str) -> None:
    """Name the write in its audit row; a slug that looks like a secret is hidden."""
    structlog.contextvars.bind_contextvars(
        audit_op_id=op_id,
        audit_op_class="write",
        row_is_audit_query=False,
        audit_slug=safe_kb_refusal_label(slug),
    )


async def _secret_refused(
    request: Request,
    session: UISessionContext,
    slug: str,
    op_id: str,
    exc: KbSecretDetectedError,
    *,
    edit: bool,
) -> HTMLResponse:
    """Record the refusal; the notice names the kind of secret, never its value."""
    await audit_kb_secret_refusal(
        tenant_id=session.tenant_id,
        actor_sub=session.operator_sub,
        op_id=op_id,
        slug=slug,
        error=exc,
        surface="console",
        method="POST",
    )
    return _refused(request, str(exc), edit=edit)


def build_kb_history_router() -> APIRouter:
    """Construct the router for the history and edit routes of ``/ui/kb/{slug}``."""
    router = APIRouter(tags=["ui-kb"])
    router.add_api_route("/ui/kb/{slug}/history", _history, response_class=HTMLResponse)
    router.add_api_route(
        "/ui/kb/{slug}/history/{revision_id}", _revision, response_class=HTMLResponse
    )
    router.add_api_route(
        "/ui/kb/{slug}/restore", _restore, methods=["POST"], response_class=HTMLResponse
    )
    router.add_api_route("/ui/kb/{slug}/edit", _edit_page, response_class=HTMLResponse)
    router.add_api_route(
        "/ui/kb/{slug}/edit", _save_edit, methods=["POST"], response_class=HTMLResponse
    )
    return router


async def _history(
    slug: str,
    request: Request,
    session: UISessionContext = _require_operator,
    before: int | None = Query(default=None, ge=1, le=MAX_REVISION_NUMBER),
) -> HTMLResponse:
    """Render one page of the entry's history."""
    page = await list_revisions(session.tenant_id, slug=slug, before=before)
    if page is None:
        raise _not_found()
    return get_templates().TemplateResponse(request, "kb/_history_panel.html", {"page": page})


async def _revision(
    slug: str,
    revision_id: uuid.UUID,
    request: Request,
    session: UISessionContext = _require_operator,
) -> HTMLResponse:
    """Render one revision and what changed from it to the current one."""
    revision = await read_revision(session.tenant_id, slug, revision_id)
    diff = await compare_revisions(session.tenant_id, slug, revision_id)
    if revision is None or diff is None:
        raise _not_found()
    return get_templates().TemplateResponse(
        request, "kb/_revision_panel.html", {"revision": revision, "diff": diff}
    )


async def _restore(
    slug: str,
    request: Request,
    session: UISessionContext = _require_person_admin,
    revision_id: uuid.UUID = Form(...),
    expected_revision: uuid.UUID = Form(...),
) -> Response:
    """Restore an old revision; ``expected_revision`` is the one the panel compared with."""
    _bind_write("kb.restore", slug)
    structlog.contextvars.bind_contextvars(audit_restored_from=str(revision_id))
    try:
        entry = await restore_revision(
            session.tenant_id,
            slug,
            revision_id,
            expected_revision=expected_revision,
            actor_sub=session.operator_sub,
        )
    except KbSecretDetectedError as exc:
        return await _secret_refused(request, session, slug, "kb.restore", exc, edit=False)
    except KbStaleRevisionError as exc:
        message = "Someone changed this entry after you opened its history. Nothing was restored."
        return _refused(request, message, exc.detail, edit=False)
    except (
        KbNothingToRestoreError,
        LessonHeaderError,
        KbSharedNotAllowedError,
        KbSharedSlugError,
    ) as exc:
        return _refused(request, str(exc), edit=False)
    if entry is None:
        raise _not_found()
    return _saved(slug)


async def _edit_page(
    slug: str,
    request: Request,
    session: UISessionContext = _require_person_admin,
) -> HTMLResponse:
    """Render the edit page with the current text and the revision it is."""
    entry = await _own_entry(session, slug)
    csrf_token = mint_csrf_token(str(session.session_id))
    response = get_templates().TemplateResponse(
        request,
        "kb/edit.html",
        {
            "entry": entry,
            "max_chars": _MAX_EDIT_CHARS,
            "operator_sub": session.operator_sub,
            "csrf_token": csrf_token,
            "active_surface": "knowledge",
            "page_title": f"Edit {slug} · Knowledge",
        },
    )
    set_csrf_cookie(response, csrf_token)
    return response


async def _save_edit(
    slug: str,
    request: Request,
    session: UISessionContext = _require_person_admin,
    body: str = Form(default="", max_length=_MAX_EDIT_CHARS),
    expected_revision: uuid.UUID = Form(...),
    merged_revision: uuid.UUID | None = Form(default=None),
) -> Response:
    """Save the edited text; the header of the entry stays as it is.

    When someone else changed the entry meanwhile, nothing is saved and the
    notice shows the difference. ``merged_revision`` is the box in that
    notice: the person says that their text now includes that revision.
    """
    _bind_write("kb.create", slug)
    await _own_entry(session, slug)
    # A browser may send the line ends of a text field as CRLF.
    text = body.replace("\r\n", "\n")
    if not text.strip():
        return _refused(request, "The text is empty. Nothing was saved.", edit=True)
    try:
        await KbService().create_entry(
            session.tenant_id,
            slug,
            text,
            actor_sub=session.operator_sub,
            expected_revision=merged_revision or expected_revision,
        )
    except KbSecretDetectedError as exc:
        return await _secret_refused(request, session, slug, "kb.create", exc, edit=True)
    except KbStaleRevisionError as exc:
        message = (
            "Someone changed this entry after you opened it. Nothing was saved, and your "
            "text is still in the field below."
        )
        return _refused(request, message, exc.detail, edit=True)
    except (LessonHeaderError, KbSharedNotAllowedError, KbSharedSlugError) as exc:
        return _refused(request, str(exc), edit=True)
    structlog.contextvars.bind_contextvars(audit_created=False)
    return _saved(slug)
