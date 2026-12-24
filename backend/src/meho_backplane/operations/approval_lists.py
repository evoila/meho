# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""One passkey touch approves a shown list of the waiting requests of one change.

A change ticket (``work_ref``) often has many steps. With
``APPROVAL_PRESENCE_TOUCH=required`` each dangerous step needs its own
passkey touch. Here the person sees the whole list first and approves it
with one touch. The touch is good for exactly the list that was shown.

**The list** (:func:`build_list`). The waiting requests of one change, in
one tenant, oldest first, at most ``APPROVAL_BATCH_MAX_LINES`` lines (never
more than 50). A request that needs its own look stays out
(:func:`_why_not_in_a_list`): the person may not approve it, it changes
rights, it needs a fresh sign-in, it runs a script, it runs only when the
person who asked calls, it is part of a multi-step operation, its preview
failed, or it is ``destructive`` with no preview hash.

**The hash.** :func:`compute_list_hash` is SHA-256 over the tenant, the
change, every line in order (the id, the four stored hashes, the risk level
and the hash of the approval card) and the summary. The touch uses the
challenge rows of the approval touch
(:mod:`meho_backplane.operations.approval_presence`) with its own binding
(:data:`LIST_BINDING_ALGORITHM`): ``card_hash`` holds the list hash, and the
binding hash adds 32 random bytes of the server. So a touch of one request
never approves a list, and a touch of one list never approves another list.

**The use.** :func:`use_list_touch` builds the list again from the stored
requests. When a line changed, was decided or may no longer be in a list,
the touch is refused and nothing is approved. Every step is then approved
only when its turn comes, and :meth:`ListProof.check_line` compares its
hashes again in the transaction of its approve. When a step fails, no later
step was approved, so none of them can run.

**Destructive lines.** A list with a ``destructive`` line is approved only
in the MEHO app on a phone (:func:`check_session`,
:mod:`meho_backplane.ui.auth.session_kind`).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import uuid
from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Final

import structlog
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.auth.approval_sign_in import (
    ApprovalAuth,
    ApprovalListMark,
    TouchBinding,
    TouchPresence,
)
from meho_backplane.auth.operator import Operator
from meho_backplane.connectors.linux.script_preview import SCRIPT_OP_IDS
from meho_backplane.db.models import (
    APPROVAL_PRESENCE_CHANNELS,
    ApprovalPresenceChallenge,
    ApprovalRequest,
)
from meho_backplane.db.timestamps import as_utc
from meho_backplane.operations.approval_chain_blocks import _ticket_key
from meho_backplane.operations.approval_context import (
    resolve_composite_context,
    resolve_target_names,
)
from meho_backplane.operations.approval_parent_check import is_step
from meho_backplane.operations.approval_presence import (
    _LOCK_SCOPE,
    TouchChallengeError,
    compute_card_hash,
    match_code,
    use_challenge,
)
from meho_backplane.operations.approval_queue import (
    ApprovalNotFoundError,
    ApprovePolicy,
    approval_deadline_passed,
    approval_risk_level,
    fresh_sign_in_missing,
    list_pending,
    load_approve_policy,
    take_approval_lock,
)
from meho_backplane.operations.approval_rights import approve_right_on_list
from meho_backplane.operations.approved_reveal import waits_for_requester
from meho_backplane.operations.grant_approval import is_rights_change
from meho_backplane.settings import get_settings

__all__ = [
    "LIST_ALGORITHM",
    "LIST_BINDING_ALGORITHM",
    "LIST_INTERRUPTED",
    "ApprovalList",
    "ApprovalListError",
    "LeftOut",
    "ListProof",
    "ListRun",
    "SummaryGroup",
    "build_list",
    "check_session",
    "compute_list_hash",
    "current_list_touch",
    "end_list_touch",
    "list_lines",
    "list_run",
    "list_touch_page",
    "lists_on",
    "open_list_touch",
    "own_list_touch",
    "pending_of_change",
    "start_list_touch",
    "store_progress",
    "unchanged_lines",
    "use_list_touch",
]

_log = structlog.get_logger(__name__)

#: The name and version of the text the list hash is made from.
LIST_ALGORITHM: Final[str] = "sha256/meho-approval-list-v1"

#: The name and version of the binding of a list touch.
LIST_BINDING_ALGORITHM: Final[str] = "sha256/meho-list-touch-binding-v1"

_SERVER_RANDOM_BYTES: Final[int] = 32

#: Requests read per page of a change. Every page is read.
_PAGE: Final[int] = 500

#: A running list renews its note every 30 seconds. An older note means it stopped.
_NO_NEWS: Final[timedelta] = timedelta(minutes=2)

#: How many times one list can be replaced before MEHO stops to follow it.
_MAX_REPLACED: Final[int] = 100

_PHONE_ONLY: Final[str] = (
    "This list deletes something. Approve it on your phone, in the installed MEHO app. "
    "If you use the app now, sign out, open MEHO from the home screen and sign in there."
)
_STEP_MISSING: Final[str] = (
    "MEHO cannot find every step of this list, so it does not say how the list stands. "
    "Look at the requests of the change."
)
LIST_INTERRUPTED: Final[str] = (
    "MEHO stopped working on this list, for example because it was restarted. "
    "The steps that still wait were not approved. Approve them with a new list."
)


class ApprovalListError(Exception):
    """A list cannot be made or used. The message is one plain sentence.

    ``reason`` is the machine-readable cause. ``left_out`` names the requests
    that stopped the list, when it was a request that did.
    """

    def __init__(self, reason: str, message: str, left_out: Sequence[LeftOut] = ()) -> None:
        self.reason = reason
        self.message = message
        self.left_out = tuple(left_out)
        super().__init__(message)


@dataclass(frozen=True)
class LeftOut:
    """A request that may not be in a list, and why (one plain sentence)."""

    request: ApprovalRequest
    why: str


@dataclass(frozen=True)
class SummaryGroup:
    """The lines with the same operation, target, risk level and kind of removed object."""

    op_id: str
    connector_id: str
    target: str | None
    risk_level: str
    count: int
    #: What the previews say is removed, for example ``vm``; ``None`` when nothing is.
    removes: str | None

    def as_dict(self) -> dict[str, Any]:
        """The group as the list hash and the REST answer hold it."""
        return {
            "op_id": self.op_id,
            "connector_id": self.connector_id,
            "target": self.target,
            "risk_level": self.risk_level,
            "count": self.count,
            "removes": self.removes,
        }


@dataclass(frozen=True)
class ApprovalList:
    """The ordered lines of one list, its summary and its hash."""

    work_ref: str
    lines: tuple[ApprovalRequest, ...]
    #: The target name of each line, in the order of ``lines``.
    targets: tuple[str | None, ...]
    summary: tuple[SummaryGroup, ...]
    list_hash: str

    @property
    def destructive(self) -> int:
        """How many lines are ``destructive``."""
        return sum(approval_risk_level(row) == "destructive" for row in self.lines)


@dataclass(frozen=True)
class ListRun:
    """Where the run of a list is: ``waiting``, ``running``, ``done``, ``stopped`` or ``ended``."""

    state: str
    #: The position (1 is the first) of the step that stopped the list.
    stopped_at: int | None = None
    detail: str | None = None


def lists_on() -> bool:
    """Whether a list can be approved with one touch: only when the touch is ``required``."""
    return get_settings().approval_presence_touch == "required"


def _canonical(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _line_facts(row: ApprovalRequest) -> dict[str, Any]:
    """What the touch says about one line. Any change of it gives another list hash."""
    return {
        "id": str(row.id),
        "params_hash": row.params_hash,
        "preview_hash": row.preview_hash,
        "target_hash": row.target_hash,
        "release_id": row.release_id,
        "risk_level": approval_risk_level(row),
        "card_hash": compute_card_hash([row]),
    }


def _line_hash(row: ApprovalRequest) -> str:
    return _sha256(_canonical(_line_facts(row)))


def compute_list_hash(
    tenant_id: uuid.UUID,
    work_ref: str,
    lines: Sequence[ApprovalRequest],
    summary: Sequence[SummaryGroup],
) -> str:
    """SHA-256 (hex) over the ordered *lines* and the *summary* the person sees."""
    return _sha256(
        _canonical(
            {
                "algorithm": LIST_ALGORITHM,
                "tenant_id": str(tenant_id),
                "work_ref": work_ref,
                "lines": [_line_hash(row) for row in lines],
                "summary": [group.as_dict() for group in summary],
            }
        )
    )


def _binding_hash(challenge_id: uuid.UUID, list_hash: str, server_random: str) -> str:
    return _sha256(
        _canonical(
            {
                "algorithm": LIST_BINDING_ALGORITHM,
                "challenge_id": str(challenge_id),
                "list_hash": list_hash,
                "server_random": server_random,
            }
        )
    )


def _removed_kind(row: ApprovalRequest) -> str | None:
    """The kind of object the stored preview says *row* removes."""
    effect = row.proposed_effect if isinstance(row.proposed_effect, dict) else {}
    block = effect.get("blast_radius")
    removed = block.get("object") if isinstance(block, dict) else None
    if not removed:
        return None
    kind = removed.get("kind") if isinstance(removed, dict) else None
    return kind if isinstance(kind, str) and kind else "object"


def _summary(
    lines: Sequence[ApprovalRequest], targets: Sequence[str | None]
) -> tuple[SummaryGroup, ...]:
    counts = Counter(
        (row.op_id, row.connector_id, target, approval_risk_level(row), _removed_kind(row))
        for row, target in zip(lines, targets, strict=True)
    )
    return tuple(
        SummaryGroup(
            op_id=op_id,
            connector_id=connector_id,
            target=target,
            risk_level=level,
            count=count,
            removes=removes,
        )
        for (op_id, connector_id, target, level, removes), count in counts.items()
    )


async def _why_not_in_a_list(
    session: AsyncSession, operator: Operator, row: ApprovalRequest, policy: ApprovePolicy
) -> str | None:
    """Why *row* may not be in a list of *operator*, or ``None`` when it may.

    Raises :class:`~meho_backplane.operations.approval_context.CompositeRiskLookupError`
    when MEHO cannot tell whether the request is part of a multi-step operation.
    """
    right = approve_right_on_list(operator, row, policy=policy)
    if not right.may_approve:
        return right.message
    if approval_deadline_passed(expires_at=row.expires_at, created_at=row.created_at):
        return "Its deadline has passed."
    if is_rights_change(row):
        return "It changes rights, so it needs its own approval."
    if fresh_sign_in_missing(operator, row, None):
        return "It needs a fresh sign-in, so it needs its own approval."
    if row.op_id in SCRIPT_OP_IDS:
        return "It runs a script. Read the script and approve it on its own."
    if waits_for_requester(row):
        return "It runs only when the person who asked calls again, so it needs its own approval."
    parent, _level = await resolve_composite_context(session, row)
    if parent is not None or is_step(row):
        return "It is a step of a multi-step operation, so it needs its own approval."
    effect = row.proposed_effect if isinstance(row.proposed_effect, dict) else {}
    if effect.get("preview_unavailable") is True:
        return "Its preview failed, so nobody can see what it does. Look at it on its own."
    if approval_risk_level(row) == "destructive" and not row.preview_hash:
        return "It deletes something and has no stored preview, so it cannot be in a list."
    return None


async def pending_of_change(
    session: AsyncSession, operator: Operator, work_ref: str
) -> tuple[list[ApprovalRequest], list[LeftOut]]:
    """The waiting requests of *work_ref*: those that may be in a list, and the others.

    Both are oldest first, in the tenant of *operator*. Every page is read.
    """
    rows: list[ApprovalRequest] = []
    while True:
        page = await list_pending(
            session,
            tenant_id=operator.tenant_id,
            work_ref=work_ref,
            limit=_PAGE,
            order="oldest",
            after=rows[-1] if rows else None,
        )
        rows.extend(page)
        if len(page) < _PAGE:
            break
    return await _sort_out(session, operator, rows)


async def _sort_out(
    session: AsyncSession, operator: Operator, rows: Sequence[ApprovalRequest]
) -> tuple[list[ApprovalRequest], list[LeftOut]]:
    policy = await load_approve_policy(operator.tenant_id, session)
    may: list[ApprovalRequest] = []
    left_out: list[LeftOut] = []
    for row in rows:
        why = await _why_not_in_a_list(session, operator, row, policy)
        if why is None:
            may.append(row)
        else:
            left_out.append(LeftOut(row, why))
    return may, left_out


async def _load(
    session: AsyncSession, tenant_id: uuid.UUID, ids: Collection[uuid.UUID]
) -> list[ApprovalRequest]:
    """The tenant's requests *ids*, oldest first; ``ApprovalNotFoundError`` when one is missing."""
    found = await session.execute(
        select(ApprovalRequest)
        .where(ApprovalRequest.id.in_(ids), ApprovalRequest.tenant_id == tenant_id)
        .order_by(ApprovalRequest.created_at.asc(), ApprovalRequest.id.asc())
        .execution_options(populate_existing=True)
    )
    rows = list(found.scalars())
    missing = set(ids) - {row.id for row in rows}
    if missing:
        raise ApprovalNotFoundError(min(missing))
    return rows


async def build_list(
    session: AsyncSession, operator: Operator, ids: Collection[uuid.UUID]
) -> ApprovalList:
    """The list of the requests *ids* for *operator*, oldest first.

    Raises :class:`ApprovalListError` when the requests are not one list:
    none or too many of them, more than one change, or a request that may
    not be in a list. Raises
    :class:`~meho_backplane.operations.approval_queue.ApprovalNotFoundError`
    for an id that is not a request of the tenant.
    """
    if not ids:
        raise ApprovalListError("list_empty", "The list has no step. Pick at least one step.")
    limit = get_settings().approval_batch_max_lines
    if len(set(ids)) > limit:
        raise ApprovalListError(
            "list_too_long",
            f"The list has {len(set(ids))} steps. One touch approves at most {limit}. "
            "Split it into smaller lists.",
        )
    rows = await _load(session, operator.tenant_id, set(ids))
    changes = {_ticket_key(row.work_ref) if row.work_ref else None for row in rows}
    work_ref = next(iter(changes))
    if len(changes) != 1 or work_ref is None:
        raise ApprovalListError(
            "list_not_one_change",
            "All steps of a list must belong to one change ticket (work_ref).",
        )
    lines, left_out = await _sort_out(session, operator, rows)
    if left_out:
        raise ApprovalListError(
            "list_refused",
            f"{len(left_out)} of these steps cannot be in a list. Take them out or approve "
            "them on their own.",
            left_out,
        )
    names = await resolve_target_names(session, tenant_id=operator.tenant_id, requests=lines)
    targets = tuple(
        names.get(row.target_id, str(row.target_id)) if row.target_id else None for row in lines
    )
    summary = _summary(lines, targets)
    return ApprovalList(
        work_ref=work_ref,
        lines=tuple(lines),
        targets=targets,
        summary=summary,
        list_hash=compute_list_hash(operator.tenant_id, work_ref, lines, summary),
    )


def check_session(shown: ApprovalList, *, on_phone: bool) -> None:
    """Refuse a list with a ``destructive`` line outside the MEHO app on a phone."""
    if shown.destructive and not on_phone:
        raise ApprovalListError("list_phone_only", _PHONE_ONLY)


def list_touch_page(challenge_id: uuid.UUID) -> str:
    """The console page of the list touch *challenge_id*."""
    return f"/ui/approvals/lists/{challenge_id}"


async def start_list_touch(
    session: AsyncSession,
    shown: ApprovalList,
    *,
    operator: Operator,
    channel: str,
    session_kind: str,
    now: datetime | None = None,
) -> ApprovalPresenceChallenge:
    """Make the challenge row of one touch for the list *shown* (flushed, not committed)."""
    if channel not in APPROVAL_PRESENCE_CHANNELS:
        raise ValueError(f"unknown channel {channel!r}")
    created_at = now or datetime.now(UTC)
    challenge_id = uuid.uuid4()
    server_random = secrets.token_bytes(_SERVER_RANDOM_BYTES).hex()
    binding_hash = _binding_hash(challenge_id, shown.list_hash, server_random)
    valid_seconds = get_settings().approval_presence_touch_valid_seconds
    challenge = ApprovalPresenceChallenge(
        id=challenge_id,
        tenant_id=operator.tenant_id,
        approver_sub=operator.sub,
        request_ids=[str(row.id) for row in shown.lines],
        binding_hash=binding_hash,
        server_random=server_random,
        card_hash=shown.list_hash,
        match_code=match_code(binding_hash),
        created_at=created_at,
        expires_at=created_at + timedelta(seconds=valid_seconds),
        channel=channel,
        session_kind=session_kind,
        list_progress={"lines": {str(row.id): _line_hash(row) for row in shown.lines}},
    )
    session.add(challenge)
    await session.flush()
    _log.info(
        "approval_list_touch_started",
        challenge_id=str(challenge_id),
        operator_sub=operator.sub,
        lines=len(shown.lines),
        destructive=shown.destructive,
        channel=channel,
    )
    return challenge


async def own_list_touch(
    session: AsyncSession, challenge_id: uuid.UUID, *, operator: Operator
) -> ApprovalPresenceChallenge | None:
    """The operator's own list touch in their tenant, also a used or ended one, else ``None``."""
    challenge = await session.get(ApprovalPresenceChallenge, challenge_id, populate_existing=True)
    if (
        challenge is None
        or challenge.tenant_id != operator.tenant_id
        or challenge.approver_sub != operator.sub
        or challenge.list_progress is None
    ):
        return None
    return challenge


async def open_list_touch(
    session: AsyncSession,
    challenge_id: uuid.UUID,
    *,
    operator: Operator,
    now: datetime | None = None,
) -> ApprovalPresenceChallenge | None:
    """The operator's own list touch when it can still be used, else ``None``."""
    challenge = await own_list_touch(session, challenge_id, operator=operator)
    if (
        challenge is None
        or challenge.used_at is not None
        or (now or datetime.now(UTC)) >= as_utc(challenge.expires_at)
    ):
        return None
    return challenge


async def end_list_touch(
    session: AsyncSession,
    challenge_id: uuid.UUID,
    *,
    operator: Operator,
    replaced_by: uuid.UUID | None,
) -> None:
    """End the operator's own unused list touch: the person now looks at another list.

    The ended row names the new touch, so the command line that made the
    first list can follow (:func:`current_list_touch`). The lock is the one of
    :func:`~meho_backplane.operations.approval_presence.use_challenge`, so a
    list is either used or replaced, never both.
    """
    await take_approval_lock(session, _LOCK_SCOPE, str(challenge_id))
    await session.execute(
        update(ApprovalPresenceChallenge)
        .where(
            ApprovalPresenceChallenge.id == challenge_id,
            ApprovalPresenceChallenge.tenant_id == operator.tenant_id,
            ApprovalPresenceChallenge.approver_sub == operator.sub,
            ApprovalPresenceChallenge.list_progress.is_not(None),
            ApprovalPresenceChallenge.used_at.is_(None),
        )
        .values(
            expires_at=datetime.now(UTC),
            list_progress={"replaced_by": str(replaced_by) if replaced_by else None},
        )
        .execution_options(synchronize_session=False)
    )


async def current_list_touch(
    session: AsyncSession, challenge_id: uuid.UUID, *, operator: Operator
) -> ApprovalPresenceChallenge | None:
    """The operator's own list touch, or the newest one that replaced it.

    ``None`` too when the list was replaced more than :data:`_MAX_REPLACED`
    times: an old list in the middle would read as "nothing was approved".
    """
    for _ in range(_MAX_REPLACED + 1):
        challenge = await own_list_touch(session, challenge_id, operator=operator)
        if challenge is None or challenge.used_at is not None:
            return challenge
        after = (challenge.list_progress or {}).get("replaced_by")
        if after is None:
            return challenge
        challenge_id = uuid.UUID(after)
    _log.warning("approval_list_replaced_too_often", challenge_id=str(challenge_id))
    return None


async def list_lines(
    session: AsyncSession, challenge: ApprovalPresenceChallenge
) -> list[ApprovalRequest]:
    """The requests of the list of *challenge*, in the order of the list.

    :class:`ApprovalListError` when one of them is not stored any more: a
    shorter list would give the later steps a wrong position.
    """
    found = await session.execute(
        select(ApprovalRequest).where(
            ApprovalRequest.id.in_([uuid.UUID(value) for value in challenge.request_ids]),
            ApprovalRequest.tenant_id == challenge.tenant_id,
        )
    )
    by_id = {str(row.id): row for row in found.scalars()}
    missing = [value for value in challenge.request_ids if value not in by_id]
    if missing:
        _log.warning(
            "approval_list_step_missing", challenge_id=str(challenge.id), missing=len(missing)
        )
        raise ApprovalListError("list_step_missing", _STEP_MISSING)
    return [by_id[value] for value in challenge.request_ids]


@dataclass(frozen=True)
class ListProof:
    """The used touch of one list: the proof every line's approve carries."""

    list_hash: str
    line_hashes: Mapping[uuid.UUID, str]
    lines: tuple[ApprovalRequest, ...]
    binding: TouchBinding

    def amend(
        self, auth: ApprovalAuth, request_id: uuid.UUID, presence: TouchPresence
    ) -> ApprovalAuth:
        """*auth* with the touch and the place of *request_id* in the list."""
        position = [row.id for row in self.lines].index(request_id) + 1
        return replace(
            auth,
            method="passkey_touch",
            presence=presence,
            binding=self.binding,
            approval_list=ApprovalListMark(
                hash=self.list_hash, position=position, count=len(self.lines)
            ),
        )

    async def check_line(
        self, session: AsyncSession, operator: Operator, request_id: uuid.UUID
    ) -> None:
        """Refuse the line *request_id* when it is not as the person saw it.

        Runs in the transaction of the line's approve, on a fresh read.
        """
        (row,) = await _load(session, operator.tenant_id, {request_id})
        if _line_hash(row) != self.line_hashes[request_id]:
            raise TouchChallengeError("request_changed")
        _may, left_out = await _sort_out(session, operator, [row])
        if left_out:
            raise ApprovalListError("list_refused", left_out[0].why, left_out)


async def use_list_touch(
    session: AsyncSession,
    challenge_id: uuid.UUID,
    *,
    operator: Operator,
    nonce: str,
    on_phone: bool,
) -> ListProof:
    """Check the touch of a list and mark it used (not committed); return the proof.

    The checks of :func:`~meho_backplane.operations.approval_presence.use_touch`
    (own row, own tenant, unused, not ended, *nonce* equal to the binding
    hash). The list built again from the stored requests must give the same
    hash. Else :class:`~meho_backplane.operations.approval_presence.TouchChallengeError`.
    A ``destructive`` list outside a phone is :class:`ApprovalListError`.
    """
    built: list[ApprovalList] = []

    async def _still_holds(db_session: AsyncSession, challenge: ApprovalPresenceChallenge) -> bool:
        if challenge.list_progress is None:
            return False
        try:
            shown = await build_list(
                db_session, operator, [uuid.UUID(value) for value in challenge.request_ids]
            )
        except (ApprovalListError, ApprovalNotFoundError, ValueError):
            return False
        check_session(shown, on_phone=on_phone)
        built.append(shown)
        binding = _binding_hash(challenge.id, shown.list_hash, challenge.server_random)
        return hmac.compare_digest(shown.list_hash, challenge.card_hash) and hmac.compare_digest(
            binding, challenge.binding_hash
        )

    used = await use_challenge(
        session, challenge_id, operator=operator, nonce=nonce, still_holds=_still_holds
    )
    (shown,) = built
    return ListProof(
        list_hash=shown.list_hash,
        line_hashes={row.id: _line_hash(row) for row in shown.lines},
        lines=shown.lines,
        binding=TouchBinding(
            algorithm=LIST_BINDING_ALGORITHM,
            hash=used.binding_hash,
            request_ids=tuple(used.request_ids),
            card_hash=used.card_hash,
            challenge_id=str(used.id),
        ),
    )


async def store_progress(
    session: AsyncSession,
    challenge_id: uuid.UUID,
    *,
    step: int,
    state: str = "running",
    detail: str | None = None,
) -> None:
    """Note on the challenge row where the run of the list is (not committed)."""
    await session.execute(
        update(ApprovalPresenceChallenge)
        .where(ApprovalPresenceChallenge.id == challenge_id)
        .values(
            list_progress={
                "step": step,
                "state": state,
                "detail": detail,
                "at": datetime.now(UTC).isoformat(),
            }
        )
        .execution_options(synchronize_session=False)
    )


def unchanged_lines(
    challenge: ApprovalPresenceChallenge, rows: Sequence[ApprovalRequest]
) -> list[uuid.UUID]:
    """The ids of the *rows* that are still as the unused list touch *challenge* showed them."""
    shown = (challenge.list_progress or {}).get("lines") or {}
    return [row.id for row in rows if shown.get(str(row.id)) == _line_hash(row)]


def list_run(challenge: ApprovalPresenceChallenge, *, now: datetime | None = None) -> ListRun:
    """Where the run of the list of *challenge* is now.

    The MEHO process that runs the list renews its note while it works. A
    list with an old note says that it stopped, not "running" for ever.
    """
    now = now or datetime.now(UTC)
    if challenge.used_at is None:
        return ListRun("ended" if now >= as_utc(challenge.expires_at) else "waiting")
    progress = challenge.list_progress or {}
    state, step = progress.get("state"), progress.get("step") or 1
    if state == "done":
        return ListRun("done")
    if state == "stopped":
        return ListRun("stopped", stopped_at=step, detail=progress.get("detail"))
    noted = progress.get("at")
    if now - (datetime.fromisoformat(noted) if noted else as_utc(challenge.used_at)) > _NO_NEWS:
        return ListRun("stopped", stopped_at=step, detail=LIST_INTERRUPTED)
    return ListRun("running")
