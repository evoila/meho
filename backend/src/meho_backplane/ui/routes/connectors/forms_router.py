# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Route registration for the target create / edit forms (Task #874).

Thin wrappers that parse FastAPI params + resolve the
tenant_admin-gated :class:`~meho_backplane.auth.operator.Operator`
dependency, then hand off to the render / submit helpers in
:mod:`~meho_backplane.ui.routes.connectors.forms`. Split from the
render logic so neither module exceeds the chassis-wide ~600-line
cap and the helpers stay unit-testable without a FastAPI
:class:`Request` fixture for the projection paths.

Route inventory (all gated server-side to a tenant admin who is a person, via
:func:`~meho_backplane.ui.routes.connectors.operator.resolve_human_admin_or_403`):

* ``GET   /ui/connectors/create``        -- HTMX-loaded create modal.
* ``POST  /ui/connectors/create``        -- create submit handler.
* ``GET   /ui/connectors/target-form/create/fields`` and
  ``GET   /ui/connectors/target-form/edit/{name}/fields`` -- the extra settings
  and the default port the connector of a product declares (HTMX, on a product
  or class change). Three or more parts after ``/ui/connectors/``, so no
  target page path matches them.
* ``GET   /ui/connectors/target/{name}/edit``   -- HTMX-loaded edit modal.
* ``PATCH /ui/connectors/target/{name}``        -- edit submit handler.
* ``GET   /ui/connectors/target/{name}/delete`` -- HTMX-loaded delete-confirm
  modal (G0.15-T10 #1218; v0.7.0 dogfood signal #6 closure UI follow-up).
* ``POST  /ui/connectors/target/{name}/delete`` -- delete submit handler.

Registration order is **load-bearing**: the literal-prefix routes
(``/ui/connectors/create``, ``/ui/connectors/target/{name}/edit``) are
mounted on their own router and the umbrella
:func:`~meho_backplane.ui.routes.connectors.build_router` includes
this router **before** the parametrised old address ``GET /ui/connectors/{name}``
so the literal ``"create"`` token is never captured as a target
``name`` by the redirect to the target page.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.auth.operator import Operator
from meho_backplane.db.engine import get_session
from meho_backplane.targets.resolver import resolve_target
from meho_backplane.ui.auth.middleware import UISessionContext, require_ui_session
from meho_backplane.ui.routes.connectors.forms import (
    render_create_modal,
    render_delete_modal,
    render_edit_modal,
    submit_create,
    submit_delete,
    submit_edit,
)
from meho_backplane.ui.routes.connectors.forms_declared import (
    declared_view,
    extra_values_from,
    load_declared,
    port_after_product_change,
)
from meho_backplane.ui.routes.connectors.operator import resolve_human_admin_or_403
from meho_backplane.ui.templating import get_templates

__all__ = ["build_forms_router"]

#: Module-level :class:`Depends` closures -- ruff B008 idiom matching
#: the chassis dashboard / topology / memory routes.
_require_session_dep = Depends(require_ui_session)
_require_admin_dep = Depends(resolve_human_admin_or_403)
_get_session_dep = Depends(get_session)

#: Form-field length caps mirroring the
#: :class:`~meho_backplane.targets.schemas.TargetCreate` field bounds.
#: The server-side Pydantic validation is authoritative; these caps
#: bound the form-body parse against a paste-from-clipboard accident
#: before the bytes reach the schema.
_NAME_MAX = 200
_PRODUCT_MAX = 100
_HOST_MAX = 512
_SECRET_REF_MAX = 1024
_ALIASES_MAX = 2048
_NOTES_MAX = 8192
_PORT_MAX = 16
_IMPL_MAX = 200


async def _create_modal_handler(
    request: Request,
    product: str = Query(default="", max_length=_PRODUCT_MAX),
    session_ctx: UISessionContext = _require_session_dep,
    operator: Operator = _require_admin_dep,
) -> HTMLResponse:
    """``GET /ui/connectors/create[?product=...]`` -- HTMX-loaded create modal fragment."""
    return await render_create_modal(request, session_ctx, operator, product=product)


async def _posted_extras(request: Request) -> dict[str, str]:
    """The ``extra__<key>`` values of the posted form (the last one of a key wins)."""
    form = await request.form()
    return extra_values_from({k: str(form.getlist(k)[-1]) for k in form})


_CREATE_FIELDS_PATH = "/ui/connectors/target-form/create/fields"


def _edit_fields_path(name: str) -> str:
    return f"/ui/connectors/target-form/edit/{quote(name)}/fields"


async def _render_target_fields(
    request: Request,
    operator: Operator,
    *,
    fields_url: str,
    product: str,
    preferred_impl_id: str | None,
    port: str | None,
    declared_port: str | None,
    stored: Mapping[str, Any] | None = None,
) -> HTMLResponse:
    """The fragment inside ``#target-declared-fields``.

    It holds the summary, the choice of connector class, and the extra
    settings. A typed value wins over a stored one. It also swaps the port
    input out of band: an empty port, or a port that was only the earlier
    declared one, becomes the new declared port. A product that declares
    nothing gets an empty fragment.
    """
    declared = await load_declared(operator, product, preferred_impl_id)
    context: dict[str, object] = {"declared": None, "fields_url": fields_url}
    new_default = None
    view: dict[str, Any] | None = None
    if declared is not None:
        values = extra_values_from(dict(request.query_params))
        view = declared_view(declared, values=values, stored=stored)
        context["declared"] = view
        new_default = declared.chosen.default_port
    if declared is not None or declared_port:
        oob_port = port_after_product_change(port, declared_port, new_default)
        context["oob_port"] = oob_port
        typed = (port or "").strip()
        person_typed = bool(typed) and typed != (declared_port or "").strip()
        if view is not None and (
            person_typed or oob_port != ("" if new_default is None else str(new_default))
        ):
            # The port stays the person's own, so the form gets no declared
            # port that a later change could take for a port MEHO filled.
            view["default_port"] = None
    return get_templates().TemplateResponse(
        request, "connectors/_target_fields_fragment.html", context
    )


async def _create_fields_handler(
    request: Request,
    product: str = Query(default="", max_length=_PRODUCT_MAX),
    preferred_impl_id: str | None = Query(default=None, max_length=_IMPL_MAX),
    port: str | None = Query(default=None, max_length=_PORT_MAX),
    declared_port: str | None = Query(default=None, max_length=_PORT_MAX),
    session_ctx: UISessionContext = _require_session_dep,
    operator: Operator = _require_admin_dep,
) -> HTMLResponse:
    """``GET /ui/connectors/target-form/create/fields`` -- the field fragment of the create form."""
    del session_ctx  # gate only.
    return await _render_target_fields(
        request,
        operator,
        fields_url=_CREATE_FIELDS_PATH,
        product=product,
        preferred_impl_id=preferred_impl_id,
        port=port,
        declared_port=declared_port,
    )


async def _edit_fields_handler(
    request: Request,
    name: str,
    product: str = Query(default="", max_length=_PRODUCT_MAX),
    preferred_impl_id: str | None = Query(default=None, max_length=_IMPL_MAX),
    port: str | None = Query(default=None, max_length=_PORT_MAX),
    declared_port: str | None = Query(default=None, max_length=_PORT_MAX),
    session_ctx: UISessionContext = _require_session_dep,
    operator: Operator = _require_admin_dep,
    db_session: AsyncSession = _get_session_dep,
) -> HTMLResponse:
    """``GET /ui/connectors/target-form/edit/{name}/fields`` -- the edit form's fragment.

    Reads the target in the tenant of the session, like the edit modal (404
    for an unknown name or one of another tenant), and fills each declared
    setting from the stored ``extras`` when no value was typed.
    """
    target = await resolve_target(db_session, session_ctx.tenant_id, name)
    return await _render_target_fields(
        request,
        operator,
        fields_url=_edit_fields_path(target.name),
        product=product,
        preferred_impl_id=preferred_impl_id,
        port=port,
        declared_port=declared_port,
        stored=target.extras or {},
    )


async def _create_submit_handler(
    request: Request,
    # ``Form(default="")`` (not ``Form(...)``) on the text fields so an
    # empty / omitted submit flows to the ``TargetCreate`` Pydantic
    # validation rather than tripping FastAPI's own raw-JSON 422 -- the
    # #874 contract is "invalid input re-renders the *form* with field
    # errors", which means the modal-rendering handler must own the
    # validation, not the framework boundary.
    name: str = Form(default="", max_length=_NAME_MAX),
    product: str = Form(default="", max_length=_PRODUCT_MAX),
    host: str = Form(default="", max_length=_HOST_MAX),
    port: str | None = Form(default=None, max_length=_PORT_MAX),
    auth_model: str = Form(default="shared_service_account"),
    secret_ref: str | None = Form(default=None, max_length=_SECRET_REF_MAX),
    vpn_required: bool = Form(default=False),
    aliases: str | None = Form(default=None, max_length=_ALIASES_MAX),
    notes: str | None = Form(default=None, max_length=_NOTES_MAX),
    managed_realm: str | None = Form(default=None, max_length=_NAME_MAX),
    preferred_impl_id: str | None = Form(default=None, max_length=_IMPL_MAX),
    session_ctx: UISessionContext = _require_session_dep,
    operator: Operator = _require_admin_dep,
    db_session: AsyncSession = _get_session_dep,
) -> HTMLResponse:
    """``POST /ui/connectors/create`` -- create one target via the REST handler.

    An unchecked ``vpn_required`` checkbox is omitted from the form
    body entirely (HTML checkbox semantics), so FastAPI's
    ``Form(default=False)`` lands the correct ``False``; a checked box
    posts the literal value the template sets and coerces to ``True``.
    """
    return await submit_create(
        request,
        session_ctx,
        operator,
        db_session,
        name=name,
        product=product,
        host=host,
        port=port,
        auth_model=auth_model,
        secret_ref=secret_ref,
        vpn_required=vpn_required,
        aliases_raw=aliases,
        notes=notes,
        managed_realm=managed_realm,
        preferred_impl_id=preferred_impl_id,
        extra_values=await _posted_extras(request),
    )


async def _edit_modal_handler(
    request: Request,
    name: str,
    session_ctx: UISessionContext = _require_session_dep,
    operator: Operator = _require_admin_dep,
    db_session: AsyncSession = _get_session_dep,
) -> HTMLResponse:
    """``GET /ui/connectors/target/{name}/edit`` -- pre-populated edit modal fragment."""
    return await render_edit_modal(request, session_ctx, operator, db_session, target_name=name)


async def _delete_modal_handler(
    request: Request,
    name: str,
    session_ctx: UISessionContext = _require_session_dep,
    operator: Operator = _require_admin_dep,
    db_session: AsyncSession = _get_session_dep,
) -> HTMLResponse:
    """``GET /ui/connectors/target/{name}/delete`` -- HTMX-loaded confirm modal.

    G0.15-T10 #1218. Pre-checks the cascade count so the modal can
    show the operator how many topology rows reference the target
    (the REST DELETE handler 409s when non-zero without ``?force=true``;
    surfacing the count here lets the modal pre-set the force flag).
    """
    del operator  # gate only.
    return await render_delete_modal(request, session_ctx, db_session, target_name=name)


async def _delete_submit_handler(
    name: str,
    force: bool = Query(default=False),
    session_ctx: UISessionContext = _require_session_dep,
    operator: Operator = _require_admin_dep,
    db_session: AsyncSession = _get_session_dep,
) -> HTMLResponse:
    """``POST /ui/connectors/target/{name}/delete[?force=true]`` -- submit handler.

    G0.15-T10 #1218. Delegates to
    :func:`~meho_backplane.api.v1.targets.delete_target` (the same
    in-process handler the REST surface exposes) so the UI write and
    the REST write share one validation + cascade-count + audit code
    path. Success -> 204 + ``HX-Redirect: /ui/connectors``; a 409 from
    a missing ``?force=true`` flag is the REST contract -- the modal
    pre-sets ``force=true`` when the GET pre-check showed cascade refs,
    so the typical submit lands clean.
    """
    return await submit_delete(
        session_ctx,
        operator,
        db_session,
        target_name=name,
        force=force,
    )


async def _edit_submit_handler(
    request: Request,
    name: str,
    # ``Form(default=...)`` for the same reason as the create handler:
    # invalid input must re-render the modal with field errors, so the
    # ``TargetUpdate`` Pydantic pass owns validation rather than the
    # framework boundary.
    product: str = Form(default="", max_length=_PRODUCT_MAX),
    host: str = Form(default="", max_length=_HOST_MAX),
    port: str | None = Form(default=None, max_length=_PORT_MAX),
    auth_model: str = Form(default="shared_service_account"),
    secret_ref: str | None = Form(default=None, max_length=_SECRET_REF_MAX),
    vpn_required: bool = Form(default=False),
    aliases: str | None = Form(default=None, max_length=_ALIASES_MAX),
    notes: str | None = Form(default=None, max_length=_NOTES_MAX),
    managed_realm: str | None = Form(default=None, max_length=_NAME_MAX),
    preferred_impl_id: str | None = Form(default=None, max_length=_IMPL_MAX),
    session_ctx: UISessionContext = _require_session_dep,
    operator: Operator = _require_admin_dep,
    db_session: AsyncSession = _get_session_dep,
) -> HTMLResponse:
    """``PATCH /ui/connectors/target/{name}`` -- update one target via the REST handler."""
    return await submit_edit(
        request,
        session_ctx,
        operator,
        db_session,
        target_name=name,
        product=product,
        host=host,
        port=port,
        auth_model=auth_model,
        secret_ref=secret_ref,
        vpn_required=vpn_required,
        aliases_raw=aliases,
        notes=notes,
        managed_realm=managed_realm,
        preferred_impl_id=preferred_impl_id,
        extra_values=await _posted_extras(request),
    )


def build_forms_router() -> APIRouter:
    """Construct the target create / edit forms :class:`APIRouter`.

    Factory function (not a module-level constant) so a test app can
    construct parallel routers without sharing route state -- mirrors
    the list / detail / probe router convention. The literal
    ``/ui/connectors/create`` route must register before the old
    address ``GET /ui/connectors/{name}`` (handled by the include order in
    :func:`~meho_backplane.ui.routes.connectors.build_router`).
    """
    router = APIRouter(tags=["ui-connectors"])
    router.add_api_route(
        "/ui/connectors/create",
        _create_modal_handler,
        methods=["GET"],
        name="ui_connectors_create_modal",
        response_class=HTMLResponse,
    )
    router.add_api_route(
        "/ui/connectors/create",
        _create_submit_handler,
        methods=["POST"],
        name="ui_connectors_create_submit",
        response_class=HTMLResponse,
    )
    router.add_api_route(
        _CREATE_FIELDS_PATH,
        _create_fields_handler,
        methods=["GET"],
        name="ui_connectors_create_fields",
        response_class=HTMLResponse,
    )
    router.add_api_route(
        "/ui/connectors/target-form/edit/{name}/fields",
        _edit_fields_handler,
        methods=["GET"],
        name="ui_connectors_edit_fields",
        response_class=HTMLResponse,
    )
    router.add_api_route(
        "/ui/connectors/target/{name}/edit",
        _edit_modal_handler,
        methods=["GET"],
        name="ui_connectors_edit_modal",
        response_class=HTMLResponse,
    )
    router.add_api_route(
        "/ui/connectors/target/{name}/delete",
        _delete_modal_handler,
        methods=["GET"],
        name="ui_connectors_delete_modal",
        response_class=HTMLResponse,
    )
    router.add_api_route(
        "/ui/connectors/target/{name}/delete",
        _delete_submit_handler,
        methods=["POST"],
        name="ui_connectors_delete_submit",
        response_class=HTMLResponse,
    )
    router.add_api_route(
        "/ui/connectors/target/{name}",
        _edit_submit_handler,
        methods=["PATCH"],
        name="ui_connectors_edit_submit",
        response_class=HTMLResponse,
    )
    return router
