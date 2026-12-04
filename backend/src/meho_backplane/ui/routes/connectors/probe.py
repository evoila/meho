# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``POST /ui/connectors/{name}/probe`` -- tenant_admin re-probe action.

Initiative #340 (G10.3 Connectors + Targets UI), Task #873 (T1) work
item #6. The re-probe button on the detail page (fingerprint card)
posts here via HTMX (``hx-post`` + ``hx-target="#fingerprint-card"``
+ ``hx-swap="outerHTML"``). The handler:

1. Lifts the full operator via
   :func:`~meho_backplane.ui.routes.connectors.operator.resolve_operator_or_403`,
   which re-validates the access token through the chassis JWT chain
   and gates on :class:`~meho_backplane.auth.operator.TenantRole.TENANT_ADMIN`
   server-side. A non-admin call raises 403 -- the template's
   ``hx-on::after-request`` handler renders the alert.

2. Resolves the target tenant-scoped via
   :func:`~meho_backplane.targets.resolver.resolve_target`. 404 on
   a cross-tenant or near-miss name (alias-aware match).

3. Runs the probe through
   :func:`~meho_backplane.api.v1.targets.probe_and_store_fingerprint`,
   the one function behind every probe of a target (the REST route,
   the ``targets.probe`` operation and the "Test connection" card use
   it too). So every check of that function runs here as well, for
   example the check of the target's secret field map. Its errors
   become alert HTML fragments, which HTMX swaps into the fingerprint
   card slot without a full-page reload:

   * no connector fits (:class:`ConnectorChoiceRefused`, reason
     ``no_connector``, 501) -> an alert naming the missing
     ``(product, version)`` pair.
   * more than one connector fits (:class:`ConnectorChoiceRefused`,
     reason ``ambiguous_connector``, 409) -> an alert naming the
     candidate set and the fix (set ``target.preferred_impl_id`` to one
     of them).
   * a secret field map that names a field the secret does not have
     (``kind`` ``secret_field_map_source_missing``) -> an alert naming
     the missing fields.
   * a target secret MEHO cannot read (422) -> an alert with the
     answer a call gets, with no Vault text and no Vault address.

   None of these writes to the row, so the stored fingerprint stays.
   The route tells these refusals apart by their type or reason code,
   never by the HTTP status. Any other error a connector raises, with
   any status, leaves with its own status and detail.

4. On success the shared function has stored the new
   :class:`FingerprintResult` in ``targets.fingerprint`` and bumped
   ``updated_at``, so a re-render of the detail page after a UI
   re-probe is the same as after a CLI re-probe.

5. Returns the freshly-rendered ``_fingerprint_card.html`` fragment.
   The HTMX swap replaces the previous card in place.

An error of the target, and MEHO's own failure, store nothing and end as
an HTTP 500, as on v0.49.0. The error that leaves the handler is
:class:`TargetProbeFailedError`: only the class name of the error and the
reason, with no cause, so no log and no answer gets the system's text. A
failed read of the target's secret ends with only the fixed message: as
:class:`CaughtSecretReadError` (HTTP 500), or with the store's HTTP status
when the store's error carries one. The route keeps its own record of the
failed secret reads of the probe (:func:`watch_secret_reads`). A target
secret MEHO cannot read keeps its 422 alert. For any other error, two
questions decide: did the probe raise, and does the record hold a failed
read. With a failed read, main's answer built from the record leaves; with
none, the error leaves as it is.

The handler is **server-side authoritative** on the RBAC gate; the
template hides the button when the operator isn't admin, but a
crafted POST hitting this endpoint with a stolen / forged form still
fails on the 403 from
:func:`~meho_backplane.ui.routes.connectors.operator.resolve_operator_or_403`.
"""

from __future__ import annotations

from typing import cast

import structlog
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.api.v1.targets import (
    ConnectorChoiceRefused,
    FingerprintFailed,
    probe_and_store_fingerprint,
)
from meho_backplane.auth.operator import Operator
from meho_backplane.auth.store_errors import logs_without_store_text
from meho_backplane.connectors._shared.credential_backend import watch_secret_reads
from meho_backplane.connectors._shared.fingerprint import (
    CaughtSecretReadError,
    secret_read_answer,
)
from meho_backplane.connectors._shared.vault_creds import (
    TargetSecretForbiddenError,
    TargetSecretNotFoundError,
)
from meho_backplane.db.engine import get_session
from meho_backplane.db.models import Target as TargetORM
from meho_backplane.operations._errors_target_secret import target_secret_error_detail
from meho_backplane.targets.resolver import resolve_target
from meho_backplane.ui.auth.middleware import UISessionContext, require_ui_session
from meho_backplane.ui.csrf import CSRF_COOKIE_NAME, mint_csrf_token
from meho_backplane.ui.routes.connectors.detail import _project_target
from meho_backplane.ui.routes.connectors.operator import resolve_operator_or_403
from meho_backplane.ui.templating import get_templates

__all__ = ["build_probe_router"]

_log = structlog.get_logger(__name__)


def _render_alert(
    request: Request,
    *,
    target_name: str,
    title: str,
    message: str,
    status_code: int,
) -> HTMLResponse:
    """Render the alert HTML fragment for a probe failure.

    Returned in place of the fingerprint card so the HTMX swap drops
    the alert into the slot without disturbing the rest of the
    detail page. The ``status_code`` is propagated so the template's
    ``hx-on::after-request`` handler can branch on the response code
    (e.g. open the alert toast at the top of the page in addition to
    swapping the slot).
    """
    return get_templates().TemplateResponse(
        request,
        "connectors/_probe_alert.html",
        {"target_name": target_name, "title": title, "message": message},
        status_code=status_code,
    )


def _alert_message(detail: object) -> str:
    """The alert text of an answer of the shared probe: its ``message``, else its text."""
    if isinstance(detail, dict):
        return str(detail.get("message", ""))
    return str(detail)


class TargetProbeFailedError(RuntimeError):
    """The console re-probe failed with an HTTP 500 of the shared probe.

    It holds only the class name of the error and the probe's reason,
    never the error's text, headers or body, and it has no cause.
    """

    def __init__(self, exception_class: str, reason: str | None) -> None:
        super().__init__(f"the probe of the target failed: {exception_class}: {reason}")


#: The alert title for each reason of the shared probe's connector-choice refusal.
_CHOICE_ALERT_TITLES: dict[str, str] = {
    "no_connector": "No matching connector",
    "ambiguous_connector": "Connector resolution ambiguous",
}

#: The ``kind`` of the shared probe's refusal of a secret field map.
_FIELD_MAP_REFUSAL = "secret_field_map_source_missing"


def _alert_title(exc: HTTPException) -> str | None:
    """The alert title for *exc*, or ``None`` when the card shows no alert for it.

    Only the shared probe's own refusals get an alert, told apart by their
    type or reason code, never by the HTTP status. Any other error, for
    example one a connector raises, leaves with its own status and detail.
    """
    if isinstance(exc, ConnectorChoiceRefused):
        return _CHOICE_ALERT_TITLES.get(exc.reason)
    detail = exc.detail
    if isinstance(detail, dict) and detail.get("kind") == _FIELD_MAP_REFUSAL:
        return "The secret field map does not match the secret"
    return None


#: Module-level :class:`fastapi.Depends` closures -- ruff B008 idiom.
_require_ui_session_dep = Depends(require_ui_session)
_get_session_dep = Depends(get_session)
_require_admin_operator_dep = Depends(resolve_operator_or_403)


async def _probe(db_session: AsyncSession, target: TargetORM, operator: Operator) -> None:
    """Run the shared probe; after a failed read of the target's secret, main's answer.

    Main's decision, in main's order: a target secret MEHO cannot read
    passes on to the route's 422 alert. For any other error, the route's
    own record of failed secret reads decides: with a failed read on record,
    the answer built from the record leaves (only the fixed message, with the
    store's HTTP status when its error has one); with an empty record, the
    error leaves as it is. A probe that did not raise keeps its answer.
    """
    failed: Exception | None = None
    with watch_secret_reads() as failed_reads:
        try:
            # The REST probe's switch is not used: an error of the target
            # stores nothing and ends as an HTTP 500, as on v0.49.0.
            await probe_and_store_fingerprint(
                db_session, target, operator=operator, store_target_errors=False
            )
        except (TargetSecretNotFoundError, TargetSecretForbiddenError):
            raise
        except Exception as exc:
            if not failed_reads:
                raise
            # Any other error after a failed read: the fixed message, HTTP 500.
            failed = secret_read_answer(exc, failed_reads) or CaughtSecretReadError(
                failed_reads[-1]
            )
    if failed is not None:
        raise failed  # outside the handler, so it has no link to the error it replaces


@logs_without_store_text  # the whole re-probe: no log line holds store text
async def _do_probe(
    request: Request,
    *,
    target_name: str,
    session_ctx: UISessionContext,
    db_session: AsyncSession,
    operator: Operator,
) -> HTMLResponse:
    """Re-run the connector probe and return the refreshed card or alert."""
    target = await resolve_target(db_session, session_ctx.tenant_id, target_name)
    failed: TargetProbeFailedError | None = None
    try:
        await _probe(db_session, target, operator)
    except (TargetSecretNotFoundError, TargetSecretForbiddenError) as secret_exc:
        # The same answer as the REST probe and a call: no Vault text, no
        # Vault address. Nothing is stored.
        detail = target_secret_error_detail(secret_exc, tenant_id=session_ctx.tenant_id)
        _log.warning(
            "ui_target_reprobe_secret_unreadable",
            target_name=target.name,
            tenant_id=str(session_ctx.tenant_id),
            operator_sub=operator.sub,
            error_code=detail["error"],
            secret_ref=detail.get("secret_ref"),
        )
        return _render_alert(
            request,
            target_name=target.name,
            title="MEHO cannot read the target's secret",
            message=str(detail["message"]),
            status_code=422,
        )
    except FingerprintFailed as exc:
        # Only the class name and the reason; the detail holds the error's text.
        reason = exc.probe_result.reason if exc.probe_result is not None else None
        detail = cast("dict[str, str]", exc.detail)  # FingerprintFailed sets a dict
        failed = TargetProbeFailedError(detail["exception_class"], reason)
    except HTTPException as exc:
        title = _alert_title(exc)
        if title is None:
            raise
        return _render_alert(
            request,
            target_name=target.name,
            title=title,
            message=_alert_message(exc.detail),
            status_code=exc.status_code,
        )
    if failed is not None:
        raise failed  # outside the handler, so it has no link to the target's error
    _log.info(
        "ui_target_reprobe_success",
        target_id=str(target.id),
        target_name=target.name,
        tenant_id=str(session_ctx.tenant_id),
        operator_sub=operator.sub,
    )
    csrf_token = mint_csrf_token(str(session_ctx.session_id))
    context = {
        "target": _project_target(target),
        "is_tenant_admin": True,
        "csrf_token": csrf_token,
    }
    response = get_templates().TemplateResponse(
        request,
        "connectors/_fingerprint_card.html",
        context,
    )
    response.set_cookie(
        key=CSRF_COOKIE_NAME,
        value=csrf_token,
        httponly=False,
        secure=True,
        samesite="strict",
        path="/ui",
    )
    return response


def build_probe_router() -> APIRouter:
    """Construct the re-probe :class:`APIRouter`.

    Registers the single ``POST /ui/connectors/{name}/probe`` route.
    The chassis :class:`~meho_backplane.ui.csrf.CSRFMiddleware`
    enforces the double-submit cookie chain on every state-changing
    UI verb; the template's ``hx-headers`` directive (set on the
    page wrapper) echoes ``X-CSRF-Token`` into the outbound request
    so the gate passes by construction.
    """
    router = APIRouter(tags=["ui-connectors"])

    async def _handler(
        request: Request,
        name: str,
        session_ctx: UISessionContext = _require_ui_session_dep,
        db_session: AsyncSession = _get_session_dep,
        operator: Operator = _require_admin_operator_dep,
    ) -> HTMLResponse:
        """``POST /ui/connectors/{name}/probe``."""
        if not name or len(name) > 200:
            raise HTTPException(status_code=404, detail=f"target {name!r} not found")
        return await _do_probe(
            request,
            target_name=name,
            session_ctx=session_ctx,
            db_session=db_session,
            operator=operator,
        )

    router.add_api_route(
        "/ui/connectors/{name}/probe",
        _handler,
        methods=["POST"],
        name="ui_connectors_reprobe",
        response_class=HTMLResponse,
        responses={
            403: {
                "description": (
                    "Operator is not a tenant_admin. The re-probe verb is "
                    "tenant_admin-only, mirroring the ``/api/v1/targets/"
                    "{name}/probe`` REST route's posture."
                ),
                "content": {"text/html": {}},
            },
            404: {
                "description": ("Target name does not resolve in the caller's tenant."),
                "content": {"text/html": {}},
            },
            409: {
                "description": (
                    "Resolver reported ambiguous connector resolution. The "
                    "alert fragment names the candidate set."
                ),
                "content": {"text/html": {}},
            },
            501: {
                "description": (
                    "Resolver found no matching connector for the target's "
                    "(product, fingerprint.version) pair."
                ),
                "content": {"text/html": {}},
            },
        },
    )
    return router
