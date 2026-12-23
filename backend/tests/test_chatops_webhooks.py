# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The address check of chat webhooks: every doubt is a refusal.

The sends run real TLS handshakes against a local server. Only two things
are faked: the DNS answers, and the last step of the connection, which
dials the local server in place of the checked address and records it.
"""

from __future__ import annotations

import asyncio
import datetime as _dt
import ipaddress
import json
import logging
import socket
import ssl
import traceback
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpcore
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from pydantic import BaseModel, ValidationError, field_validator

from meho_backplane.chatops import webhooks
from meho_backplane.chatops.webhooks import (
    WebhookRefusedError,
    WebhookRules,
    WebhookSendError,
    check_webhook,
    parse_webhook_url,
    send_webhook,
)
from meho_backplane.input_refusal import refusal_text
from meho_backplane.logging import configure_logging

# Made-up values only.
_SLACK_KEY = "MadeUpSlackKey0123456789"
_TEAMS_KEY = "madeUpTeamsSignature_0123456789-abcdefghijk"
_MM_KEY = "madeupmattermostkey0123456"
_KEYS = (_SLACK_KEY, _TEAMS_KEY, _MM_KEY)
_TEAMS_HOST = "default0123456789abcdef.d1.environment.api.powerplatform.com"
_MM_HOST = "chat.example.com"

_SLACK = f"https://hooks.slack.com/services/T00MADEUP/B00MADEUP/{_SLACK_KEY}"
_TEAMS = (
    f"https://{_TEAMS_HOST}:443/powerautomate/automations/direct/cu/20/workflows/{'0a' * 16}"
    "/triggers/manual/paths/invoke?api-version=1&sp=%2Ftriggers%2Fmanual%2Frun&sv=1.0"
    f"&sig={_TEAMS_KEY}"
)
_MM = f"https://{_MM_HOST}:8443/hooks/{_MM_KEY}"

_PUBLIC = "8.8.8.8"
_PUBLIC_2 = "2001:4860:4860::8888"
_PRIVATE = "10.20.30.40"
_RANGES_ENV = "MEHO_TARGET_SSRF_PROTECTED_RANGES"

_RULES = WebhookRules(
    approved_hosts=frozenset(
        {("hooks.slack.com", 443), (_TEAMS_HOST, 443), (_MM_HOST, 8443)},
    )
)
_PRIVATE_RULES = WebhookRules(
    approved_hosts=_RULES.approved_hosts,
    private_ranges=(ipaddress.ip_network("10.20.0.0/16"),),
)

_PRODUCTS = pytest.mark.parametrize(
    ("provider", "url"),
    [("slack", _SLACK), ("teams_workflows", _TEAMS), ("mattermost", _MM)],
    ids=["slack", "teams_workflows", "mattermost"],
)


async def _send(provider: str, url: str, rules: WebhookRules) -> object:
    return await send_webhook(provider, url, rules, {"text": "An approval waits"})


_Use = Callable[[str, str, WebhookRules], Awaitable[object]]

#: The four moments an address is used, and what each of them calls.
_USES = pytest.mark.parametrize(
    "use",
    [check_webhook, check_webhook, _send, _send],
    ids=["save", "edit", "test", "send"],
)


class _Dns:
    """The DNS answers of the test. A name with no entry does not resolve."""

    def __init__(self) -> None:
        self.answers: dict[str, list[str]] = {}
        self.asked: list[tuple[str, int]] = []

    def lookup(self, host: str, port: int, **_: Any) -> list[tuple[Any, ...]]:
        self.asked.append((host, port))
        if host not in self.answers:
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
        return [(0, 0, 0, "", (address, port)) for address in self.answers[host]]


@pytest.fixture(autouse=True)
def dns(monkeypatch: pytest.MonkeyPatch) -> _Dns:
    fake = _Dns()
    monkeypatch.setattr(webhooks.socket, "getaddrinfo", fake.lookup)
    monkeypatch.delenv("KUBERNETES_SERVICE_HOST", raising=False)
    monkeypatch.setenv(_RANGES_ENV, "10.42.0.0/16,10.43.0.0/16")
    return fake


@pytest.fixture(autouse=True)
def dialed(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, int]]:
    """Every address a connection was opened to; nothing listens by default."""
    seen: list[tuple[str, int]] = []

    async def _connect(self: Any, host: str, port: int, **_: Any) -> Any:
        seen.append((host, port))
        raise httpcore.ConnectError("nothing listens in this test")

    monkeypatch.setattr(httpcore._backends.auto.AutoBackend, "connect_tcp", _connect)
    return seen


def _assert_no_key(text: str) -> None:
    for key in _KEYS:
        assert key not in text


def _refused(info: pytest.ExceptionInfo[BaseException], reason: str) -> None:
    assert isinstance(info.value, WebhookRefusedError)
    assert info.value.reason == reason
    _assert_no_key("".join(traceback.format_exception(info.value)))
    _assert_no_key(repr(info.value))


# --- the shape of the address ----------------------------------------------


@_PRODUCTS
def test_a_good_address_passes_and_repr_hides_it(provider: str, url: str) -> None:
    webhook = parse_webhook_url(provider, url)
    assert webhook.url == url
    _assert_no_key(repr(webhook))
    _assert_no_key(str(webhook))


@pytest.mark.parametrize(
    ("provider", "url"),
    [
        ("teams_workflows", _TEAMS.replace(":443", "")),
        ("teams_workflows", _TEAMS.replace("/cu/20", "")),
        ("mattermost", f"https://{_MM_HOST}/hooks/{_MM_KEY}"),
        ("mattermost", f"https://{_MM_HOST}/team/chat/hooks/{_MM_KEY}"),
    ],
)
def test_other_forms_the_products_make_pass(provider: str, url: str) -> None:
    assert parse_webhook_url(provider, url).url == url


@pytest.mark.parametrize(
    ("provider", "url"),
    [
        ("slack", ""),
        ("slack", None),
        ("slack", 7),
        ("slack", "x" * 5000),
        ("slack", _SLACK + "/" * 3000),
        ("slack", _SLACK + "\n"),
        ("slack", " " + _SLACK),
        ("slack", _SLACK.replace("https", "http")),
        ("slack", _SLACK.replace("https://", "https://user:pw@")),
        ("slack", _SLACK.replace("hooks.slack.com", "hooks.slack.com:8443")),
        ("slack", _SLACK.replace("hooks.slack.com", "hooks.slack.com.")),
        ("slack", _SLACK.replace("hooks.slack.com", "hooks.slack.com.example.com")),
        ("slack", _SLACK.replace("hooks.slack.com", "hooks.slack.com\\@example.com")),
        ("slack", _SLACK.replace("/services/", "/triggers/")),
        ("slack", _SLACK.replace("/services/", "/services/../services/")),
        ("slack", _SLACK + "?x=1"),
        ("slack", _SLACK + "#x"),
        ("slack", _MM),
        ("teams_workflows", _TEAMS.partition("?")[0]),
        ("teams_workflows", _TEAMS.replace(f"&sig={_TEAMS_KEY}", "")),
        ("teams_workflows", _TEAMS.replace(_TEAMS_KEY, "")),
        ("teams_workflows", _TEAMS + "&sig=second"),
        ("teams_workflows", _TEAMS + "&next=1"),
        ("teams_workflows", _TEAMS.replace(":443", ":444")),
        ("teams_workflows", _TEAMS.replace("powerplatform.com", "powerplatform.example.com")),
        ("teams_workflows", _TEAMS.replace("/invoke", "/invoke/more")),
        ("mattermost", f"https://{_MM_HOST}/hooks/{_MM_KEY[:-1]}"),
        ("mattermost", f"https://{_MM_HOST}/hooks/{_MM_KEY}/more"),
        ("mattermost", f"https://{_MM_HOST}/../hooks/{_MM_KEY}"),
        ("mattermost", f"https://{_MM_HOST}/api/v4/posts"),
        ("mattermost", f"https://{_MM_HOST}:0/hooks/{_MM_KEY}"),
        ("mattermost", f"https://{_MM_HOST}:70000/hooks/{_MM_KEY}"),
        ("mattermost", f"https://10.20.30.40/hooks/{_MM_KEY}"),
        ("mattermost", f"https://0x7f.1/hooks/{_MM_KEY}"),
        ("mattermost", f"https://2130706433/hooks/{_MM_KEY}"),
        ("mattermost", f"https://[::1]/hooks/{_MM_KEY}"),
        ("mattermost", f"https://localhost/hooks/{_MM_KEY}"),
        ("mattermost", f"https://chat.meho.svc/hooks/{_MM_KEY}"),
        ("mattermost", f"https://chat.meho.svc.cluster.local/hooks/{_MM_KEY}"),
        ("mattermost", f"https://chät.example.com/hooks/{_MM_KEY}"),
    ],
)
def test_a_wrong_shape_is_refused(provider: str, url: Any) -> None:
    with pytest.raises(WebhookRefusedError) as info:
        parse_webhook_url(provider, url)
    _refused(info, "shape")


@pytest.mark.parametrize("provider", ["webhook", "generic", "", "SLACK", None])
def test_there_is_no_generic_webhook(provider: Any) -> None:
    with pytest.raises(WebhookRefusedError) as info:
        parse_webhook_url(provider, _SLACK)
    _refused(info, "provider")


@_USES
@pytest.mark.parametrize("provider", ["teams_workflows", "mattermost"])
@pytest.mark.parametrize(
    "host",
    [
        "made-up.webhook.office.com",
        "outlook.office.com",
        "outlook.office365.com",
        "prod-01.region.logic.azure.com",
    ],
)
async def test_a_retired_teams_address_is_refused_even_when_approved(
    use: _Use, provider: str, host: str, dns: _Dns
) -> None:
    dns.answers[host] = [_PUBLIC]
    rules = WebhookRules(approved_hosts=frozenset({(host, 443)}))
    with pytest.raises(WebhookRefusedError) as info:
        await use(provider, f"https://{host}/webhookb2/{_SLACK_KEY}", rules)
    _refused(info, "retired_teams_address")
    assert dns.asked == []


# --- where the address points, at save, edit, test and send ------------------


@_USES
@pytest.mark.parametrize(
    ("answers", "reason"),
    [
        (None, "unresolved"),
        ([], "unresolved"),
        (["not-an-address"], "unresolved"),
        ([_PUBLIC, "not-an-address"], "unresolved"),
        ([_PUBLIC, _PRIVATE], "mixed_addresses"),
        ([_PRIVATE, _PUBLIC_2], "mixed_addresses"),
        ([_PRIVATE], "private_address"),
        (["100.64.0.1"], "private_address"),
        (["224.0.0.1"], "private_address"),
        (["fd12::1"], "private_address"),
        (["127.0.0.1"], "protected_address"),
        ([_PUBLIC, "127.0.0.1"], "protected_address"),
        (["::1"], "protected_address"),
        (["::ffff:127.0.0.1"], "protected_address"),
        (["::ffff:8.8.8.8"], "protected_address"),
        (["2002:7f00:1::"], "protected_address"),
        (["64:ff9b::7f00:1"], "protected_address"),
        (["64:ff9b::a14:1e28"], "private_address"),
        (["0.0.0.0"], "protected_address"),
        (["169.254.169.254"], "protected_address"),
        (["fe80::1"], "protected_address"),
        (["168.63.129.16"], "protected_address"),
        (["fd00:ec2::254"], "protected_address"),
        (["10.42.0.7"], "protected_address"),
        (["10.43.0.1"], "protected_address"),
    ],
)
async def test_a_bad_dns_answer_is_refused_the_same_way_everywhere(
    use: _Use,
    answers: list[str] | None,
    reason: str,
    dns: _Dns,
    dialed: list[tuple[str, int]],
) -> None:
    if answers is not None:
        dns.answers["hooks.slack.com"] = answers
    with pytest.raises(WebhookRefusedError) as info:
        await use("slack", _SLACK, _RULES)
    _refused(info, reason)
    assert dns.asked == [("hooks.slack.com", 443)]
    assert dialed == []


@_USES
@pytest.mark.parametrize(
    "approved",
    [
        frozenset(),
        frozenset({("other.example.com", 8443)}),
        frozenset({(_MM_HOST, 443)}),
        frozenset({("example.com", 8443)}),
    ],
    ids=["none", "other-host", "other-port", "parent-domain"],
)
async def test_a_host_that_is_not_approved_is_refused_before_any_lookup(
    use: _Use, approved: frozenset[tuple[str, int]], dns: _Dns
) -> None:
    dns.answers[_MM_HOST] = [_PUBLIC]
    with pytest.raises(WebhookRefusedError) as info:
        await use("mattermost", _MM, WebhookRules(approved_hosts=approved))
    _refused(info, "host_not_approved")
    assert dns.asked == []


@_USES
async def test_all_uses_run_the_same_resolver(
    use: _Use, dns: _Dns, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[Any, ...]] = []

    def _spy(*args: Any) -> list[str]:
        calls.append(args)
        raise WebhookRefusedError("spy", "stopped by the test")

    monkeypatch.setattr(webhooks, "resolve_webhook_addresses", _spy)
    with pytest.raises(WebhookRefusedError, match="stopped by the test"):
        await use("mattermost", _MM, _PRIVATE_RULES)
    assert calls == [("mattermost", _MM_HOST, 8443, _PRIVATE_RULES)]


@_USES
async def test_the_approval_of_one_tenant_does_not_count_for_another(use: _Use, dns: _Dns) -> None:
    """Same address, two tenants at once: only the one with the approval gets through."""
    dns.answers[_MM_HOST] = [_PRIVATE]
    other_tenant = WebhookRules(approved_hosts=frozenset({("hooks.slack.com", 443)}))
    no_range = WebhookRules(approved_hosts=_RULES.approved_hosts)

    allowed, other, closed = await asyncio.gather(
        *(use("mattermost", _MM, rules) for rules in (_PRIVATE_RULES, other_tenant, no_range)),
        return_exceptions=True,
    )

    assert not isinstance(allowed, WebhookRefusedError)
    assert isinstance(other, WebhookRefusedError)
    assert other.reason == "host_not_approved"
    assert isinstance(closed, WebhookRefusedError)
    assert closed.reason == "private_address"


# --- private addresses for a self-hosted Mattermost -------------------------


async def test_an_opened_private_range_admits_mattermost_only(dns: _Dns) -> None:
    dns.answers = {_MM_HOST: [_PRIVATE], "hooks.slack.com": [_PRIVATE], _TEAMS_HOST: [_PRIVATE]}
    await check_webhook("mattermost", _MM, _PRIVATE_RULES)
    for provider, url in (("slack", _SLACK), ("teams_workflows", _TEAMS)):
        with pytest.raises(WebhookRefusedError) as info:
            await check_webhook(provider, url, _PRIVATE_RULES)
        _refused(info, "private_address")


@pytest.mark.parametrize(
    ("answers", "reason"),
    [
        ([_PRIVATE, "10.99.0.1"], "private_address"),
        ([_PRIVATE, _PUBLIC], "mixed_addresses"),
        (["10.42.0.7"], "protected_address"),
        (["10.0.0.1"], "protected_address"),
        (["127.0.0.1"], "protected_address"),
        (["169.254.169.254"], "protected_address"),
        (["fd00:ec2::254"], "protected_address"),
    ],
)
async def test_a_wide_open_range_never_admits_a_protected_or_mixed_answer(
    answers: list[str], reason: str, dns: _Dns, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.0.0.1")
    dns.answers[_MM_HOST] = answers
    opened = "10.20.0.0/16" if reason == "private_address" else "10.0.0.0/8"
    wide = WebhookRules(
        approved_hosts=_RULES.approved_hosts,
        private_ranges=(ipaddress.ip_network(opened), ipaddress.ip_network("fc00::/7")),
    )
    with pytest.raises(WebhookRefusedError) as info:
        await check_webhook("mattermost", _MM, wide)
    _refused(info, reason)


@pytest.mark.parametrize("value", [None, "", " , "])
async def test_a_private_address_needs_the_cluster_ranges(
    value: str | None, dns: _Dns, monkeypatch: pytest.MonkeyPatch
) -> None:
    if value is None:
        monkeypatch.delenv(_RANGES_ENV)
    else:
        monkeypatch.setenv(_RANGES_ENV, value)
    dns.answers = {_MM_HOST: [_PRIVATE], "hooks.slack.com": [_PUBLIC]}
    with pytest.raises(WebhookRefusedError) as info:
        await check_webhook("mattermost", _MM, _PRIVATE_RULES)
    _refused(info, "cluster_ranges_unknown")
    # A public address does not need them.
    await check_webhook("slack", _SLACK, _RULES)


@pytest.mark.parametrize(
    "text", ["0.0.0.0/0", "::/0", "8.8.8.0/24", "127.0.0.0/8", "169.254.0.0/16", "10.0.0.0/7"]
)
def test_only_private_space_can_be_opened(text: str) -> None:
    with pytest.raises(WebhookRefusedError) as info:
        WebhookRules(approved_hosts=frozenset(), private_ranges=(ipaddress.ip_network(text),))
    _refused(info, "private_range_invalid")


async def test_a_slow_name_lookup_is_a_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _never(*_: Any) -> None:
        await asyncio.sleep(60)

    monkeypatch.setattr(webhooks, "_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(webhooks.asyncio, "to_thread", _never)
    with pytest.raises(WebhookRefusedError) as info:
        await check_webhook("slack", _SLACK, _RULES)
    _refused(info, "unresolved")


# --- the send ---------------------------------------------------------------


@dataclass
class _Server:
    """A local TLS server with one fixed answer; keeps every request it got."""

    answer: bytes = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok"
    requests: list[bytes] = field(default_factory=list)
    port: int = 0

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            length = next(
                int(line.partition(b":")[2])
                for line in head.split(b"\r\n")
                if line.lower().startswith(b"content-length:")
            )
            self.requests.append(head + await reader.readexactly(length))
            writer.write(self.answer)
            await writer.drain()
        except (OSError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()


def _certificate(host: str, tmp_path: Path) -> Path:
    """A self-signed certificate for *host*, with its key in the same file."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, host)])
    now = _dt.datetime.now(_dt.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - _dt.timedelta(minutes=1))
        .not_valid_after(now + _dt.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(host)]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .sign(key, hashes.SHA256())
    )
    path = tmp_path / f"{host}.pem"
    path.write_bytes(
        cert.public_bytes(serialization.Encoding.PEM)
        + key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return path


_Start = Callable[..., Awaitable[_Server]]


@pytest.fixture
async def start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dialed: list[tuple[str, int]]
) -> AsyncIterator[_Start]:
    """Start the local server; each connection then reaches it, whatever it dials."""
    running: list[asyncio.Server] = []

    async def _start(cert_host: str, *, trusted: bool = True, **kwargs: Any) -> _Server:
        chain = _certificate(cert_host, tmp_path)
        other = _certificate("other.example.com", tmp_path)
        monkeypatch.setenv("SSL_CERT_FILE", str(chain if trusted else other))
        monkeypatch.delenv("SSL_CERT_DIR", raising=False)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(chain)
        server = _Server(**kwargs)
        listener = await asyncio.start_server(server.handle, "127.0.0.1", 0, ssl=context)
        running.append(listener)
        server.port = listener.sockets[0].getsockname()[1]

        async def _connect(self: Any, host: str, port: int, **kwargs: Any) -> Any:
            dialed.append((host, port))
            return await httpcore.AnyIOBackend().connect_tcp("127.0.0.1", server.port)

        monkeypatch.setattr(httpcore._backends.auto.AutoBackend, "connect_tcp", _connect)
        return server

    yield _start
    for listener in running:
        listener.close()
        await listener.wait_closed()


@_PRODUCTS
async def test_a_send_reaches_the_checked_address_and_logs_no_key(
    provider: str,
    url: str,
    start: _Start,
    dns: _Dns,
    dialed: list[tuple[str, int]],
    capfd: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    webhook = parse_webhook_url(provider, url)
    dns.answers[webhook.host] = [_PUBLIC]
    server = await start(webhook.host)
    monkeypatch.setattr(logging.getLogger("httpx"), "disabled", False)
    configure_logging(logging.DEBUG)

    await send_webhook(provider, url, _RULES, {"text": "An approval waits"})

    assert dialed == [(_PUBLIC, webhook.port)]
    (request,) = server.requests
    head, _, body = request.partition(b"\r\n\r\n")
    assert head.startswith(b"POST /")
    assert f"host: {webhook.host}".encode() in head.lower()
    assert json.loads(body) == {"text": "An approval waits"}
    out, err = capfd.readouterr()
    assert "HTTP Request: POST" in out
    _assert_no_key(out + err)


async def test_a_name_that_moves_after_the_save_is_refused_at_the_send(
    start: _Start, dns: _Dns, dialed: list[tuple[str, int]]
) -> None:
    dns.answers["hooks.slack.com"] = [_PUBLIC]
    server = await start("hooks.slack.com")
    await check_webhook("slack", _SLACK, _RULES)
    dns.answers["hooks.slack.com"] = ["127.0.0.1"]
    with pytest.raises(WebhookRefusedError) as info:
        await _send("slack", _SLACK, _RULES)
    _refused(info, "protected_address")
    assert dialed == []
    assert server.requests == []


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308, 304])
async def test_a_redirect_is_refused_and_not_followed(
    status: int, start: _Start, dns: _Dns, dialed: list[tuple[str, int]]
) -> None:
    dns.answers["hooks.slack.com"] = [_PUBLIC]
    server = await start(
        "hooks.slack.com",
        answer=f"HTTP/1.1 {status} Moved\r\nLocation: {_SLACK}\r\nContent-Length: 0\r\n"
        "Connection: close\r\n\r\n".encode(),
    )
    with pytest.raises(WebhookRefusedError) as info:
        await _send("slack", _SLACK, _RULES)
    _refused(info, "redirect")
    assert len(server.requests) == 1
    assert len(dialed) == 1


@pytest.mark.parametrize("status", [400, 403, 404, 410, 429, 500, 503])
async def test_an_error_answer_names_only_the_status(status: int, start: _Start, dns: _Dns) -> None:
    dns.answers["hooks.slack.com"] = [_PUBLIC]
    await start(
        "hooks.slack.com",
        answer=f"HTTP/1.1 {status} No\r\nContent-Length: {len(_SLACK)}\r\n"
        f"Connection: close\r\n\r\n{_SLACK}".encode(),
    )
    with pytest.raises(WebhookSendError, match=f"status {status}") as info:
        await _send("slack", _SLACK, _RULES)
    assert info.value.status_code == status
    _assert_no_key("".join(traceback.format_exception(info.value)))


@pytest.mark.parametrize(
    ("cert_host", "trusted"),
    [("hooks.slack.com", False), ("wrong.example.com", True)],
    ids=["unknown-issuer", "wrong-name"],
)
async def test_a_bad_certificate_gets_no_message(
    cert_host: str, trusted: bool, start: _Start, dns: _Dns
) -> None:
    dns.answers["hooks.slack.com"] = [_PUBLIC]
    server = await start(cert_host, trusted=trusted)
    with pytest.raises(WebhookSendError, match="could not be reached") as info:
        await _send("slack", _SLACK, _RULES)
    assert server.requests == []
    assert info.value.__context__ is None


async def test_a_dead_service_is_an_error_with_no_key(
    dns: _Dns, dialed: list[tuple[str, int]]
) -> None:
    dns.answers["hooks.slack.com"] = [_PUBLIC, _PUBLIC_2]
    with pytest.raises(WebhookSendError, match="could not be reached") as info:
        await _send("slack", _SLACK, _RULES)
    assert dialed == [(_PUBLIC, 443), (_PUBLIC_2, 443)]
    assert info.value.__context__ is None
    _assert_no_key("".join(traceback.format_exception(info.value)))


async def test_an_answer_that_never_comes_ends_in_an_error(
    start: _Start, dns: _Dns, monkeypatch: pytest.MonkeyPatch
) -> None:
    dns.answers["hooks.slack.com"] = [_PUBLIC]
    await start("hooks.slack.com", answer=b"HTTP/1.1 ")
    monkeypatch.setattr(webhooks, "_TIMEOUT_SECONDS", 0.5)
    with pytest.raises(WebhookSendError, match="could not be reached"):
        await _send("slack", _SLACK, _RULES)


def test_a_refused_field_of_a_request_body_does_not_repeat_the_address() -> None:
    class _Body(BaseModel):
        url: str

        @field_validator("url")
        @classmethod
        def _check(cls, value: str) -> str:
            return parse_webhook_url("teams_workflows", value).url

    with pytest.raises(ValidationError) as info:
        _Body(url=_SLACK)
    text = refusal_text(info.value)
    assert "incoming webhook" in text
    _assert_no_key(text)
