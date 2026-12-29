# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The "Add target" wizard: system, login, test.

* ``GET  /ui/connectors/target-form/new`` -- the page, at step 1.
* ``GET  /ui/connectors/target-form/secrets`` -- one Vault folder to pick from.
* ``POST /ui/connectors/target-form/new`` -- adds the target and answers step 3:
  its credential card and "Test connection", the same as on the target page.

Steps 1 and 2 are one form; ``target-wizard.js`` shows one step at a time. The
form is checked and saved by the code of the create form (:mod:`.forms`) and the
REST create handler, so every rule and the audit row stay the same. A refused
form comes back at the step with the error, with what the person typed.

The target is committed before step 3 is sent, because step 3 can start the test
at once and the test reads the target in a request of its own. Its address is
the target's page: a reload opens that page and starts nothing.

Only a tenant admin who is a person may use it, like the create form.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Final

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.api.v1.targets import create_target
from meho_backplane.auth.operator import Operator
from meho_backplane.connectors.schemas import AuthModel
from meho_backplane.db.engine import get_raw_session
from meho_backplane.targets.schemas import TargetCreate
from meho_backplane.targets.ssrf_guard import TargetDestinationBlockedError
from meho_backplane.ui.auth.middleware import UISessionContext, require_ui_session
from meho_backplane.ui.csrf import mint_csrf_token, set_csrf_cookie
from meho_backplane.ui.routes.connectors.forms import (
    _build_form_context,
    _create_body,
    _read_declared,
    _validation_errors_by_field,
    target_page_path,
)
from meho_backplane.ui.routes.connectors.forms_declared import (
    EXTRA_PREFIX,
    DeclaredForm,
    declared_view,
    extra_values_from,
)
from meho_backplane.ui.routes.connectors.forms_router import (
    _ALIASES_MAX,
    _HOST_MAX,
    _IMPL_MAX,
    _NAME_MAX,
    _NOTES_MAX,
    _PORT_MAX,
    _PRODUCT_MAX,
    _SECRET_REF_MAX,
)
from meho_backplane.ui.routes.connectors.operator import resolve_person_admin_or_403
from meho_backplane.ui.routes.connectors.secret_folder import (
    folder_of,
    read_secret_folder,
    secret_ref_of,
)
from meho_backplane.ui.templating import get_templates

__all__ = ["build_target_wizard_router"]

_log = structlog.get_logger(__name__)

_PATH: Final[str] = "/ui/connectors/target-form/new"
_SECRETS_PATH: Final[str] = "/ui/connectors/target-form/secrets"
#: PostgreSQL text cannot hold a NUL character.
_NO_NUL: Final[str] = r"^[^\x00]*$"
#: Where the login of the new target comes from.
_LOGINS: Final[tuple[str, ...]] = ("later", "stored", "typed")
#: An error in one of these fields opens step 2.
_LOGIN_FIELDS: Final[frozenset[str]] = frozenset({"login", "secret_ref", "auth_model"})
#: The fields of step 1 that always have a place for their error.
_SYSTEM_FIELDS: Final[frozenset[str]] = frozenset(
    {"product", "name", "host", "port", "managed_realm", "aliases", "notes"}
)
#: The input with the path of the secret, for each login choice that needs one.
_REF_INPUTS: Final[dict[str, str]] = {"stored": "secret_ref", "typed": "typed_secret_ref"}
#: The longest text of each field: the limits of the create form.
_MAX_LENGTHS: Final[dict[str, int]] = {
    "product": _PRODUCT_MAX,
    "name": _NAME_MAX,
    "host": _HOST_MAX,
    "port": _PORT_MAX,
    "managed_realm": _NAME_MAX,
    "preferred_impl_id": _IMPL_MAX,
    "aliases": _ALIASES_MAX,
    "notes": _NOTES_MAX,
    "secret_ref": _SECRET_REF_MAX,
    "typed_secret_ref": _SECRET_REF_MAX,
}

_SECRET_REF_TEXTS: Final[dict[str, str]] = {
    "secret_ref_outside_tenant_scope": (
        "MEHO may not use this secret for your tenant. Pick one from your tenant's folder."
    ),
    "secret_ref_project_not_allowed": (
        "The Google Cloud project of this secret is not on MEHO's list of allowed projects."
    ),
}

_require_session_dep = Depends(require_ui_session)
_require_admin_person_dep = Depends(resolve_person_admin_or_403)
_get_raw_session_dep = Depends(get_raw_session)


def _render(
    request: Request,
    session_ctx: UISessionContext,
    template: str,
    context: dict[str, object],
    status_code: int = status.HTTP_200_OK,
) -> HTMLResponse:
    token = mint_csrf_token(str(session_ctx.session_id))
    page = _build_form_context(token, mode="create") | {"wizard_url": _PATH} | context
    response = get_templates().TemplateResponse(request, template, page, status_code=status_code)
    set_csrf_cookie(response, token)
    return response


def _placed(
    errors: Mapping[str, str], values: Mapping[str, str], declared: DeclaredForm | None
) -> dict[str, str]:
    """*errors*, with those that have no field on the page under ``_form``.

    The page shows ``_form`` above both steps, so no refusal is without a reason.
    """
    shown = {*_SYSTEM_FIELDS, "login", "auth_model"}
    if values.get("login") in _REF_INPUTS:
        shown.add("secret_ref")
    if declared is not None:
        shown.update(EXTRA_PREFIX + field.key for field in declared.fields)
        if declared.needs_choice:
            shown.add("preferred_impl_id")
    placed = {name: text for name, text in errors.items() if name in shown}
    others = dict.fromkeys(text for name, text in errors.items() if name not in shown)
    return placed | ({"_form": " ".join(others)} if others else {})


def _refused(
    request: Request,
    session_ctx: UISessionContext,
    values: Mapping[str, str],
    errors: dict[str, str],
    declared: DeclaredForm | None,
) -> HTMLResponse:
    """The form again (422), at the step with the first error."""
    errors = _placed(errors, values, declared)
    picked = values.get("secret_ref", "")
    if len(picked) > _SECRET_REF_MAX or "\x00" in picked:
        picked = ""  # the list of secrets would refuse it
    context: dict[str, object] = {
        "values": values,
        "errors": errors,
        "step": 2 if errors.keys() <= _LOGIN_FIELDS else 1,
        "secret_folder": folder_of(picked),
        "picked_secret": picked,
    }
    if declared is not None:
        context["declared"] = declared_view(declared, values=values, errors=errors)
    return _render(
        request,
        session_ctx,
        "connectors/_target_wizard_form.html",
        context,
        status.HTTP_422_UNPROCESSABLE_CONTENT,
    )


def _login_errors(values: Mapping[str, str]) -> tuple[str | None, dict[str, str]]:
    """The secret path that the login choice names, and what is wrong with the choice."""
    errors: dict[str, str] = {}
    login = values.get("login", "")
    ref = values.get(_REF_INPUTS.get(login, ""), "").strip()
    if login not in _LOGINS:
        errors["login"] = "Choose where the login of this system is."
    elif login != "later" and not ref:
        errors["secret_ref"] = (
            "Pick a secret from the list." if login == "stored" else "Type the path of the secret."
        )
    if values.get("auth_model") not in set(AuthModel):
        errors["auth_model"] = "Choose who MEHO signs in as."
    return (None if login == "later" else ref), errors


def _length_errors(values: Mapping[str, str]) -> dict[str, str]:
    """An error for each field with more text than the create form takes."""
    errors: dict[str, str] = {}
    used_ref = _REF_INPUTS.get(values.get("login", ""))
    for name, most in _MAX_LENGTHS.items():
        if len(values.get(name, "")) <= most:
            continue
        if name not in _REF_INPUTS.values():
            errors[name] = f"This text is too long. MEHO takes at most {most} characters."
        else:
            errors["secret_ref" if name == used_ref else "_form"] = (
                f"The path of the secret is too long. MEHO takes at most {most} characters."
            )
    return errors


def _body_errors(exc: ValueError) -> dict[str, str]:
    """The field errors of a target that the schema refused."""
    if not isinstance(exc, ValidationError):
        return {"_form": "MEHO cannot read a value of this form."}
    errors = {
        name: text[:1].upper() + text[1:]
        for name, message in _validation_errors_by_field(exc).items()
        if (text := message.removeprefix("Value error, "))
    }
    # The check of the address needs host and port, so its error names no field.
    if any(
        isinstance(error.get("ctx", {}).get("error"), TargetDestinationBlockedError)
        for error in exc.errors()
        if not error["loc"]
    ):
        errors["host"] = errors.pop("__root__")
    return errors


async def _read_form(
    operator: Operator, sent: Mapping[str, str]
) -> tuple[TargetCreate | None, dict[str, str], DeclaredForm | None]:
    """The target the form describes, or its field errors."""
    if any("\x00" in value for value in sent.values()):
        return None, {"_form": "A field holds a character that MEHO cannot store."}, None
    too_long = _length_errors(sent)
    # A text that is too long is not read any further.
    values = {
        name: text for name, text in sent.items() if len(text) <= _MAX_LENGTHS.get(name, len(text))
    }
    product, realm = values.get("product", ""), values.get("managed_realm")
    declared, extras, impl_id, errors = await _read_declared(
        operator, product, realm, values.get("preferred_impl_id"), extra_values_from(dict(values))
    )
    secret_ref, login_errors = _login_errors(values)
    errors |= login_errors
    port = values.get("port", "").strip()
    if port and not (port.isascii() and port.isdigit()):
        errors["port"] = "The port must be a whole number between 1 and 65535."
    body = None
    try:
        body = _create_body(
            name=values.get("name", "").strip(),
            product=product,
            host=values.get("host", "").strip(),
            port=None if "port" in errors else port,
            auth_model=(
                AuthModel.SHARED_SERVICE_ACCOUNT
                if "auth_model" in errors
                else values.get("auth_model", "")
            ),
            vpn_required=values.get("vpn_required") == "true",
            aliases_raw=values.get("aliases"),
            notes=values.get("notes"),
            secret_ref=secret_ref,
            extras=extras,
            impl_id=impl_id,
            managed_realm=realm,
        )
    except ValueError as exc:  # also pydantic's ValidationError
        errors = _body_errors(exc) | errors
    errors |= too_long
    return (None if errors else body), errors, declared


def _refusal(exc: HTTPException) -> dict[str, str]:
    """Which field a refusal of the create handler belongs to, in plain words."""
    if exc.status_code == status.HTTP_409_CONFLICT:
        return {"name": "Your tenant already has a target with this name."}
    detail: dict[str, object] = exc.detail if isinstance(exc.detail, dict) else {}
    kind = str(detail.get("kind") or "")
    if kind == "unknown_product":
        return {"product": "Choose a product from the list."}
    if kind in _SECRET_REF_TEXTS:
        return {"secret_ref": _SECRET_REF_TEXTS[kind]}
    message = detail.get("message") or exc.detail
    return {"_form": message if isinstance(message, str) else "MEHO refused this target."}


async def _submit(
    request: Request,
    session_ctx: UISessionContext = _require_session_dep,
    operator: Operator = _require_admin_person_dep,
    db_session: AsyncSession = _get_raw_session_dep,
) -> HTMLResponse:
    """``POST /ui/connectors/target-form/new``."""
    # The last value of a name counts: a ticked box comes after its hidden "false".
    form = await request.form()
    values = {name: text for name, text in form.multi_items() if isinstance(text, str)}
    body, errors, declared = await _read_form(operator, values)
    if body is None:
        return _refused(request, session_ctx, values, errors, declared)
    try:
        async with db_session.begin():
            created = await create_target(body=body, operator=operator, session=db_session)
    except HTTPException as exc:
        if exc.status_code >= status.HTTP_500_INTERNAL_SERVER_ERROR:
            raise
        return _refused(request, session_ctx, values, _refusal(exc), declared)
    _log.info(
        "ui_target_wizard_create",
        tenant_id=str(session_ctx.tenant_id),
        operator_sub=session_ctx.operator_sub,
        name=body.name,
        login=values["login"],
    )
    page = target_page_path(body.name)
    response = _render(
        request,
        session_ctx,
        "connectors/_target_wizard_test.html",
        {
            "target": {"name": body.name},
            "warnings": created.warnings,
            "autostart": values["login"] != "later",
        },
    )
    response.headers["HX-Push-Url"] = page
    return response


async def _page(
    request: Request,
    session_ctx: UISessionContext = _require_session_dep,
    _operator: Operator = _require_admin_person_dep,
) -> HTMLResponse:
    """``GET /ui/connectors/target-form/new``."""
    return _render(
        request,
        session_ctx,
        "connectors/target_wizard.html",
        {"step": 1, "secret_folder": "", "picked_secret": ""},
    )


async def _secrets(
    request: Request,
    folder: str = Query(default="", max_length=_SECRET_REF_MAX, pattern=_NO_NUL),
    picked: str = Query(default="", max_length=_SECRET_REF_MAX, pattern=_NO_NUL),
    _session: UISessionContext = _require_session_dep,
    operator: Operator = _require_admin_person_dep,
) -> HTMLResponse:
    """``GET /ui/connectors/target-form/secrets?folder=...``."""
    listed = await read_secret_folder(operator, folder)
    return get_templates().TemplateResponse(
        request,
        "connectors/_target_wizard_secrets.html",
        {"listed": listed, "picked": picked, "secret_ref_of": secret_ref_of},
    )


def build_target_wizard_router() -> APIRouter:
    """Construct the router of the wizard."""
    # Pages and page parts only, so they stay out of the API file and the Go client.
    router = APIRouter(tags=["ui-connectors"], include_in_schema=False)
    for path, handler, method, name in (
        (_PATH, _page, "GET", "ui_target_wizard"),
        (_PATH, _submit, "POST", "ui_target_wizard_submit"),
        (_SECRETS_PATH, _secrets, "GET", "ui_target_wizard_secrets"),
    ):
        router.add_api_route(
            path, handler, methods=[method], name=name, response_class=HTMLResponse
        )
    return router
