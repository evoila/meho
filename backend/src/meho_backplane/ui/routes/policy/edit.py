# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The forms of the policy page: preview and import a file, and explain one call.

* ``POST /ui/policy/file/preview`` -- the mistakes and the diff of an
  uploaded tenant policy file, with what it loosens first. Writes nothing.
* ``POST /ui/policy/file/import`` -- asks to import the same file. The
  request waits for approval in the approvals window
  (the ``policy.apply`` operation), as ``POST /api/v1/policy/import``
  does. A file can loosen the policy, so the request needs a fresh sign-in
  (:func:`~meho_backplane.ui.routes.approvals.sign_in.console_run_auth`);
  without one the answer links to a new sign-in and nothing is asked. The
  form sends back what the preview showed, signed for the session
  (:mod:`~meho_backplane.ui.routes.policy.preview_form`). When the file, the
  tenant or the changes are not the ones of the preview, nothing is asked:
  the person looked at other changes.
* ``POST /ui/policy/explain`` -- why one call runs, waits or is denied,
  with the stored policy (:func:`~meho_backplane.policy.explain.explain_call`):
  for yourself, for a made-up login with login groups, or for a login of
  the tenant (:mod:`~meho_backplane.policy.explain_logins`). With a policy
  file that is not imported, it also shows the answer that file would give.
  The preview of a change made in a form brings its file along
  (``file_b64``), so a drafted rule is tried out before anybody asks for it.
  Runs nothing and stores nothing.
* ``GET /ui/policy/explain/logins`` -- the logins the explain form can ask for.

The form of the install's outer limits is in
:mod:`~meho_backplane.ui.routes.policy.limits_edit`. The forms for one agent
rule and for the stricter approvals are in
:mod:`~meho_backplane.ui.routes.policy.tenant_edit`; what they preview is
asked for with the import form here.

Each form needs a tenant admin (or a Platform Admin, who counts as one).
Preview and import also need a person, like the REST import route. The
console middleware checks the CSRF token of every POST. The forms answer
200 with the result or the reason, so htmx shows it.
"""

from __future__ import annotations

import base64
from dataclasses import replace
from typing import Any, Final, Literal

import structlog
from fastapi import Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse
from starlette.datastructures import FormData, UploadFile

from meho_backplane.auth.operator import Operator
from meho_backplane.auth.principal_block import PrincipalBlockUnavailableError
from meho_backplane.connectors.policy.apply import POLICY_APPLY_OP_ID
from meho_backplane.connectors.policy.classify import POLICY_REGISTRY_CONNECTOR_ID
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.operations.dispatcher import dispatch
from meho_backplane.policy.classification import Scope
from meho_backplane.policy.document import MAX_POLICY_BYTES
from meho_backplane.policy.explain import CallQuestion, explain_call
from meho_backplane.policy.explain_asker import ExplainInputError, Principal, what_if_operator
from meho_backplane.policy.explain_logins import list_logins, login_operator
from meho_backplane.policy.service import PolicyPlan, build_plan
from meho_backplane.policy.store import InvalidStoredPolicyError
from meho_backplane.ui.auth.human import ensure_ui_human
from meho_backplane.ui.auth.middleware import UISessionContext, require_ui_operator
from meho_backplane.ui.routes.approvals.sign_in import console_run_auth, fresh_sign_in_url
from meho_backplane.ui.routes.connectors.operator import resolve_operator_or_403
from meho_backplane.ui.routes.policy.preview_form import (
    NO_PREVIEW,
    STALE,
    PreviewError,
    Seen,
    changed_since,
    check_preview,
    preview_fields,
)
from meho_backplane.ui.templating import get_templates

__all__ = [
    "POLICY_NEEDS_ADMIN",
    "explain_form",
    "explain_logins",
    "import_file",
    "preview_file",
    "resolve_policy_admin",
]

_Via = Literal["web", "token"]

#: The 403 text of the policy page and its forms for a person who is not a tenant admin.
POLICY_NEEDS_ADMIN = "The policy page needs the tenant_admin role."

_require_operator_dep = Depends(require_ui_operator)
_MAX_FORM_PART_BYTES: Final[int] = MAX_POLICY_BYTES * 4 // 3 + 1024
#: The longest base64 text of a file that is not too large.
_MAX_ENCODED: Final[int] = (MAX_POLICY_BYTES + 2) // 3 * 4
_NO_FILE: Final[str] = "Choose a policy file first."
_TOO_LARGE: Final[str] = f"The file is larger than {MAX_POLICY_BYTES // 1024} KiB."


async def resolve_policy_admin(request: Request, session_ctx: UISessionContext) -> Operator:
    """The person of the session when a tenant admin, else 403 :data:`POLICY_NEEDS_ADMIN`.

    The check of the override report
    (:func:`~meho_backplane.ui.routes.connectors.operator.resolve_operator_or_403`).
    """
    try:
        return await resolve_operator_or_403(request, session_ctx)
    except HTTPException as exc:
        if exc.status_code != 403:
            raise
        raise HTTPException(status_code=403, detail=POLICY_NEEDS_ADMIN) from exc


def _bind(op_id: str, op_class: str) -> None:
    structlog.contextvars.bind_contextvars(
        audit_op_id=op_id, audit_op_class=op_class, row_is_audit_query=False
    )


def _sized(content: bytes) -> bytes | str:
    if not content:
        return _NO_FILE
    return _TOO_LARGE if len(content) > MAX_POLICY_BYTES else content


async def _read_upload(request: Request) -> bytes | str:
    """The bytes of the upload field, or a refusal."""
    form = await request.form(max_files=1, max_fields=4, max_part_size=_MAX_FORM_PART_BYTES)
    upload = form.get("file")
    if not isinstance(upload, UploadFile) or not upload.filename:
        return _NO_FILE
    return _sized(await upload.read(MAX_POLICY_BYTES + 1))


def _previewed_file(form: FormData) -> bytes | str:
    """The bytes the import form sends back, or a refusal.

    The form never holds an upload: a chosen file is a file nobody looked at.
    """
    encoded = form.get("file_b64")
    if "file" in form:
        return NO_PREVIEW
    if not isinstance(encoded, str):
        return _NO_FILE
    if len(encoded) > _MAX_ENCODED:
        return _TOO_LARGE
    try:
        return _sized(base64.b64decode(encoded, validate=True))
    except ValueError:
        return _NO_FILE


async def _plan(operator: Operator, content: bytes, *, runs_at_once: bool = True) -> PolicyPlan:
    async with get_sessionmaker()() as session:
        return await build_plan(
            session,
            scope="tenant",
            tenant_id=operator.tenant_id,
            content=content,
            runs_at_once=runs_at_once,
        )


def _refused(request: Request, error: str, **more: Any) -> HTMLResponse:
    structlog.contextvars.bind_contextvars(audit_outcome="refused")
    return _result(request, {"error": error, **more})


def _result(request: Request, context: dict[str, Any]) -> HTMLResponse:
    keys = ("error", "requested", "plan", "form_fields", "sign_in_url", "limits", "edit_target")
    empty = dict.fromkeys(keys)
    return get_templates().TemplateResponse(
        request, "policy/_file_result.html", {**empty, **context}
    )


def _plan_result(
    request: Request,
    session_ctx: UISessionContext,
    operator: Operator,
    content: bytes,
    plan: PolicyPlan,
    *,
    edit_target: str | None = None,
) -> HTMLResponse:
    """The *plan* of *content*, with the import form when there is something to ask for.

    *edit_target* is the page element of a form that sent no file.
    """
    fields = None
    if plan.diff and not plan.mistakes and not plan.no_change:
        fields = preview_fields(session_ctx, operator, content, plan)
    return _result(request, {"plan": plan, "form_fields": fields, "edit_target": edit_target})


async def preview_file(
    request: Request, session_ctx: UISessionContext = _require_operator_dep
) -> HTMLResponse:
    """The mistakes, warnings and diff of the uploaded file. Writes nothing."""
    operator = await resolve_policy_admin(request, session_ctx)
    ensure_ui_human(operator)
    _bind("policy.file.preview", "read")
    content = await _read_upload(request)
    if isinstance(content, str):
        return _result(request, {"error": content})
    return _plan_result(request, session_ctx, operator, content, await _plan(operator, content))


async def import_file(
    request: Request, session_ctx: UISessionContext = _require_operator_dep
) -> HTMLResponse:
    """Ask to import the previewed file; the request waits for approval.

    It is refused when the form is not the one of a preview by this session
    in this tenant, when it holds another file, or when the file would now
    change something else than the preview showed.
    """
    operator = await resolve_policy_admin(request, session_ctx)
    ensure_ui_human(operator)
    _bind("policy.file.import", "write")
    form = await request.form(max_files=1, max_fields=8, max_part_size=_MAX_FORM_PART_BYTES)
    content = _previewed_file(form)
    if isinstance(content, str):
        return _refused(request, content)
    try:
        seen = check_preview(form, session_ctx, operator, content)
    except PreviewError as exc:
        return _refused(request, str(exc))
    if await console_run_auth(operator) is None:
        return _needs_sign_in(request)
    plan = await _plan(operator, content)
    return await _ask(request, operator, "tenant", content, plan, seen)


def _needs_sign_in(request: Request) -> HTMLResponse:
    return _refused(
        request,
        "Asking for a change of the policy needs a fresh sign-in.",
        sign_in_url=fresh_sign_in_url("/ui/policy"),
    )


async def _ask(
    request: Request,
    operator: Operator,
    scope: Scope,
    content: bytes,
    plan: PolicyPlan,
    seen: Seen,
) -> HTMLResponse:
    """Ask ``policy.apply`` to import *content*, when *plan* is what the preview showed."""
    # Only a file with no mistake and with a change gets the form, so the same
    # changes now also mean: no mistake, and not "No change.".
    if changed_since(seen, plan):
        return _refused(request, STALE)
    result = await dispatch(
        operator=operator,
        connector_id=POLICY_REGISTRY_CONNECTOR_ID,
        op_id=POLICY_APPLY_OP_ID,
        target=None,
        params={
            "scope": scope,
            "file": content.decode("utf-8"),
            "file_sha256": plan.file_sha256,
            "based_on": plan.based_on,
            # The operation plans again: a change until then is refused there.
            "plan_sha256": seen.plan_sha256,
        },
    )
    if result.status != "awaiting_approval":
        return _refused(request, result.error or f"MEHO refused the import ({result.status}).")
    return _result(request, {"requested": result.extras.get("approval_request_id")})


async def explain_logins(
    request: Request, session_ctx: UISessionContext = _require_operator_dep
) -> HTMLResponse:
    """The logins of the tenant that the explain form can ask for."""
    operator = await resolve_policy_admin(request, session_ctx)
    ensure_ui_human(operator)
    _bind("policy.explain.logins", "read")
    return get_templates().TemplateResponse(
        request, "policy/_explain_logins.html", {"logins": await list_logins(operator)}
    )


async def _explain_file(request: Request, operator: Operator) -> PolicyPlan | str | None:
    """The plan of the policy file of the explain form, a refusal, or ``None`` with no file.

    The file is an upload, or ``file_b64``: the change of a preview on the page.
    """
    form = await request.form()
    upload = form.get("file")
    if "file_b64" in form:
        content = _previewed_file(form)
    elif isinstance(upload, UploadFile) and upload.filename:
        content = await _read_upload(request)
    else:
        return None
    if isinstance(content, str):
        return content
    return await _plan(operator, content, runs_at_once=False)


async def _asker(
    operator: Operator, login: str, groups: list[str], principal: Principal, via: _Via | None
) -> Operator:
    """The login the question is for; raises :class:`ExplainInputError` when nobody can be asked."""
    if login:
        ensure_ui_human(operator)
        return await login_operator(operator, login=login, groups=groups, via=via)
    if groups:
        return what_if_operator(operator, groups=groups, principal=principal, via=via)
    if principal != "person":
        raise ExplainInputError("An agent or a service needs login groups.")
    return operator if via is None else operator.model_copy(update={"web_session": via == "web"})


async def explain_form(
    request: Request,
    connector_id: str = Form(min_length=1, max_length=256),
    op_id: str = Form(min_length=1, max_length=512),
    target: str = Form(default="", max_length=256),
    groups: str = Form(default="", max_length=512),
    principal: Principal = Form(default="person"),
    login: str = Form(default="", max_length=256),
    via: _Via | None = Form(default=None),
    session_ctx: UISessionContext = _require_operator_dep,
) -> HTMLResponse:
    """Why one call runs, waits or is denied, and what a policy file would change about it."""
    operator = await resolve_policy_admin(request, session_ctx)
    _bind("policy.explain", "read")
    group_list = [g.strip() for g in groups.split(",") if g.strip()]
    login = login.strip()
    context: dict[str, Any] = {"error": None, "mistakes": [], "answer": None, "with_file": None}
    try:
        question = CallQuestion(
            asker=await _asker(operator, login, group_list, principal, via),
            me=not group_list and not login,
            connector_id=connector_id.strip(),
            op_id=op_id.strip(),
            groups=tuple(group_list),
            target=target.strip() or None,
        )
        plan = await _explain_file(request, operator)
        if isinstance(plan, str):
            raise ExplainInputError(plan)
        if plan is not None and plan.mistakes:
            context |= {"error": "The file has mistakes.", "mistakes": plan.mistakes}
        else:
            context["answer"] = await explain_call(question)
            if plan is not None and context["answer"].status == "ok":
                context["with_file"] = await explain_call(
                    replace(question, file_document=plan.document)
                )
    except PrincipalBlockUnavailableError:
        context["error"] = "MEHO cannot read which logins are blocked, so it gives no answer."
    except (ExplainInputError, InvalidStoredPolicyError) as exc:
        context["error"] = str(exc)
    context |= {"login": login, "draft": "file_b64" in await request.form()}
    return get_templates().TemplateResponse(request, "policy/_explain_result.html", context)
