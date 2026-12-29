# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Route registration for the create + cancel write surfaces (Task #1826).

Thin wrappers that parse FastAPI params + resolve the tenant_admin-gated
:class:`~meho_backplane.auth.operator.Operator` dependency, then hand off
to the render / submit helpers in
:mod:`~meho_backplane.ui.routes.scheduler.create` and
:mod:`~meho_backplane.ui.routes.scheduler.cancel`. Split from the render
logic so neither module exceeds the chassis ~600-line cap and the helpers
stay unit-testable without a FastAPI :class:`Request` fixture.

Route inventory (all gated server-side to a tenant_admin who is a person via
:func:`~meho_backplane.ui.routes.scheduler.operator.resolve_human_admin_or_403`;
an agent, service or runner login gets 403 ``human_principal_required``):

* ``GET  /ui/scheduler/create``              -- HTMX-loaded create modal.
* ``POST /ui/scheduler/validate-cron``       -- live cron validate + preview.
* ``POST /ui/scheduler/create``              -- create submit handler.
* ``GET  /ui/scheduler/{id}/cancel``         -- HTMX-loaded confirm modal.
* ``POST /ui/scheduler/{id}/cancel``         -- terminal cancel submit.

Registration order is **load-bearing**: this router is included **before**
the parametrised ``GET /ui/scheduler/{trigger_id}`` detail route (in the
umbrella :func:`~meho_backplane.ui.routes.scheduler.build_router`) so the
literal ``"create"`` / ``"validate-cron"`` tokens are never captured as a
trigger id by the detail handler.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse
from pydantic import Field

from meho_backplane.auth.operator import Operator
from meho_backplane.ui.auth.middleware import UISessionContext, require_ui_session
from meho_backplane.ui.routes.scheduler.cancel import render_cancel_modal, submit_cancel
from meho_backplane.ui.routes.scheduler.create import (
    cadence_choice,
    create_trigger,
    render_create_modal,
    validate_cron,
)
from meho_backplane.ui.routes.scheduler.operator import resolve_human_admin_or_403
from meho_backplane.work_ref import WORK_REF_MAX_CHARS

__all__ = ["build_forms_router"]

#: Module-level ``Depends`` closures -- ruff B008 idiom matching the
#: connectors / memory routes.
_require_session_dep = Depends(require_ui_session)
_require_admin_dep = Depends(resolve_human_admin_or_403)

#: Form-field length caps mirroring the
#: :class:`~meho_backplane.scheduler.schemas.ScheduledTriggerCreate` field
#: bounds. The server-side Pydantic validation is authoritative; these
#: caps bound the form-body parse against a paste-from-clipboard accident
#: before the bytes reach the schema.
_CRON_MAX = 128
_TIMEZONE_MAX = 64
_FIRE_AT_MAX = 64
_JSON_MAX = 16384
_SHORT_MAX = 16
#: A name typed into a search field comes back instead of an id.
_REF_MAX = 256


def _cadence_fields(
    # Without ``repeat`` the cron expression counts, as before the builder.
    repeat: Annotated[str, Form(max_length=_SHORT_MAX)] = "custom",
    every_minutes: Annotated[str, Form(max_length=_SHORT_MAX)] = "",
    every_hours: Annotated[str, Form(max_length=_SHORT_MAX)] = "",
    minute: Annotated[str, Form(max_length=_SHORT_MAX)] = "",
    at: Annotated[str, Form(max_length=_SHORT_MAX)] = "",
    # At most 16 days, and each of them is a short text.
    weekday: Annotated[
        list[Annotated[str, Field(max_length=_SHORT_MAX)]] | None, Form(max_length=_SHORT_MAX)
    ] = None,
    month_day: Annotated[str, Form(max_length=_SHORT_MAX)] = "",
    cron_expr: Annotated[str, Form(max_length=_CRON_MAX)] = "",
    timezone: Annotated[str, Form(max_length=_TIMEZONE_MAX)] = "UTC",
) -> dict[str, Any]:
    """The fields of the schedule builder, for the preview and the submit."""
    return {
        "repeat": repeat,
        "every_minutes": every_minutes,
        "every_hours": every_hours,
        "minute": minute,
        "at": at,
        "weekday": weekday or [],
        "month_day": month_day,
        "cron_expr": cron_expr,
        "timezone": timezone,
    }


_cadence_dep = Depends(_cadence_fields)


async def _create_modal_handler(
    request: Request,
    session_ctx: UISessionContext = _require_session_dep,
    operator: Operator = _require_admin_dep,
) -> HTMLResponse:
    """``GET /ui/scheduler/create`` -- HTMX-loaded create modal fragment."""
    del operator  # gate only; render needs no operator-specific context.
    return await render_create_modal(request, session_ctx)


async def _validate_cron_handler(
    request: Request,
    cadence: dict[str, Any] = _cadence_dep,
    session_ctx: UISessionContext = _require_session_dep,
    operator: Operator = _require_admin_dep,
) -> HTMLResponse:
    """``POST /ui/scheduler/validate-cron`` -- the schedule in words and its next runs."""
    del operator  # gate only.
    return await validate_cron(
        request, choice=cadence_choice(cadence), timezone=cadence["timezone"]
    )


async def _create_submit_handler(
    request: Request,
    # A default on every field: a missing one goes to the schema check, which
    # gives the dialog back with a sentence, and not a raw 422.
    cadence: dict[str, Any] = _cadence_dep,
    kind: str = Form(default="cron", max_length=_SHORT_MAX),
    agent_definition_id: str = Form(default="", max_length=_REF_MAX),
    fire_at: str = Form(default="", max_length=_FIRE_AT_MAX),
    fire_at_local: str = Form(default="", max_length=_FIRE_AT_MAX),
    start_on: str = Form(default="custom", max_length=_SHORT_MAX),
    sensor_ref: str = Form(default="", max_length=_REF_MAX),
    dashboard_ref: str = Form(default="", max_length=_REF_MAX),
    only_worsening: bool = Form(default=False),
    event_filter: str = Form(default="", max_length=_JSON_MAX),
    prompt: str = Form(default="", max_length=_JSON_MAX),
    inputs: str = Form(default="", max_length=_JSON_MAX),
    in_flight_policy: str = Form(default="fail_into_audit", max_length=64),
    work_ref: str = Form(default="", max_length=WORK_REF_MAX_CHARS),
    session_ctx: UISessionContext = _require_session_dep,
    operator: Operator = _require_admin_dep,
) -> HTMLResponse:
    """``POST /ui/scheduler/create`` -- create one trigger via the in-process service."""
    form = cadence | {
        "kind": kind,
        "agent_definition_id": agent_definition_id,
        "fire_at": fire_at,
        "fire_at_local": fire_at_local,
        "start_on": start_on,
        "sensor_ref": sensor_ref,
        "dashboard_ref": dashboard_ref,
        "only_worsening": only_worsening,
        "event_filter": event_filter,
        "prompt": prompt,
        "inputs": inputs,
        "in_flight_policy": in_flight_policy,
        "work_ref": work_ref,
    }
    return await create_trigger(request, session_ctx, operator, form=form)


async def _cancel_modal_handler(
    request: Request,
    trigger_id: uuid.UUID,
    session_ctx: UISessionContext = _require_session_dep,
    operator: Operator = _require_admin_dep,
) -> HTMLResponse:
    """``GET /ui/scheduler/{id}/cancel`` -- HTMX-loaded terminal-confirm modal."""
    del operator  # gate only.
    return await render_cancel_modal(request, session_ctx, trigger_id)


async def _cancel_submit_handler(
    request: Request,
    trigger_id: uuid.UUID,
    session_ctx: UISessionContext = _require_session_dep,
    operator: Operator = _require_admin_dep,
) -> HTMLResponse:
    """``POST /ui/scheduler/{id}/cancel`` -- cancel one trigger (terminal)."""
    return await submit_cancel(request, session_ctx, operator, trigger_id)


def build_forms_router() -> APIRouter:
    """Construct the scheduler create + cancel forms :class:`APIRouter`.

    Factory function (chassis convention). The literal-prefix routes
    (``/ui/scheduler/create``, ``/ui/scheduler/validate-cron``) must
    register before the parametrised ``GET /ui/scheduler/{trigger_id}``
    detail route -- handled by the include order in
    :func:`~meho_backplane.ui.routes.scheduler.build_router`. The
    ``/ui/scheduler/{id}/cancel`` routes carry an extra literal segment
    so they never collide with the bare detail path.
    """
    router = APIRouter(tags=["ui-scheduler"])
    router.add_api_route(
        "/ui/scheduler/create",
        _create_modal_handler,
        methods=["GET"],
        name="ui_scheduler_create_modal",
        response_class=HTMLResponse,
    )
    router.add_api_route(
        "/ui/scheduler/validate-cron",
        _validate_cron_handler,
        methods=["POST"],
        name="ui_scheduler_validate_cron",
        response_class=HTMLResponse,
    )
    router.add_api_route(
        "/ui/scheduler/create",
        _create_submit_handler,
        methods=["POST"],
        name="ui_scheduler_create_submit",
        response_class=HTMLResponse,
    )
    router.add_api_route(
        "/ui/scheduler/{trigger_id}/cancel",
        _cancel_modal_handler,
        methods=["GET"],
        name="ui_scheduler_cancel_modal",
        response_class=HTMLResponse,
    )
    router.add_api_route(
        "/ui/scheduler/{trigger_id}/cancel",
        _cancel_submit_handler,
        methods=["POST"],
        name="ui_scheduler_cancel_submit",
        response_class=HTMLResponse,
    )
    return router
