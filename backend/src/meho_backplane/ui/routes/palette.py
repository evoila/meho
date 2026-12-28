# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``GET /ui/palette/search?q=<text>`` -- the records the command palette finds.

Cmd+K or Ctrl+K opens the palette on every console page
(``templates/_command_palette.html``). The browser finds the console pages by
itself; this route finds the records: targets, approval requests that wait,
agents and runbooks. It answers with a part of a page.

* **Who sees what.** The ``operator`` role, like the four list pages. A row is
  here only when its list page shows it too: the tenant of the session, no
  deleted target, only requests that wait, the latest version of a runbook.
* **What is searched** is what the answer shows, plus the other names and
  addresses of a target and the ticket of a request. Nothing else is read from
  the database, so a match cannot tell that a secret path, a system prompt or
  the parameters of a request contain a text.
* **Bounded.** At most :data:`ROWS_PER_KIND` rows of each kind, best match
  first. When more match, the answer says so.
* **Fails closed.** When one read fails, the whole answer is a 503. A kind that
  could not be read never looks like a kind without a match.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Any, Final
from urllib.parse import quote

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from pydantic import StringConstraints
from sqlalchemy import ColumnElement, Text, and_, case, cast, func, literal, or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute

from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import (
    AgentDefinition,
    ApprovalRequest,
    ApprovalRequestStatus,
    RunbookTemplate,
    Target,
)
from meho_backplane.no_store import NO_STORE_HEADERS, set_no_store
from meho_backplane.ui.auth.middleware import UISessionContext, require_ui_operator
from meho_backplane.ui.templating import get_templates

__all__ = ["MAX_TEXT_LENGTH", "ROWS_PER_KIND", "build_palette_router", "find_records"]

_log = structlog.get_logger(__name__)

ROWS_PER_KIND: Final[int] = 6
MAX_TEXT_LENGTH: Final[int] = 200

_require_operator_dep = Depends(require_ui_operator)

type _Column = ColumnElement[Any] | InstrumentedAttribute[Any]


@dataclass(frozen=True)
class _Row:
    """One record. *path* is the address of its page after ``/ui/``."""

    path: str
    label: str
    detail: str
    state: str = ""
    at: datetime | None = None


@dataclass(frozen=True)
class _Kind:
    """The matches of one kind of record. *more* is true when some are left out."""

    title: str
    icon: str
    rows: list[_Row]
    more: bool


def _kind(title: str, icon: str, rows: list[_Row]) -> _Kind:
    # Each query reads one row more than it shows.
    return _Kind(title, icon, rows[:ROWS_PER_KIND], more=len(rows) > ROWS_PER_KIND)


def _contains(text: str, columns: Sequence[_Column]) -> ColumnElement[bool]:
    # ``autoescape``: "%" and "_" are plain characters here.
    return or_(*(column.icontains(text, autoescape=True) for column in columns))


def _rank(text: str, names: Sequence[_Column]) -> ColumnElement[int]:
    """Whole name first, then its start, then a part of it, then another field."""
    return case(
        (or_(*(func.lower(name) == func.lower(text) for name in names)), 0),
        (or_(*(name.istartswith(text, autoescape=True) for name in names)), 1),
        (_contains(text, names), 2),
        else_=3,
    )


def _in_path(name: str) -> str:
    return quote(name, safe="")


async def _targets(db: AsyncSession, tenant_id: uuid.UUID, text: str) -> _Kind:
    on_postgres = (await db.connection()).dialect.name == "postgresql"
    # The other names: an array on PostgreSQL, JSON text on SQLite (tests).
    aliases: ColumnElement[Any] = (
        func.array_to_string(Target.aliases, literal("\n"))
        if on_postgres
        else cast(Target.aliases, Text)
    )
    searched: list[_Column] = [Target.name, Target.host, Target.fqdn, Target.product, aliases]
    found = await db.execute(
        select(Target.name, Target.product, Target.host)
        .where(
            Target.tenant_id == tenant_id,
            Target.deleted_at.is_(None),
            _contains(text, searched),
        )
        .order_by(_rank(text, [Target.name]), Target.name)
        .limit(ROWS_PER_KIND + 1)
    )
    rows = [
        _Row(f"connectors/target/{_in_path(name)}", name, f"{product} · {host}")
        for name, product, host in found
    ]
    return _kind("Targets", "server", rows)


async def _approvals(db: AsyncSession, tenant_id: uuid.UUID, text: str) -> _Kind:
    request = ApprovalRequest
    found = await db.execute(
        select(request.id, request.op_id, Target.name, request.created_at)
        .outerjoin(
            Target, and_(Target.id == request.target_id, Target.tenant_id == request.tenant_id)
        )
        .where(
            request.tenant_id == tenant_id,
            request.status == ApprovalRequestStatus.PENDING.value,
            _contains(text, [request.op_id, request.connector_id, request.work_ref, Target.name]),
        )
        .order_by(_rank(text, [request.op_id]), request.created_at.desc(), request.id)
        .limit(ROWS_PER_KIND + 1)
    )
    rows = [
        _Row(f"approvals?open={request_id}", op_id, target or "no target", at=asked_at)
        for request_id, op_id, target, asked_at in found
    ]
    return _kind("Waiting approvals", "bell", rows)


async def _agents(db: AsyncSession, tenant_id: uuid.UUID, text: str) -> _Kind:
    agent = AgentDefinition
    found = await db.execute(
        select(agent.name, agent.model_tier, agent.enabled)
        .where(agent.tenant_id == tenant_id, _contains(text, [agent.name]))
        .order_by(_rank(text, [agent.name]), agent.name)
        .limit(ROWS_PER_KIND + 1)
    )
    rows = [
        _Row(f"agents/{_in_path(name)}", name, f"model: {tier}", "" if enabled else "disabled")
        for name, tier, enabled in found
    ]
    return _kind("Agents", "bot", rows)


async def _runbooks(db: AsyncSession, tenant_id: uuid.UUID, text: str) -> _Kind:
    book = RunbookTemplate
    # The latest version first, then the text: an old title is not a match.
    latest = (
        select(book.slug.label("slug"), func.max(book.version).label("version"))
        .where(book.tenant_id == tenant_id)
        .group_by(book.slug)
        .subquery()
    )
    found = await db.execute(
        select(book.slug, book.title, book.status)
        .join(latest, and_(book.slug == latest.c.slug, book.version == latest.c.version))
        .where(book.tenant_id == tenant_id, _contains(text, [book.slug, book.title]))
        .order_by(_rank(text, [book.slug, book.title]), book.slug)
        .limit(ROWS_PER_KIND + 1)
    )
    rows = [
        _Row(f"runbooks/{_in_path(slug)}", title, slug, "" if status == "published" else status)
        for slug, title, status in found
    ]
    return _kind("Runbooks", "scroll", rows)


async def find_records(tenant_id: uuid.UUID, text: str) -> list[_Kind]:
    """What matches *text* in one tenant. A failed read raises."""
    async with get_sessionmaker()() as db:
        return [
            await _targets(db, tenant_id, text),
            await _approvals(db, tenant_id, text),
            await _agents(db, tenant_id, text),
            await _runbooks(db, tenant_id, text),
        ]


def build_palette_router() -> APIRouter:
    """Construct the router with the search route of the command palette."""
    router = APIRouter(tags=["ui-palette"])

    @router.get(
        "/ui/palette/search",
        response_class=HTMLResponse,
        name="ui_palette_search",
        responses={503: {"description": "The database cannot answer. Nothing is known."}},
    )
    async def palette_search(
        request: Request,
        q: Annotated[
            Annotated[
                str,
                # PostgreSQL refuses a text with a NUL character.
                StringConstraints(
                    strip_whitespace=True,
                    min_length=1,
                    max_length=MAX_TEXT_LENGTH,
                    pattern=r"^[^\x00]*$",
                ),
            ],
            Query(description="A name, or a part of one."),
        ],
        session: UISessionContext = _require_operator_dep,
    ) -> HTMLResponse:
        """The targets, waiting approvals, agents and runbooks that match a text."""
        try:
            kinds = await find_records(session.tenant_id, q)
        except (SQLAlchemyError, OSError) as exc:
            # The error text can hold the search text, so only its class is logged.
            _log.warning(
                "ui_palette_search_unavailable",
                tenant_id=str(session.tenant_id),
                error_class=type(exc).__name__,
            )
            raise HTTPException(
                status_code=503, detail="palette_search_unavailable", headers=NO_STORE_HEADERS
            ) from exc
        return set_no_store(
            get_templates().TemplateResponse(request, "palette/_records.html", {"kinds": kinds})
        )

    return router
