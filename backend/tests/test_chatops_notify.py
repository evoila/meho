# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The notice "An approval waits" to a chat channel (``chatops_notify/``).

The database, the audit rows and the address check are real. Only the DNS
answer and the connection to Slack are faked, and the fake connection asks
the real address check first, like the real one.

The dispatcher keeps no memory of what it sent, so two calls with the same
audit id are the same as two copies of MEHO.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import uuid
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError
from structlog.contextvars import bound_contextvars

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.chatops import webhooks
from meho_backplane.chatops.channels import seal_webhook_url
from meho_backplane.chatops_notify import dispatcher
from meho_backplane.chatops_notify.dispatcher import NOTIFY_OP_ID, wait_for_sends_for_testing
from meho_backplane.chatops_notify.slack import slack_payload
from meho_backplane.connectors.registry import clear_registry
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import ApprovalChatopsChannel, ApprovalRequest, AuditLog, Tenant
from meho_backplane.main import app
from meho_backplane.operations import approval_queue, reset_dispatcher_caches
from meho_backplane.operations._preview import _PREVIEW_BUILDERS, register_preview_builder
from meho_backplane.operations.meta_tools import call_operation, preview_operation
from meho_backplane.settings import get_settings

from ._route_tree_helpers import iter_routes
from .test_destructive_preview_binding import (
    _CONNECTOR_ID,
    _OP_ID,
    _PARAMS,
    _TENANT,
    _blast_radius_builder,
    _insert_destructive_descriptor,
    _register_recording_connector,
    _seed_target,
)

_OTHER_TENANT = uuid.UUID("99999999-9999-9999-9999-999999999999")
# Made-up values only.
_KEY = "MadeUpSlackKey0123456789"
_OTHER_KEY = "MadeUpOtherKey9876543210"
_SECRET = "made-up-password-4711"
_PAGE = "https://meho.example.com/ui/approvals"


def _url(key: str) -> str:
    return f"https://hooks.slack.com/services/T00MADEUP/B00MADEUP/{key}"


class _Slack:
    """The DNS answer and the Slack service."""

    def __init__(self) -> None:
        self.address = "8.8.8.8"
        self.status = 200
        self.requests: list[httpx.Request] = []
        self.before: Callable[[], Any] | None = None
        self.running = self.most_running = 0

    def transport(self, resolver: Callable[[str, int], Any]) -> httpx.MockTransport:
        async def _answer(request: httpx.Request) -> httpx.Response:
            resolver(request.url.host, request.url.port or 443)
            self.requests.append(request)
            self.running += 1
            self.most_running = max(self.most_running, self.running)
            try:
                if self.before is not None:
                    await self.before()
            finally:
                self.running -= 1
            return httpx.Response(self.status, text="made-up answer")

        return httpx.MockTransport(_answer)

    @property
    def urls(self) -> list[str]:
        return [str(request.url) for request in self.requests]


@pytest.fixture(autouse=True)
def chat_notices_off() -> None:
    """Replaces the fixture of ``conftest.py``: here the notices run."""


@pytest.fixture(autouse=True)
async def slack(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Slack]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    monkeypatch.setenv("BACKPLANE_URL", "https://meho.example.com/")
    monkeypatch.setenv("WEB_PUSH_ENABLED", "false")
    get_settings.cache_clear()
    slack = _Slack()
    monkeypatch.setattr(
        webhooks, "_lookup", lambda _host, _port: [ipaddress.ip_address(slack.address)]
    )
    monkeypatch.setattr(webhooks, "build_port_pinned_async_transport", slack.transport)
    dispatcher.reset_for_testing()
    async with get_sessionmaker()() as session:
        session.add(Tenant(id=_TENANT, slug="chat-a", name="Tenant A"))
        session.add(Tenant(id=_OTHER_TENANT, slug="chat-b", name="Tenant B"))
        await session.commit()
    yield slack
    slack.before = None
    await wait_for_sends_for_testing()
    dispatcher.reset_for_testing()
    get_settings.cache_clear()


async def _channel(
    key: str = _KEY, *, tenant_id: uuid.UUID = _TENANT, **fields: Any
) -> ApprovalChatopsChannel:
    now = datetime.now(UTC)
    values: dict[str, Any] = {
        "label": f"Ops room {key[-4:]}",
        "provider": "slack",
        "enabled": True,
        "min_risk_level": None,
        **fields,
    }
    row = ApprovalChatopsChannel(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        created_by_sub="admin-1",
        created_at=now,
        updated_at=now,
        **values,
    )
    seal_webhook_url(row, _url(key))
    async with get_sessionmaker()() as session:
        session.add(row)
        await session.commit()
    return row


async def _request(
    *, tenant_id: uuid.UUID = _TENANT, status: str = "pending", effect: Any = None
) -> ApprovalRequest:
    """A saved request with a made-up secret in every free text."""
    level = {"safety_level": "caution", "registered_level": "caution"}
    request = ApprovalRequest(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        principal_sub=f"person-{_SECRET}",
        principal_name=f"Name {_SECRET}",
        op_id=f"POST:/vms/{_SECRET}",
        connector_id=f"connector-{_SECRET}",
        params_hash="0" * 64,
        params={"password": _SECRET},
        proposed_effect={"target": _SECRET, "reason": _SECRET, **(effect or level)},
        work_ref=f"ticket-{_SECRET}",
        agent_session_id=uuid.uuid4(),
        status=status,
    )
    async with get_sessionmaker()() as session:
        session.add(request)
        await session.commit()
    return request


async def _step(
    request: ApprovalRequest, decision: str = "pending", audit_id: uuid.UUID | None = None
) -> uuid.UUID:
    audit_id = audit_id or uuid.uuid4()
    await approval_queue.record_approval_step_event(
        tenant_id=request.tenant_id, request=request, decision=decision, audit_id=audit_id
    )
    return audit_id


async def _audit() -> list[AuditLog]:
    async with get_sessionmaker()() as session:
        rows = await session.scalars(
            select(AuditLog).where(AuditLog.path == NOTIFY_OP_ID).order_by(AuditLog.occurred_at)
        )
        return list(rows)


async def _results() -> list[tuple[int, Any]]:
    return [(row.status_code, row.payload["delivery"]) for row in await _audit()]


def _text(output: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture) -> str:
    captured = output.readouterr()
    return captured.out + captured.err + caplog.text


# ---------------------------------------------------------------------------
# What the notice says
# ---------------------------------------------------------------------------


async def test_the_notice_has_only_the_words_and_the_link(
    slack: _Slack, capfd: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    channel = await _channel()
    request = await _request()
    # Fields of the call that waits are bound while it is parked.
    with bound_contextvars(audit_params=_SECRET, op_id=_SECRET):
        audit_id = await _step(request)
    await wait_for_sends_for_testing()

    [sent] = slack.requests
    assert str(sent.url) == _url(_KEY)
    assert json.loads(sent.content) == {
        "text": "An approval waits",
        "blocks": [
            {"type": "section", "text": {"type": "plain_text", "text": "An approval waits"}},
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": f"<{_PAGE}|Open the approvals page>"},
            },
        ],
    }
    started, delivered = await _audit()
    assert (started.status_code, delivered.status_code) == (202, 200)
    for row in (started, delivered):
        assert (row.tenant_id, row.parent_audit_id) == (_TENANT, audit_id)
        assert row.agent_session_id == request.agent_session_id
        assert row.payload["channel_id"] == str(channel.id)
        assert _SECRET not in json.dumps(row.payload)
        assert _KEY not in json.dumps(row.payload)
    text = _text(capfd, caplog)
    assert _SECRET not in text
    assert _KEY not in text


@pytest.mark.parametrize("fault", ["status", "refused", "error", "claim"])
async def test_no_secret_in_the_logs_and_audit_rows_of_a_failure(
    slack: _Slack,
    fault: str,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    await _channel()

    async def _broken(*_: Any) -> Any:
        raise RuntimeError(f"{_SECRET} {_url(_KEY)}")

    if fault == "status":
        slack.status = 500
    elif fault == "refused":
        slack.address = "169.254.169.254"
    elif fault == "error":
        slack.before = _broken
    else:
        monkeypatch.setattr(dispatcher, "_claim", _broken)
    await _step(await _request())
    await wait_for_sends_for_testing()

    text = _text(capfd, caplog) + json.dumps([row.payload for row in await _audit()])
    assert _SECRET not in text
    assert _KEY not in text
    if fault in ("error", "claim"):
        assert "chatops_notice_failed" in text


def test_the_link_cannot_end_the_slack_link_early() -> None:
    text = slack_payload("https://meho.example.com/a?b&c<d>")["blocks"][1]["text"]["text"]
    assert text == "<https://meho.example.com/a?b&amp;c&lt;d&gt;|Open the approvals page>"


@pytest.mark.parametrize("decision", ["approved", "rejected", "expired", "withdrawn"])
async def test_a_decision_sends_nothing(slack: _Slack, decision: str) -> None:
    await _channel()
    await _step(await _request(), decision)
    await wait_for_sends_for_testing()
    assert slack.requests == []
    assert await _audit() == []


def test_the_chat_has_no_way_back_into_meho() -> None:
    """The only chat routes manage the channels. None of them decides anything."""
    found = {
        (method, route.path)
        for route in iter_routes(app.routes)
        if any(name in route.path.lower() for name in ("chatops", "slack", "teams", "mattermost"))
        for method in route.methods
    }
    base = "/api/v1/approvals/chatops-channels"
    assert found == {
        ("GET", base),
        ("POST", base),
        ("GET", base + "/{channel_id}"),
        ("PATCH", base + "/{channel_id}"),
        ("DELETE", base + "/{channel_id}"),
        ("POST", base + "/{channel_id}/test"),
    }


# ---------------------------------------------------------------------------
# Which channel gets it
# ---------------------------------------------------------------------------


async def test_a_channel_never_gets_the_notice_of_another_tenant(slack: _Slack) -> None:
    await _channel()
    await _channel(_OTHER_KEY, tenant_id=_OTHER_TENANT)

    await _step(await _request())
    await wait_for_sends_for_testing()
    assert slack.urls == [_url(_KEY)]

    await _step(await _request(tenant_id=_OTHER_TENANT))
    await wait_for_sends_for_testing()
    assert slack.urls == [_url(_KEY), _url(_OTHER_KEY)]
    assert {row.tenant_id for row in await _audit()} == {_TENANT, _OTHER_TENANT}


async def test_a_request_of_another_tenant_is_not_found(slack: _Slack) -> None:
    """A step that names the wrong tenant sends nothing to either of them."""
    await _channel()
    await _channel(_OTHER_KEY, tenant_id=_OTHER_TENANT)
    foreign = await _request(tenant_id=_OTHER_TENANT)
    await approval_queue.record_approval_step_event(
        tenant_id=_TENANT, request=foreign, decision="pending", audit_id=uuid.uuid4()
    )
    await wait_for_sends_for_testing()
    assert slack.requests == []


@pytest.mark.parametrize(
    ("effect", "min_level", "sent"),
    [
        ({"safety_level": "caution", "registered_level": "caution"}, None, True),
        ({"safety_level": "caution", "registered_level": "caution"}, "caution", True),
        ({"safety_level": "caution", "registered_level": "caution"}, "dangerous", False),
        ({"safety_level": "destructive", "registered_level": "safe"}, "dangerous", True),
        # A level that MEHO cannot read counts as destructive.
        ({"safety_level": "made-up", "registered_level": "safe"}, "destructive", True),
        ({"safety_level": None}, "destructive", True),
    ],
)
async def test_the_channel_level_filters(
    slack: _Slack, effect: dict[str, Any], min_level: str | None, sent: bool
) -> None:
    await _channel(min_risk_level=min_level)
    await _step(await _request(effect=effect))
    await wait_for_sends_for_testing()
    assert len(slack.requests) == int(sent)


@pytest.mark.parametrize("fields", [{"enabled": False}, {"provider": "mattermost"}])
async def test_a_channel_that_is_off_or_not_slack_gets_nothing(
    slack: _Slack, fields: dict[str, Any]
) -> None:
    await _channel(**fields)
    await _step(await _request())
    await wait_for_sends_for_testing()
    assert slack.requests == []
    assert await _audit() == []


@pytest.mark.parametrize("change", ["turned_off", "deleted", "level", "decided"])
async def test_the_channel_and_the_request_are_read_again_before_the_send(
    slack: _Slack, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    channel = await _channel()
    request = await _request()
    real_claim = dispatcher._claim

    async def _changed_first(*args: Any) -> Any:
        async with get_sessionmaker()() as session:
            if change == "deleted":
                await session.delete(await session.get_one(ApprovalChatopsChannel, channel.id))
            elif change == "decided":
                await session.execute(update(ApprovalRequest).values(status="approved"))
            else:
                new = (
                    {"enabled": False}
                    if change == "turned_off"
                    else {"min_risk_level": "dangerous"}
                )
                await session.execute(update(ApprovalChatopsChannel).values(**new))
            await session.commit()
        return await real_claim(*args)

    monkeypatch.setattr(dispatcher, "_claim", _changed_first)
    await _step(request)
    await wait_for_sends_for_testing()
    assert slack.requests == []
    assert await _audit() == []


@pytest.mark.parametrize("missing", ["BACKPLANE_URL", "APPROVAL_HANDOFF_ENCRYPTION_KEY"])
async def test_without_the_link_or_the_key_nothing_is_sent(
    slack: _Slack, monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    await _channel()
    monkeypatch.setenv(missing, "")
    get_settings.cache_clear()
    await _step(await _request())
    await wait_for_sends_for_testing()
    assert slack.requests == []
    assert await _audit() == []


# ---------------------------------------------------------------------------
# Two copies of MEHO
# ---------------------------------------------------------------------------


async def test_two_copies_send_one_notice(slack: _Slack, monkeypatch: pytest.MonkeyPatch) -> None:
    """Both copies are at the claim at the same time, and only one gets it."""
    await _channel()
    await _channel(_OTHER_KEY)
    request = await _request()
    real_claim_id = dispatcher._claim_id
    claimed: list[uuid.UUID] = []

    def _count(*args: Any) -> uuid.UUID:
        claimed.append(real_claim_id(*args))
        return claimed[-1]

    monkeypatch.setattr(dispatcher, "_claim_id", _count)
    audit_id = await _step(request)
    await _step(request, audit_id=audit_id)
    await wait_for_sends_for_testing()
    # And a copy that comes later, with an empty memory.
    dispatcher.reset_for_testing()
    await _step(request, audit_id=audit_id)
    await wait_for_sends_for_testing()

    # Each of the three really tried both channels.
    assert (len(claimed), len(set(claimed))) == (6, 2)
    assert sorted(slack.urls) == sorted([_url(_KEY), _url(_OTHER_KEY)])
    assert sorted(await _results()) == [(200, "delivered")] * 2 + [(202, "started")] * 2


async def test_two_requests_give_two_notices(slack: _Slack) -> None:
    await _channel()
    await _step(await _request())
    await _step(await _request())
    await wait_for_sends_for_testing()
    assert len(slack.requests) == 2


async def test_many_requests_that_expire_at_once_in_two_copies_send_nothing(
    slack: _Slack,
) -> None:
    await _channel()
    requests = [await _request(status="expired") for _ in range(10)]
    ids = [uuid.uuid4() for _ in requests]
    for _copy in range(2):
        for request, audit_id in zip(requests, ids, strict=True):
            await _step(request, "expired", audit_id)
            # Also when the late "pending" step comes after the expiry.
            await _step(request, "pending", audit_id)
    await wait_for_sends_for_testing()
    assert slack.requests == []
    assert await _audit() == []


# ---------------------------------------------------------------------------
# A failure never reaches the approval
# ---------------------------------------------------------------------------


async def _park() -> dict[str, Any]:
    """Send a real call that waits for approval."""
    builders = dict(_PREVIEW_BUILDERS)
    reset_dispatcher_caches()
    clear_registry()
    try:
        _register_recording_connector()
        register_preview_builder(_OP_ID, _blast_radius_builder)
        await _seed_target(name="gh-prod")
        await _insert_destructive_descriptor(embedding=[0.1] * 384)
        requester = Operator(
            sub="op-requester",
            raw_jwt="<test-raw-jwt>",
            tenant_id=_TENANT,
            tenant_role=TenantRole.OPERATOR,
        )
        args = {"connector_id": _CONNECTOR_ID, "op_id": _OP_ID, "target": "gh-prod"}
        args["params"] = _PARAMS
        preview = await preview_operation(requester, args)
        return await call_operation(requester, {**args, "preview_hash": preview["preview_hash"]})
    finally:
        reset_dispatcher_caches()
        clear_registry()
        _PREVIEW_BUILDERS.clear()
        _PREVIEW_BUILDERS.update(builders)


async def test_a_real_call_sends_the_notice_after_its_audit_row(slack: _Slack) -> None:
    await _channel()
    seen: list[AuditLog] = []

    async def _read_audit() -> None:
        async with get_sessionmaker()() as session:
            seen.extend(
                await session.scalars(select(AuditLog).where(AuditLog.path == "approval.request"))
            )

    slack.before = _read_audit
    result = await _park()
    await wait_for_sends_for_testing()

    assert result["status"] == "awaiting_approval", result
    [sent] = slack.requests
    [request_row] = seen
    assert [row.parent_audit_id for row in await _audit()] == [request_row.id] * 2
    for private in ("vm-42", "gh-prod", _OP_ID, "op-requester", "Tenant A"):
        assert private not in sent.content.decode()
    assert result["extras"]["approval_request_id"] not in sent.content.decode()


async def test_a_commit_that_fails_sends_nothing(
    slack: _Slack, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _channel()
    real_create = approval_queue.create_pending_request

    async def _create_then_fail(session: Any, **kwargs: Any) -> ApprovalRequest:
        request = await real_create(session, **kwargs)

        async def _refuse() -> None:
            raise RuntimeError("database refused the commit")

        monkeypatch.setattr(session, "commit", _refuse)
        return request

    monkeypatch.setattr(approval_queue, "create_pending_request", _create_then_fail)
    result = await _park()
    await wait_for_sends_for_testing()
    assert result["status"] != "awaiting_approval"
    assert slack.requests == []


@pytest.mark.parametrize("fault", ["full", "status", "timeout", "database", "settings"])
async def test_a_fault_never_breaks_a_call_that_waits(
    slack: _Slack, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    await _channel()
    expected: list[tuple[int, str]] = []

    def _raise(*_: Any, **__: Any) -> Any:
        raise OperationalError("made-up", {}, OSError("database is gone"))

    if fault == "full":
        monkeypatch.setattr(dispatcher, "MAX_WAITING", 0)
    elif fault == "status":
        slack.status = 503
        expected = [(202, "started"), (502, "failed")]
    elif fault == "timeout":
        slack.before = asyncio.Event().wait  # Never answers.
        monkeypatch.setattr(dispatcher, "SEND_TIMEOUT_SECONDS", 0.05)
        expected = [(202, "started"), (502, "failed")]
    elif fault == "database":
        monkeypatch.setattr(dispatcher, "get_sessionmaker", _raise)
    else:
        monkeypatch.setattr(dispatcher, "approval_risk_level", _raise)

    result = await _park()
    await wait_for_sends_for_testing()

    assert result["status"] == "awaiting_approval", result
    assert await _results() == expected


async def test_the_queue_and_the_sends_are_bounded(
    slack: _Slack, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(dispatcher, "MAX_WAITING", 6)
    await _channel()
    requests = [await _request() for _ in range(8)]
    go_on = asyncio.Event()
    slack.before = go_on.wait

    # Slack hangs, and still each step returns at once.
    async with asyncio.timeout(20):
        for request in requests:
            await _step(request)
        while slack.running < dispatcher.MAX_SENDS:
            await asyncio.sleep(0.01)
    assert len(dispatcher._TASKS) == 6
    go_on.set()
    await wait_for_sends_for_testing()

    assert slack.most_running == dispatcher.MAX_SENDS
    assert len(slack.requests) == 6
    assert capfd.readouterr().out.count("chatops_notice_dropped") == 2


async def test_one_broken_channel_does_not_stop_the_other(slack: _Slack) -> None:
    broken = await _channel()
    await _channel(_OTHER_KEY)
    async with get_sessionmaker()() as session:
        await session.execute(
            update(ApprovalChatopsChannel)
            .where(ApprovalChatopsChannel.id == broken.id)
            .values(webhook_ciphertext=b"made-up")
        )
        await session.commit()
    await _step(await _request())
    await wait_for_sends_for_testing()
    assert slack.urls == [_url(_OTHER_KEY)]
    assert (503, "not_sent") in await _results()
    assert (200, "delivered") in await _results()
