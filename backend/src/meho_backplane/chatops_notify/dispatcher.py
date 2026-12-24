# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Send "An approval waits" to the chat channels of a tenant.

:func:`notify_approval_waits` is called by
:func:`~meho_backplane.operations.approval_queue.record_approval_step_event`,
which every call site runs only **after** the transaction with the audit row
has committed. It starts a background task and returns at once, so no chat
service can slow or break an approval.

* **What goes out.** Only the fixed notice, in the form of the channel's chat
  product (:data:`_PAYLOADS`). The background task gets ids and the risk
  level, never the request, so nothing of the request can reach a message or
  a log line.
* **When.** Only for a new request (``pending``). A decision or an expiry
  sends nothing. The risk level is only compared with the channel's
  ``min_risk_level``.
* **Checked again before each send.** The channel is still there, on, and of
  this tenant; the request still waits; and the webhook address passes the
  strict check (:func:`~meho_backplane.chatops.webhooks.send_webhook`).
* **At most once, over all copies of MEHO.** The audit row "started" has an
  id made from the tenant, the channel and the audit id of the request
  (:func:`_claim_id`). It commits before the send. A second copy cannot
  write the same id, so it sends nothing. This needs no order between the
  copies and no memory in one of them.
* **Bounded.** At most :data:`MAX_WAITING` steps wait and :data:`MAX_SENDS`
  sends run at once in one copy, each for at most
  :data:`SEND_TIMEOUT_SECONDS`. A step over the limit is dropped with a log
  line. A failed send is not tried again. The approvals page always shows
  every request.
"""

from __future__ import annotations

import asyncio
import contextvars
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final

import structlog
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.chatops.channels import StoredAddressError, open_webhook_url, webhook_rules
from meho_backplane.chatops.webhooks import (
    WebhookProvider,
    WebhookRefusedError,
    WebhookSendError,
    send_webhook,
)
from meho_backplane.chatops_notify.mattermost import mattermost_payload
from meho_backplane.chatops_notify.slack import slack_payload
from meho_backplane.chatops_notify.teams import teams_payload
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import (
    ApprovalChatopsChannel,
    ApprovalRequest,
    ApprovalRequestStatus,
    AuditEventClass,
    AuditLog,
)
from meho_backplane.db.models.approvals import CHATOPS_MIN_RISK_LEVELS
from meho_backplane.operations._audit import SESSION_FROM_CLIENT_KEY
from meho_backplane.operations.approval_handoff import ApprovalHandoffKeyError
from meho_backplane.operations.approval_queue import (
    approval_deadline_passed,
    approval_risk_level,
)
from meho_backplane.settings import get_settings
from meho_backplane.web_push.send import APPROVALS_PAGE

__all__ = [
    "CHANNEL_BATCH_SIZE",
    "MAX_SENDS",
    "MAX_WAITING",
    "NOTIFY_OP_ID",
    "SEND_TIMEOUT_SECONDS",
    "notify_approval_waits",
    "reset_for_testing",
    "wait_for_sends_for_testing",
]

_log = structlog.get_logger(__name__)

#: At most this many approval steps wait in one copy of MEHO.
MAX_WAITING: Final = 100
#: At most this many sends run at once in one copy of MEHO.
MAX_SENDS: Final = 4
#: Number of channel ids loaded per keyset page when fanning out one notice.
CHANNEL_BATCH_SIZE: Final = MAX_SENDS * 4
#: The limit for one send, with its name lookup.
SEND_TIMEOUT_SECONDS: Final = 10.0
#: ``op_id`` and ``path`` of the audit rows of a notice.
NOTIFY_OP_ID: Final = "approval_chatops_channel.notify"
_OPERATOR_SUB: Final = "system:chatops-notify"
#: The fixed namespace of :func:`_claim_id`. Never change it: two releases
#: that run side by side in an upgrade must make the same ids.
_CLAIM_NAMESPACE: Final = uuid.UUID("6f0a3c1e-5d0b-4c39-9f55-0b6a8c1d2e47")

#: The notice of each chat product. A channel of any other product gets nothing.
_PAYLOADS: Final[dict[str, Callable[[str], dict[str, Any]]]] = {
    WebhookProvider.SLACK.value: slack_payload,
    WebhookProvider.TEAMS_WORKFLOWS.value: teams_payload,
    WebhookProvider.MATTERMOST.value: mattermost_payload,
}

_TASKS: set[asyncio.Task[None]] = set()
_sends = asyncio.Semaphore(MAX_SENDS)


@dataclass(frozen=True)
class _Step:
    """What the background task may know: ids and the risk level."""

    tenant_id: uuid.UUID
    request_id: uuid.UUID
    audit_id: uuid.UUID
    risk_level: str
    agent_session_id: uuid.UUID | None
    session_from_client: bool

    def reaches(self, min_risk_level: str | None) -> bool:
        levels = CHATOPS_MIN_RISK_LEVELS
        return min_risk_level is None or (
            levels.index(self.risk_level) >= levels.index(min_risk_level)
        )


def _warn_in_empty_context(event: str, **fields: str) -> None:
    """Log *event* in an empty context so caller log fields never attach to it."""
    contextvars.Context().run(_log.warning, event, **fields)


def notify_approval_waits(
    *, tenant_id: uuid.UUID, request: ApprovalRequest, decision: str, audit_id: uuid.UUID
) -> None:
    """Start the notices for one new approval request; never raises.

    Call only after the transaction with the audit row committed. Does
    nothing for a decision, and nothing without
    ``APPROVAL_HANDOFF_ENCRYPTION_KEY``: no saved address opens without it.
    """
    if decision != "pending":
        return
    try:
        if not get_settings().approval_handoff_encryption_key.get_secret_value():
            return
        if len(_TASKS) >= MAX_WAITING:
            _warn_in_empty_context(
                "chatops_notice_dropped", tenant_id=str(tenant_id), reason="queue_full"
            )
            return
        step = _Step(
            tenant_id=tenant_id,
            request_id=request.id,
            audit_id=audit_id,
            risk_level=approval_risk_level(request),
            agent_session_id=request.agent_session_id,
            session_from_client=bool(request.session_from_client),
        )
        # An empty context: no log field or audit field of the call that
        # waits reaches the background task.
        coro = _notify(step)
        try:
            task = asyncio.create_task(coro, name="chatops-notice", context=contextvars.Context())
        except Exception:
            coro.close()
            raise
        _TASKS.add(task)
        task.add_done_callback(_TASKS.discard, context=contextvars.Context())
    except Exception as exc:
        _warn_in_empty_context("chatops_notice_skipped", error=type(exc).__name__)


def _remaining_ms(deadline: float) -> int:
    """Milliseconds left until *deadline*, clamped to at least 1 ms (0 disables PG timeouts)."""
    remaining = deadline - asyncio.get_running_loop().time()
    return max(1, int(remaining * 1000))


async def _set_pg_timeouts(session: AsyncSession, timeout_ms: int) -> None:
    """Bound PostgreSQL lock and statement waits for the current transaction."""
    conn = await session.connection()
    if conn.dialect.name != "postgresql":
        return
    value = f"{max(1, timeout_ms)}ms"
    await session.execute(
        text("SELECT set_config('lock_timeout', :timeout, true)"), {"timeout": value}
    )
    await session.execute(
        text("SELECT set_config('statement_timeout', :timeout, true)"), {"timeout": value}
    )


async def _next_channel_batch(
    tenant_id: uuid.UUID, after_id: uuid.UUID | None, batch_size: int
) -> list[uuid.UUID]:
    """Read one id-ordered page of enabled channels for *tenant_id*."""
    query = (
        select(ApprovalChatopsChannel.id)
        .where(
            ApprovalChatopsChannel.tenant_id == tenant_id,
            ApprovalChatopsChannel.enabled.is_(True),
            ApprovalChatopsChannel.provider.in_(_PAYLOADS),
        )
        .order_by(ApprovalChatopsChannel.id)
        .limit(batch_size)
    )
    if after_id is not None:
        query = query.where(ApprovalChatopsChannel.id > after_id)
    async with _sends:
        deadline = asyncio.get_running_loop().time() + SEND_TIMEOUT_SECONDS
        async with asyncio.timeout_at(deadline), get_sessionmaker()() as session:
            await _set_pg_timeouts(session, _remaining_ms(deadline))
            return list((await session.scalars(query)).all())


async def _send_batch(step: _Step, channel_ids: list[uuid.UUID], page: str) -> None:
    """Deliver one page of channel ids with at most :data:`MAX_SENDS` workers."""
    pending = iter(channel_ids)

    async def _worker() -> None:
        for channel_id in pending:
            await _send(step, channel_id, page)

    worker_count = min(len(channel_ids), max(1, MAX_SENDS))
    await asyncio.gather(*(_worker() for _ in range(worker_count)))


async def _notify(step: _Step) -> None:
    """Send the notice to every channel of the tenant that wants it."""
    try:
        batch_size = max(1, CHANNEL_BATCH_SIZE)
        channel_ids = await _next_channel_batch(step.tenant_id, None, batch_size)
        if not channel_ids:
            return
        base = get_settings().backplane_url.strip().rstrip("/")
        if not base:
            _log.warning("chatops_notice_skipped", error="backplane_url_missing")
            return
        page = f"{base}{APPROVALS_PAGE}"
        while True:
            await _send_batch(step, channel_ids, page)
            if len(channel_ids) < batch_size:
                break
            channel_ids = await _next_channel_batch(step.tenant_id, channel_ids[-1], batch_size)
            if not channel_ids:
                break
    except Exception as exc:
        _log.warning(
            "chatops_notice_failed", tenant_id=str(step.tenant_id), error=type(exc).__name__
        )


async def _send(step: _Step, channel_id: uuid.UUID, page: str) -> None:
    """Send the notice to one channel. A failure stays with this channel."""
    try:
        channel: ApprovalChatopsChannel | None = None
        async with _sends:
            deadline = asyncio.get_running_loop().time() + SEND_TIMEOUT_SECONDS
            try:
                async with asyncio.timeout_at(deadline):
                    channel = await _claim(step, channel_id, deadline)
                    if channel is None:
                        return
                    status_code, delivery, reason = await _post(step, channel, page, deadline)
            except TimeoutError:
                if channel is None:
                    raise
                status_code, delivery, reason = (
                    502,
                    "failed",
                    "The chat service did not answer in time.",
                )
        # Write the outcome audit row after releasing the send slot, still bounded.
        audit_timeout = max(SEND_TIMEOUT_SECONDS, 1.0)
        async with asyncio.timeout(audit_timeout), get_sessionmaker()() as session:
            await _set_pg_timeouts(session, int(audit_timeout * 1000))
            session.add(_audit_row(step, channel, uuid.uuid4(), status_code, delivery, reason))
            await session.commit()
    except Exception as exc:
        # Only the type: the text of an error can hold an address.
        _log.warning(
            "chatops_notice_failed",
            tenant_id=str(step.tenant_id),
            channel_id=str(channel_id),
            error=type(exc).__name__,
        )


def _claim_id(step: _Step, channel_id: uuid.UUID) -> uuid.UUID:
    """The same id in every copy of MEHO for one tenant, channel and audit id."""
    return uuid.uuid5(_CLAIM_NAMESPACE, f"{step.tenant_id}/{channel_id}/{step.audit_id}")


async def _claim(
    step: _Step, channel_id: uuid.UUID, deadline: float | None = None
) -> ApprovalChatopsChannel | None:
    """Commit the audit row "started"; ``None`` when nothing may be sent."""
    limit = (
        deadline
        if deadline is not None
        else asyncio.get_running_loop().time() + SEND_TIMEOUT_SECONDS
    )
    async with get_sessionmaker()() as session:
        await _set_pg_timeouts(session, _remaining_ms(limit))
        channel = await session.scalar(
            select(ApprovalChatopsChannel)
            .where(
                ApprovalChatopsChannel.id == channel_id,
                ApprovalChatopsChannel.tenant_id == step.tenant_id,
                ApprovalChatopsChannel.enabled.is_(True),
                ApprovalChatopsChannel.provider.in_(_PAYLOADS),
            )
            .with_for_update()
        )
        request_row = (
            await session.execute(
                select(
                    ApprovalRequest.status,
                    ApprovalRequest.expires_at,
                    ApprovalRequest.created_at,
                ).where(
                    ApprovalRequest.id == step.request_id,
                    ApprovalRequest.tenant_id == step.tenant_id,
                )
            )
        ).one_or_none()
        if (
            channel is None
            or request_row is None
            or request_row.status != ApprovalRequestStatus.PENDING.value
            or approval_deadline_passed(
                expires_at=request_row.expires_at,
                created_at=request_row.created_at,
            )
            or not step.reaches(channel.min_risk_level)
        ):
            return None
        session.add(_audit_row(step, channel, _claim_id(step, channel_id), 202, "started"))
        try:
            await session.commit()
        except IntegrityError:
            # Another copy of MEHO has this notice.
            return None
    return channel


async def _channel_unchanged_before_send(
    step: _Step, claimed: ApprovalChatopsChannel, deadline: float
) -> bool:
    """Re-verify the channel row before opening the HTTP connection (never locks across I/O)."""
    async with get_sessionmaker()() as session:
        await _set_pg_timeouts(session, _remaining_ms(deadline))
        current = await session.scalar(
            select(ApprovalChatopsChannel)
            .where(
                ApprovalChatopsChannel.id == claimed.id,
                ApprovalChatopsChannel.tenant_id == step.tenant_id,
                ApprovalChatopsChannel.enabled.is_(True),
                ApprovalChatopsChannel.provider.in_(_PAYLOADS),
            )
            .with_for_update(read=True)
        )
    if current is None:
        return False
    return current.webhook_ciphertext == claimed.webhook_ciphertext and step.reaches(
        current.min_risk_level
    )


async def _post(
    step: _Step, channel: ApprovalChatopsChannel, page: str, deadline: float
) -> tuple[int, str, str | None]:
    """Send the notice; the status code, the result and the reason for the audit row."""
    try:
        if not await _channel_unchanged_before_send(step, channel, deadline):
            return 409, "not_sent", "channel_changed_before_send"
        url = open_webhook_url(channel).get_secret_value()
        rules = webhook_rules(channel.tenant_id)
        await send_webhook(channel.provider, url, rules, _PAYLOADS[channel.provider](page))
    except (ApprovalHandoffKeyError, StoredAddressError):
        return 503, "not_sent", "stored_address_unreadable"
    except WebhookRefusedError as exc:
        return 422, "refused", exc.reason
    except WebhookSendError as exc:
        return 502, "failed", str(exc)
    return 200, "delivered", None


def _audit_row(
    step: _Step,
    channel: ApprovalChatopsChannel,
    row_id: uuid.UUID,
    status_code: int,
    delivery: str,
    reason: str | None = None,
) -> AuditLog:
    """One audit row of a notice, below the audit row of the request."""
    payload: dict[str, object] = {
        "op_id": NOTIFY_OP_ID,
        "op_class": "write",
        "channel_id": str(channel.id),
        "channel_label": channel.label,
        "provider": channel.provider,
        "delivery": delivery,
        "delivery_reason": reason,
    }
    if step.session_from_client:
        payload[SESSION_FROM_CLIENT_KEY] = True
    return AuditLog(
        id=row_id,
        occurred_at=datetime.now(UTC),
        operator_sub=_OPERATOR_SUB,
        tenant_id=step.tenant_id,
        parent_audit_id=step.audit_id,
        agent_session_id=step.agent_session_id,
        event_class=AuditEventClass.OPERATION_EXECUTION,
        audit_query=False,
        method="INTERNAL",
        path=NOTIFY_OP_ID,
        status_code=status_code,
        payload=payload,
    )


def reset_for_testing() -> None:
    """Forget the waiting steps and the send slots of an earlier event loop."""
    global _sends
    _TASKS.clear()
    _sends = asyncio.Semaphore(MAX_SENDS)


async def wait_for_sends_for_testing() -> None:
    """Wait until every background send has finished."""
    while pending := [task for task in _TASKS if not task.done()]:
        await asyncio.gather(*pending, return_exceptions=True)
