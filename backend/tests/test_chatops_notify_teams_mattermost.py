# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The notice "An approval waits" to Teams Workflows and Mattermost.

The message forms are compared whole, so a new field fails the test. The
database, the audit rows, the install settings and the address check are
real. Only the DNS answer and the connection are faked, by the fixtures of
``test_chatops_notify.py``.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import httpx
import pytest

from meho_backplane.chatops.channels import TEST_MESSAGE, payload_for_test
from meho_backplane.chatops.webhooks import WebhookProvider
from meho_backplane.chatops_notify import dispatcher
from meho_backplane.chatops_notify.dispatcher import wait_for_sends_for_testing
from meho_backplane.chatops_notify.mattermost import mattermost_payload
from meho_backplane.settings import get_settings

from .test_chatops_notify import (
    _KEY,
    _OTHER_TENANT,
    _PAGE,
    _SECRET,
    _TENANT,
    _audit,
    _channel,
    _request,
    _results,
    _Slack,
    _step,
    _text,
    _url,
    chat_notices_off,  # noqa: F401 - replaces the fixture of conftest.py
    slack,  # noqa: F401 - an autouse fixture, read through ``chat``
)

# Made-up values only.
_TEAMS_KEY = "madeUpTeamsSignature_0123456789-abcdefghijk"
_MM_KEY = "madeupmattermostkey0123456"
_TEAMS_HOST = "default0123456789abcdef.d1.environment.api.powerplatform.com"
_TEAMS = (
    f"https://{_TEAMS_HOST}/powerautomate/automations/direct/workflows/{'0a' * 16}"
    "/triggers/manual/paths/invoke?api-version=1&sp=%2Ftriggers%2Fmanual%2Frun&sv=1.0"
    f"&sig={_TEAMS_KEY}"
)
_MM_HOST = "chat.example.com"
_MM = f"https://{_MM_HOST}:8443/hooks/{_MM_KEY}"
_RETIRED_HOST = "made-up.webhook.office.com"
_PRIVATE = "10.20.30.40"

_PRODUCTS = pytest.mark.parametrize(
    ("provider", "url"), [("teams_workflows", _TEAMS), ("mattermost", _MM)]
)


def _card(text: str) -> dict[str, Any]:
    return {
        "type": "message",
        "attachments": [
            {
                "contentType": "application/vnd.microsoft.card.adaptive",
                "contentUrl": None,
                "content": {
                    "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
                    "type": "AdaptiveCard",
                    "version": "1.2",
                    "body": [{"type": "TextBlock", "text": text, "wrap": True}],
                    "actions": [
                        {
                            "type": "Action.OpenUrl",
                            "title": "Open the approvals page",
                            "url": _PAGE,
                        }
                    ],
                },
            }
        ],
    }


_NOTICES = {
    "teams_workflows": _card("An approval waits"),
    "mattermost": {"text": f"An approval waits: [Open the approvals page]({_PAGE})"},
}


@pytest.fixture
def chat(request: pytest.FixtureRequest) -> _Slack:
    """The faked DNS answer and chat service."""
    service: _Slack = request.getfixturevalue("slack")
    return service


@pytest.fixture(autouse=True)
def install(chat: _Slack, monkeypatch: pytest.MonkeyPatch) -> None:
    """The install opens the hosts and one private range, for the first tenant only."""
    hosts = (_TEAMS_HOST, f"{_MM_HOST}:8443", _RETIRED_HOST)
    monkeypatch.setenv("APPROVAL_CHATOPS_HOSTS", ",".join(f"{_TENANT}={host}" for host in hosts))
    monkeypatch.setenv("APPROVAL_CHATOPS_PRIVATE_RANGES", f"{_TENANT}=10.0.0.0/8")
    monkeypatch.setenv("MEHO_TARGET_SSRF_PROTECTED_RANGES", "10.42.0.0/16")
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.43.0.1")
    get_settings.cache_clear()


async def _reasons() -> list[tuple[int, Any, Any]]:
    return [
        (row.status_code, row.payload["delivery"], row.payload["delivery_reason"])
        for row in await _audit()
    ]


# --- what the notice says ---------------------------------------------------


@_PRODUCTS
async def test_the_notice_has_only_the_words_and_the_link(
    chat: _Slack,
    provider: str,
    url: str,
    capfd: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    await _channel(provider=provider, url=url)
    await _step(await _request())
    await wait_for_sends_for_testing()

    [sent] = chat.requests
    assert (sent.method, str(sent.url)) == ("POST", url)
    assert sent.headers["content-type"] == "application/json"
    assert json.loads(sent.content) == _NOTICES[provider]
    assert await _results() == [(202, "started"), (200, "delivered")]
    text = _text(capfd, caplog) + json.dumps([row.payload for row in await _audit()])
    for secret in (_SECRET, _TEAMS_KEY, _MM_KEY):
        assert secret not in text


def test_the_teams_test_message_has_the_same_form() -> None:
    assert payload_for_test("teams_workflows", _PAGE) == _card(TEST_MESSAGE)


def test_the_link_cannot_end_the_mattermost_link_early() -> None:
    payload = mattermost_payload("https://meho.example.com/a) @all [b](c<d>\\e")
    assert payload == {
        "text": "An approval waits: [Open the approvals page]"
        "(https://meho.example.com/a%29%20@all%20[b]%28c%3Cd%3E%5Ce)"
    }


def test_every_product_that_can_be_saved_has_a_notice() -> None:
    assert set(dispatcher._PAYLOADS) == set(WebhookProvider)


async def test_each_product_gets_its_own_form_of_one_request(chat: _Slack) -> None:
    await _channel()
    await _channel(provider="teams_workflows", url=_TEAMS, label="Teams")
    await _channel(provider="mattermost", url=_MM, label="Mattermost")
    await _step(await _request())
    await wait_for_sends_for_testing()

    sent = {str(request.url): json.loads(request.content) for request in chat.requests}
    assert len(chat.requests) == 3
    assert "blocks" in sent.pop(_url(_KEY))
    assert sent == {_TEAMS: _NOTICES["teams_workflows"], _MM: _NOTICES["mattermost"]}


async def test_a_product_with_no_notice_gets_nothing(
    chat: _Slack, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delitem(dispatcher._PAYLOADS, "teams_workflows")
    await _channel(provider="teams_workflows", url=_TEAMS)
    await _step(await _request())
    await wait_for_sends_for_testing()
    assert chat.requests == []
    assert await _audit() == []


# --- where the notice goes --------------------------------------------------


@pytest.mark.parametrize("provider", ["teams_workflows", "mattermost"])
async def test_a_saved_office_365_connector_address_is_refused(
    chat: _Slack,
    provider: str,
    capfd: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Also when the install lists the host."""
    await _channel(provider=provider, url=f"https://{_RETIRED_HOST}/webhookb2/{_KEY}")
    await _step(await _request())
    await wait_for_sends_for_testing()
    assert chat.requests == []
    assert await _reasons() == [
        (202, "started", None),
        (422, "refused", "retired_teams_address"),
    ]
    text = _text(capfd, caplog) + json.dumps([row.payload for row in await _audit()])
    assert _KEY not in text


async def test_an_opened_private_range_admits_mattermost(chat: _Slack) -> None:
    chat.address = _PRIVATE
    await _channel(provider="mattermost", url=_MM)
    await _step(await _request())
    await wait_for_sends_for_testing()
    assert chat.urls == [_MM]
    assert await _results() == [(202, "started"), (200, "delivered")]


async def test_a_private_address_is_refused_for_teams(chat: _Slack) -> None:
    chat.address = _PRIVATE
    await _channel(provider="teams_workflows", url=_TEAMS)
    await _step(await _request())
    await wait_for_sends_for_testing()
    assert chat.requests == []
    assert (await _reasons())[1] == (422, "refused", "private_address")


@pytest.mark.parametrize(
    "address",
    ["127.0.0.1", "::1", "169.254.169.254", "fd00:ec2::254", "10.42.0.7", "10.43.0.1"],
    ids=["loopback", "loopback-v6", "metadata", "metadata-v6", "cluster", "api-server"],
)
async def test_an_opened_range_never_admits_a_protected_address(
    chat: _Slack, address: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    ranges = f"{_TENANT}=10.0.0.0/8,{_TENANT}=fc00::/7"
    monkeypatch.setenv("APPROVAL_CHATOPS_PRIVATE_RANGES", ranges)
    get_settings.cache_clear()
    chat.address = address
    await _channel(provider="mattermost", url=_MM)
    await _step(await _request())
    await wait_for_sends_for_testing()
    assert chat.requests == []
    assert (await _reasons())[1] == (422, "refused", "protected_address")


@pytest.mark.parametrize("opened", ["nothing", "host"])
async def test_what_the_install_opens_for_one_tenant_is_closed_for_another(
    chat: _Slack, opened: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    if opened == "host":
        hosts = f"{_TENANT}={_MM_HOST}:8443,{_OTHER_TENANT}={_MM_HOST}:8443"
        monkeypatch.setenv("APPROVAL_CHATOPS_HOSTS", hosts)
        get_settings.cache_clear()
    chat.address = _PRIVATE
    await _channel(provider="mattermost", url=_MM)
    await _channel(provider="mattermost", url=_MM, tenant_id=_OTHER_TENANT)

    await _step(await _request(tenant_id=_OTHER_TENANT))
    await wait_for_sends_for_testing()
    assert chat.requests == []
    reason = "private_address" if opened == "host" else "host_not_approved"
    assert (await _reasons())[1] == (422, "refused", reason)
    assert {row.tenant_id for row in await _audit()} == {_OTHER_TENANT}

    await _step(await _request())
    await wait_for_sends_for_testing()
    assert chat.urls == [_MM]


# --- a send that fails ------------------------------------------------------


@_PRODUCTS
@pytest.mark.parametrize("fault", ["status", "connection", "broken", "unreadable"])
async def test_a_failed_send_leaks_nothing(
    chat: _Slack,
    provider: str,
    url: str,
    fault: str,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    await _channel(provider=provider, url=url)

    async def _no_connection() -> None:
        raise httpx.ConnectError(f"{_SECRET} {url}")

    async def _broken() -> None:
        raise RuntimeError(f"{_SECRET} {url}")

    if fault == "status":
        chat.status = 500
    elif fault == "connection":
        chat.before = _no_connection
    elif fault == "broken":
        chat.before = _broken
    else:
        # The same row, but its address was sealed for another channel.
        monkeypatch.setattr("meho_backplane.chatops.channels._bound", lambda _: {"id": "other"})
    await _step(await _request(), audit_id=uuid.uuid4())
    await wait_for_sends_for_testing()

    text = _text(capfd, caplog) + json.dumps([row.payload for row in await _audit()])
    for secret in (_SECRET, _TEAMS_KEY, _MM_KEY):
        assert secret not in text
    results = await _results()
    assert (200, "delivered") not in results
    if fault == "broken":
        assert "chatops_notice_failed" in text
    else:
        failed = (503, "not_sent") if fault == "unreadable" else (502, "failed")
        assert results == [(202, "started"), failed]
