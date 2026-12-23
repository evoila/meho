# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""REST tests for ``/api/v1/approvals/chatops-channels``.

The routes run for real, with the database, the audit rows and the address
check. Only two things are faked: the DNS answers, and the connection to the
chat service, which first asks the real address check like the real one.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import uuid
from collections.abc import Callable, Iterator
from typing import Any

import httpx
import pytest
import respx
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import select, update

from meho_backplane.api.v1 import approval_chatops_channels as routes
from meho_backplane.auth.jwt import clear_jwks_cache
from meho_backplane.chatops import webhooks
from meho_backplane.chatops.channels import TEST_MESSAGE, webhook_rules
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import ApprovalChatopsChannel, AuditLog
from meho_backplane.main import app
from meho_backplane.operations import approval_rate_limit as limits
from meho_backplane.settings import get_settings

from ._oidc_jwt_helpers import AUDIENCE, ISSUER, make_rsa_keypair, mint_token, public_jwks
from ._oidc_jwt_helpers import mock_discovery_and_jwks as mock_jwks

_BASE = "/api/v1/approvals/chatops-channels"
_TENANT_A = uuid.UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
_TENANT_B = uuid.UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")

# Made-up values only.
_KEY = "MadeUpSlackKey0123456789"
_NEW_KEY = "MadeUpRotatedKey987654321"
_MM_KEY = "madeupmattermostkey0123456"
_SLACK = f"https://hooks.slack.com/services/T00MADEUP/B00MADEUP/{_KEY}"
_SLACK_NEW = f"https://hooks.slack.com/services/T00MADEUP/B00MADEUP/{_NEW_KEY}"
_MM = f"https://chat.example.com:8443/hooks/{_MM_KEY}"
_TEAMS_HOST = "default0123456789abcdef.d1.environment.api.powerplatform.com"
_TEAMS_KEY = "madeUpTeamsSignature_0123456789-abcdefghijk"
_TEAMS = (
    f"https://{_TEAMS_HOST}/powerautomate/automations/direct/workflows/{'0a' * 16}"
    "/triggers/manual/paths/invoke?api-version=1&sp=%2Ftriggers%2Fmanual%2Frun&sv=1.0"
    f"&sig={_TEAMS_KEY}"
)
#: The keys, their last characters, and the rest of the addresses.
_SECRETS = (
    *(part for key in (_KEY, _NEW_KEY, _MM_KEY, _TEAMS_KEY) for part in (key, key[-6:])),
    "T00MADEUP",
    "hooks.slack.com/services",
    "chat.example.com",
)
_BODY = {"label": "Ops room", "provider": "slack", "webhook_url": _SLACK}
_SHOWN = {"id", "label", "provider", "enabled", "min_risk_level", "created_at", "updated_at"}

type _Call = Callable[..., httpx.Response]


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", ISSUER)
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", AUDIENCE)
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    monkeypatch.setenv("BACKPLANE_URL", "https://meho.example.com/")
    monkeypatch.setenv(
        "APPROVAL_CHATOPS_HOSTS",
        f"{_TENANT_A}=chat.example.com:8443, {_TENANT_A}={_TEAMS_HOST}",
    )
    get_settings.cache_clear()
    clear_jwks_cache()
    yield
    get_settings.cache_clear()
    clear_jwks_cache()


class _Chat:
    """The DNS answer and the chat service."""

    def __init__(self) -> None:
        self.address = "8.8.8.8"
        self.status = 200
        self.requests: list[httpx.Request] = []

    def lookup(self, _host: str, _port: int) -> list[Any]:
        return [ipaddress.ip_address(self.address)]

    def transport(self, resolver: Callable[[str, int], Any]) -> httpx.MockTransport:
        def _answer(request: httpx.Request) -> httpx.Response:
            resolver(request.url.host, request.url.port or 443)
            self.requests.append(request)
            return httpx.Response(self.status, text="made-up answer")

        return httpx.MockTransport(_answer)


@pytest.fixture
def chat(monkeypatch: pytest.MonkeyPatch) -> _Chat:
    chat = _Chat()
    monkeypatch.setattr(webhooks, "_lookup", chat.lookup)
    monkeypatch.setattr(webhooks, "build_port_pinned_async_transport", chat.transport)
    return chat


@pytest.fixture
def call(chat: _Chat) -> Iterator[_Call]:
    """Send one request as a login; the default is a tenant admin of tenant A."""
    key = make_rsa_keypair("kid-chatops")

    def _call(
        method: str,
        path: str = "",
        body: Any = None,
        *,
        tenant: uuid.UUID = _TENANT_A,
        role: str = "tenant_admin",
        kind: str | None = None,
    ) -> httpx.Response:
        token = mint_token(
            key, sub="admin-1", tenant_id=str(tenant), tenant_role=role, principal_kind=kind
        )
        return client.request(
            method, _BASE + path, json=body, headers={"Authorization": f"Bearer {token}"}
        )

    with respx.mock(assert_all_called=False) as router:
        mock_jwks(router, public_jwks(key))
        client = TestClient(app, raise_server_exceptions=False)
        yield _call


def _rows(model: Any) -> list[Any]:
    async def _read() -> list[Any]:
        async with get_sessionmaker()() as session:
            return list((await session.execute(select(model))).scalars().all())

    return asyncio.run(_read())


def _audit() -> list[tuple[str, int, dict[str, Any]]]:
    rows = sorted(_rows(AuditLog), key=lambda row: row.occurred_at)
    return [
        (row.payload["op_id"], row.status_code, row.payload)
        for row in rows
        if str(row.payload.get("op_id", "")).startswith("approval_chatops_channel.")
    ]


def _set_columns(**values: Any) -> None:
    async def _write() -> None:
        async with get_sessionmaker()() as session:
            await session.execute(update(ApprovalChatopsChannel).values(**values))
            await session.commit()

    asyncio.run(_write())


def _assert_no_secret(text: str) -> None:
    assert [part for part in _SECRETS if part in text] == []


def _create(call: _Call, **fields: Any) -> str:
    answer = call("POST", body={**_BODY, **fields})
    assert answer.status_code == 201, answer.text
    return str(answer.json()["id"])


_ROUTES = pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("GET", "", None),
        ("POST", "", _BODY),
        ("GET", "/{id}", None),
        ("PATCH", "/{id}", {"enabled": False}),
        ("DELETE", "/{id}", None),
        ("POST", "/{id}/test", None),
    ],
)


# A runner token is refused before the route (401), so it is not in this list.
@_ROUTES
@pytest.mark.parametrize(
    ("role", "kind", "error"),
    [
        ("tenant_admin", "agent", "human_principal_required"),
        ("tenant_admin", "service", "human_principal_required"),
        ("operator", None, "insufficient_role"),
        ("read_only", None, "insufficient_role"),
    ],
)
def test_only_a_person_who_is_tenant_admin_gets_in(
    call: _Call, chat: _Chat, method: str, path: str, body: Any, role: str, kind: str, error: str
) -> None:
    channel = _create(call)
    answer = call(method, path.format(id=channel), body, role=role, kind=kind)
    assert answer.status_code == 403
    assert error in answer.text
    assert [row.enabled for row in _rows(ApprovalChatopsChannel)] == [True]
    assert chat.requests == []


@_ROUTES
def test_a_second_tenant_sees_and_changes_nothing(
    call: _Call, chat: _Chat, method: str, path: str, body: Any
) -> None:
    channel = _create(call)
    answer = call(method, path.format(id=channel), body, tenant=_TENANT_B)
    if "{id}" in path:
        assert (answer.status_code, answer.json()) == (404, {"detail": "chatops_channel_not_found"})
        # The same answer as for a channel that does not exist.
        assert call(method, path.format(id=uuid.uuid4()), body).json() == answer.json()
    elif method == "GET":
        assert answer.json() == {"items": [], "next_cursor": None}
    else:
        assert answer.status_code == 201  # The label is unique per tenant only.
    [row] = [row for row in _rows(ApprovalChatopsChannel) if row.tenant_id == _TENANT_A]
    assert (str(row.id), row.enabled) == (channel, True)
    assert chat.requests == []


def test_the_fixed_path_is_never_read_as_a_request_id(call: _Call) -> None:
    """Read as a request id, the path would be a 422 (not a UUID)."""
    answer = call("GET")
    assert (answer.status_code, answer.json()) == (200, {"items": [], "next_cursor": None})
    # The request routes next to it still answer.
    other = call("GET", f"/../{uuid.uuid4()}")
    assert other.status_code == 404
    assert "chatops" not in other.text


def test_add_change_and_delete_never_show_the_address(
    call: _Call, caplog: pytest.LogCaptureFixture, capfd: pytest.CaptureFixture[str]
) -> None:
    texts = []
    created = call("POST", body={**_BODY, "min_risk_level": "dangerous"})
    channel = created.json()["id"]
    assert created.status_code == 201
    assert set(created.json()) == _SHOWN
    before = _rows(ApprovalChatopsChannel)[0].webhook_ciphertext

    changed = call(
        "PATCH",
        f"/{channel}",
        {"label": "Night shift", "webhook_url": _SLACK_NEW, "min_risk_level": None},
    )
    shown = call("GET", f"/{channel}")
    listed = call("GET")
    assert shown.json() == listed.json()["items"][0]
    assert set(shown.json()) == set(changed.json()) == _SHOWN
    assert (shown.json()["label"], shown.json()["provider"]) == ("Night shift", "slack")
    assert shown.json()["min_risk_level"] is None

    [row] = _rows(ApprovalChatopsChannel)
    assert row.webhook_ciphertext != before
    texts += [before.decode(), row.webhook_ciphertext.decode()]
    assert call("DELETE", f"/{channel}").status_code == 204
    assert call("DELETE", f"/{channel}").status_code == 404
    assert _rows(ApprovalChatopsChannel) == []

    audit_rows = _audit()
    changes = [(op, code) for op, code, _ in audit_rows if op.split(".")[1] not in ("list", "show")]
    assert changes[:3] == [
        ("approval_chatops_channel.create", 201),
        ("approval_chatops_channel.update", 200),
        ("approval_chatops_channel.delete", 204),
    ]
    assert audit_rows[1][2]["changed_fields"] == "label, min_risk_level, webhook_url"
    texts += [created.text, changed.text, shown.text, listed.text, json.dumps(audit_rows)]
    _assert_no_secret("\n".join([*texts, caplog.text, *capfd.readouterr()]))


def test_the_list_pages_to_the_end(call: _Call) -> None:
    for label in ("c", "a", "b"):
        _create(call, label=label)
    first = call("GET", "?limit=2").json()
    second = call("GET", f"?limit=2&cursor={first['next_cursor']}").json()
    assert [item["label"] for item in first["items"] + second["items"]] == ["a", "b", "c"]
    assert second["next_cursor"] is None


@pytest.mark.parametrize(
    "bad",
    [
        {"label": ""},
        {"label": "   "},
        {"label": None},
        {"label": "x" * 101},
        {"label": "two\nlines"},
        {"label": _SLACK},
        {"label": f"room /hooks/{_MM_KEY}"},
        {"provider": "generic"},
        {"provider": "teams"},
        {"provider": None},
        {"webhook_url": ""},
        {"webhook_url": None},
        {"webhook_url": 7},
        {"webhook_url": [_SLACK]},
        {"webhook_url": _SLACK + "x" * 2048},
        {"enabled": "yes"},
        {"min_risk_level": "high"},
        {"url": _SLACK},
        {"tenant_id": str(_TENANT_B)},
    ],
)
def test_a_bad_field_is_refused_and_not_repeated(call: _Call, bad: dict[str, Any]) -> None:
    answer = call("POST", body={**_BODY, **bad})
    assert answer.status_code == 422
    _assert_no_secret(answer.text)
    assert _rows(ApprovalChatopsChannel) == []


@pytest.mark.parametrize(
    "bad",
    [
        {},
        {"label": None},
        {"webhook_url": None},
        {"enabled": None},
        {"provider": "mattermost"},
        {"webhook_url": _MM},
    ],
)
def test_a_bad_change_changes_nothing(call: _Call, bad: dict[str, Any]) -> None:
    channel = _create(call)
    before = _rows(ApprovalChatopsChannel)[0].webhook_ciphertext
    answer = call("PATCH", f"/{channel}", bad)
    assert answer.status_code == 422
    _assert_no_secret(answer.text)
    [row] = _rows(ApprovalChatopsChannel)
    assert (row.label, row.provider, row.enabled) == ("Ops room", "slack", True)
    assert row.webhook_ciphertext == before


@pytest.mark.parametrize("address", ["127.0.0.1", "169.254.169.254", "10.0.0.5"])
def test_an_address_inside_is_refused_at_save_and_edit(
    call: _Call, chat: _Chat, address: str
) -> None:
    channel = _create(call)
    chat.address = address
    for answer in (
        call("POST", body={**_BODY, "label": "second"}),
        call("PATCH", f"/{channel}", {"webhook_url": _SLACK_NEW}),
    ):
        assert answer.status_code == 422
        assert answer.json()["detail"]["error"] == "webhook_refused"
        assert answer.json()["detail"]["reason"] in ("protected_address", "private_address")
        _assert_no_secret(answer.text)
        assert address not in answer.text
    assert len(_rows(ApprovalChatopsChannel)) == 1


def test_a_label_is_used_once_in_a_tenant(call: _Call) -> None:
    _create(call)
    second = _create(call, label="Second")
    for answer in (call("POST", body=_BODY), call("PATCH", f"/{second}", {"label": "Ops room"})):
        assert answer.status_code == 409
        assert answer.json()["detail"]["error"] == "label_in_use"
        _assert_no_secret(answer.text)


def test_without_the_encryption_key_nothing_is_stored(
    call: _Call, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("APPROVAL_HANDOFF_ENCRYPTION_KEY", "")
    get_settings.cache_clear()
    answer = call("POST", body=_BODY)
    assert answer.status_code == 503
    assert answer.json()["detail"]["error"] == "encryption_key_missing"
    assert _rows(ApprovalChatopsChannel) == []


def test_the_install_opens_hosts_and_ranges_for_one_tenant(
    call: _Call, chat: _Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = {"label": "Own server", "provider": "mattermost", "webhook_url": _MM}
    assert call("POST", body=body).status_code == 201
    other = call("POST", body=body, tenant=_TENANT_B)
    assert other.json()["detail"]["reason"] == "host_not_approved"

    chat.address = "10.20.30.40"
    monkeypatch.setenv("MEHO_TARGET_SSRF_PROTECTED_RANGES", "10.42.0.0/16")
    monkeypatch.setenv("APPROVAL_CHATOPS_HOSTS", f"{_TENANT_A}=chat.example.com:8443")
    monkeypatch.setenv("APPROVAL_CHATOPS_PRIVATE_RANGES", f"{_TENANT_B}=10.20.0.0/16")
    get_settings.cache_clear()
    refused = call("POST", body={**body, "label": "second"})
    assert refused.json()["detail"]["reason"] == "private_address"
    monkeypatch.setenv("APPROVAL_CHATOPS_PRIVATE_RANGES", f"{_TENANT_A}=10.20.0.0/16")
    get_settings.cache_clear()
    assert call("POST", body={**body, "label": "second"}).status_code == 201


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("APPROVAL_CHATOPS_HOSTS", "chat.example.com"),
        ("APPROVAL_CHATOPS_HOSTS", "not-a-uuid=chat.example.com"),
        ("APPROVAL_CHATOPS_HOSTS", f"{_TENANT_A}="),
        ("APPROVAL_CHATOPS_HOSTS", f"{_TENANT_A}=chat.example.com:https"),
        ("APPROVAL_CHATOPS_HOSTS", f"{_TENANT_A}=chat.example.com:"),
        ("APPROVAL_CHATOPS_PRIVATE_RANGES", f"{_TENANT_A}=10.20.0.0/99"),
        ("APPROVAL_CHATOPS_PRIVATE_RANGES", "10.20.0.0/16"),
    ],
)
def test_a_malformed_install_setting_stops_the_start(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    with pytest.raises((ValueError, ValidationError)):
        get_settings()


def test_with_no_install_setting_only_slack_is_open(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("APPROVAL_CHATOPS_HOSTS")
    get_settings.cache_clear()
    rules = webhook_rules(_TENANT_A)
    assert rules.approved_hosts == {("hooks.slack.com", 443)}
    assert rules.private_ranges == ()


@pytest.mark.parametrize(
    ("provider", "url"),
    [("slack", _SLACK), ("mattermost", _MM), ("teams_workflows", _TEAMS)],
)
def test_a_test_sends_the_fixed_text_to_the_saved_address(
    call: _Call, chat: _Chat, provider: str, url: str, caplog: pytest.LogCaptureFixture
) -> None:
    # A channel that is off can be tested before it is turned on.
    channel = _create(call, provider=provider, webhook_url=url, enabled=False)
    # What the caller sends is never used.
    answer = call("POST", f"/{channel}/test", {"webhook_url": _SLACK_NEW, "text": "made-up text"})
    assert (answer.status_code, answer.json()) == (200, {"channel_id": channel, "delivered": True})
    [request] = chat.requests
    assert str(request.url) == url
    sent = request.content.decode()
    assert TEST_MESSAGE in sent
    assert "https://meho.example.com/ui/approvals" in sent
    assert "made-up text" not in sent
    for private in (str(_TENANT_A), channel, "admin-1", "Ops room"):
        assert private not in sent

    tests = [row for row in _audit() if row[0].endswith(".test")]
    assert [(code, payload["delivery"]) for _, code, payload in tests] == [
        (202, "started"),
        (200, "delivered"),
    ]
    assert {payload["channel_id"] for *_, payload in tests} == {channel}
    _assert_no_secret(json.dumps(tests) + answer.text + caplog.text)


def test_a_saved_address_that_moved_inside_gets_no_test(call: _Call, chat: _Chat) -> None:
    channel = _create(call)
    chat.address = "169.254.169.254"
    answer = call("POST", f"/{channel}/test")
    assert answer.status_code == 422
    assert answer.json()["detail"]["reason"] == "protected_address"
    assert chat.requests == []
    _, code, payload = _audit()[-1]
    assert (code, payload["delivery"], payload["delivery_reason"]) == (
        422,
        "refused",
        "protected_address",
    )
    _assert_no_secret(answer.text + json.dumps(payload))


@pytest.mark.parametrize(("status", "code"), [(500, 502), (404, 502), (302, 422)])
def test_an_answer_that_is_not_2xx_is_never_a_success(
    call: _Call, chat: _Chat, status: int, code: int
) -> None:
    channel = _create(call)
    chat.status = status
    answer = call("POST", f"/{channel}/test")
    assert answer.status_code == code
    assert "made-up answer" not in answer.text
    assert _audit()[-1][1] == code
    assert _audit()[-1][2]["delivery"] != "delivered"


@pytest.mark.parametrize("change", ["other_row", "other_provider", "broken", "other_key"])
def test_a_stored_address_opens_only_for_its_own_row(
    call: _Call, chat: _Chat, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    channel = _create(call)
    if change == "other_row":
        other = call("POST", body={**_BODY, "webhook_url": _SLACK_NEW}, tenant=_TENANT_B)
        foreign = next(r for r in _rows(ApprovalChatopsChannel) if str(r.id) == other.json()["id"])
        _set_columns(webhook_ciphertext=foreign.webhook_ciphertext)
    elif change == "other_provider":
        _set_columns(provider="mattermost")
    elif change == "broken":
        _set_columns(webhook_ciphertext=b"made-up")
    else:
        monkeypatch.setenv("APPROVAL_HANDOFF_ENCRYPTION_KEY", "")
        get_settings.cache_clear()
    answer = call("POST", f"/{channel}/test")
    assert answer.status_code == 503
    assert answer.json()["detail"]["error"] == "stored_address_unreadable"
    assert chat.requests == []
    assert _audit()[-1][2]["delivery"] == "not_sent"


def test_without_the_address_of_meho_no_test_is_sent(
    call: _Call, chat: _Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    channel = _create(call)
    monkeypatch.setenv("BACKPLANE_URL", "")
    get_settings.cache_clear()
    answer = call("POST", f"/{channel}/test")
    assert answer.status_code == 503
    assert answer.json()["detail"]["error"] == "backplane_url_missing"
    assert chat.requests == []


def test_when_the_audit_row_cannot_be_written_nothing_happens(
    call: _Call, chat: _Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    channel = _create(call)

    async def _no_row(*_: Any, **__: Any) -> None:
        raise RuntimeError("the audit table is away")

    monkeypatch.setattr(routes, "commit_with_request_audit_row", _no_row)
    assert call("POST", f"/{channel}/test").status_code == 500
    assert call("PATCH", f"/{channel}", {"enabled": False}).status_code == 500
    assert call("DELETE", f"/{channel}").status_code == 500
    assert call("POST", body={**_BODY, "label": "second"}).status_code == 500
    assert chat.requests == []
    assert [row.enabled for row in _rows(ApprovalChatopsChannel)] == [True]


def test_a_test_keeps_its_audit_rows_when_routine_rows_are_off(
    call: _Call, chat: _Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With request counting on, a refused test still has its own rows."""
    channel = _create(call)
    monkeypatch.setenv("REQUEST_USAGE_RETENTION_DAYS", "30")
    get_settings.cache_clear()
    chat.address = "127.0.0.1"
    assert call("POST", f"/{channel}/test").status_code == 422
    deliveries = [payload.get("delivery") for *_, payload in _audit()]
    assert deliveries[-2:] == ["started", "refused"]


def test_a_person_over_the_limit_sends_no_test(
    call: _Call, chat: _Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(limits, "_now", lambda: 1_800_000_030)
    channel = _create(call)
    for _ in range(limits.CHANNEL_TEST_LIMIT):
        assert call("POST", f"/{channel}/test").status_code == 200
    answer = call("POST", f"/{channel}/test")
    assert (answer.status_code, answer.json()) == (429, {"detail": limits.TOO_MANY_CHANNEL_TESTS})
    assert answer.headers["Retry-After"] == "30"
    assert len(chat.requests) == limits.CHANNEL_TEST_LIMIT
