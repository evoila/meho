# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``/api/v1/approvals/chatops-channels`` -- chat channels for approval notices.

Every route, reads too, is for a person with the ``tenant_admin`` role
(:func:`~meho_backplane.auth.rbac.require_human_admin`). A machine login
gets 403 ``human_principal_required``, a lower role 403
``insufficient_role``. There is no MCP tool.

* ``GET ""`` and ``GET /{channel_id}`` -- show channels, never the address.
* ``POST ""`` / ``PATCH /{channel_id}`` -- add or change one. A new address
  is checked first (:func:`~meho_backplane.chatops.webhooks.check_webhook`)
  and stored encrypted.
* ``DELETE /{channel_id}`` -- remove the row with its address.
* ``POST /{channel_id}/test`` -- send the fixed test message to the saved
  address. The route takes no body, so nobody can choose the address or
  the text. The number of tests per person is limited
  (:func:`~meho_backplane.api.v1._approval_step_limit.limit_channel_test`).

A channel of another tenant answers the same 404 as one that does not exist.
A change and its audit row commit together. A test commits one audit row
before the send, so nothing is sent without a record, and one with the
result. No row holds the address.

``main.py`` includes this router before the approvals router, so the fixed
path is never read as ``/api/v1/approvals/{request_id}``.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Annotated, Any, NoReturn

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.api.v1._approval_step_limit import limit_channel_test
from meho_backplane.audit import commit_with_request_audit_row
from meho_backplane.auth.operator import Operator
from meho_backplane.auth.rbac import require_human_admin
from meho_backplane.chatops.channels import (
    ChatopsChannelCreate,
    ChatopsChannelList,
    ChatopsChannelRead,
    ChatopsChannelTestResult,
    ChatopsChannelUpdate,
    StoredAddressError,
    open_webhook_url,
    payload_for_test,
    seal_webhook_url,
    webhook_rules,
)
from meho_backplane.chatops.webhooks import (
    WebhookRefusedError,
    WebhookSendError,
    check_webhook,
    send_webhook,
)
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import ApprovalChatopsChannel
from meho_backplane.operations.approval_handoff import ApprovalHandoffKeyError
from meho_backplane.settings import get_settings
from meho_backplane.web_push.send import APPROVALS_PAGE

__all__ = ["router"]

router = APIRouter(prefix="/api/v1/approvals/chatops-channels", tags=["approvals"])

_require_human_admin = Depends(require_human_admin)


def _bind_audit(action: str, op_class: str, **fields: str | None) -> None:
    structlog.contextvars.bind_contextvars(
        audit_op_id=f"approval_chatops_channel.{action}",
        audit_op_class=op_class,
        row_is_audit_query=False,
        **{f"audit_{name}": value for name, value in fields.items()},
    )


def _refuse(status_code: int, error: str, message: str, **more: str) -> NoReturn:
    raise HTTPException(status_code, detail={"error": error, "message": message, **more}) from None


async def _find(
    session: AsyncSession, operator: Operator, channel_id: uuid.UUID, *, lock: bool = False
) -> ApprovalChatopsChannel:
    """The channel of the caller's tenant, or 404."""
    query = select(ApprovalChatopsChannel).where(
        ApprovalChatopsChannel.id == channel_id,
        ApprovalChatopsChannel.tenant_id == operator.tenant_id,
    )
    row = (await session.execute(query.with_for_update() if lock else query)).scalar_one_or_none()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="chatops_channel_not_found")
    return row


async def _check_address(operator: Operator, provider: str, url: SecretStr) -> None:
    """Refuse an address MEHO would not send to, before it is stored."""
    try:
        await check_webhook(provider, url.get_secret_value(), webhook_rules(operator.tenant_id))
    except WebhookRefusedError as exc:
        _refuse(422, "webhook_refused", str(exc), reason=exc.reason)


def _seal(row: ApprovalChatopsChannel, url: SecretStr) -> None:
    try:
        seal_webhook_url(row, url.get_secret_value())
    except ApprovalHandoffKeyError as exc:
        _refuse(503, "encryption_key_missing", f"MEHO cannot store the address: {exc}.")


async def _flush(session: AsyncSession) -> None:
    try:
        await session.flush()
    except IntegrityError:
        _refuse(409, "label_in_use", "Another chat channel of this tenant has this label.")


@router.get("", response_model=ChatopsChannelList)
async def list_chatops_channels(
    operator: Operator = _require_human_admin,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    cursor: Annotated[str | None, Query(description="``next_cursor`` of the page before.")] = None,
) -> ChatopsChannelList:
    """List the chat channels of the tenant by label. The webhook address is never shown."""
    _bind_audit("list", "read")
    query = select(ApprovalChatopsChannel).where(
        ApprovalChatopsChannel.tenant_id == operator.tenant_id
    )
    if cursor is not None:
        query = query.where(ApprovalChatopsChannel.label > cursor)
    query = query.order_by(ApprovalChatopsChannel.label).limit(limit + 1)
    async with get_sessionmaker()() as session:
        rows = (await session.execute(query)).scalars().all()
    return ChatopsChannelList(
        items=[ChatopsChannelRead.model_validate(row) for row in rows[:limit]],
        next_cursor=rows[limit - 1].label if len(rows) > limit else None,
    )


@router.get("/{channel_id}", response_model=ChatopsChannelRead)
async def show_chatops_channel(
    channel_id: uuid.UUID, operator: Operator = _require_human_admin
) -> ChatopsChannelRead:
    """Show one chat channel. The webhook address is never shown."""
    _bind_audit("show", "read")
    async with get_sessionmaker()() as session:
        return ChatopsChannelRead.model_validate(await _find(session, operator, channel_id))


@router.post("", response_model=ChatopsChannelRead, status_code=status.HTTP_201_CREATED)
async def create_chatops_channel(
    body: ChatopsChannelCreate, request: Request, operator: Operator = _require_human_admin
) -> ChatopsChannelRead:
    """Add a chat channel.

    MEHO checks the webhook address, stores it encrypted and never shows it
    again. 422 ``webhook_refused`` with a ``reason`` when MEHO does not send
    to the address, 409 when the label is in use, 503 when the install has
    no ``APPROVAL_HANDOFF_ENCRYPTION_KEY``.
    """
    await _check_address(operator, body.provider, body.webhook_url)
    now = datetime.now(UTC)
    row = ApprovalChatopsChannel(
        id=uuid.uuid4(),
        tenant_id=operator.tenant_id,
        label=body.label,
        provider=body.provider.value,
        enabled=body.enabled,
        min_risk_level=body.min_risk_level,
        created_by_sub=operator.sub,
        created_at=now,
        updated_at=now,
    )
    _seal(row, body.webhook_url)
    answer = ChatopsChannelRead.model_validate(row)
    _bind_audit(
        "create", "write", channel_id=str(row.id), channel_label=row.label, provider=row.provider
    )
    async with get_sessionmaker()() as session:
        session.add(row)
        await _flush(session)
        await commit_with_request_audit_row(session, request.scope, uuid.uuid4(), status_code=201)
    return answer


@router.patch("/{channel_id}", response_model=ChatopsChannelRead)
async def update_chatops_channel(
    channel_id: uuid.UUID,
    body: ChatopsChannelUpdate,
    request: Request,
    operator: Operator = _require_human_admin,
) -> ChatopsChannelRead:
    """Change the named fields of a chat channel.

    A new ``webhook_url`` is checked like at the add. ``min_risk_level: null``
    clears the level. The provider cannot change.
    """
    changes: dict[str, Any] = body.model_dump(exclude_unset=True, exclude={"webhook_url"})
    async with get_sessionmaker()() as session:
        provider = (await _find(session, operator, channel_id)).provider
    # The name lookup can take seconds, so it runs outside the transaction.
    if body.webhook_url is not None:
        await _check_address(operator, provider, body.webhook_url)
    async with get_sessionmaker()() as session:
        row = await _find(session, operator, channel_id, lock=True)
        for name, value in changes.items():
            setattr(row, name, value)
        if body.webhook_url is not None:
            _seal(row, body.webhook_url)
        row.updated_at = datetime.now(UTC)
        await _flush(session)
        answer = ChatopsChannelRead.model_validate(row)
        _bind_audit(
            "update",
            "write",
            channel_id=str(row.id),
            channel_label=row.label,
            provider=row.provider,
            changed_fields=", ".join(sorted(body.model_fields_set)),
        )
        await commit_with_request_audit_row(session, request.scope, uuid.uuid4())
    return answer


@router.delete("/{channel_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_chatops_channel(
    channel_id: uuid.UUID, request: Request, operator: Operator = _require_human_admin
) -> Response:
    """Delete a chat channel and its stored webhook address."""
    async with get_sessionmaker()() as session:
        row = await _find(session, operator, channel_id, lock=True)
        _bind_audit(
            "delete",
            "write",
            channel_id=str(row.id),
            channel_label=row.label,
            provider=row.provider,
        )
        await session.delete(row)
        await session.flush()
        await commit_with_request_audit_row(session, request.scope, uuid.uuid4(), status_code=204)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


async def _record_delivery(
    request: Request, status_code: int, delivery: str, reason: str | None = None
) -> None:
    """Commit one audit row of the test with the state of the *delivery*."""
    structlog.contextvars.bind_contextvars(audit_delivery=delivery, audit_delivery_reason=reason)
    async with get_sessionmaker()() as session:
        await commit_with_request_audit_row(
            session, request.scope, uuid.uuid4(), status_code=status_code
        )


@router.post("/{channel_id}/test", response_model=ChatopsChannelTestResult)
async def send_chatops_channel_test(
    channel_id: uuid.UUID, request: Request, operator: Operator = _require_human_admin
) -> ChatopsChannelTestResult:
    """Send a fixed test message to a saved chat channel, also when it is off.

    The request takes no address and no text. MEHO checks the saved address
    again before it sends. 422 ``webhook_refused`` when it does not pass, 502
    ``webhook_not_delivered`` when the chat service did not accept the
    message, 503 when the saved address cannot be read or the install has
    no ``BACKPLANE_URL``. A person may send 5 tests in a minute: 429 with
    ``Retry-After`` over that, 503 when MEHO cannot count the test.
    """
    await limit_channel_test(operator)
    async with get_sessionmaker()() as session:
        row = await _find(session, operator, channel_id)
    _bind_audit(
        "test",
        "write",
        channel_id=str(row.id),
        channel_label=row.label,
        provider=row.provider,
    )
    # Committed before the send: without this row nothing goes out.
    await _record_delivery(request, 202, "started")
    base = get_settings().backplane_url.strip().rstrip("/")
    if not base:
        await _record_delivery(request, 503, "not_sent", "backplane_url_missing")
        _refuse(503, "backplane_url_missing", "BACKPLANE_URL is not set, so there is no link.")
    try:
        url = open_webhook_url(row).get_secret_value()
        payload = payload_for_test(row.provider, f"{base}{APPROVALS_PAGE}")
        await send_webhook(row.provider, url, webhook_rules(operator.tenant_id), payload)
    except (ApprovalHandoffKeyError, StoredAddressError) as exc:
        await _record_delivery(request, 503, "not_sent", "stored_address_unreadable")
        _refuse(503, "stored_address_unreadable", str(exc))
    except WebhookRefusedError as exc:
        await _record_delivery(request, 422, "refused", exc.reason)
        _refuse(422, "webhook_refused", str(exc), reason=exc.reason)
    except WebhookSendError as exc:
        await _record_delivery(request, 502, "failed", str(exc))
        _refuse(502, "webhook_not_delivered", str(exc))
    await _record_delivery(request, 200, "delivered")
    return ChatopsChannelTestResult(channel_id=row.id, delivered=True)
