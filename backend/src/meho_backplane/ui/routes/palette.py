# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``GET /ui/palette`` -- what the command palette of the console finds.

A person presses Cmd+K or Ctrl+K on any console page and types a part of a
name. This route answers with the console pages, targets, waiting approval
requests, agents and runbooks that match, as links. With no text it answers
with the newest waiting requests and every page.

**Who sees what.** Each kind has the role floor of the page that lists it: a
Reader gets the few pages a Reader may open and no records. The role comes
from the access token of the session, checked again on each request. Every
query is limited to the tenant of the session. A service login with a read
scope finds only the targets of its scope.

**What is searched.** Only names and addresses that the list pages show: never
the parameters of a request, the prompt of an agent, the steps of a runbook or
the secret path of a target. So a search cannot tell that one of them holds a
text.

**Bounded, and it says so.** Each kind gives at most :data:`MAX_PER_KIND`
matches, and the exact number of all matches when there are more.

**No half answers.** When one read fails, the whole answer is 503. A list
without the targets would look like "there is no such target".
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated, Any, Final
from urllib.parse import quote

import sqlalchemy as sa
import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.auth.rbac import may_read_approvals
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import (
    AgentDefinition,
    ApprovalRequest,
    ApprovalRequestStatus,
    RunbookTemplate,
    Target,
)
from meho_backplane.db.timestamps import as_utc
from meho_backplane.no_store import NO_STORE_HEADERS, set_no_store
from meho_backplane.operations.service_read_scopes import targets_in_read_scope
from meho_backplane.targets.caller_view import NoTargetViewError
from meho_backplane.ui.auth.middleware import UISessionContext, require_ui_session
from meho_backplane.ui.roles import lift_ui_operator, role_probe
from meho_backplane.ui.templating import get_templates

__all__ = ["MAX_PER_KIND", "MAX_TEXT_LENGTH", "PAGES", "PalettePage", "build_palette_router"]

_log = structlog.get_logger(__name__)

#: Most matches of one kind in an answer.
MAX_PER_KIND: Final[int] = 6
#: Longest text a person can search for.
MAX_TEXT_LENGTH: Final[int] = 100

#: The errors that mean "nothing is known". An :class:`OSError` is a database
#: that cannot be reached.
_UNREADABLE: Final = (NoTargetViewError, SQLAlchemyError, OSError)

_require_session = Depends(require_ui_session)


@dataclass(frozen=True, slots=True)
class PalettePage:
    """One console page: its address, name, icon, and the lowest role that opens it."""

    href: str
    label: str
    icon: str
    lowest: TenantRole = TenantRole.OPERATOR


#: The pages of the side menu, in its order, plus the account page. A test
#: compares this list with ``base.html``, and each role with the page's answer.
PAGES: Final[tuple[PalettePage, ...]] = (
    PalettePage("/ui/", "Dashboard", "activity", TenantRole.READ_ONLY),
    PalettePage("/ui/get-started", "Get started", "check"),
    PalettePage("/ui/broadcast", "Broadcast", "radio-tower"),
    PalettePage("/ui/approvals", "Approvals", "bell"),
    PalettePage("/ui/audit", "Audit", "scroll-text"),
    PalettePage("/ui/grants", "Grants", "shield-check"),
    PalettePage("/ui/connectors", "Targets", "plug"),
    PalettePage("/ui/operations", "Operations", "terminal"),
    PalettePage("/ui/agents", "Agents", "bot"),
    PalettePage("/ui/kb", "Knowledge", "book-open"),
    PalettePage("/ui/runbooks", "Runbooks", "scroll"),
    PalettePage("/ui/topology/estate", "Topology", "waypoints"),
    PalettePage("/ui/checks", "Checks", "activity"),
    PalettePage("/ui/sensors", "Sensors", "zap"),
    PalettePage("/ui/scheduler", "Scheduler", "clock"),
    PalettePage("/ui/event-sources", "Event Sources", "radio-tower"),
    PalettePage("/ui/automation", "Automation", "share-2", TenantRole.READ_ONLY),
    PalettePage("/ui/memory", "Memory", "brain", TenantRole.READ_ONLY),
    PalettePage("/ui/conventions", "Conventions", "gauge"),
    PalettePage("/ui/corpus", "Docs Corpus", "library"),
    PalettePage("/ui/retrieval", "Retrieval", "search"),
    PalettePage("/ui/connectors/registry", "Connectors", "package"),
    PalettePage("/ui/blocked-people", "Blocked people", "ban", TenantRole.TENANT_ADMIN),
    PalettePage("/ui/roles", "Roles", "user"),
    PalettePage("/ui/runners", "Runners", "monitor"),
    PalettePage("/ui/keycloak", "Keycloak", "key-round"),
    PalettePage("/ui/vault", "Vault", "lock"),
    PalettePage("/ui/pairing", "Pairing", "plug"),
    PalettePage("/ui/settings", "Settings file", "table", TenantRole.TENANT_ADMIN),
    PalettePage("/ui/policy", "Policy", "shield-check", TenantRole.TENANT_ADMIN),
    PalettePage("/ui/run-approvals", "Run approvals", "shield-check"),
    PalettePage("/ui/account", "Account", "user", TenantRole.READ_ONLY),
)


@dataclass(frozen=True, slots=True)
class _Item:
    """One link. ``href`` starts with ``/ui/``; names in it are percent-encoded."""

    href: str
    name: str
    icon: str
    detail: str = ""


@dataclass(frozen=True, slots=True)
class _Group:
    """The matches of one kind, and how many there are in all."""

    key: str
    title: str
    items: list[_Item]
    total: int
    #: The page that lists everything of this kind.
    all_href: str = ""
    all_label: str = ""


async def _targets_in_scope(operator: Operator) -> sa.ColumnElement[bool] | None:
    """What limits the targets to the read scope of a service login. ``None`` for no limit.

    Closes its own session first, so one call never holds two connections.
    """
    if operator.principal_kind is not PrincipalKind.SERVICE:
        return None
    async with get_sessionmaker()() as session:
        rows = (
            await session.scalars(
                sa.select(Target).where(
                    Target.tenant_id == operator.tenant_id, Target.deleted_at.is_(None)
                )
            )
        ).all()
    kept, _, scoped = await targets_in_read_scope(operator, rows)
    return Target.id.in_([row.id for row in kept]) if scoped else None


def _every_word(text: str, *columns: Any) -> list[sa.ColumnElement[bool]]:
    """Each word of *text* is in one of the *columns*. ``%`` and ``_`` are plain letters."""
    return [
        sa.or_(*(column.icontains(word, autoescape=True) for column in columns))
        for word in text.split()
    ]


def _best_first(text: str, name: Any) -> sa.ColumnElement[int]:
    """Order: the whole name, then its start, then the rest."""
    return sa.case(
        (sa.func.lower(name) == sa.func.lower(text), 0),
        (name.istartswith(text, autoescape=True), 1),
        else_=2,
    )


async def _read(session: AsyncSession, stmt: sa.Select[Any]) -> tuple[list[Any], int]:
    """The first :data:`MAX_PER_KIND` rows of *stmt*, and the number of all its rows."""
    counted = stmt.add_columns(sa.func.count().over().label("total")).limit(MAX_PER_KIND)
    rows = list((await session.execute(counted)).all())
    return rows, rows[0].total if rows else 0


async def _find_targets(
    session: AsyncSession, operator: Operator, text: str, scope: sa.ColumnElement[bool] | None
) -> _Group:
    """The targets, by what the targets page searches: name, product, host, or alias."""
    # The database's own text of the list, for example ``{old-name,other-name}``.
    aliases = sa.cast(Target.aliases, sa.Text)
    stmt = (
        sa.select(Target.name, Target.product, Target.host)
        .where(
            Target.tenant_id == operator.tenant_id,
            Target.deleted_at.is_(None),
            *([] if scope is None else [scope]),
            *_every_word(text, Target.name, Target.product, Target.host, aliases),
        )
        .order_by(_best_first(text, Target.name), Target.name)
    )
    rows, total = await _read(session, stmt)
    items = [
        _Item(
            f"/ui/connectors/target/{quote(row.name, safe='')}",
            row.name,
            "server",
            f"{row.product} · {row.host}",
        )
        for row in rows
    ]
    return _Group("targets", "Targets", items, total, "/ui/connectors", "Targets")


async def _find_approvals(session: AsyncSession, operator: Operator, text: str) -> _Group:
    """The requests that wait for a decision, newest first, as the bell counts them."""
    target_name = (
        sa.select(Target.name)
        .where(
            Target.id == ApprovalRequest.target_id, Target.tenant_id == ApprovalRequest.tenant_id
        )
        .scalar_subquery()
    )
    stmt = (
        sa.select(
            ApprovalRequest.id,
            ApprovalRequest.op_id,
            ApprovalRequest.connector_id,
            ApprovalRequest.work_ref,
            ApprovalRequest.created_at,
            target_name.label("target_name"),
        )
        .where(
            ApprovalRequest.tenant_id == operator.tenant_id,
            ApprovalRequest.status == ApprovalRequestStatus.PENDING.value,
            *_every_word(
                text,
                ApprovalRequest.op_id,
                ApprovalRequest.connector_id,
                ApprovalRequest.work_ref,
                target_name,
            ),
        )
        .order_by(ApprovalRequest.created_at.desc(), ApprovalRequest.id.desc())
    )
    rows, total = await _read(session, stmt)
    items = []
    for row in rows:
        asked = as_utc(row.created_at).strftime("%Y-%m-%d %H:%M UTC")
        # The ticket is last: it can be long, and the end is cut off.
        about = [row.target_name or row.connector_id, asked, row.work_ref]
        items.append(
            _Item(
                f"/ui/approvals?open={row.id}",
                row.op_id,
                "bell",
                " · ".join(part for part in about if part),
            )
        )
    return _Group("approvals", "Waiting approvals", items, total, "/ui/approvals", "Approvals")


async def _find_agents(session: AsyncSession, operator: Operator, text: str) -> _Group:
    stmt = (
        sa.select(AgentDefinition.name, AgentDefinition.model_tier, AgentDefinition.enabled)
        .where(
            AgentDefinition.tenant_id == operator.tenant_id,
            *_every_word(text, AgentDefinition.name),
        )
        .order_by(_best_first(text, AgentDefinition.name), AgentDefinition.name)
    )
    rows, total = await _read(session, stmt)
    items = [
        _Item(
            f"/ui/agents/{quote(row.name, safe='')}",
            row.name,
            "bot",
            f"{row.model_tier} · {'on' if row.enabled else 'off'}",
        )
        for row in rows
    ]
    return _Group("agents", "Agents", items, total, "/ui/agents", "Agents")


async def _find_runbooks(session: AsyncSession, operator: Operator, text: str) -> _Group:
    """The newest version of each runbook, as the runbooks page lists them."""
    newest = (
        sa.select(RunbookTemplate.slug, sa.func.max(RunbookTemplate.version).label("version"))
        .where(RunbookTemplate.tenant_id == operator.tenant_id)
        .group_by(RunbookTemplate.slug)
        .subquery()
    )
    stmt = (
        sa.select(RunbookTemplate.slug, RunbookTemplate.title, RunbookTemplate.status)
        .join(
            newest,
            sa.and_(
                RunbookTemplate.slug == newest.c.slug,
                RunbookTemplate.version == newest.c.version,
            ),
        )
        .where(
            RunbookTemplate.tenant_id == operator.tenant_id,
            *_every_word(text, RunbookTemplate.slug, RunbookTemplate.title),
        )
        .order_by(_best_first(text, RunbookTemplate.slug), RunbookTemplate.slug)
    )
    rows, total = await _read(session, stmt)
    items = [
        _Item(
            f"/ui/runbooks/{quote(row.slug, safe='')}",
            row.title,
            "scroll",
            f"{row.slug} · {row.status}",
        )
        for row in rows
    ]
    return _Group("runbooks", "Runbooks", items, total, "/ui/runbooks", "Runbooks")


def _find_pages(operator: Operator, text: str) -> _Group:
    """The pages this person may open. All of them: the list is short and fixed."""
    may = role_probe(operator)
    opens = {
        TenantRole.READ_ONLY: True,
        TenantRole.OPERATOR: may.is_operator,
        TenantRole.TENANT_ADMIN: may.is_tenant_admin,
    }
    words = text.casefold().split()
    found = [
        page
        for page in PAGES
        if (may_read_approvals(operator) if page.href == "/ui/approvals" else opens[page.lowest])
        and all(word in page.label.casefold() for word in words)
    ]
    if words:
        found.sort(key=lambda page: not page.label.casefold().startswith(text.casefold()))
    items = [_Item(page.href, page.label, page.icon) for page in found]
    return _Group("pages", "Pages", items, len(items))


async def _find(operator: Operator, text: str) -> list[_Group]:
    """What *operator* finds for *text*, without the kinds that have no match."""
    may_read = role_probe(operator).is_operator
    pages = _find_pages(operator, text)
    groups: list[_Group] = [pages] if text else []
    scope = await _targets_in_scope(operator) if text and may_read else None
    async with get_sessionmaker()() as session:
        if text and may_read:
            groups.append(await _find_targets(session, operator, text, scope))
        if may_read_approvals(operator):
            groups.append(await _find_approvals(session, operator, text))
        if text and may_read:
            groups.append(await _find_agents(session, operator, text))
            groups.append(await _find_runbooks(session, operator, text))
    if not text:
        groups.append(pages)
    return [group for group in groups if group.items]


async def _palette(
    request: Request,
    q: Annotated[str, Query(max_length=MAX_TEXT_LENGTH, pattern=r"^[^\x00]*$")] = "",
    session_ctx: UISessionContext = _require_session,
) -> HTMLResponse:
    """The list under the search field of the command palette."""
    text = " ".join(q.split())
    operator = await lift_ui_operator(session_ctx)
    try:
        groups = await _find(operator, text)
    except _UNREADABLE as exc:
        # The error text can hold the search text, so only its class is logged.
        _log.warning(
            "ui_palette_unavailable",
            tenant_id=str(session_ctx.tenant_id),
            error_class=type(exc).__name__,
        )
        raise HTTPException(
            status_code=503, detail="palette_unavailable", headers=NO_STORE_HEADERS
        ) from exc
    response = get_templates().TemplateResponse(
        request, "palette/_results.html", {"text": text, "groups": groups}
    )
    return set_no_store(response)


def build_palette_router() -> APIRouter:
    """Construct the router of the command palette."""
    router = APIRouter(tags=["ui-palette"])
    router.add_api_route(
        "/ui/palette",
        _palette,
        methods=["GET"],
        name="ui_palette",
        response_class=HTMLResponse,
        # HTML for the browser; it stays out of the API file and the Go client.
        include_in_schema=False,
    )
    return router
