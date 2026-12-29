# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The chat channel page of the console: ``/ui/approvals/notifications``.

The page, the database, the audit rows, the CSRF check and the address check
run for real. Faked are the login of the session, the DNS answers and the
connection to the chat service.
"""

from __future__ import annotations

import asyncio
import json
import re
import uuid
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from sqlalchemy import select

from meho_backplane.api.v1 import approval_chatops_channels as rest
from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.chatops.channels import TEST_MESSAGE, seal_webhook_url
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import ApprovalChatopsChannel, AuditLog
from meho_backplane.operations import approval_rate_limit as limits
from meho_backplane.ui.auth import revalidation
from meho_backplane.ui.csrf import CSRF_COOKIE_NAME, CSRF_HEADER_NAME
from meho_backplane.ui.routes.approvals import notifications
from meho_backplane.ui.routes.approvals.step_limit import STEP_REFUSED_HEADER
from tests._console_app import console_app_guard
from tests._runner_enroll_fakes import BrokenValkey
from tests.test_api_v1_approval_chatops_channels import _Chat, chat
from tests.test_ui_approvals import (
    _HX_HEADERS,
    _RESOLVE_OPERATOR,
    _TENANT_A,
    _TENANT_B,
    _authenticated_client,
    _bff_env,
    _csrf_token,
    _operator,
    _seed_session_sync,
    _seed_tenant,
)

__all__ = ["_bff_env", "chat", "console_app_guard"]

_PAGE = "/ui/approvals/notifications"
_GET_CLIENT = "meho_backplane.operations.approval_rate_limit.get_broadcast_client"

# Made-up values only.
_KEY = "MadeUpSlackKey0123456789"
_SLACK = f"https://hooks.slack.com/services/T00MADEUP/B00MADEUP/{_KEY}"
_SECRETS = (_SLACK, _KEY, _KEY[-6:], _KEY[-4:], "T00MADEUP", "B00MADEUP", "hooks.slack.com")


@pytest.fixture(autouse=True)
def _setup(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two tenants, and a clock that stands still: every test counts in one window."""
    monkeypatch.setattr(limits, "_now", lambda: 1_800_000_030)
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_tenant(_TENANT_B, "tenant-b")


def _channel(label: str = "Ops room", *, tenant: uuid.UUID = _TENANT_A, **more: Any) -> uuid.UUID:
    now = datetime.now(UTC)
    row = ApprovalChatopsChannel(
        id=uuid.uuid4(),
        tenant_id=tenant,
        label=label,
        created_by_sub="admin-1",
        created_at=now,
        updated_at=now,
        **{"provider": "slack", "enabled": True, **more},
    )
    seal_webhook_url(row, _SLACK)
    channel_id = row.id

    async def _write() -> None:
        async with get_sessionmaker()() as session, session.begin():
            session.add(row)

    asyncio.run(_write())
    return channel_id


def _admin(sub: str = "op-42", tenant: uuid.UUID = _TENANT_A) -> Operator:
    return _operator(tenant_id=tenant, sub=sub, role=TenantRole.TENANT_ADMIN)


def _send(method: str, path: str, login: Operator | None = None, **kwargs: Any) -> httpx.Response:
    """One request of *login*; a POST carries the right CSRF token unless told otherwise."""
    login = login or _admin()
    csrf = kwargs.pop("csrf", True)
    session_id = _seed_session_sync(tenant_id=login.tenant_id, operator_sub=login.sub)
    # The sign-in tells the menu the role, as it does for a real login.
    revalidation.mark_session_validated(
        session_id,
        tenant_id=login.tenant_id,
        tenant_admin=login.tenant_role is TenantRole.TENANT_ADMIN,
        reader=login.tenant_role is TenantRole.READ_ONLY,
    )
    client = _authenticated_client(session_id)
    headers = dict(_HX_HEADERS) if method == "POST" else {}
    if method == "POST" and csrf:
        token = _csrf_token(session_id)
        client.cookies.set(CSRF_COOKIE_NAME, token)
        headers[CSRF_HEADER_NAME] = token
    with patch(_RESOLVE_OPERATOR, new_callable=AsyncMock, return_value=login):
        return client.request(method, path, headers=headers, **kwargs)


def _test(channel: object, login: Operator | None = None, **kwargs: Any) -> httpx.Response:
    return _send("POST", f"{_PAGE}/{channel}/test", login, **kwargs)


def _audit() -> list[AuditLog]:
    async def _read() -> list[AuditLog]:
        async with get_sessionmaker()() as session:
            rows = await session.execute(select(AuditLog).order_by(AuditLog.occurred_at))
            return list(rows.scalars().all())

    return asyncio.run(_read())


def _deliveries() -> list[tuple[int, str]]:
    return [
        (row.status_code, row.payload["delivery"])
        for row in _audit()
        if row.payload.get("op_id") == "approval_chatops_channel.test"
    ]


def _assert_no_secret(text: str) -> None:
    assert [part for part in _SECRETS if part in text] == []


def test_the_fixed_path_is_not_read_as_a_request_id() -> None:
    """Read as a request id, the path would be a 422 (not a UUID)."""
    answer = _send("GET", _PAGE)
    assert answer.status_code == 200, answer.text
    assert "data-chat-channels-page" in answer.text
    assert "data-chat-channels-empty" in answer.text
    assert _send("GET", f"/ui/approvals/{uuid.uuid4()}").status_code == 404
    assert _send("GET", "/ui/approvals/not-an-id").status_code == 422


def test_the_page_shows_label_and_provider_only() -> None:
    _channel("Ops <b>room</b>")
    _channel("Teams room", provider="teams_workflows", enabled=False, min_risk_level="dangerous")
    _channel("Own server", provider="mattermost")
    _channel("Other tenant room", tenant=_TENANT_B)

    answer = _send("GET", _PAGE)

    assert answer.status_code == 200, answer.text
    rows = re.findall(
        r"<tr data-chat-channel=.*?<td[^>]*>(.*?)</td>\s*<td>(.*?)</td>", answer.text, re.DOTALL
    )
    assert rows == [
        ("Ops &lt;b&gt;room&lt;/b&gt;", "Slack"),
        ("Own server", "Mattermost"),
        ("Teams room", "Microsoft Teams (Workflows)"),
    ]
    assert "Other tenant room" not in answer.text
    _assert_no_secret(answer.text)


def test_the_page_reads_on_to_the_last_channel(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(notifications, "_PAGE_SIZE", 2)
    for label in ("a&b", "c d", "e"):
        _channel(label)
    first = _send("GET", _PAGE).text
    found = re.search(r'href="([^"]*)" data-chat-channels-next', first)
    assert found is not None, first
    second = _send("GET", found.group(1)).text
    assert first.count("data-chat-channel=") == 2
    assert second.count("data-chat-channel=") == 1
    assert re.search(r"<td[^>]*>e</td>", second)
    assert "data-chat-channels-next" not in second
    assert "data-chat-channels-first" in second


@pytest.mark.parametrize("cursor", ["%00", "x" * 101])
def test_a_bad_cursor_is_refused(cursor: str) -> None:
    assert _send("GET", f"{_PAGE}?cursor={cursor}").status_code == 422


@pytest.mark.parametrize(
    ("role", "kind", "error"),
    [
        (TenantRole.OPERATOR, PrincipalKind.USER, "insufficient_role"),
        (TenantRole.READ_ONLY, PrincipalKind.USER, "insufficient_role"),
        (TenantRole.TENANT_ADMIN, PrincipalKind.AGENT, "human_principal_required"),
        (TenantRole.TENANT_ADMIN, PrincipalKind.SERVICE, "human_principal_required"),
    ],
)
def test_only_a_person_who_is_tenant_admin_gets_in(
    chat: _Chat, role: TenantRole, kind: PrincipalKind, error: str
) -> None:
    channel = _channel()
    login = _admin().model_copy(update={"tenant_role": role, "principal_kind": kind})
    for answer in (_send("GET", _PAGE, login), _test(channel, login)):
        assert answer.status_code == 403
        assert error in answer.text
        assert "Ops room" not in answer.text
    assert chat.requests == []
    assert _deliveries() == []


@pytest.mark.parametrize(("role", "shown"), [("tenant_admin", True), ("operator", False)])
def test_the_approvals_page_links_to_it_for_an_admin(role: str, shown: bool) -> None:
    login = _operator(tenant_id=_TENANT_A, role=TenantRole(role))
    answer = _send("GET", "/ui/approvals", login)
    assert answer.status_code == 200
    assert (f'href="{_PAGE}"' in answer.text) is shown


def test_the_button_sends_the_fixed_text_to_the_saved_address(
    chat: _Chat, caplog: pytest.LogCaptureFixture
) -> None:
    channel = _channel(enabled=False)
    page = _send("GET", _PAGE).text
    assert f'hx-post="{_PAGE}/{channel}/test"' in page
    # What the browser sends along is never used.
    answer = _test(channel, data={"webhook_url": "https://example.com/x", "text": "made-up text"})

    assert answer.status_code == 200, answer.text
    assert 'data-channel-test="sent"' in answer.text
    [request] = chat.requests
    assert str(request.url) == _SLACK
    sent = request.content.decode()
    assert TEST_MESSAGE in sent
    assert "made-up text" not in sent

    assert _deliveries() == [(202, "started"), (200, "delivered")]
    rows = [row for row in _audit() if "delivery" in row.payload]
    assert {(row.operator_sub, row.tenant_id) for row in rows} == {("op-42", _TENANT_A)}
    assert {row.payload["channel_id"] for row in rows} == {str(channel)}
    _assert_no_secret(json.dumps([row.payload for row in rows]) + answer.text + caplog.text)


@pytest.mark.parametrize("known", [True, False])
def test_a_channel_of_another_tenant_is_not_found(chat: _Chat, known: bool) -> None:
    other = _channel(tenant=_TENANT_B) if known else uuid.uuid4()
    answer = _test(other)
    assert answer.status_code == 404
    assert chat.requests == []
    assert _deliveries() == []


def test_an_id_that_is_no_id_is_refused(chat: _Chat) -> None:
    assert _test("not-an-id").status_code == 422
    assert chat.requests == []


def test_without_the_csrf_token_nothing_is_sent(chat: _Chat) -> None:
    answer = _test(_channel(), csrf=False)
    assert answer.status_code == 403
    assert chat.requests == []
    assert _deliveries() == []


def test_a_person_sends_only_a_few_tests_in_a_minute(chat: _Chat) -> None:
    channel = _channel()
    other_tenant = _channel(tenant=_TENANT_B)
    for _ in range(limits.CHANNEL_TEST_LIMIT):
        assert _test(channel).status_code == 200
    refused = _test(channel)

    assert refused.status_code == 429
    assert limits.TOO_MANY_CHANNEL_TESTS in refused.text
    # The console script shows a 429 only with this header.
    assert refused.headers[STEP_REFUSED_HEADER] == "1"
    assert refused.headers["Retry-After"] == "30"
    assert len(chat.requests) == limits.CHANNEL_TEST_LIMIT
    [row] = [row for row in _audit() if row.path == limits.RATE_LIMITED_PATH]
    assert (row.status_code, row.payload["kind"]) == (429, "channel_test")
    assert (row.operator_sub, row.tenant_id) == ("op-42", _TENANT_A)

    # Another person, and the same person in another tenant, have their own count.
    assert _test(channel, _admin("op-43")).status_code == 200
    assert _test(other_tenant, _admin(tenant=_TENANT_B)).status_code == 200


def test_a_test_that_cannot_be_counted_is_not_sent(chat: _Chat) -> None:
    channel = _channel()
    with patch(_GET_CLIENT, lambda: BrokenValkey()):
        answer = _test(channel)
    assert answer.status_code == 503
    assert limits.CHANNEL_TEST_UNAVAILABLE in answer.text
    assert answer.headers[STEP_REFUSED_HEADER] == "1"
    assert chat.requests == []


@pytest.mark.parametrize(
    ("address", "status", "audited"),
    [("8.8.8.8", 500, (502, "failed")), ("169.254.169.254", 200, (422, "refused"))],
)
def test_a_failed_test_never_looks_like_a_success(
    chat: _Chat, address: str, status: int, audited: tuple[int, str]
) -> None:
    channel = _channel()
    chat.address, chat.status = address, status
    answer = _test(channel)
    assert answer.status_code == 200  # The browser shows no other error answer.
    assert 'data-channel-test="failed"' in answer.text
    assert 'data-channel-test="sent"' not in answer.text
    assert "made-up answer" not in answer.text
    assert address not in answer.text
    assert _deliveries() == [(202, "started"), audited]
    _assert_no_secret(answer.text)


def test_a_saved_address_that_does_not_open_is_not_tested(
    chat: _Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _broken(_row: Any) -> Any:
        raise rest.StoredAddressError("The stored webhook address cannot be read. Save it again.")

    channel = _channel()
    monkeypatch.setattr(rest, "open_webhook_url", _broken)
    answer = _test(channel)
    assert answer.status_code == 503
    assert "Save it again." in answer.text
    assert answer.headers[STEP_REFUSED_HEADER] == "1"
    assert chat.requests == []


def test_without_an_audit_row_nothing_is_sent(chat: _Chat, monkeypatch: pytest.MonkeyPatch) -> None:
    async def _no_row(*_: Any, **__: Any) -> None:
        raise RuntimeError("the audit table is away")

    channel = _channel()
    monkeypatch.setattr(rest, "commit_with_request_audit_row", _no_row)
    with pytest.raises(RuntimeError):
        _test(channel)
    assert chat.requests == []
