# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The saved chat channels of a tenant: input, stored address, rules, test text.

The webhook address is a secret. It comes in as a
:class:`~pydantic.SecretStr` and is stored encrypted with
``APPROVAL_HANDOFF_ENCRYPTION_KEY``. The encrypted text also names the
tenant, the channel and the provider, so a value copied to another row or
tenant does not open. No read model has the address, its host or a part of it.

Who may be sent to is not the choice of a tenant admin:
:func:`webhook_rules` reads it from the install settings
``APPROVAL_CHATOPS_HOSTS`` and ``APPROVAL_CHATOPS_PRIVATE_RANGES``, for one
tenant. Slack has one fixed host, so it needs no entry.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime
from typing import Annotated, Any, Final, Self

from cryptography.fernet import InvalidToken
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    StrictBool,
    StringConstraints,
    model_validator,
)

from meho_backplane.chatops.webhooks import WebhookProvider, WebhookRules
from meho_backplane.db.models import ApprovalChatopsChannel
from meho_backplane.input_refusal import FixedMessageError
from meho_backplane.operations.approval_handoff import _fernet
from meho_backplane.operations.ingest.schemas import SafetyLevel
from meho_backplane.redaction.webhook_secret import webhook_spans
from meho_backplane.settings import get_settings

__all__ = [
    "LINK_TITLE",
    "TEST_MESSAGE",
    "ChatopsChannelCreate",
    "ChatopsChannelList",
    "ChatopsChannelRead",
    "ChatopsChannelTestResult",
    "ChatopsChannelUpdate",
    "StoredAddressError",
    "open_webhook_url",
    "payload_for_test",
    "seal_webhook_url",
    "teams_card_message",
    "webhook_rules",
]

#: The whole text of a test message. It names no request, tenant or person.
TEST_MESSAGE: Final = "Test message from MEHO: this channel can get approval notices."
#: The text of the link in a test message and in a notice.
LINK_TITLE: Final = "Open the approvals page"
_SLACK_HOST: Final = ("hooks.slack.com", 443)


class _ChannelInputError(FixedMessageError):
    """A refused field. The text is fixed and never holds the input."""


class StoredAddressError(Exception):
    """The stored address does not open for this channel."""


def _checked_label(label: str) -> str:
    if not label.isprintable():
        raise _ChannelInputError("The label must be one line of plain text.")
    if "://" in label or webhook_spans(label):
        raise _ChannelInputError("The label is shown to people, so it must not hold an address.")
    return label


_Label = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=100),
    AfterValidator(_checked_label),
    Field(description="The name people see, unique in the tenant. Not the webhook address."),
]
_WebhookUrl = Annotated[
    SecretStr,
    Field(
        min_length=1,
        max_length=2048,
        description="The incoming webhook address. It is a secret: MEHO never shows it again.",
    ),
]
_MinRiskLevel = Annotated[
    SafetyLevel | None,
    Field(description="The lowest risk level that causes a notice. Empty means every level."),
]


class ChatopsChannelCreate(BaseModel):
    """A new chat channel."""

    model_config = ConfigDict(extra="forbid")

    label: _Label
    provider: WebhookProvider
    webhook_url: _WebhookUrl
    enabled: StrictBool = True
    min_risk_level: _MinRiskLevel = None


class ChatopsChannelUpdate(BaseModel):
    """The fields to change. The provider is fixed: delete and add instead."""

    model_config = ConfigDict(extra="forbid")

    label: _Label | None = None
    webhook_url: _WebhookUrl | None = None
    enabled: StrictBool | None = None
    min_risk_level: _MinRiskLevel = None

    @model_validator(mode="after")
    def _names_a_change(self) -> Self:
        if not self.model_fields_set:
            raise _ChannelInputError("Name at least one field to change.")
        for name in self.model_fields_set - {"min_risk_level"}:
            if getattr(self, name) is None:
                raise _ChannelInputError("Only min_risk_level can be cleared with null.")
        return self


class ChatopsChannelRead(BaseModel):
    """What MEHO shows of a channel: never the address, its host or a part of it."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    label: str
    provider: WebhookProvider
    enabled: bool
    min_risk_level: SafetyLevel | None
    created_at: datetime
    updated_at: datetime


class ChatopsChannelList(BaseModel):
    """One page of channels. ``next_cursor`` is set when more follow."""

    items: list[ChatopsChannelRead]
    next_cursor: str | None


class ChatopsChannelTestResult(BaseModel):
    """The chat service accepted the test message."""

    channel_id: uuid.UUID
    delivered: bool


def _bound(channel: ApprovalChatopsChannel) -> dict[str, str]:
    return {
        "channel_id": str(channel.id),
        "tenant_id": str(channel.tenant_id),
        "provider": channel.provider,
    }


def seal_webhook_url(channel: ApprovalChatopsChannel, url: str) -> None:
    """Encrypt *url* for this one *channel* and set it on the row.

    Raises :class:`~meho_backplane.operations.approval_handoff.ApprovalHandoffKeyError`
    when ``APPROVAL_HANDOFF_ENCRYPTION_KEY`` is missing or malformed.
    """
    data = json.dumps({**_bound(channel), "webhook_url": url}).encode()
    channel.webhook_ciphertext = _fernet().encrypt(data)


def open_webhook_url(channel: ApprovalChatopsChannel) -> SecretStr:
    """Decrypt the address of *channel*, only when it was stored for this row."""
    try:
        stored = json.loads(_fernet().decrypt(channel.webhook_ciphertext))
    except (InvalidToken, ValueError):
        stored = None
    if isinstance(stored, dict):
        url = stored.pop("webhook_url", None)
        if stored == _bound(channel) and isinstance(url, str):
            return SecretStr(url)
    raise StoredAddressError("The stored webhook address cannot be read. Save it again.")


def webhook_rules(tenant_id: uuid.UUID) -> WebhookRules:
    """The hosts and private ranges the install opened for *tenant_id*."""
    settings = get_settings()
    hosts = {
        (host, port)
        for tenant, host, port in settings.approval_chatops_hosts
        if tenant == tenant_id
    }
    return WebhookRules(
        approved_hosts=frozenset({_SLACK_HOST, *hosts}),
        private_ranges=tuple(
            network
            for tenant, network in settings.approval_chatops_private_ranges
            if tenant == tenant_id
        ),
    )


def teams_card_message(text: str, page: str) -> dict[str, Any]:
    """The Teams Workflows form of *text* with one link to *page*.

    This is the body of the Teams trigger "When a Teams webhook request is
    received": one Adaptive Card, with ``contentUrl`` always null. The button
    only opens the link; it sends nothing back.
    """
    card = {
        "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
        "type": "AdaptiveCard",
        "version": "1.2",
        "body": [{"type": "TextBlock", "text": text, "wrap": True}],
        "actions": [{"type": "Action.OpenUrl", "title": LINK_TITLE, "url": page}],
    }
    content_type = "application/vnd.microsoft.card.adaptive"
    return {
        "type": "message",
        "attachments": [{"contentType": content_type, "contentUrl": None, "content": card}],
    }


def payload_for_test(provider: str, page: str) -> dict[str, Any]:
    """The fixed test message with the link *page*, in the form of *provider*."""
    if provider == WebhookProvider.TEAMS_WORKFLOWS:
        return teams_card_message(TEST_MESSAGE, page)
    return {"text": f"{TEST_MESSAGE}\n{page}"}
