# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""What changed on the estate map, and the last known state of a removed node.

* ``GET /ui/topology/api/drift?drift=24h`` -- JSON for the marks on the map:
  which nodes were added or changed, which were removed, and the words for each
  target. ``drift`` is ``1h``, ``24h``, ``7d``, ``30d`` or an ISO-8601 time in
  the past, as in the graph view.
* ``GET /ui/topology/removed/{node_id}?since=<time>`` -- an HTML fragment for
  ``#node-drawer``. It only reads: it has no form and no button that changes
  something.

Who may see what is in :mod:`meho_backplane.topology.estate_drift`. A removed
node that the caller may not see and one that never existed look the same: 404.

**The words are made here**, so that a number that is not complete never reads
as "no change". When the database cannot answer, both routes say 503.

**Fields.** Of a changed node only the names of the reviewed fields in
:data:`_FIELD_WORDS` leave MEHO, never a value. Other fields are only counted: a
connector can give a property any name.
"""

from __future__ import annotations

import re
import uuid
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated, Final, Literal

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import SQLAlchemyError

from meho_backplane.no_store import set_no_store
from meho_backplane.settings import get_settings
from meho_backplane.targets.caller_view import NoTargetViewError
from meho_backplane.topology.drift import MAX_CHANGED
from meho_backplane.topology.estate_drift import (
    EstateDrift,
    RemovedAssetNotFoundError,
    read_estate_drift,
    read_removed_asset,
)
from meho_backplane.topology.expand import GroupId
from meho_backplane.ui.auth.middleware import UISessionContext, require_ui_operator
from meho_backplane.ui.roles import lift_ui_operator
from meho_backplane.ui.routes.topology.detail import format_structured_props
from meho_backplane.ui.routes.topology.drift import (
    DRIFT_PRESET_WINDOWS,
    MAX_DRIFT_LOOKBACK,
    parse_drift_window,
)
from meho_backplane.ui.templating import get_templates

__all__ = ["MAX_REMOVED_CARDS", "build_estate_drift_router"]

_log = structlog.get_logger(__name__)

#: Module-level :class:`fastapi.Depends` closure -- ruff B008 guard.
_require_ui_operator_dep = Depends(require_ui_operator)

#: Most removed nodes in one answer. The map draws a card for each of them.
MAX_REMOVED_CARDS: Final[int] = 200

#: Most changed fields that one card names.
_MAX_NAMED_FIELDS: Final[int] = 3

_PRESET_WORDS: Final[Mapping[str, str]] = {
    "1h": "in 1 h",
    "24h": "in 24 h",
    "7d": "in 7 days",
    "30d": "in 30 days",
}

_ChangeKind = Literal["created", "updated", "removed"]

_CHANGE_WORDS: Final[tuple[tuple[_ChangeKind, str], ...]] = (
    ("created", "added"),
    ("updated", "changed"),
    ("removed", "removed"),
)

#: The changed fields a card may name, in plain words. A field that is not here
#: is only counted, so add none that can hold a login, a key or a note.
_FIELD_WORDS: Final[Mapping[str, str]] = {
    "address": "Address",
    "capacity_gb": "Capacity",
    "cidr": "Network range",
    "connection_status": "Connection",
    "cpu": "CPU",
    "cpu_count": "CPU",
    "discovered_by": "Found by",
    "enabled": "Enabled",
    "fqdn": "Host name",
    "free_gb": "Free space",
    "health": "Health",
    "health_status": "Health",
    "hostname": "Host name",
    "image": "Image",
    "ip": "Address",
    "ip_address": "Address",
    "kind": "Kind",
    "kubernetes_version": "Kubernetes version",
    "location": "Location",
    "memory_gb": "Memory",
    "memory_mb": "Memory",
    "name": "Name",
    "node_count": "Number of nodes",
    "os_name": "Operating system",
    "os_type": "Operating system",
    "os_version": "Operating system version",
    "phase": "Phase",
    "power_state": "Power state",
    "provisioning_state": "Provisioning",
    "region": "Region",
    "replicas": "Replicas",
    "server_version": "Version",
    "size": "Size",
    "size_gb": "Size",
    "sku": "Size",
    "source": "Source",
    "state": "State",
    "status": "Status",
    "sync_status": "Sync status",
    "target_id": "Target",
    "used_pct": "Used space",
    "used_percent": "Used space",
    "version": "Version",
    "vlan": "VLAN",
    "zone": "Zone",
}


#: What the redaction writes in the place of a secret. A person reads "(hidden)".
_REDACTED: Final = re.compile(r"\[REDACTED[^\]]*\]")


class _Answer(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class DriftBadge(_Answer):
    """How many nodes of one target changed in one way."""

    change: _ChangeKind
    text: str


class DriftWords(_Answer):
    """What a card says about its target."""

    state: Literal["drift", "none", "unknown"] = Field(
        description="`unknown`: MEHO cannot tell. This is never the same as `none`."
    )
    text: str
    badges: list[DriftBadge]


class GroupDrift(DriftWords):
    """The words for one target with changes."""

    id: GroupId


class ChangedNode(_Answer):
    """One node that is on the map now and was added or changed."""

    id: uuid.UUID
    change: Literal["created", "updated"]
    fields: str | None = Field(description="The changed fields in words. Never a value.")


class RemovedNode(_Answer):
    """One node that is not in the live graph any more."""

    id: uuid.UUID
    kind: str
    name: str
    group: GroupId
    group_label: str
    removed_at: datetime


class EstateDriftAnswer(_Answer):
    """The answer of ``GET /ui/topology/api/drift``."""

    as_of: datetime
    since: datetime = Field(description="Where the window really starts.")
    complete: bool = Field(description="False when there can be more changes than the answer has.")
    summary: str
    notices: list[str] = Field(description="What is missing and why, one sentence each.")
    other_groups: DriftWords = Field(description="For every target that `groups` does not name.")
    groups: list[GroupDrift]
    changed: list[ChangedNode]
    removed: list[RemovedNode] = Field(description="The newest first, at most 200.")
    removed_total: int


@dataclass(frozen=True, slots=True)
class _Window:
    since: datetime
    words: str
    #: The person asked for an older time than MEHO looks back.
    shortened: bool


def _utc_words(at: datetime) -> str:
    return f"{at.astimezone(UTC):%Y-%m-%d %H:%M} UTC"


def _read_window(raw: str, now: datetime) -> _Window | None:
    """What ``?drift=`` asks for; ``None`` when it is no time in the past."""
    token, since = parse_drift_window(raw, now=now)
    if since is None:
        return None
    if token in DRIFT_PRESET_WINDOWS:
        return _Window(since, _PRESET_WORDS[token], shortened=False)
    return _Window(since, f"since {_utc_words(since)}", shortened=since == now - MAX_DRIFT_LOOKBACK)


def _fields(changed_keys: Iterable[str]) -> str | None:
    """The changed fields in words: the reviewed names, and how many others."""
    keys = list(changed_keys)
    known = sorted({_FIELD_WORDS[key] for key in keys if key in _FIELD_WORDS})
    named = known[:_MAX_NAMED_FIELDS]
    others = len(known) - len(named) + sum(key not in _FIELD_WORDS for key in keys)
    if not others:
        return ", ".join(named) or None
    more = f"{others:,} {'other ' if named else ''}field{'' if others == 1 else 's'}"
    return f"{', '.join(named)} and {more}" if named else more


def _words(
    counts: Mapping[str, int], window: _Window, *, complete: bool, on_record: bool
) -> tuple[Literal["drift", "none", "unknown"], str]:
    """State and text of a card. ``on_record``: the history covers the whole window."""
    if any(counts.values()):
        return "drift", f"{'Changes' if complete else 'At least these changes'} {window.words}"
    if not complete:
        return "unknown", f"Changes {window.words} not known"
    return "none", f"No {'' if on_record else 'recorded '}change {window.words}"


def _summary(counts: Mapping[str, int], window: _Window, *, complete: bool, on_record: bool) -> str:
    total = {kind: counts.get(kind, 0) for kind, _word in _CHANGE_WORDS}
    if any(total.values()):
        parts = ", ".join(f"{total[kind]:,} {word}" for kind, word in _CHANGE_WORDS)
        return f"Nodes {window.words}: {'' if complete else 'at least '}{parts}."
    if not complete:
        return f"MEHO cannot tell whether a node was added, changed or removed {window.words}."
    if not on_record:
        return f"MEHO has no record that a node was added, changed or removed {window.words}."
    return f"No node was added, changed or removed {window.words}."


def _notices(
    drift: EstateDrift, window: _Window, now: datetime, *, removed: int, shown: int
) -> list[str]:
    """What is missing and why. Nothing is cut off without a sentence here."""
    found = []
    if window.shortened:
        found.append(
            f"MEHO looks back {MAX_DRIFT_LOOKBACK.days} days at most. The map shows what "
            f"changed since {_utc_words(window.since)}, not since the time you picked."
        )
    if drift.capped:
        found.append(
            f"More than {MAX_CHANGED:,} nodes or links changed. MEHO counts only the newest, so "
            "there can be more changes than the map shows. Pick a shorter time."
        )
    if drift.older_than_history:
        days = get_settings().topology_history_retention_days
        found.append(
            f"MEHO keeps changes for {days:,} day{'' if days == 1 else 's'}. What changed before "
            f"{_utc_words(now - timedelta(days=days))} is not known."
        )
    elif drift.history_start is None:
        found.append("MEHO has no record of any change in this estate yet.")
    elif drift.history_start > window.since:
        found.append(
            f"The oldest change on record is from {_utc_words(drift.history_start)}. MEHO has no "
            "record of changes before that."
        )
    if shown < removed:
        found.append(f"The map has cards for {shown:,} of {removed:,} removed nodes.")
    return found


def _answer(drift: EstateDrift, window: _Window, now: datetime) -> EstateDriftAnswer:
    complete = not (drift.capped or drift.older_than_history)
    on_record = drift.history_start is not None and drift.history_start <= window.since
    per_group = drift.counts
    totals = sum(per_group.values(), Counter[str]())

    def words(counts: Mapping[str, int]) -> DriftWords:
        state, text = _words(counts, window, complete=complete, on_record=on_record)
        return DriftWords(
            state=state,
            text=text,
            badges=[
                DriftBadge(change=kind, text=f"{counts[kind]:,} {word}")
                for kind, word in _CHANGE_WORDS
                if counts.get(kind)
            ],
        )

    changed: list[ChangedNode] = []
    removed: list[RemovedNode] = []
    for one in drift.changes:
        node = one.node
        if node.id is None:
            continue  # its history row has no id: it is counted, nobody can open it
        if node.change_kind != "removed":
            changed.append(
                ChangedNode(id=node.id, change=node.change_kind, fields=_fields(node.changed_keys))
            )
        elif len(removed) < MAX_REMOVED_CARDS:
            removed.append(
                RemovedNode(
                    id=node.id,
                    kind=node.kind,
                    name=node.name or "Name not known",
                    group=one.group,
                    group_label=one.group_label,
                    removed_at=node.changed_at,
                )
            )
    return EstateDriftAnswer(
        as_of=now,
        since=window.since,
        complete=complete,
        summary=_summary(totals, window, complete=complete, on_record=on_record),
        notices=_notices(drift, window, now, removed=totals["removed"], shown=len(removed)),
        other_groups=words({}),
        groups=[
            GroupDrift(id=group, **words(counts).model_dump())
            for group, counts in per_group.items()
        ],
        changed=changed,
        removed=removed,
        removed_total=totals["removed"],
    )


def _known_time(value: str | None) -> datetime | None:
    """A time from a history row; ``None`` when it is missing or no time."""
    try:
        at = datetime.fromisoformat(value or "")
        return at.replace(tzinfo=UTC) if at.tzinfo is None else at.astimezone(UTC)
    except (ValueError, OverflowError):
        return None


def _properties(properties: dict[str, object]) -> list[tuple[str, str]]:
    """Label and value of each property. The service has taken the secrets out."""
    return [
        (_REDACTED.sub("(hidden)", label), _REDACTED.sub("(hidden)", value))
        for label, value in format_structured_props(properties)
    ]


def _earliest(since: datetime, now: datetime) -> datetime:
    """*since* in UTC, but no older than the longest window.

    A day more: the card of a node can be on the screen for a while before a
    person opens it, and the longest window moves on meanwhile.
    """
    oldest = now - MAX_DRIFT_LOOKBACK - timedelta(days=1)
    start = max(since.replace(tzinfo=UTC) if since.tzinfo is None else since, oldest)
    try:
        return start.astimezone(UTC)
    except OverflowError:
        return now  # Too far in the future: a time too long ago is *oldest* by now.


def build_estate_drift_router() -> APIRouter:
    """Construct the router with the drift route and the drawer of a removed node."""
    router = APIRouter(tags=["ui-topology"])

    async def _drift(
        response: Response,
        drift: Annotated[
            str,
            Query(
                min_length=1,
                max_length=64,
                description="`1h`, `24h`, `7d`, `30d` or an ISO-8601 time in the past.",
            ),
        ],
        session_ctx: UISessionContext = _require_ui_operator_dep,
    ) -> EstateDriftAnswer:
        """What was added, changed and removed on the estate map since a point in time."""
        now = datetime.now(UTC)
        window = _read_window(drift, now)
        if window is None:
            raise HTTPException(status_code=422, detail="topology_drift_window_invalid")
        try:
            # The full login: a service login may have a read scope.
            operator = await lift_ui_operator(session_ctx)
            found = await read_estate_drift(operator, since=window.since, now=now)
        except (NoTargetViewError, SQLAlchemyError, OSError) as exc:
            _log.warning(
                "ui_topology_drift_unavailable",
                tenant_id=str(session_ctx.tenant_id),
                error_class=type(exc).__name__,
            )
            raise HTTPException(status_code=503, detail="topology_drift_unavailable") from exc
        set_no_store(response)
        return _answer(found, window, now)

    async def _removed(
        request: Request,
        node_id: uuid.UUID,
        since: Annotated[
            datetime, Query(description="Where the window starts in which the node was removed.")
        ],
        session_ctx: UISessionContext = _require_ui_operator_dep,
    ) -> HTMLResponse:
        """The last known state of a removed node. Nothing can be done with it here."""
        found = None
        try:
            # The full login: a service login may have a read scope.
            operator = await lift_ui_operator(session_ctx)
            found = await read_removed_asset(
                operator, node_id, since=_earliest(since, datetime.now(UTC))
            )
        except RemovedAssetNotFoundError:
            pass  # one page for all reasons, so that it tells nobody which one it is
        except (NoTargetViewError, SQLAlchemyError, OSError) as exc:
            _log.warning(
                "ui_topology_removed_unavailable",
                tenant_id=str(session_ctx.tenant_id),
                error_class=type(exc).__name__,
            )
            raise HTTPException(status_code=503, detail="topology_removed_unavailable") from exc
        detail = found.detail if found is not None else None
        response = get_templates().TemplateResponse(
            request,
            "topology/_removed_drawer.html",
            {
                "found": found,
                "first_seen": _known_time(detail.first_seen) if detail else None,
                "last_seen": _known_time(detail.last_seen) if detail else None,
                "properties": _properties(detail.properties) if detail else [],
            },
            status_code=200 if found is not None else 404,
        )
        set_no_store(response)
        return response

    router.add_api_route(
        "/ui/topology/api/drift",
        _drift,
        methods=["GET"],
        name="ui_topology_drift",
        response_model=EstateDriftAnswer,
        responses={503: {"description": "The database cannot answer. No change is known."}},
    )
    router.add_api_route(
        "/ui/topology/removed/{node_id}",
        _removed,
        methods=["GET"],
        name="ui_topology_removed",
        response_class=HTMLResponse,
        responses={
            404: {
                "description": "No such removed node that this caller may see.",
                "content": {"text/html": {}},
            },
            503: {"description": "The database cannot answer. Nothing is known."},
        },
    )
    return router
