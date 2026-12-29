# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The create form of a schedule or an event trigger: render, preview, submit.

All three need a person with ``tenant_admin``; the routes check that.

* :func:`render_create_modal` -- ``GET /ui/scheduler/create``. The dialog with
  the schedule builder. It mints a fresh CSRF token and sets the cookie again,
  so the form of a swapped dialog can be sent (#1693 / #1754).
* :func:`validate_cron` -- ``POST /ui/scheduler/validate-cron``. The preview
  under the builder: the schedule in words, its cron expression and the next
  runs. It uses the code of the submit
  (:mod:`~meho_backplane.ui.routes.scheduler.cadence`), so what it shows is what
  gets stored.
* :func:`create_trigger` -- ``POST /ui/scheduler/create``. Builds a
  :class:`~meho_backplane.scheduler.schemas.ScheduledTriggerCreate` and saves it
  with the service that the REST route uses. Success is 204 with ``HX-Redirect``
  to the list. After a mistake the dialog comes back with the message and with
  everything the person typed.
"""

from __future__ import annotations

import json
import math
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, Final

import structlog
from fastapi import HTTPException, Request, status
from fastapi.responses import HTMLResponse
from pydantic import ValidationError

from meho_backplane.agents.service import AgentDefinitionService
from meho_backplane.auth.operator import Operator
from meho_backplane.db.models import (
    ScheduledTriggerInFlightPolicy,
    ScheduledTriggerKind,
)
from meho_backplane.scheduler.schemas import (
    CheckSource,
    ScheduledTriggerCreate,
)
from meho_backplane.scheduler.service import (
    AgentDefinitionMissingError,
    CheckSourceNotFoundError,
    SchedulerAdminService,
)
from meho_backplane.ui.auth.middleware import UISessionContext
from meho_backplane.ui.csrf import mint_csrf_token, set_csrf_cookie
from meho_backplane.ui.routes.scheduler.cadence import (
    EVERY_HOURS,
    EVERY_MINUTES,
    REPEATS,
    WEEKDAYS,
    CadenceChoice,
    CadenceError,
    cron_of,
    describe_cron,
    next_runs,
)
from meho_backplane.ui.routes.work_ref_form import form_work_ref
from meho_backplane.ui.templating import get_templates

__all__ = [
    "cadence_choice",
    "create_trigger",
    "render_create_modal",
    "validate_cron",
]

_log = structlog.get_logger(__name__)

#: Levels of a JSON field. A person needs a few; thousands stop the JSON writer.
_MAX_JSON_LEVELS: Final = 32

#: What the form shows first. The names are those of the form fields.
_EMPTY_FORM: Final[Mapping[str, Any]] = {
    "kind": ScheduledTriggerKind.CRON.value,
    "agent_definition_id": "",
    "repeat": "days",
    "every_minutes": "15",
    "every_hours": "1",
    "minute": "0",
    "at": "09:00",
    "weekday": ["1"],
    "month_day": "1",
    "cron_expr": "",
    "timezone": "UTC",
    "fire_at_local": "",
    "start_on": "sensor",
    "sensor_ref": "",
    "dashboard_ref": "",
    "only_worsening": False,
    "event_filter": "",
    "prompt": "",
    "inputs": "",
    "in_flight_policy": ScheduledTriggerInFlightPolicy.FAIL_INTO_AUDIT.value,
    "work_ref": "",
}

#: What MEHO does with a run that a restart of MEHO stopped.
_IN_FLIGHT_LABELS: Final[Mapping[str, str]] = {
    ScheduledTriggerInFlightPolicy.FAIL_INTO_AUDIT.value: (
        "Mark the run as failed. The next run starts fresh."
    ),
    ScheduledTriggerInFlightPolicy.RESUME.value: "Continue the run. A step can happen twice.",
}


async def _render_modal(
    request: Request,
    session_ctx: UISessionContext,
    *,
    form: Mapping[str, Any] = _EMPTY_FORM,
    error_message: str | None = None,
) -> HTMLResponse:
    """The create dialog with the values of *form*, and a fresh CSRF token."""
    # One is enough: the field searches them (``ui/routes/pickers.py``).
    has_agents = bool(await AgentDefinitionService().list_(session_ctx.tenant_id, limit=1))
    csrf_token = mint_csrf_token(str(session_ctx.session_id))
    context: dict[str, object] = {
        "csrf_token": csrf_token,
        "has_agents": has_agents,
        "form": form,
        "repeats": REPEATS,
        "every_minutes": EVERY_MINUTES,
        "every_hours": EVERY_HOURS,
        "weekdays": WEEKDAYS,
        "in_flight_labels": {
            p.value: _IN_FLIGHT_LABELS.get(p.value, p.value) for p in ScheduledTriggerInFlightPolicy
        },
        "error_message": error_message,
    }
    response = get_templates().TemplateResponse(request, "scheduler/_create_modal.html", context)
    set_csrf_cookie(response, csrf_token)
    return response


async def render_create_modal(
    request: Request,
    session_ctx: UISessionContext,
) -> HTMLResponse:
    """The empty create dialog. Without an agent in the tenant it cannot be sent."""
    return await _render_modal(request, session_ctx)


async def validate_cron(request: Request, *, choice: CadenceChoice, timezone: str) -> HTMLResponse:
    """The preview: the schedule in words, its cron expression and the next runs.

    An empty cron field is no mistake yet: the person still types.
    """
    zone = timezone.strip() or "UTC"
    context: dict[str, object] = {"timezone": zone, "error": None, "cron_expr": "", "runs": []}
    typing = choice.repeat == "custom" and not choice.cron_expr.strip()
    if not typing:
        try:
            expr = cron_of(choice)
            context |= {
                "cron_expr": expr,
                "words": describe_cron(expr),
                "runs": next_runs(expr, zone, datetime.now(UTC)),
                "skips_months": choice.repeat == "months" and int(choice.month_day) > 28,
            }
        except CadenceError as exc:
            context["error"] = str(exc)
    return get_templates().TemplateResponse(request, "scheduler/_cron_preview.html", context)


def _parse_json_field(raw: str | None, *, field_name: str) -> dict[str, object] | None:
    """Parse an optional JSON-object form field, or 422 on malformed input.

    ``inputs`` and ``event_filter`` arrive as JSON text from a textarea.
    Empty / whitespace -> ``None`` (omitted). A non-object or unparseable
    value surfaces as a 422 the caller maps to a re-rendered modal banner.
    So does a value that the database cannot store (:func:`_check_storable`).
    """
    if raw is None or not raw.strip():
        return None
    try:
        parsed = json.loads(raw)
    except (ValueError, RecursionError) as exc:  # a huge number is a plain ValueError
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"{field_name} must be valid JSON",
        ) from exc
    if not isinstance(parsed, dict):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"{field_name} must be a JSON object",
        )
    _check_storable(parsed, field_name=field_name)
    return parsed


def _check_storable(value: object, *, field_name: str) -> None:
    """Refuse what a ``JSONB`` column of PostgreSQL cannot hold.

    A NUL character and half of a surrogate pair (``"\\u0000"`` and ``"\\ud800"`` are
    good JSON), and ``NaN`` and ``Infinity``, which Python reads from JSON. Keys count
    too. Without this check the save fails with a server error.
    """
    level: list[object] = [value]
    for _ in range(_MAX_JSON_LEVELS):
        below: list[object] = []
        for item in level:
            if isinstance(item, dict):
                below += [*item.keys(), *item.values()]
            elif isinstance(item, list):
                below += item
            elif isinstance(item, str):
                if any(char == "\x00" or "\ud800" <= char <= "\udfff" for char in item):
                    raise _refuse(f"{field_name} has a character that MEHO cannot store.")
            elif isinstance(item, float) and not math.isfinite(item):
                raise _refuse(f"{field_name} has a number that is not a real number.")
        if not below:
            return
        level = below
    raise _refuse(f"{field_name} has more than {_MAX_JSON_LEVELS} levels.")


def _parse_check_source(
    start_on: str,
    ref: str | None,
    *,
    only_worsening: bool,
) -> CheckSource:
    """Build the ``check_source`` from the "Start on" choice (blank = any)."""
    value = (ref or "").strip()
    source_id: uuid.UUID | None = None
    if value:
        try:
            source_id = uuid.UUID(value)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=(
                    f"Pick the {start_on} from the list, "
                    f"or leave the field empty for any {start_on}."
                ),
            ) from exc
    return CheckSource.model_validate(
        {"kind": start_on, "id": source_id, "only_worsening": only_worsening}
    )


def _parse_fire_at(raw: str | None) -> datetime | None:
    """Parse the ``one_off`` ``fire_at`` datetime-local field.

    The browser ``<input type="datetime-local">`` posts an ISO-8601
    string without a timezone offset (e.g. ``2026-07-01T09:30``). Treat a
    naive value as UTC wall-clock (the column's storage tz) so the trigger
    fires at the instant the operator intends; an offset-carrying value is
    honoured as-is. ``None`` / empty -> ``None`` (the schema validator then
    rejects a one-off with no fire_at as 422).
    """
    if raw is None or not raw.strip():
        return None
    try:
        parsed = datetime.fromisoformat(raw.strip())
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="fire_at must be an ISO-8601 datetime",
        ) from exc
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed


def _refuse(detail: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=detail)


def _inputs_of(prompt: str, inputs_raw: str) -> dict[str, object] | None:
    """The run inputs: the prompt field, and the JSON object for more."""
    inputs = _parse_json_field(inputs_raw, field_name="More inputs")
    if not prompt.strip():
        return inputs
    _check_storable(prompt, field_name="The prompt")
    if inputs and "prompt" in inputs:
        raise _refuse("The prompt is there twice: in its own field and in the JSON. Keep one.")
    return {"prompt": prompt.strip(), **(inputs or {})}


def _schedule_of(form: Mapping[str, Any]) -> str:
    """The cron expression of the form, checked: it has a next run in its time zone."""
    choice = cadence_choice(form)
    try:
        expr = cron_of(choice)
        next_runs(expr, str(form["timezone"]).strip() or "UTC", datetime.now(UTC), count=1)
    except CadenceError as exc:
        raise _refuse(str(exc)) from exc
    return expr


def cadence_choice(form: Mapping[str, Any]) -> CadenceChoice:
    """The schedule fields of the form."""
    return CadenceChoice(
        repeat=form["repeat"],
        every_minutes=form["every_minutes"],
        every_hours=form["every_hours"],
        minute=form["minute"],
        at=form["at"],
        weekdays=form["weekday"],
        month_day=form["month_day"],
        cron_expr=form["cron_expr"],
    )


def _build_create_payload(form: Mapping[str, Any]) -> ScheduledTriggerCreate:
    """Build + check a :class:`ScheduledTriggerCreate` from the form fields.

    Only the fields of the chosen ``kind`` count: the form also sends the fields
    of the parts it does not show. A mistake raises a 422 with one sentence.
    """
    try:
        kind = ScheduledTriggerKind(form["kind"])
    except ValueError as exc:
        raise _refuse(f"unknown trigger kind: {form['kind']!r}") from exc
    try:
        agent_id = uuid.UUID(form["agent_definition_id"])
    except ValueError as exc:
        raise _refuse("Pick an agent from the list.") from exc
    try:
        policy = ScheduledTriggerInFlightPolicy(form["in_flight_policy"])
    except ValueError as exc:
        raise _refuse(f"unknown in_flight_policy: {form['in_flight_policy']!r}") from exc

    fields: dict[str, Any] = {}
    start_on = form["start_on"]
    if kind == ScheduledTriggerKind.CRON:
        fields = {
            "cron_expr": _schedule_of(form),
            "timezone": form["timezone"].strip() or "UTC",
        }
    elif kind == ScheduledTriggerKind.ONE_OFF:
        fields = {"fire_at": _parse_fire_at(form["fire_at"])}
    elif start_on in ("sensor", "dashboard"):
        fields = {
            "check_source": _parse_check_source(
                start_on, form[f"{start_on}_ref"], only_worsening=form["only_worsening"]
            )
        }
    else:  # an event with a custom filter
        fields = {
            "event_filter": _parse_json_field(form["event_filter"], field_name="event_filter")
        }

    try:
        return ScheduledTriggerCreate(
            kind=kind,
            agent_definition_id=agent_id,
            inputs=_inputs_of(form["prompt"], form["inputs"]),
            in_flight_policy=policy,
            work_ref=form_work_ref(form["work_ref"]),
            **fields,
        )
    except ValidationError as exc:
        raise _refuse(_first_validation_message(exc)) from exc


def _first_validation_message(exc: ValidationError) -> str:
    """Extract a single human message from a Pydantic ValidationError.

    The discriminated-union + cron validators raise clear ``ValueError``
    messages ("cron triggers require cron_expr", "invalid cron
    expression: ..."); surface the first so the modal banner is
    actionable without dumping the full error chain.
    """
    errors = exc.errors()
    if errors:
        msg = errors[0].get("msg", "")
        # Pydantic prefixes "Value error, " on raised ValueErrors; strip it.
        return str(msg).removeprefix("Value error, ") or "invalid trigger payload"
    return "invalid trigger payload"


def _bind_audit_for_create(*, session_ctx: UISessionContext, kind: str) -> None:
    """Bind contextvars so the chassis audit + broadcast hooks fire.

    Mirrors the Bearer ``POST /api/v1/scheduler/triggers`` route's binding
    so the UI-driven create commits an audit row under the canonical
    ``scheduler.create`` op id (the UI session middleware does not bind
    these contextvars itself).
    """
    structlog.contextvars.bind_contextvars(
        operator_sub=session_ctx.operator_sub,
        tenant_id=str(session_ctx.tenant_id),
        audit_op_id="scheduler.create",
        audit_op_class="write",
        row_is_audit_query=False,
        audit_trigger_kind=kind,
    )


async def create_trigger(
    request: Request,
    session_ctx: UISessionContext,
    operator: Operator,
    *,
    form: Mapping[str, Any],
) -> HTMLResponse:
    """Save a new trigger and send the browser to the list.

    A mistake gives the dialog again, with the message and the typed values.
    """
    try:
        payload = _build_create_payload(form)
    except HTTPException as exc:
        detail = exc.detail if isinstance(exc.detail, str) else str(exc.detail)
        return await _render_modal(request, session_ctx, form=form, error_message=detail)

    _bind_audit_for_create(session_ctx=session_ctx, kind=payload.kind.value)

    service = SchedulerAdminService()
    try:
        entry = await service.create(
            tenant_id=operator.tenant_id,
            created_by_sub=operator.sub,
            payload=payload,
        )
    except AgentDefinitionMissingError:
        return await _render_modal(
            request,
            session_ctx,
            form=form,
            error_message="No agent definition with that id exists in this tenant.",
        )
    except CheckSourceNotFoundError:
        return await _render_modal(
            request,
            session_ctx,
            form=form,
            error_message="That Sensor or Dashboard does not exist in this tenant.",
        )

    structlog.contextvars.bind_contextvars(audit_trigger_id=str(entry.id))
    _log.info(
        "ui_scheduler_create",
        tenant_id=str(session_ctx.tenant_id),
        operator_sub=session_ctx.operator_sub,
        trigger_id=str(entry.id),
        kind=payload.kind.value,
    )
    return HTMLResponse(
        status_code=status.HTTP_204_NO_CONTENT,
        headers={"HX-Redirect": "/ui/scheduler"},
    )
