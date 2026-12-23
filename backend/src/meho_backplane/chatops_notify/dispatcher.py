# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Send "An approval waits" to the chat channels of a tenant.

:func:`notify_approval_waits` is called by
:func:`~meho_backplane.operations.approval_queue.record_approval_step_event`,
which every call site runs only **after** the transaction with the audit row
has committed. It starts a background task and returns at once, so no chat
service can slow or break an approval.

* **What goes out.** Only the fixed notice of
  :mod:`~meho_backplane.chatops_notify.slack`. The background task gets ids
  and the risk level, never the request, so nothing of the request can reach
  a message or a log line.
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
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final

import structlog
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from meho_backplane.chatops.channels import StoredAddressError, open_webhook_url, webhook_rules
from meho_backplane.chatops.webhooks import (
    WebhookProvider,
    WebhookRefusedError,
    WebhookSendError,
    send_webhook,
)
from meho_backplane.chatops_notify.slack import slack_payload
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
from meho_backplane.operations.approval_queue import approval_risk_level
from meho_backplane.settings import get_settings
from meho_backplane.web_push.send import APPROVALS_PAGE

__all__ = [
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
#: The limit for one send, with its name lookup.
SEND_TIMEOUT_SECONDS: Final = 10.0
#: ``op_id`` and ``path`` of the audit rows of a notice.
NOTIFY_OP_ID: Final = "approval_chatops_channel.notify"
_OPERATOR_SUB: Final = "system:chatops-notify"
#: The fixed namespace of :func:`_claim_id`. Never change it: two releases
#: that run side by side in an upgrade must make the same ids.
_CLAIM_NAMESPACE: Final = uuid.UUID("6f0a3c1e-5d0b-4c39-9f55-0b6a8c1d2e47")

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
            _log.warning("chatops_notice_dropped", tenant_id=str(tenant_id), reason="queue_full")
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
        task = asyncio.create_task(
            _notify(step), name="chatops-notice", context=contextvars.Context()
        )
        _TASKS.add(task)
        task.add_done_callback(_TASKS.discard)
    except Exception as exc:
        _log.warning("chatops_notice_skipped", error=type(exc).__name__)


async def _notify(step: _Step) -> None:
    """Send the notice to every channel of the tenant that wants it."""
    try:
        async with _sends, get_sessionmaker()() as session:
            channels = await session.scalars(
                select(ApprovalChatopsChannel.id).where(
                    ApprovalChatopsChannel.tenant_id == step.tenant_id,
                    ApprovalChatopsChannel.enabled.is_(True),
                    ApprovalChatopsChannel.provider == WebhookProvider.SLACK.value,
                )
            )
            channel_ids = channels.all()
        if not channel_ids:
            return
        base = get_settings().backplane_url.strip().rstrip("/")
        if not base:
            _log.warning("chatops_notice_skipped", error="backplane_url_missing")
            return
        page = f"{base}{APPROVALS_PAGE}"
        await asyncio.gather(*(_send(step, channel_id, page) for channel_id in channel_ids))
    except Exception as exc:
        _log.warning(
            "chatops_notice_failed", tenant_id=str(step.tenant_id), error=type(exc).__name__
        )


async def _send(step: _Step, channel_id: uuid.UUID, page: str) -> None:
    """Send the notice to one channel. A failure stays with this channel."""
    try:
        async with _sends:
            channel = await _claim(step, channel_id)
            if channel is None:
                return
            status_code, delivery, reason = await _post(channel, page)
            async with get_sessionmaker()() as session:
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


async def _claim(step: _Step, channel_id: uuid.UUID) -> ApprovalChatopsChannel | None:
    """Commit the audit row "started"; ``None`` when nothing may be sent."""
    async with get_sessionmaker()() as session:
        channel = await session.scalar(
            select(ApprovalChatopsChannel).where(
                ApprovalChatopsChannel.id == channel_id,
                ApprovalChatopsChannel.tenant_id == step.tenant_id,
                ApprovalChatopsChannel.enabled.is_(True),
            )
        )
        status = await session.scalar(
            select(ApprovalRequest.status).where(
                ApprovalRequest.id == step.request_id,
                ApprovalRequest.tenant_id == step.tenant_id,
            )
        )
        if (
            channel is None
            or status != ApprovalRequestStatus.PENDING.value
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


async def _post(channel: ApprovalChatopsChannel, page: str) -> tuple[int, str, str | None]:
    """Send the notice; the status code, the result and the reason for the audit row."""
    try:
        url = open_webhook_url(channel).get_secret_value()
        rules = webhook_rules(channel.tenant_id)
        async with asyncio.timeout(SEND_TIMEOUT_SECONDS):
            await send_webhook(channel.provider, url, rules, slack_payload(page))
    except (ApprovalHandoffKeyError, StoredAddressError):
        return 503, "not_sent", "stored_address_unreadable"
    except WebhookRefusedError as exc:
        return 422, "refused", exc.reason
    except WebhookSendError as exc:
        return 502, "failed", str(exc)
    except TimeoutError:
        return 502, "failed", "The chat service did not answer in time."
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
