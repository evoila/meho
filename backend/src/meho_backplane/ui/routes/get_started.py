# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The "Get started" page: ``GET /ui/get-started``.

It leads a new person from the install checks to the first read, in five
steps. Each step shows done, not done or not known, from live data, and links
to the page or form that does it:

1. **Check the install.** The checks of MEHO's own site
   (:func:`~meho_backplane.first_start.run_site_checks`) for a person who may
   see the first-start list, and the secret store check of
   ``GET /api/v1/health``. The fifth first-start check, which signs in to every
   target, is left out: this page uses no credential of a target, and a target
   that is not set up yet must not make the install look broken.
2. **Pick a product.** The connectors of this install.
3. **Add a target.** The target form, with the product already picked.
4. **Store its credential.** The credential card of the target.
5. **Test the connection.** The "Test connection" card of the target.

Steps 3 to 5 are about one target
(:func:`~meho_backplane.ui.tested_system.target_to_guide`). The page stores
nothing and starts no write. It runs two reads, ``vault.kv.read_hidden`` and
``vault.kv.versions``, and neither returns a secret value. (An install on
Google Secret Manager reads its own test secret instead, as the health route
does.)

It needs the ``operator`` role. Only a person with the admin role gets the
buttons that add and test a target; the routes behind them check it again.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Final, Literal

import structlog
from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse

from meho_backplane.api.v1.connectors_target_form import _classes_for
from meho_backplane.api.v1.health import VaultStatus, _federation_status_for
from meho_backplane.auth.operator import Operator
from meho_backplane.db.models import Target as TargetORM
from meho_backplane.first_start import FirstStartLine, may_see_first_start, run_site_checks
from meho_backplane.operations.ingest.list_connectors import list_ingested_connectors
from meho_backplane.ui.auth.middleware import UISessionContext, require_ui_operator
from meho_backplane.ui.csrf import mint_csrf_token, set_csrf_cookie
from meho_backplane.ui.routes.connectors.credential_plan import (
    _declared_ways,
    plan_credential_card,
    read_stored_status,
)
from meho_backplane.ui.routes.connectors.forms import target_page_path
from meho_backplane.ui.routes.connectors.operator import lift_operator_from_session
from meho_backplane.ui.routes.vault.routes import _vault_connector_id
from meho_backplane.ui.templating import get_templates
from meho_backplane.ui.tested_system import target_to_guide

__all__ = ["build_get_started_router"]

_log = structlog.get_logger(__name__)

_PRODUCT_MAX: Final[int] = 100
_AGENT_DOCS_URL: Final[str] = "https://evoila.github.io/meho/clients/"

StepState = Literal["done", "not_done", "unknown"]


@dataclass(frozen=True)
class StepResult:
    """The state of one step, with the sentences the page shows for it."""

    state: StepState
    lines: tuple[str, ...]


@dataclass(frozen=True)
class ProductChoice:
    """One product of step 2."""

    product: str
    summary: str
    #: The connector has not declared its credential fields.
    command_line_only: bool


def _store_sentence(store: VaultStatus) -> str:
    if store.read_ok:
        return "MEHO can read the secret store."
    if store.reachable:
        return "MEHO reached the secret store, but could not read its test secret."
    return "MEHO could not reach the secret store or sign in to it."


def _site_sentences(site: list[FirstStartLine]) -> list[str]:
    """One summary sentence, then the message of each red or warning line."""
    problems = [line.message for line in site if line.status in ("fail", "warn")]
    fine = len(site) - len(problems)
    return [f"{fine} of {len(site)} checks of this MEHO's own site found no problem.", *problems]


async def _check_install(operator: Operator, *, is_admin: bool) -> StepResult:
    """Step 1. Without the admin role the site checks do not run, so it is never "done"."""
    if not is_admin:
        store = await _federation_status_for(operator, _log)
        return StepResult(
            "unknown" if store.read_ok else "not_done",
            (_store_sentence(store), "Only an Admin of this tenant sees the other checks."),
        )
    store, site = await asyncio.gather(_federation_status_for(operator, _log), run_site_checks())
    passed = store.read_ok and all(line.ok for line in site)
    return StepResult(
        "done" if passed else "not_done", (*_site_sentences(site), _store_sentence(store))
    )


async def _product_choices(operator: Operator) -> list[ProductChoice]:
    """The products of the installed connectors that a target can have, by name."""
    rows = await list_ingested_connectors(operator=operator)
    choices: list[ProductChoice] = []
    for product in sorted({r.product for r in rows if r.state in ("ingested", "registered")}):
        # No class: nothing a target can use (a built-in set of operations, or
        # an old copy under a former product name).
        classes = await _classes_for(operator, product.lower())
        if classes:
            choices.append(
                ProductChoice(
                    product=product,
                    summary=next((c.summary for c in classes if c.summary), ""),
                    command_line_only=_declared_ways(classes, None) is None,
                )
            )
    return choices


async def _check_credential(operator: Operator, target: TargetORM, *, tested: bool) -> StepResult:
    """Step 4. What MEHO cannot see is "unknown", never "done"."""
    plan = await plan_credential_card(operator, target)
    if plan.state == "no_credential":
        return StepResult("done", ("This connector needs no credential.",))
    if plan.store == "vault":
        connector_id = await _vault_connector_id(operator)
        stored = await read_stored_status(operator, connector_id, plan.mount, plan.path)
        if stored.state == "stored":
            return StepResult("done", ("A credential is stored for this target.",))
        if stored.state == "none":
            return StepResult("not_done", ("No credential is stored for this target yet.",))
        return StepResult("unknown", ("MEHO cannot tell if a credential is stored.",))
    if tested:
        return StepResult(
            "done", ("An operation on this target worked, so MEHO can sign in to it.",)
        )
    if not plan.store:
        return StepResult("not_done", ("This target has no secret path yet.",))
    return StepResult(
        "unknown",
        ("This install keeps the credential outside Vault, so MEHO cannot tell if it is stored.",),
    )


async def _get_started(
    request: Request,
    product: str = Query(default="", max_length=_PRODUCT_MAX),
    session_ctx: UISessionContext = Depends(require_ui_operator),
) -> HTMLResponse:
    """``GET /ui/get-started``. *product* is the product picked in step 2."""
    operator = await lift_operator_from_session(session_ctx)
    # The same rule as the target form and the connection test: a person with
    # the admin role of the tenant.
    is_admin = may_see_first_start(operator)
    install = await _check_install(operator, is_admin=is_admin)
    choices = await _product_choices(operator)
    target, tested = await target_to_guide(session_ctx.tenant_id)
    credential = (
        await _check_credential(operator, target, tested=tested) if target is not None else None
    )
    csrf_token = mint_csrf_token(str(session_ctx.session_id))
    context: dict[str, object] = {
        "page_title": "Get started",
        "active_surface": "get-started",
        "csrf_token": csrf_token,
        "is_admin": is_admin,
        "install": install,
        "choices": choices,
        "picked": next((c for c in choices if c.product == product), None),
        "target": target,
        "target_page": target_page_path(target.name) if target is not None else None,
        "credential": credential,
        "tested": tested,
        "agent_docs_url": _AGENT_DOCS_URL,
    }
    response = get_templates().TemplateResponse(request, "get_started/index.html", context)
    set_csrf_cookie(response, csrf_token)
    return response


def build_get_started_router() -> APIRouter:
    """Construct the "Get started" page :class:`APIRouter`."""
    router = APIRouter(tags=["ui-get-started"])
    router.add_api_route(
        "/ui/get-started",
        _get_started,
        methods=["GET"],
        name="ui_get_started",
        response_class=HTMLResponse,
    )
    return router
