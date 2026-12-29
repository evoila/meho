# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""What a person reads about a runner: its checks and its last results.

Two paged reads, both for one runner of one tenant:

* :func:`list_runner_checks` — the hand-written list of the runner first (in
  the order it was saved), then the Sensors with its ``runner_name`` by name.
* :func:`list_runner_results` — the stored results of the runner
  (``runner_check_results``), newest first.

Every query filters by ``tenant_id`` and ``runner_name``. A page that is not
the last one has a ``next_cursor``. No answer holds what the target sent back:
a result names the check, the operation, the status and the error class.
The params of a check are left out as well.
"""

from __future__ import annotations

import base64
import binascii
import json
import uuid
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.checks.connector_fit import target_name
from meho_backplane.db.models import RunnerCheckResult, Sensor, SensorStatus
from meho_backplane.gateway.repository import get_assignment_row
from meho_backplane.gateway.schemas import AuthoredCheckItem

__all__ = [
    "RunnerCheckListResponse",
    "RunnerCheckRead",
    "RunnerResultListResponse",
    "RunnerResultRead",
    "RunnerViewCursorError",
    "list_runner_checks",
    "list_runner_results",
]


class RunnerViewCursorError(Exception):
    """The page cursor is not one MEHO gave out."""

    error_code = "runner_view_invalid_cursor"

    def __init__(self) -> None:
        super().__init__("the cursor is not valid; use the next_cursor of the page before")


class RunnerCheckRead(BaseModel):
    """One check that a runner runs."""

    model_config = ConfigDict(frozen=True)

    source: Annotated[
        Literal["sensor", "list"],
        Field(
            description="`sensor`: a sensor with this `runner_name`. "
            "`list`: an item of the hand-written list of the runner."
        ),
    ]
    check_ref: Annotated[
        str, Field(description="The sensor id, or the `check_ref` of the list item.")
    ]
    name: Annotated[str | None, Field(description="The sensor name; `null` for a list item.")] = (
        None
    )
    target_name: str | None
    op_id: str
    status: Annotated[
        SensorStatus,
        Field(description="A runner does not run a `paused` sensor. A list item is `active`."),
    ]
    interval_seconds: Annotated[
        int | None,
        Field(
            description="The interval of a sensor. `null` for a list item: the runner "
            "runs it each time it asks for its list."
        ),
    ] = None
    cron_expr: Annotated[
        str | None,
        Field(description="Set only for a sensor that was saved with a cron schedule."),
    ] = None
    last_state: Annotated[
        Literal["ok", "degraded", "critical", "unknown", "skip"] | None,
        Field(description="The last state of a sensor; `null` for a list item."),
    ] = None
    last_evaluated_at: datetime | None = None


class RunnerCheckListResponse(BaseModel):
    """One page of the checks of a runner."""

    model_config = ConfigDict(frozen=True)

    items: list[RunnerCheckRead]
    next_cursor: str | None = None


class RunnerResultRead(BaseModel):
    """One stored result of a runner, without the answer of the target."""

    model_config = ConfigDict(frozen=True)

    result_uid: str
    check_ref: str
    sensor_name: Annotated[
        str | None,
        Field(description="The sensor `check_ref` names; `null` when it names none."),
    ] = None
    op_id: str
    status: Annotated[
        Literal["ok", "refused", "error"],
        Field(description="What the runner says about the call. It is not the state of a check."),
    ]
    error: str | None
    received_at: Annotated[datetime, Field(description="When MEHO got the result.")]


class RunnerResultListResponse(BaseModel):
    """One page of the results of a runner, newest first."""

    model_config = ConfigDict(frozen=True)

    items: list[RunnerResultRead]
    next_cursor: str | None = None


def _encode_cursor(kind: str, *key: str | int) -> str:
    # No \uXXXX escapes: they make the cursor of a long name too long to send back.
    text = json.dumps([kind, *key], ensure_ascii=False)
    return base64.urlsafe_b64encode(text.encode("utf-8")).decode("ascii")


def _decode_cursor(cursor: str) -> list[object]:
    """The parts of *cursor*; :class:`RunnerViewCursorError` when it is not a JSON list."""
    try:
        parts = json.loads(base64.b64decode(cursor.encode("ascii"), altchars=b"-_", validate=True))
    except (ValueError, binascii.Error, RecursionError) as exc:
        raise RunnerViewCursorError from exc
    if not isinstance(parts, list):
        raise RunnerViewCursorError
    return parts


def _is_storable(text: str) -> bool:
    """True when PostgreSQL can hold *text*: no NUL and no lone surrogate."""
    return "\x00" not in text and not any("\ud800" <= char <= "\udfff" for char in text)


def _checks_cursor(cursor: str | None) -> tuple[int, str | None]:
    """``(first list index, last sensor name)`` where the next page starts."""
    if cursor is None:
        return 0, None
    match _decode_cursor(cursor):
        case ["list", index] if type(index) is int and index >= 0:  # not true or false
            return index, None
        case ["sensor", str(name)] if _is_storable(name):
            return -1, name
    raise RunnerViewCursorError


def _results_cursor(cursor: str | None) -> tuple[datetime, uuid.UUID] | None:
    """``(received_at, id)`` of the last result of the page before."""
    if cursor is None:
        return None
    match _decode_cursor(cursor):
        case ["result", str(when), str(row_id)]:
            try:
                received_at = datetime.fromisoformat(when)
                if received_at.tzinfo is not None:
                    return received_at.astimezone(UTC), uuid.UUID(row_id)
            except (ValueError, OverflowError) as exc:
                raise RunnerViewCursorError from exc
    raise RunnerViewCursorError


def _utc(value: datetime) -> datetime:
    """*value* in UTC. SQLite gives a stored time back without a time zone."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _list_item_read(raw: dict[str, object]) -> RunnerCheckRead:
    item = AuthoredCheckItem.model_validate(raw)
    return RunnerCheckRead(
        source="list",
        check_ref=item.check_ref,
        target_name=item.target_name,
        op_id=item.op,
        status=SensorStatus.ACTIVE,
    )


def _sensor_read(sensor: Sensor) -> RunnerCheckRead:
    return RunnerCheckRead.model_validate(
        {
            "source": "sensor",
            "check_ref": str(sensor.id),
            "name": sensor.name,
            "target_name": target_name(sensor.target),
            "op_id": sensor.op_id,
            "status": sensor.status,
            "interval_seconds": sensor.interval_seconds,
            "cron_expr": sensor.cron_expr,
            "last_state": sensor.last_state,
            "last_evaluated_at": sensor.last_evaluated_at and _utc(sensor.last_evaluated_at),
        }
    )


async def list_runner_checks(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    runner_name: str,
    limit: int,
    cursor: str | None = None,
) -> RunnerCheckListResponse:
    """One page of the checks of *runner_name* in *tenant_id*, also the paused ones.

    Raises:
        RunnerViewCursorError: *cursor* is not a cursor of this read.
    """
    first_index, after_name = _checks_cursor(cursor)
    page: list[RunnerCheckRead] = []
    if after_name is None:
        row = await get_assignment_row(session, tenant_id=tenant_id, runner_name=runner_name)
        stored = list(row.items) if row is not None else []
        end = first_index + limit
        page = [_list_item_read(raw) for raw in stored[first_index:end]]
        if len(stored) > end:
            return RunnerCheckListResponse(items=page, next_cursor=_encode_cursor("list", end))
    room = limit - len(page)
    query = select(Sensor).where(Sensor.tenant_id == tenant_id, Sensor.runner_name == runner_name)
    if after_name is not None:
        query = query.where(Sensor.name > after_name)
    sensors = list((await session.scalars(query.order_by(Sensor.name).limit(room + 1))).all())
    page.extend(_sensor_read(sensor) for sensor in sensors[:room])
    if len(sensors) <= room:
        return RunnerCheckListResponse(items=page)
    # With no room left, the next page starts at the first sensor.
    next_cursor = (
        _encode_cursor("sensor", sensors[room - 1].name)
        if room
        else _encode_cursor("list", first_index + limit)
    )
    return RunnerCheckListResponse(items=page, next_cursor=next_cursor)


async def _sensor_names(
    session: AsyncSession, tenant_id: uuid.UUID, check_refs: Iterable[str]
) -> dict[str, str]:
    """``{check_ref: sensor name}`` for each ref that is the id of a Sensor of *tenant_id*."""
    ids: set[uuid.UUID] = set()
    for ref in check_refs:
        try:
            ids.add(uuid.UUID(ref))
        except ValueError:
            continue
    if not ids:
        return {}
    rows = await session.execute(
        select(Sensor.id, Sensor.name).where(Sensor.tenant_id == tenant_id, Sensor.id.in_(ids))
    )
    return {str(sensor_id): name for sensor_id, name in rows.tuples()}


async def list_runner_results(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    runner_name: str,
    limit: int,
    check_ref: str | None = None,
    cursor: str | None = None,
) -> RunnerResultListResponse:
    """One page of the stored results of *runner_name* in *tenant_id*, newest first.

    *check_ref* keeps only the results of that check. The answer column of the
    table is not read.

    Raises:
        RunnerViewCursorError: *cursor* is not a cursor of this read.
    """
    after = _results_cursor(cursor)
    if check_ref is not None and not _is_storable(check_ref):
        return RunnerResultListResponse(items=[])  # no stored result can have it
    table = RunnerCheckResult
    query = select(
        table.id,
        table.received_at,
        table.result_uid,
        table.check_ref,
        table.op_id,
        table.status,
        table.error,
    ).where(table.tenant_id == tenant_id, table.runner_name == runner_name)
    if check_ref is not None:
        query = query.where(table.check_ref == check_ref)
    if after is not None:
        received_at, row_id = after
        query = query.where(
            or_(
                table.received_at < received_at,
                and_(table.received_at == received_at, table.id < row_id),
            )
        )
    query = query.order_by(table.received_at.desc(), table.id.desc()).limit(limit + 1)
    rows = (await session.execute(query)).all()
    page = rows[:limit]
    names = await _sensor_names(session, tenant_id, {row.check_ref for row in page})
    return RunnerResultListResponse(
        items=[
            RunnerResultRead(
                result_uid=row.result_uid,
                check_ref=row.check_ref,
                sensor_name=names.get(row.check_ref),
                op_id=row.op_id,
                status=row.status,
                error=row.error,
                received_at=_utc(row.received_at),
            )
            for row in page
        ],
        next_cursor=(
            _encode_cursor("result", _utc(page[-1].received_at).isoformat(), str(page[-1].id))
            if len(rows) > limit
            else None
        ),
    )
