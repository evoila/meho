# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The permission restrictions of a session, a hosted agent run or a login client.

An admin can restrict one caller to some connectors, targets, operations and
a highest risk level (``permission_narrowing``). The policy decision asks
:func:`check_narrowing` for every call and every step of a multi-step
operation, before a standing grant, an agent rule or a run approval counts.
The answer only refuses, so a restriction never gives a right,
and a call it allows still waits for approval as before.

* **Who is restricted** comes from what MEHO checked or made itself
  (:func:`narrowing_of`): the sign-in session and the login client of the
  checked token, the agent of a hosted run, and the id of that run with the
  runs above it. No header and no argument counts.
* **Every restriction that holds must allow the call.** Two restrictions
  give the smaller of the two.
* **A restriction that ended allows nothing.** When every restriction set
  for a session, run or client was revoked or ran out, its calls are refused
  until it has one that holds. Only deleting the row takes a restriction
  away.
* **An approval keeps the restrictions it was asked under.** The request
  records them (:func:`record_narrowing`). When one of them ended while the
  request waited, the approved call does not run, also when the caller has a
  new and wider restriction by then. The restrictions the policy decision
  checked the call against must all still hold when its request is stored;
  else the call makes no request.
* **What MEHO cannot tell is refused**: a call with no target under a target
  list, a list it cannot read, a run whose parent run it cannot find.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from fnmatch import fnmatchcase
from typing import TYPE_CHECKING, Any, Final, NamedTuple, cast
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import and_, or_, select

from meho_backplane.auth.client_identity import sid_hash
from meho_backplane.auth.delegation import resolve_actor_sub
from meho_backplane.auth.narrowing_record import (
    AGENT_RUN,
    CLIENT,
    SESSION,
    UNRECORDED,
    BoundTo,
    NarrowingRecord,
)
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AgentRun, PermissionNarrowing
from meho_backplane.db.timestamps import as_utc
from meho_backplane.operations.card_reads import remembered
from meho_backplane.operations.deny_reasons import PERMISSION_NARROWED

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from meho_backplane.auth.operator import Operator

__all__ = [
    "NARROWING_KEY",
    "NarrowingAnswer",
    "NarrowingRefusedError",
    "check_narrowing",
    "narrowing_of",
    "record_narrowing",
    "recorded_narrowing",
]

#: The key of the record of who asked that holds its :class:`NarrowingRecord`.
#: No answer shows it.
NARROWING_KEY: Final[str] = "narrowing"

#: How many runs MEHO follows from a hosted run to the runs above it.
_MOST_RUNS_ABOVE: Final[int] = 64

_LEVELS: Final[tuple[str, ...]] = ("safe", "caution", "dangerous", "destructive")

_NOT_KNOWN: Final[str] = (
    f"{PERMISSION_NARROWED}: MEHO cannot tell which permission restrictions hold for this call"
)


class NarrowingRefusedError(Exception):
    """A restriction refuses the call when MEHO is about to store its approval request.

    The policy decision allowed the call to wait, and a restriction ended
    since. Nothing is stored: a request that does not name the ended
    restriction could run under a later one.
    """

    #: The reason code of the refusal.
    code = PERMISSION_NARROWED


def narrowing_of(operator: Operator) -> NarrowingRecord:
    """What the restrictions of this call are looked up by.

    For the one who asked for an approved call, rebuilt from its request, the
    record of the request; else the facts of the call itself.
    """
    if operator.narrowing is not None:
        return operator.narrowing
    # Imported here: the agent runtime imports the dispatcher.
    from meho_backplane.agent.invoke import current_agent_run_id_var

    keys: set[tuple[BoundTo, str]] = {
        (CLIENT, client)
        for client in (operator.azp, operator.client_id, resolve_actor_sub())
        if client
    }
    session = sid_hash(operator.sid)
    if session is not None:
        keys.add((SESSION, session))
    run_id = current_agent_run_id_var.get()
    if run_id is not None:
        keys.add((AGENT_RUN, str(run_id)))
    return NarrowingRecord(keys=tuple(sorted(keys)))


def recorded_narrowing(subject: Mapping[str, Any] | None) -> NarrowingRecord:
    """The record in *subject*, the record of who asked.

    ``UNRECORDED`` for none, a broken one, or one that leaves a field out: a
    field that is not there must not read as "no restriction".
    """
    try:
        record = NarrowingRecord.model_validate((subject or {})[NARROWING_KEY])
    except (KeyError, ValidationError):
        return UNRECORDED
    complete = record.model_fields_set == NarrowingRecord.model_fields.keys()
    return record if complete else UNRECORDED


async def record_narrowing(
    session: AsyncSession, tenant_id: UUID, record: NarrowingRecord, checked: Iterable[UUID]
) -> NarrowingRecord:
    """*record* with the ids of the restrictions that hold now, for a new approval request.

    *checked* are the restrictions the policy decision checked the call
    against (:attr:`NarrowingAnswer.held`). Each must still hold. The keys of
    *record* alone do not show that one ended: another restriction of the
    same caller may hold, and a deleted one leaves no row.

    Raises:
        NarrowingRefusedError: a restriction of *record* or *checked* ended
            or was deleted, or MEHO cannot tell which ones hold.
    """
    record = record.merged(NarrowingRecord(ids=tuple(checked)))
    found = await _find(session, tenant_id, record)
    if found.refusal is not None:
        raise NarrowingRefusedError(found.refusal)
    return record.merged(NarrowingRecord(ids=tuple(row.id for row in found.live)))


class NarrowingAnswer(NamedTuple):
    """What the restrictions of the caller say to one call."""

    #: Why they refuse the call, or ``None``.
    refusal: str | None
    #: The restrictions the call was checked against, when they allow it.
    held: tuple[UUID, ...] = ()


async def check_narrowing(
    operator: Operator,
    *,
    op_id: str,
    steps: Iterable[str],
    connector_id: str | None,
    target: Any,
    level: str,
) -> NarrowingAnswer:
    """Whether a restriction of the caller refuses this call, and which ones were asked.

    *level* is the level in force. *steps* are the declared steps of a
    multi-step operation: one that is not allowed refuses the operation
    before anything runs. Each step is asked about again when it runs.
    """
    record = narrowing_of(operator)

    async def load() -> _Found:
        async with get_sessionmaker()() as session:
            return await _find(session, operator.tenant_id, record)

    found = cast("_Found", await remembered(("narrowing", operator.tenant_id, record), load))
    if found.refusal is not None:
        return NarrowingAnswer(found.refusal)
    for row in found.live:
        why = await _outside(row, op_id, steps, connector_id, target, level)
        if why is not None:
            return NarrowingAnswer(
                f"{PERMISSION_NARROWED}: {why} (permission restriction {row.id})"
            )
    return NarrowingAnswer(None, tuple(row.id for row in found.live))


class _Found(NamedTuple):
    """The restrictions that hold for a caller, or why every call of it is refused."""

    live: tuple[PermissionNarrowing, ...] = ()
    refusal: str | None = None


async def _find(session: AsyncSession, tenant_id: UUID, record: NarrowingRecord) -> _Found:
    """The restrictions of *record* in *tenant_id*, and whether one it needs has ended."""
    of_tenant = select(PermissionNarrowing).where(PermissionNarrowing.tenant_id == tenant_id)
    if not record.recorded:
        any_row = (await session.execute(of_tenant.limit(1))).scalars().first()
        return _Found(refusal=None if any_row is None else _NOT_KNOWN)
    keys, all_runs_known = await _with_runs_above(session, tenant_id, record.keys)
    if not all_runs_known:
        of_runs = of_tenant.where(PermissionNarrowing.bound_to == AGENT_RUN)
        if (await session.execute(of_runs.limit(1))).scalars().first() is not None:
            return _Found(refusal=_NOT_KNOWN)
    if not keys and not record.ids:
        return _Found()
    bound = [
        and_(PermissionNarrowing.bound_to == kind, PermissionNarrowing.bound_value == value)
        for kind, value in sorted(keys)
    ]
    rows = (
        await session.execute(
            of_tenant.where(or_(PermissionNarrowing.id.in_(record.ids), *bound)).order_by(
                PermissionNarrowing.created_at, PermissionNarrowing.id
            )
        )
    ).scalars()
    now = datetime.now(UTC)
    live: list[PermissionNarrowing] = []
    ended: list[PermissionNarrowing] = []
    for row in rows:
        (live if _holds(row, now) else ended).append(row)
    gone = set(record.ids) - {row.id for row in live}
    held = {(row.bound_to, row.bound_value) for row in live}
    gone |= {row.id for row in ended if (row.bound_to, row.bound_value) not in held}
    if gone:
        return _Found(
            refusal=(
                f"{PERMISSION_NARROWED}: the permission restriction {min(gone)} was revoked, "
                "ran out or was deleted, so nothing asked under it runs"
            )
        )
    return _Found(live=tuple(live))


async def _with_runs_above(
    session: AsyncSession, tenant_id: UUID, keys: Iterable[tuple[BoundTo, str]]
) -> tuple[set[tuple[BoundTo, str]], bool]:
    """*keys* with the runs above each hosted run, and whether MEHO found all of them.

    A run that an agent run starts has its own id, so a restriction of the
    first run would not hold for it without this. A chain longer than
    :data:`_MOST_RUNS_ABOVE` counts as not found.
    """
    found = set(keys)
    pending = [value for kind, value in found if kind == AGENT_RUN]
    asked = 0
    while pending:
        asked += 1
        if asked > _MOST_RUNS_ABOVE:
            return found, False
        try:
            run_id = UUID(pending.pop())
        except ValueError:
            return found, False
        run = (
            await session.execute(
                select(AgentRun.id, AgentRun.parent_run_id).where(
                    AgentRun.id == run_id, AgentRun.tenant_id == tenant_id
                )
            )
        ).first()
        if run is None:
            return found, False
        above = run.parent_run_id
        if above is not None and (AGENT_RUN, str(above)) not in found:
            found.add((AGENT_RUN, str(above)))
            pending.append(str(above))
    return found, True


def _holds(row: PermissionNarrowing, now: datetime) -> bool:
    """True when *row* was not revoked and has not run out."""
    return row.revoked_at is None and (row.expires_at is None or as_utc(row.expires_at) > now)


def _names(value: object) -> tuple[str, ...]:
    """The entries of a stored list; nothing for a value that is not a list of texts."""
    if not isinstance(value, list) or not all(isinstance(entry, str) for entry in value):
        return ()
    return tuple(value)


async def _outside(
    row: PermissionNarrowing,
    op_id: str,
    steps: Iterable[str],
    connector_id: str | None,
    target: Any,
    level: str,
) -> str | None:
    """Why *row* does not allow the call, or ``None``."""
    highest = row.max_safety_level
    known = level in _LEVELS and highest in _LEVELS[:-1]
    if not known or _LEVELS.index(level) > _LEVELS.index(highest):
        return f"the level in force {level!r} is above the highest level {highest!r}"
    if row.allowed_ops is not None:
        patterns = _names(row.allowed_ops)
        for asked in (op_id, *steps):
            if not any(fnmatchcase(asked, pattern) for pattern in patterns):
                return f"the operation {asked!r} is not allowed"
    if row.allowed_targets is not None:
        target_id = getattr(target, "id", None)
        if target_id is None or str(target_id) not in _names(row.allowed_targets):
            return "the target of the call is not allowed"
    if row.allowed_connectors is not None and not await _on_a_connector(
        connector_id, target, _names(row.allowed_connectors)
    ):
        return "the connector of the call is not allowed"
    return None


async def _on_a_connector(connector_id: str | None, target: Any, allowed: tuple[str, ...]) -> bool:
    """True when the call's connector and the connector of its target are in *allowed*.

    The dispatcher picks the connector from the target, so the
    ``connector_id`` of the call alone does not say what runs. A name counts
    as in the connector list of an MCP profile: ``vmware-rest`` counts for
    ``vmware-rest-9.0``.
    """
    # Imported here: the ``mcp`` package imports the policy gate.
    from meho_backplane.mcp.profiles import connector_in_families, target_connector_id

    families = tuple(name.strip().lower() for name in allowed if name.strip())
    if connector_id is None or not connector_in_families(connector_id, families):
        return False
    if target is None:
        return True
    of_target = await target_connector_id(target)
    return of_target is not None and connector_in_families(of_target, families)
