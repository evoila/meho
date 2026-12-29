# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``GET /ui/pickers/{kind}``: what a form field of the console offers to pick from.

A form that needs a target, an operation, a connector, an agent, an agent
principal, a login, a sensor, a check dashboard or a time zone lets the person search
for it, so nobody copies an id by hand. The browser half is
``static/src/app/picker.js``; ``_picker.html`` turns it on for a field.

Each kind offers what the caller may already read on its own page or REST route:

* **targets**: not deleted, in the bound target view, and inside the read scope of
  a service login (:func:`~meho_backplane.topology.visibility.read_node_visibility`);
* **operations** and **connectors**: what a call of this tenant can find now;
* **agents**: the agent definitions of the tenant;
* **principals**: the agent principals that are not revoked;
* **people**: the people in the role groups of the tenant, read from Keycloak. Only
  an admin who is a person gets them, as on the page "People and roles";
* **sensors** and **dashboards**: those of the tenant;
* **timezones**: the names that this server knows, with the offset of now.

An answer has an id, a name and one line of detail, never a host, a secret path or a
prompt. It has at most :data:`MAX_OPTIONS` options and says when it left some out.
When the database or Keycloak cannot answer, the route says 503, never an empty list.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from enum import StrEnum
from functools import cache
from typing import Annotated, Any, Final
from zoneinfo import available_timezones

import sqlalchemy as sa
import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field

from meho_backplane.auth.operator import Operator, TenantRole, is_human_principal
from meho_backplane.auth.tenant_people import PeopleNotReadError
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import (
    AgentDefinition,
    AgentPrincipal,
    CheckDashboard,
    EndpointDescriptor,
    Sensor,
    Target,
)
from meho_backplane.no_store import NO_STORE_HEADERS, set_no_store
from meho_backplane.operations._code_presence import code_missing_connectors
from meho_backplane.operations._lookup import (
    enabled_for_tenant_clause,
    installed_owner_clause,
    parse_connector_id,
    visible_scope_clause,
)
from meho_backplane.policy.explain_logins import list_logins
from meho_backplane.policy.tenant_edit import rule_connector_choices
from meho_backplane.scheduler.cron import resolve_timezone
from meho_backplane.topology.visibility import read_node_visibility
from meho_backplane.ui.auth.middleware import UISessionContext, require_ui_operator
from meho_backplane.ui.roles import lift_ui_operator
from meho_backplane.ui.routes.topology.read_access import UNREADABLE

__all__ = ["MAX_OPTIONS", "PickerKind", "PickerOption", "PickerPage", "build_pickers_router"]

_log = structlog.get_logger(__name__)

#: The most options in one answer. A person who sees this many types more.
MAX_OPTIONS: Final = 50
_MAX_QUERY_LENGTH: Final = 200
_MAX_WORDS: Final = 12
_MAX_CONNECTOR_ID_LENGTH: Final = 256
_MAX_DETAIL_LENGTH: Final = 160
#: PostgreSQL text cannot hold a NUL character.
_NO_NUL: Final = r"^[^\x00]*$"

#: Module-level :class:`fastapi.Depends` closure -- ruff B008 guard.
_require_ui_operator_dep = Depends(require_ui_operator)


class PickerKind(StrEnum):
    """What a field picks."""

    TARGETS = "targets"
    OPERATIONS = "operations"
    CONNECTORS = "connectors"
    AGENTS = "agents"
    PRINCIPALS = "principals"
    PEOPLE = "people"
    SENSORS = "sensors"
    DASHBOARDS = "dashboards"
    TIMEZONES = "timezones"


class PickerOption(BaseModel):
    """One record to pick."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = Field(description="The value that names the record for good.")
    name: str = Field(description="What the field shows.")
    detail: str = Field(description="One line that tells it from the others. Can be empty.")


class PickerPage(BaseModel):
    """The options that match, by name."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    options: list[PickerOption]
    complete: bool = Field(description="False when more records match than are listed.")


def _words(text: str) -> list[str]:
    """The first different words of *text*. More words do not narrow the search."""
    return list(dict.fromkeys(text.split()))[:_MAX_WORDS]


def _contains_all(text: str, *columns: Any) -> sa.ColumnElement[bool]:
    """Each word of *text* is in at least one of *columns*. True for no words."""
    return sa.and_(
        sa.true(),
        *(sa.or_(*(c.icontains(word, autoescape=True) for c in columns)) for word in _words(text)),
    )


def _is_id(column: Any, text: str) -> sa.ColumnElement[bool]:
    """*text* is the whole id: a form that holds an id asks for its name."""
    try:
        return column == uuid.UUID(text)  # type: ignore[no-any-return]
    except ValueError:
        return sa.false()


def _by_name(name: Any, text: str) -> tuple[sa.ColumnElement[Any], ...]:
    """Names that start with *text* first, then all by name."""
    return sa.case((name.istartswith(text, autoescape=True), 0), else_=1), name


async def _rows(stmt: sa.Select[Any], limit: int) -> list[Any]:
    async with get_sessionmaker()() as session:
        return list((await session.execute(stmt.limit(limit + 1))).all())


async def _targets(operator: Operator, text: str, limit: int, _: str) -> list[PickerOption]:
    seen = (await read_node_visibility(operator)).target_ids
    stmt = sa.select(Target.id, Target.name, Target.product).where(
        Target.tenant_id == operator.tenant_id,
        Target.deleted_at.is_(None),
        sa.or_(_contains_all(text, Target.name, Target.product), _is_id(Target.id, text)),
    )
    if seen is not None:
        stmt = stmt.where(Target.id.in_(seen))
    rows = await _rows(stmt.order_by(*_by_name(Target.name, text)), limit)
    return [PickerOption(id=str(r.id), name=r.name, detail=r.product) for r in rows]


async def _operations(
    operator: Operator, text: str, limit: int, connector_id: str
) -> list[PickerOption]:
    row = EndpointDescriptor
    connector = (row.impl_id + "-" + row.version).label("connector")
    stmt = sa.select(row.op_id, row.summary, connector).where(
        visible_scope_clause(
            row,
            tenant_id=operator.tenant_id,
            product=row.product,
            version=row.version,
            impl_id=row.impl_id,
        ),
        enabled_for_tenant_clause(tenant_id=operator.tenant_id),
        installed_owner_clause(),
        _contains_all(text, row.op_id, row.summary, connector),
    )
    if connector_id:
        stmt = stmt.where(connector == connector_id)
    async with get_sessionmaker()() as session:
        missing = await code_missing_connectors(session, operator_tenant_id=operator.tenant_id)
        for tenant_id, product, version, impl_id in missing:
            stmt = stmt.where(
                sa.not_(
                    sa.and_(
                        row.tenant_id.is_not_distinct_from(tenant_id),
                        row.product == product,
                        row.version == version,
                        row.impl_id == impl_id,
                    )
                )
            )
        stmt = stmt.order_by(*_by_name(row.op_id, text), connector).limit(limit + 1)
        rows = (await session.execute(stmt)).all()
    return [
        PickerOption(
            id=r.op_id,
            name=r.op_id,
            detail=" · ".join(filter(None, (r.connector, r.summary)))[:_MAX_DETAIL_LENGTH],
        )
        for r in rows
    ]


async def _connectors(operator: Operator, text: str, limit: int, _: str) -> list[PickerOption]:
    async with get_sessionmaker()() as session:
        names = await rule_connector_choices(session, operator.tenant_id)
    words = _words(text.lower())
    options = [PickerOption(id=n, name=n, detail=parse_connector_id(n)[0]) for n in names]
    found = [o for o in options if all(w in f"{o.name} {o.detail}".lower() for w in words)]
    return found[: limit + 1]


async def _agents(operator: Operator, text: str, limit: int, _: str) -> list[PickerOption]:
    row = AgentDefinition
    stmt = sa.select(row.id, row.name, row.enabled, row.identity_ref).where(
        row.tenant_id == operator.tenant_id,
        sa.or_(_contains_all(text, row.name, row.identity_ref), _is_id(row.id, text)),
    )
    rows = await _rows(stmt.order_by(*_by_name(row.name, text)), limit)
    return [
        PickerOption(
            id=str(r.id),
            name=r.name,
            detail=r.identity_ref if r.enabled else f"disabled · {r.identity_ref}",
        )
        for r in rows
    ]


async def _principals(operator: Operator, text: str, limit: int, _: str) -> list[PickerOption]:
    # A grant and an agent name a principal by this client id, not by the row id.
    row = AgentPrincipal
    client_id = row.keycloak_client_id
    stmt = sa.select(client_id, row.name).where(
        row.tenant_id == operator.tenant_id,
        row.revoked.is_(False),
        _contains_all(text, client_id, row.name),
    )
    rows = await _rows(stmt.order_by(*_by_name(client_id, text)), limit)
    return [
        PickerOption(id=r.keycloak_client_id, name=r.keycloak_client_id, detail=r.name)
        for r in rows
    ]


async def _people(operator: Operator, text: str, limit: int, _: str) -> list[PickerOption]:
    admin = operator.effective_tenant_role == TenantRole.TENANT_ADMIN
    if not (admin and is_human_principal(operator)):
        raise HTTPException(403, "picker_people_need_an_admin", headers=NO_STORE_HEADERS)
    known = await list_logins(operator)
    if known.people_not_read:
        raise PeopleNotReadError
    words = _words(text.casefold())
    found = [
        PickerOption(id=p.id, name=p.label, detail=p.role.value.replace("_", " ") if p.role else "")
        for p in known.people
        # A form that comes back with an error asks for the name of the id it holds.
        if p.id == text or all(word in p.label.casefold() for word in words)
    ]
    return found[: limit + 1]


async def _sensors(operator: Operator, text: str, limit: int, _: str) -> list[PickerOption]:
    row = Sensor
    stmt = sa.select(row.id, row.name, row.connector_id, row.op_id).where(
        row.tenant_id == operator.tenant_id,
        sa.or_(_contains_all(text, row.name, row.connector_id, row.op_id), _is_id(row.id, text)),
    )
    rows = await _rows(stmt.order_by(*_by_name(row.name, text)), limit)
    return [
        PickerOption(
            id=str(r.id),
            name=r.name,
            detail=f"{r.connector_id} · {r.op_id}"[:_MAX_DETAIL_LENGTH],
        )
        for r in rows
    ]


async def _dashboards(operator: Operator, text: str, limit: int, _: str) -> list[PickerOption]:
    row = CheckDashboard
    stmt = sa.select(row.id, row.name, row.description).where(
        row.tenant_id == operator.tenant_id,
        sa.or_(_contains_all(text, row.name, row.description), _is_id(row.id, text)),
    )
    rows = await _rows(stmt.order_by(*_by_name(row.name, text)), limit)
    return [
        PickerOption(id=str(r.id), name=r.name, detail=(r.description or "")[:_MAX_DETAIL_LENGTH])
        for r in rows
    ]


@cache
def _timezone_names() -> tuple[str, ...]:
    """UTC first, then by name. It reads the files of the system, so once is enough."""
    return "UTC", *sorted(available_timezones() - {"UTC"})


async def _timezones(_: Operator, text: str, limit: int, __: str) -> list[PickerOption]:
    words = _words(text.lower().replace("_", " "))
    names = [n for n in _timezone_names() if all(w in n.lower().replace("_", " ") for w in words)]
    now = datetime.now(UTC)
    return [
        PickerOption(id=n, name=n, detail=now.astimezone(resolve_timezone(n)).strftime("UTC%:z"))
        for n in names[: limit + 1]
    ]


#: Reads up to one option more than the limit, so the answer knows of the rest.
_READERS: Final[
    dict[PickerKind, Callable[[Operator, str, int, str], Awaitable[list[PickerOption]]]]
] = {
    PickerKind.TARGETS: _targets,
    PickerKind.OPERATIONS: _operations,
    PickerKind.CONNECTORS: _connectors,
    PickerKind.AGENTS: _agents,
    PickerKind.PRINCIPALS: _principals,
    PickerKind.PEOPLE: _people,
    PickerKind.SENSORS: _sensors,
    PickerKind.DASHBOARDS: _dashboards,
    PickerKind.TIMEZONES: _timezones,
}


def build_pickers_router() -> APIRouter:
    """Construct the router with the one picker route."""
    # Only the console's own script calls it; it stays out of the API file and the Go client.
    router = APIRouter(tags=["ui-pickers"], include_in_schema=False)

    async def _pick(
        response: Response,
        kind: PickerKind,
        q: Annotated[str, Query(max_length=_MAX_QUERY_LENGTH, pattern=_NO_NUL)] = "",
        limit: Annotated[int, Query(ge=1, le=MAX_OPTIONS)] = MAX_OPTIONS,
        connector_id: Annotated[
            str,
            Query(
                max_length=_MAX_CONNECTOR_ID_LENGTH,
                pattern=_NO_NUL,
                description="Only the operations of this connector. The other kinds ignore it.",
            ),
        ] = "",
        session_ctx: UISessionContext = _require_ui_operator_dep,
    ) -> PickerPage:
        """The records of one kind that match a text, for a form field."""
        try:
            # The full login: a service login may have a read scope.
            operator = await lift_ui_operator(session_ctx)
            found = await _READERS[kind](operator, q.strip(), limit, connector_id.strip())
        except (*UNREADABLE, PeopleNotReadError) as exc:
            # The error text can hold the search text, so only its class is logged.
            _log.warning(
                "ui_picker_unavailable",
                kind=kind.value,
                tenant_id=str(session_ctx.tenant_id),
                error_class=type(exc).__name__,
            )
            raise HTTPException(
                status_code=503, detail="picker_unavailable", headers=NO_STORE_HEADERS
            ) from exc
        set_no_store(response)
        return PickerPage(options=found[:limit], complete=len(found) <= limit)

    router.add_api_route(
        "/ui/pickers/{kind}",
        _pick,
        methods=["GET"],
        name="ui_picker",
        response_model=PickerPage,
        responses={503: {"description": "The records cannot be read. Nothing is known."}},
    )
    return router
