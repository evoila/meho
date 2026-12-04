# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A built-in operation declared as a read sends no HTTP request that can change something.

An operation that declares ``effect="read"`` is ``safe``, so every agent may
run it at once, without approval. A wrong "read" declaration is therefore a
real risk. This test calls the handler of every built-in typed operation that
declares ``effect="read"`` and whose connector talks HTTP through ``httpx``
(a file in the handler's connector package imports ``httpx``). It calls each
handler with example parameters, against a recording HTTP transport:

* ``httpx.AsyncHTTPTransport.handle_async_request`` (and the sync one) are
  replaced. So every ``httpx`` client of every connector is covered, without
  a change of connector code. The transport answers every request with one
  fixed, harmless answer (:data:`ANSWER`) and writes down the method, the
  host and the path.
* No other network call leaves the test: name lookups and socket connects
  fail.
* The example parameters come from the operation's parameter schema: the
  first example, with each ``<placeholder>`` replaced by a plain value of the
  field's type, and every missing required field filled the same way. The
  few operations that need a real-shaped value are in :data:`PARAMS`.
* The test target gets the settings its connector checks before it sends
  (:data:`TARGET_SETTINGS`). The target's secret is a fake one
  (:class:`_FakeSecretStore`). The Google login, which runs google-auth over
  ``requests``, answers with a fake token.

The test fails when a request with a method other than ``GET`` or ``HEAD``
leaves, unless it is a login (the client marks it, or it is in
:data:`UNMARKED_LOGINS`) or the operation is in :data:`NON_GET_READS`: a
vendor that reads by ``POST``, with the reason. An operation that sends no
request at all must be named in :data:`NOT_REACHED` or
:data:`NOT_REACHED_CONNECTORS`, with the reason. Both lists only hold what
is still true, so a stale entry fails the test too. The test prints the
operations it checked (counts by connector), the "not reached" list and the
allowed list.

Connectors out of reach of an HTTP recorder are not called here:

* ``vault`` uses the ``hvac`` library;
* ``kubernetes`` sends most calls through its own client library
  (``kubernetes_asyncio``), so its reads are on the "not reached" list;
* ``mssql``, ``mongodb`` and ``postgres`` use database drivers;
* ``linux``, ``winsrv``, ``msad``, ``hyperv``, ``pfsense``, ``bind9``,
  ``rke2``, ``wsfc`` and ``windows_dns`` run commands over SSH or WinRM;
* the ``net.*`` probes in :data:`NOT_RUN` use raw sockets or a command.

Their read declarations are covered by the second, independent check on each
declaration pull request, and by the live read probes on a test install.
"""

from __future__ import annotations

import asyncio
import re
import socket
from collections import Counter
from collections.abc import Awaitable, Callable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Final
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import select

import meho_backplane.connectors as connectors_package
from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.connectors._shared import credential_backend
from meho_backplane.connectors._shared.login_mark import in_login_request, is_login
from meho_backplane.connectors.gcloud.connector import GcloudConnector
from meho_backplane.connectors.registry import all_connectors_v2
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import EndpointDescriptor, Target
from meho_backplane.operations._branches import dispatch_typed
from meho_backplane.operations._handler_resolve import import_handler, is_unbound_method
from meho_backplane.operations.typed_register import run_typed_op_registrars
from meho_backplane.settings import get_settings

READ_METHODS: Final[frozenset[str]] = frozenset({"GET", "HEAD"})

#: The one answer the recording transport gives to every request. A login
#: finds a token in it, and a read finds an empty object.
ANSWER: Final[dict[str, Any]] = {
    "access_token": "fake-token",
    "token_type": "Bearer",
    "expires_in": 3600,
}

#: How long one handler may run before the test stops it.
HANDLER_TIME_LIMIT_S: Final[float] = 10.0

_CONNECTORS_DIR: Final[Path] = Path(connectors_package.__file__).parent
_HANDLER_PREFIX: Final[str] = "meho_backplane.connectors."
_ZERO_GUID: Final[str] = "00000000-0000-0000-0000-000000000000"
_TENANT_ID: Final[UUID] = UUID(int=5)

#: ``op_id`` -> the one non-GET request the read may send, and why that
#: request changes nothing on the target. Each entry is a vendor that reads
#: by ``POST``.
NON_GET_READS: Final[Mapping[str, tuple[str, str]]] = {
    "azure.avs.quota.show": (
        r"POST /subscriptions/[^/]+/providers/Microsoft\.AVS/.+/checkQuotaAvailability",
        "Azure VMware Solution answers the quota check by POST; it only reads the quota",
    ),
    "azure.cost.forecast": (
        r"POST /subscriptions/[^/]+/providers/Microsoft\.CostManagement/forecast",
        "Cost Management takes the forecast question in a POST body; it only reads",
    ),
    "azure.cost.query": (
        r"POST /subscriptions/[^/]+/providers/Microsoft\.CostManagement/query",
        "Cost Management takes the cost question in a POST body; it only reads",
    ),
    **dict.fromkeys(
        (
            "azure.graph.query",
            "azure.inventory.aks.list",
            "azure.inventory.network.list",
            "azure.inventory.summary",
            "azure.inventory.vm.list",
            "azure.patching.assessment.list",
            "azure.patching.installation.list",
        ),
        (
            r"POST /providers/Microsoft\.ResourceGraph/resources",
            "Azure Resource Graph takes the query in a POST body; it only reads",
        ),
    ),
    "azure.policy.compliance.summary": (
        r"POST /subscriptions/[^/]+/providers/Microsoft\.PolicyInsights/.+/summarize",
        "Policy Insights sums up the compliance state by POST; it only reads",
    ),
    "gcloud.iam.policy.read": (
        r"POST /v1/projects/[^/]+:getIamPolicy",
        "Google reads an IAM policy by POST getIamPolicy; it changes nothing",
    ),
    "gcloud.iam.service_accounts.policy.read": (
        r"POST /v1/projects/[^/]+/serviceAccounts/[^/]+:getIamPolicy",
        "Google reads an IAM policy by POST getIamPolicy; it changes nothing",
    ),
    **{
        f"freeipa.{name}": (
            r"POST /ipa/session/json",
            "FreeIPA's JSON-RPC API takes every call by POST; this one runs a find, "
            "show, ping or hbactest command, which only reads",
        )
        for name in (
            "about",
            "group.list",
            "group.show",
            "hbac.test",
            "hbacrule.list",
            "hbacrule.show",
            "host.list",
            "host.show",
            "hostgroup.list",
            "hostgroup.show",
            "pwpolicy.show",
            "role.list",
            "role.show",
            "sudorule.list",
            "sudorule.show",
            "user.list",
            "user.show",
        )
    },
    "net.fingerprint": (
        r"POST /sdk",
        "the vSphere SOAP API answers RetrieveServiceContent by POST; it only reads",
    ),
}

#: Login requests that the client does not mark as a login, and why.
UNMARKED_LOGINS: Final[Mapping[str, str]] = {
    r"POST login\.microsoftonline\.com /[^/]+/oauth2/v2\.0/token": (
        "the Microsoft sign-in of Azure and Entra ID gets a token with its own client"
    ),
}

#: Connectors whose reads send no request through ``httpx``, and why.
NOT_REACHED_CONNECTORS: Final[Mapping[str, str]] = {
    "k8s": "the Kubernetes reads send through kubernetes_asyncio (aiohttp), not httpx",
}

#: Reads that send no request through ``httpx`` here, and why.
NOT_REACHED: Final[Mapping[str, str]] = {}

#: Reads of an HTTP connector that this test does not call, and why.
NOT_RUN: Final[Mapping[str, str]] = {
    "net.dns_lookup": "a DNS query over a raw socket, no HTTP",
    "net.ntp_check": "an NTP query over a raw socket, no HTTP",
    "net.path_mtu": "a ping command, no HTTP",
    "net.ping": "a ping command, no HTTP",
    "net.ssh_keyscan": "an SSH handshake over a raw socket, no HTTP",
    "net.tcp_check": "a TCP connect over a raw socket, no HTTP",
    "net.tls_inspect": "a TLS handshake over a raw socket, no HTTP",
    "net.trace": "a traceroute command, no HTTP",
}

#: Settings of the test target that a connector checks before it sends.
TARGET_SETTINGS: Final[Mapping[str, Mapping[str, Any]]] = {
    "azure-arm": {"host": "management.azure.com", "extras": {"subscription_id": _ZERO_GUID}},
    "entra-graph": {"host": "graph.microsoft.com"},
    "gcloud-rest": {
        "auth_model": "impersonation",
        "extras": {
            "gcp_project": "example-project",
            "gcp_impersonate_sa": "meho@example-project.iam.gserviceaccount.com",
        },
    },
    "keycloak-admin": {"extras": {"managed_realm": "example"}},
    "phpipam-rest": {"extras": {"app_id": "example"}},
}

#: Fake secrets of connectors that check the shape of the secret.
SECRETS: Final[Mapping[str, Mapping[str, str]]] = {
    "azure-arm": {"tenant_id": _ZERO_GUID, "client_id": _ZERO_GUID, "client_secret": "fake"},
    "entra-graph": {"tenant_id": _ZERO_GUID, "client_id": _ZERO_GUID, "client_secret": "fake"},
    "keycloak-admin": {"username": "fake-user", "password": "fake-password"},
}

#: Parameters of the few operations that need a value of a real shape.
PARAMS: Final[Mapping[str, Mapping[str, Any]]] = {
    "gcloud.iam.service_account_keys.list": {
        "service_account_email": "example@example-project.iam.gserviceaccount.com"
    },
    "loki.get": {"path": "/loki/api/v1/labels"},
    "net.http_probe": {"url": "https://example.com/"},
    "prometheus.get": {"path": "/api/v1/status/buildinfo"},
    "tempo.get": {"path": "/api/echo"},
}

_KUBECONFIG: Final[str] = """apiVersion: v1
kind: Config
clusters:
- name: example
  cluster: {server: 'https://target.example.com:443'}
users:
- name: example
  user: {token: fake-token}
contexts:
- name: example
  context: {cluster: example, user: example}
current-context: example
"""


# ---------------------------------------------------------------------------
# The recording transport
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SentRequest:
    """One request that left through ``httpx``."""

    method: str
    host: str
    path: str
    login: bool

    def __str__(self) -> str:
        return f"{self.method} {self.path}"


def _is_unmarked_login(method: str, host: str, path: str) -> bool:
    return any(re.fullmatch(pattern, f"{method} {host} {path}") for pattern in UNMARKED_LOGINS)


def _record(sent: list[SentRequest], request: httpx.Request) -> httpx.Response:
    method, host, path = request.method, request.url.host, request.url.path
    login = in_login_request() or is_login(request) or _is_unmarked_login(method, host, path)
    sent.append(SentRequest(method, host, path, login))
    return httpx.Response(
        200,
        json=ANSWER,
        headers={"Set-Cookie": "ipa_session=fake; Path=/ipa"},
        request=request,
    )


def _no_network(*_args: object, **_kwargs: object) -> Any:
    raise OSError("this test sends nothing to the network")


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[SentRequest]:
    """Record every ``httpx`` request; refuse every other network call."""
    requests: list[SentRequest] = []

    async def handle_async(_self: object, request: httpx.Request) -> httpx.Response:
        return _record(requests, request)

    def handle(_self: object, request: httpx.Request) -> httpx.Response:
        return _record(requests, request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle_async)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", handle)
    monkeypatch.setattr(socket, "getaddrinfo", _no_network)
    monkeypatch.setattr(socket.socket, "connect", _no_network)
    monkeypatch.setattr(socket.socket, "connect_ex", _no_network)
    return requests


# ---------------------------------------------------------------------------
# The check
# ---------------------------------------------------------------------------


def check_requests(
    op_id: str,
    requests: list[SentRequest],
    non_get_reads: Mapping[str, tuple[str, str]] = NON_GET_READS,
) -> list[str]:
    """One message per request of *op_id* that can change something."""
    allowed = non_get_reads.get(op_id)
    return [
        f"{op_id} is declared a read but sends {request}"
        for request in requests
        if not request.login
        and request.method not in READ_METHODS
        and not (allowed and re.fullmatch(allowed[0], str(request)))
    ]


async def run_handler(
    handler: Callable[..., Awaitable[Any]],
    *,
    target: Any,
    params: dict[str, Any],
    sent: list[SentRequest],
) -> tuple[list[SentRequest], str | None]:
    """Run *handler* once; return the requests it sent and its error, if any."""
    sent.clear()
    operator = Operator(
        sub="declared-reads-test",
        name="Declared reads test",
        email=None,
        raw_jwt="fake.operator.jwt",
        tenant_id=_TENANT_ID,
        tenant_role=TenantRole.OPERATOR,
    )
    try:
        await asyncio.wait_for(
            dispatch_typed(handler=handler, operator=operator, target=target, params=params),
            HANDLER_TIME_LIMIT_S,
        )
    except Exception as exc:  # the request record is the result, not the answer
        return list(sent), type(exc).__name__
    return list(sent), None


# ---------------------------------------------------------------------------
# The test target, its fake secret, and the example parameters
# ---------------------------------------------------------------------------


class _AnyField(dict[str, object]):
    """A fake secret that holds every field a connector asks for."""

    def __contains__(self, key: object) -> bool:
        return True

    def __getitem__(self, key: str) -> object:
        return _KUBECONFIG if key == "kubeconfig" else f"fake-{key}"

    def get(self, key: str, default: object = None) -> object:  # type: ignore[override]
        return self[key]


class _FakeSecretStore:
    """The secret store of the test targets: ``fake:<connector>``."""

    async def load_secret_data(
        self, secret_ref: str, operator: Operator, *, target_name: str, mount: str
    ) -> dict[str, object]:
        connector = secret_ref.rsplit("/", 1)[-1]
        return dict(SECRETS[connector]) if connector in SECRETS else _AnyField()


def _plain_value(schema: Mapping[str, Any]) -> Any:
    if schema.get("enum"):
        return schema["enum"][0]
    kind = schema.get("type")
    if isinstance(kind, list):
        kind = next((k for k in kind if k != "null"), "string")
    plain: dict[str, Any] = {"integer": 1, "number": 1, "boolean": False, "array": [], "object": {}}
    return plain.get(str(kind), "example")


def _filled(value: Any, schema: Mapping[str, Any]) -> Any:
    if isinstance(value, str) and re.fullmatch(r"<[^<>]+>", value):
        return _plain_value(schema)
    if isinstance(value, dict):
        fields = schema.get("properties", {})
        return {key: _filled(item, fields.get(key, {})) for key, item in value.items()}
    if isinstance(value, list):
        return [_filled(item, schema.get("items", {})) for item in value]
    return value


def example_params(op_id: str, schema: Mapping[str, Any]) -> dict[str, Any]:
    """The first example of *schema*, with placeholders replaced and required fields filled."""
    examples = schema.get("examples") or [{}]
    params: dict[str, Any] = _filled(examples[0], schema)
    fields = schema.get("properties", {})
    for name in schema.get("required", []):
        params.setdefault(name, _plain_value(fields.get(name, {})))
    return {**params, **PARAMS.get(op_id, {})}


def example_target(impl_id: str, product: str) -> Target:
    """A target that is never stored, with the settings its connector checks."""
    fields: dict[str, Any] = {
        "id": uuid4(),
        "tenant_id": _TENANT_ID,
        "name": f"{impl_id}-example",
        "product": product,
        "host": "target.example.com",
        "port": 443,
        "secret_ref": f"fake:targets/{impl_id}",
        "auth_model": "shared_service_account",
        "verify_tls": True,
        "aliases": [],
        "extras": {},
    }
    fields.update(TARGET_SETTINGS.get(impl_id, {}))
    return Target(**fields)


# ---------------------------------------------------------------------------
# The declared reads of the HTTP connectors
# ---------------------------------------------------------------------------


def _imports_httpx(package: str) -> bool:
    pattern = re.compile(r"^\s*(?:import httpx|from httpx\b)", re.MULTILINE)
    folder = _CONNECTORS_DIR / package
    return any(pattern.search(path.read_text("utf-8")) for path in folder.rglob("*.py"))


def http_package(handler_ref: str) -> str | None:
    """The connector package of *handler_ref*, when a file in it imports ``httpx``."""
    if not handler_ref.startswith(_HANDLER_PREFIX):
        return None
    package = handler_ref.removeprefix(_HANDLER_PREFIX).split(".", 1)[0]
    return package if _imports_httpx(package) else None


@dataclass(frozen=True)
class DeclaredRead:
    """One typed operation declared ``effect="read"``."""

    impl_id: str
    op_id: str
    handler_ref: str
    parameter_schema: Mapping[str, Any]


def _stub_embedding_service() -> AsyncMock:
    service = AsyncMock()
    service.encode_one.return_value = [0.1] * 384
    service.encode.return_value = [[0.1] * 384]
    service.dimension = 384
    return service


async def declared_http_reads() -> list[DeclaredRead]:
    """Every built-in typed read whose connector talks HTTP through ``httpx``."""
    await run_typed_op_registrars(embedding_service=_stub_embedding_service())
    async with get_sessionmaker()() as session:
        rows = (
            await session.scalars(
                select(EndpointDescriptor).where(
                    EndpointDescriptor.tenant_id.is_(None),
                    EndpointDescriptor.source_kind == "typed",
                    EndpointDescriptor.effect == "read",
                )
            )
        ).all()
    return sorted(
        (
            DeclaredRead(row.impl_id, row.op_id, row.handler_ref or "", row.parameter_schema or {})
            for row in rows
            if http_package(row.handler_ref or "")
        ),
        key=lambda read: read.op_id,
    )


def _bound_handler(read: DeclaredRead) -> tuple[Callable[..., Awaitable[Any]], Any]:
    """The handler of *read*, bound to a new connector, and its test target."""
    classes = {impl_id: cls for (_, _, impl_id), cls in all_connectors_v2().items()}
    handler = import_handler(read.handler_ref)
    cls = classes.get(read.impl_id)
    if cls is None:
        # A connector with no class (the net tools) runs without a target.
        return handler, None
    if is_unbound_method(handler, cls):
        handler = handler.__get__(cls(), cls)
    return handler, example_target(read.impl_id, cls.product)


# ---------------------------------------------------------------------------
# The run over every declared read
# ---------------------------------------------------------------------------


#: Where the net tools may send in this test: the example names and the
#: documentation address ranges that the examples use.
NET_PROBE_ALLOWLIST: Final[str] = (
    "example.com,target.example.com,192.0.2.0/24,198.51.100.0/24,203.0.113.0/24"
)


def _fake_google_login(_self: GcloudConnector, _target: object) -> tuple[str, object]:
    return "fake-token", SimpleNamespace(token="fake-token", valid=True, expired=False)


@pytest.fixture(autouse=True)
def _settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The env :class:`Settings` needs, the net tools' allow list, and the fake secret store."""
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    monkeypatch.setenv("MEHO_NETDIAG_PROBE_ALLOWLIST", NET_PROBE_ALLOWLIST)
    # The Google login runs google-auth over ``requests``, not ``httpx``.
    monkeypatch.setattr(GcloudConnector, "_fetch_token_sync", _fake_google_login)
    monkeypatch.setitem(credential_backend.CREDENTIAL_BACKEND_REGISTRY, "fake", _FakeSecretStore())
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@dataclass
class RunReport:
    """What the run over every declared read found."""

    checked: Counter[str]
    not_reached: dict[str, str]
    non_get_seen: set[str]
    problems: list[str]

    def text(self) -> str:
        lines = [f"Checked {sum(self.checked.values())} declared reads:"]
        lines += [f"  {impl_id}: {count}" for impl_id, count in sorted(self.checked.items())]
        lines.append(f"Not reached ({len(self.not_reached)}):")
        lines += [f"  {op_id}: {why}" for op_id, why in sorted(self.not_reached.items())]
        lines.append(f"Not run ({len(NOT_RUN)}):")
        lines += [f"  {op_id}: {why}" for op_id, why in sorted(NOT_RUN.items())]
        lines.append(f"Allowed non-GET reads ({len(NON_GET_READS)}):")
        lines += [f"  {op_id}: {why}" for op_id, (_, why) in sorted(NON_GET_READS.items())]
        return "\n".join(lines)


def _not_reached_reason(read: DeclaredRead) -> str | None:
    """Why *read* sends nothing, from the lists; ``None`` when no list names it."""
    return NOT_REACHED.get(read.op_id) or NOT_REACHED_CONNECTORS.get(read.impl_id)


async def run_every_declared_read(sent: list[SentRequest]) -> tuple[list[DeclaredRead], RunReport]:
    """Run each declared HTTP read once and check what it sent."""
    reads = await declared_http_reads()
    report = RunReport(Counter(), {}, set(), [])
    for read in reads:
        if read.op_id in NOT_RUN:
            continue
        handler, target = _bound_handler(read)
        params = example_params(read.op_id, read.parameter_schema)
        requests, error = await run_handler(handler, target=target, params=params, sent=sent)
        if not [request for request in requests if not request.login]:
            reason = _not_reached_reason(read)
            report.not_reached[read.op_id] = reason or f"not listed (error: {error})"
            if reason is None:
                report.problems.append(
                    f"{read.op_id} sent no request (error: {error}); make it reach the "
                    "recording transport here, or name it in NOT_REACHED with the reason"
                )
            continue
        report.checked[read.impl_id] += 1
        report.problems += check_requests(read.op_id, requests)
        if any(r.method not in READ_METHODS and not r.login for r in requests):
            report.non_get_seen.add(read.op_id)
    return reads, report


def stale_list_entries(reads: list[DeclaredRead], report: RunReport) -> list[str]:
    """Entries of the lists that are no longer true, so each list stays short."""
    op_ids = {read.op_id for read in reads}
    not_reached_impls = {read.impl_id for read in reads if read.op_id in report.not_reached}
    messages = [
        f"NOT_RUN names {op_id}, which is no declared read of an HTTP connector"
        for op_id in sorted(set(NOT_RUN) - op_ids)
    ]
    messages += [
        f"NOT_REACHED names {op_id}, which now sends a request; remove it"
        for op_id in sorted(set(NOT_REACHED) - set(report.not_reached))
    ]
    messages += [
        f"NOT_REACHED_CONNECTORS names {impl_id}, whose reads all send a request; remove it"
        for impl_id in sorted(set(NOT_REACHED_CONNECTORS) - not_reached_impls)
    ]
    messages += [
        f"NON_GET_READS names {op_id}, which sends no request other than GET or HEAD; remove it"
        for op_id in sorted(set(NON_GET_READS) - report.non_get_seen)
    ]
    return messages


@pytest.mark.asyncio
async def test_declared_reads_send_no_change(sent: list[SentRequest]) -> None:
    """Every declared read of an HTTP connector sends only GET or HEAD, or is listed."""
    reads, report = await run_every_declared_read(sent)
    print(report.text())
    assert report.checked, "no declared read of an HTTP connector was checked"
    messages = report.problems + stale_list_entries(reads, report)
    assert not messages, "\n".join(messages)


# ---------------------------------------------------------------------------
# The check itself, with fake operations
# ---------------------------------------------------------------------------


def _fake_read(method: str) -> Callable[..., Awaitable[Any]]:
    """A fake operation declared a read whose handler sends *method*."""

    async def handler(operator: Operator, target: Any, params: dict[str, Any]) -> Any:
        async with httpx.AsyncClient(base_url="https://target.example.com") as client:
            return (await client.request(method, "/api/things")).json()

    return handler


@pytest.mark.asyncio
async def test_a_read_that_sends_post_fails_and_is_named(sent: list[SentRequest]) -> None:
    requests, _ = await run_handler(_fake_read("POST"), target=None, params={}, sent=sent)

    assert check_requests("fake.thing.list", requests, non_get_reads={}) == [
        "fake.thing.list is declared a read but sends POST /api/things"
    ]


@pytest.mark.asyncio
async def test_a_read_that_sends_post_passes_on_the_allowed_list(
    sent: list[SentRequest],
) -> None:
    requests, _ = await run_handler(_fake_read("POST"), target=None, params={}, sent=sent)
    allowed = {"fake.thing.list": (r"POST /api/things", "the vendor reads by POST")}

    assert requests
    assert check_requests("fake.thing.list", requests, non_get_reads=allowed) == []


@pytest.mark.asyncio
async def test_a_read_that_sends_only_get_passes(sent: list[SentRequest]) -> None:
    requests, _ = await run_handler(_fake_read("GET"), target=None, params={}, sent=sent)

    assert [str(request) for request in requests] == ["GET /api/things"]
    assert check_requests("fake.thing.list", requests, non_get_reads={}) == []
