# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A built-in operation declared as a read sends no HTTP request that can change something.

Most operations that declare ``effect="read"`` are ``safe``, so every agent
may run them at once, without approval. A wrong "read" declaration is
therefore a real risk. This test calls the handler of every built-in typed or
composite operation that declares ``effect="read"`` and whose connector talks
HTTP through ``httpx`` (a file in the handler's connector package imports
``httpx``). It calls each handler with example parameters, against a
recording HTTP transport:

* ``httpx.AsyncHTTPTransport.handle_async_request`` (and the sync one) are
  replaced. So every ``httpx`` client of every connector is covered, without
  a change of connector code. The transport answers every request with one
  fixed, harmless answer (:data:`ANSWER`) and writes down the method, the
  host, the path and the command in the body (the FreeIPA JSON-RPC method,
  the SOAP action, the GraphQL operation type).
* No other network call leaves the test: name lookups, socket connects,
  datagram sends and the Kubernetes client's requests fail.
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
vendor that reads by ``POST``, with the one request and command the read may
send, and the reason. An operation whose handler ran and sent no request must
be named in :data:`NOT_REACHED`, with the reason. A read whose handler only
calls other operations is not run; it is named in :data:`NOT_RUN`, with the
reason. The lists hold single
operations and only what is still true: a listed operation that sends a
request, or an allowed one that sends only ``GET`` or ``HEAD``, fails the
test. The test prints the operations it checked (counts by connector), the
"not reached" list, the "not run" list and the allowed list.

The connectors with no ``httpx`` in their package (``vault`` with ``hvac``,
the database drivers, the SSH and WinRM connectors) are not called here.
Their read declarations are covered by the second, independent check on each
declaration pull request, and by the live read probes on a test install.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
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
from kubernetes_asyncio.client.rest import RESTClientObject
from sqlalchemy import select

import meho_backplane.connectors as connectors_package
from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.connectors._shared import credential_backend
from meho_backplane.connectors._shared.login_mark import in_login_request, is_login
from meho_backplane.connectors.gcloud.connector import GcloudConnector
from meho_backplane.connectors.registry import all_connectors_v2
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import EndpointDescriptor, Target
from meho_backplane.operations._branches import dispatch_composite, dispatch_typed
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

#: ``op_id`` -> the one non-GET request the read may send (method, path and,
#: for FreeIPA, SOAP and GraphQL, the command in the body), and why that request
#: changes nothing on the target. Each entry is a vendor that reads by ``POST``.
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
    "gh.composite.project_view": (
        r"POST /graphql query",
        "GitHub reads a Projects board only by a GraphQL query sent by POST; a query only reads",
    ),
    **{
        f"freeipa.{name}": (
            f"POST /ipa/session/json {command}",
            f"FreeIPA's JSON-RPC API takes every call by POST; {command} only reads",
        )
        for name, command in (
            ("about", "ping"),
            ("group.list", "group_find"),
            ("group.show", "group_show"),
            ("hbac.test", "hbactest"),
            ("hbacrule.list", "hbacrule_find"),
            ("hbacrule.show", "hbacrule_show"),
            ("host.list", "host_find"),
            ("host.show", "host_show"),
            ("hostgroup.list", "hostgroup_find"),
            ("hostgroup.show", "hostgroup_show"),
            ("pwpolicy.show", "pwpolicy_show"),
            ("role.list", "role_find"),
            ("role.show", "role_show"),
            ("sudorule.list", "sudorule_find"),
            ("sudorule.show", "sudorule_show"),
            ("user.list", "user_find"),
            ("user.show", "user_show"),
        )
    },
    "net.fingerprint": (
        r"POST /sdk RetrieveServiceContent",
        "the vSphere SOAP API answers RetrieveServiceContent by POST; it only reads",
    ),
}

#: Login requests that the client does not mark as a login, and why.
UNMARKED_LOGINS: Final[Mapping[str, str]] = {
    r"POST login\.microsoftonline\.com /[^/]+/oauth2/v2\.0/token": (
        "the Microsoft sign-in of Azure and Entra ID gets a token with its own client"
    ),
}

#: Reads whose handler ran here and sent no request through ``httpx``, and why.
NOT_REACHED: Final[Mapping[str, str]] = {
    **dict.fromkeys(
        (
            "k8s.about",
            "k8s.admission_webhook.list",
            "k8s.auth.can_i",
            "k8s.auth.rules",
            "k8s.configmap.info",
            "k8s.configmap.list",
            "k8s.cr.info",
            "k8s.cr.list",
            "k8s.crd.list",
            "k8s.cronjob.list",
            "k8s.deployment.info",
            "k8s.deployment.list",
            "k8s.event.list",
            "k8s.ingress.list",
            "k8s.job.info",
            "k8s.job.list",
            "k8s.logs",
            "k8s.logs.read",
            "k8s.ls",
            "k8s.namespace.list",
            "k8s.node.disk",
            "k8s.node.images",
            "k8s.node.list",
            "k8s.persistentvolume.list",
            "k8s.persistentvolumeclaim.list",
            "k8s.pod.info",
            "k8s.pod.list",
            "k8s.secret.compare_to_ref",
            "k8s.secret.info",
            "k8s.secret.list",
            "k8s.service.list",
            "k8s.storageclass.list",
            "k8s.workload.list",
        ),
        "it sends through the Kubernetes client (kubernetes_asyncio over aiohttp), not httpx",
    ),
    "net.dns_lookup": "a DNS query over a UDP socket, no HTTP",
    "net.ntp_check": "an NTP query over a UDP socket, no HTTP",
    "net.path_mtu": "UDP datagrams with the do-not-fragment flag, no HTTP",
    "net.ping": "ICMP echo over a datagram socket, no HTTP",
    "net.ssh_keyscan": "an SSH handshake over a TCP socket, no HTTP",
    "net.tcp_check": "a TCP connect, no HTTP",
    "net.tls_inspect": "a TLS handshake over a TCP socket, no HTTP",
    "net.trace": "UDP datagrams with a growing TTL, no HTTP",
}

#: Reads of an HTTP connector that this test does not run, and why.
NOT_RUN: Final[Mapping[str, str]] = {
    "proxmox.migration.inventory": (
        "the handler sends nothing itself, it only calls other operations"
    ),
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
    "gh-rest": {"token": "fake-token"},
    "keycloak-admin": {"username": "fake-user", "password": "fake-password"},
}

#: Parameters of the few operations that need a value of a real shape.
PARAMS: Final[Mapping[str, Mapping[str, Any]]] = {
    "gcloud.iam.service_account_keys.list": {
        "service_account_email": "example@example-project.iam.gserviceaccount.com"
    },
    "k8s.meho.release.info": {"namespace": "meho", "host": "meho.example.com"},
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
    command: str | None = None

    def __str__(self) -> str:
        return " ".join(part for part in (self.method, self.path, self.command) if part)


_GRAPHQL_COMMAND: Final[re.Pattern[str]] = re.compile(r"\s*(query|mutation|subscription)\b")
_SOAP_COMMAND: Final[re.Pattern[bytes]] = re.compile(rb"<(?:\w+:)?Body\b[^>]*>\s*<(?:\w+:)?(\w+)")


def _command(body: bytes) -> str | None:
    """The FreeIPA JSON-RPC method, the GraphQL operation type or the SOAP action in *body*."""
    with contextlib.suppress(ValueError):
        data = json.loads(body)
        if isinstance(data, dict) and isinstance(data.get("method"), str):
            return str(data["method"])
        graphql = _GRAPHQL_COMMAND.match(data.get("query", "")) if isinstance(data, dict) else None
        if graphql:
            return graphql.group(1)
    found = _SOAP_COMMAND.search(body)
    return found.group(1).decode() if found else None


def _is_unmarked_login(method: str, host: str, path: str) -> bool:
    return any(re.fullmatch(pattern, f"{method} {host} {path}") for pattern in UNMARKED_LOGINS)


def _record(sent: list[SentRequest], request: httpx.Request) -> httpx.Response:
    method, host, path = request.method, request.url.host, request.url.path
    login = in_login_request() or is_login(request) or _is_unmarked_login(method, host, path)
    sent.append(SentRequest(method, host, path, login, _command(request.content)))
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
        await request.aread()
        return _record(requests, request)

    def handle(_self: object, request: httpx.Request) -> httpx.Response:
        request.read()
        return _record(requests, request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle_async)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", handle)
    monkeypatch.setattr(socket, "getaddrinfo", _no_network)
    monkeypatch.setattr(socket.socket, "connect", _no_network)
    monkeypatch.setattr(socket.socket, "connect_ex", _no_network)
    monkeypatch.setattr(socket.socket, "sendto", _no_network)
    monkeypatch.setattr(socket.socket, "sendmsg", _no_network)
    monkeypatch.setattr(RESTClientObject, "request", _no_network)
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


async def _no_sub_operation(*_args: object, **_kwargs: object) -> Any:
    raise RuntimeError("a read here runs no sub-operation")


async def run_handler(
    handler: Callable[..., Awaitable[Any]],
    *,
    target: Any,
    params: dict[str, Any],
    sent: list[SentRequest],
    composite_of: Any = None,
) -> tuple[list[SentRequest], str | None]:
    """Run *handler* once; return the requests it sent and its error, if any.

    *composite_of* is the connector of a composite operation: the handler
    then runs the way the dispatcher runs a composite, with that connector.
    """
    sent.clear()
    operator = Operator(
        sub="declared-reads-test",
        name="Declared reads test",
        email=None,
        raw_jwt="fake.operator.jwt",
        tenant_id=_TENANT_ID,
        tenant_role=TenantRole.OPERATOR,
    )
    run = (
        dispatch_typed(handler=handler, operator=operator, target=target, params=params)
        if composite_of is None
        else dispatch_composite(
            handler=handler,
            operator=operator,
            op_id="declared-reads-test",
            target=target,
            params=params,
            dispatch_child=_no_sub_operation,
            audit_id=uuid4(),
            connector_instance=composite_of,
        )
    )
    try:
        await asyncio.wait_for(run, HANDLER_TIME_LIMIT_S)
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
    """One typed or composite operation declared ``effect="read"``."""

    impl_id: str
    op_id: str
    handler_ref: str
    parameter_schema: Mapping[str, Any]
    composite: bool = False


def _stub_embedding_service() -> AsyncMock:
    service = AsyncMock()
    service.encode_one.return_value = [0.1] * 384
    service.encode.return_value = [[0.1] * 384]
    service.dimension = 384
    return service


async def declared_http_reads() -> list[DeclaredRead]:
    """Every built-in typed or composite read whose connector talks HTTP through ``httpx``."""
    await run_typed_op_registrars(embedding_service=_stub_embedding_service())
    async with get_sessionmaker()() as session:
        rows = (
            await session.scalars(
                select(EndpointDescriptor).where(
                    EndpointDescriptor.tenant_id.is_(None),
                    EndpointDescriptor.source_kind.in_(("typed", "composite")),
                    EndpointDescriptor.effect == "read",
                )
            )
        ).all()
    return sorted(
        (
            DeclaredRead(
                row.impl_id,
                row.op_id,
                row.handler_ref or "",
                row.parameter_schema or {},
                row.source_kind == "composite",
            )
            for row in rows
            if http_package(row.handler_ref or "") or row.op_id in NOT_RUN
        ),
        key=lambda read: read.op_id,
    )


def _bound_handler(read: DeclaredRead) -> tuple[Callable[..., Awaitable[Any]], Any, Any]:
    """The handler of *read*, its test target, and the connector of a composite."""
    classes = {impl_id: cls for (_, _, impl_id), cls in all_connectors_v2().items()}
    handler = import_handler(read.handler_ref)
    cls = classes.get(read.impl_id)
    if cls is None:
        # A connector with no class (the net tools) runs without a target.
        return handler, None, None
    if read.composite:
        return handler, example_target(read.impl_id, cls.product), cls()
    if is_unbound_method(handler, cls):
        handler = handler.__get__(cls(), cls)
    return handler, example_target(read.impl_id, cls.product), None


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


async def run_every_declared_read(sent: list[SentRequest]) -> tuple[list[DeclaredRead], RunReport]:
    """Run each declared HTTP read once and check what it sent."""
    reads = await declared_http_reads()
    report = RunReport(Counter(), {}, set(), [])
    for read in reads:
        if read.op_id in NOT_RUN:
            continue
        handler, target, composite_of = _bound_handler(read)
        params = example_params(read.op_id, read.parameter_schema)
        requests, error = await run_handler(
            handler, target=target, params=params, sent=sent, composite_of=composite_of
        )
        if not [request for request in requests if not request.login]:
            reason = NOT_REACHED.get(read.op_id)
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
    messages = [
        f"NOT_RUN names {op_id}, which is no declared read here; take it off the list"
        for op_id in sorted(set(NOT_RUN) - {read.op_id for read in reads})
    ]
    messages += [
        f"NOT_REACHED names {op_id}, which sends a request or is no declared read here; "
        "take it off the list"
        for op_id in sorted(set(NOT_REACHED) - set(report.not_reached))
    ]
    messages += [
        f"NON_GET_READS names {op_id}, which sends no request other than GET or HEAD; "
        "take it off the list"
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


def _fake_read(
    method: str, path: str = "/api/things", body: Any = None
) -> Callable[..., Awaitable[Any]]:
    """A fake operation declared a read whose handler sends *method* to *path*."""

    async def handler(operator: Operator, target: Any, params: dict[str, Any]) -> Any:
        async with httpx.AsyncClient(base_url="https://target.example.com") as client:
            return (await client.request(method, path, json=body)).json()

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


@pytest.mark.asyncio
async def test_a_write_command_on_the_allowed_path_fails(sent: list[SentRequest]) -> None:
    body = {"method": "user_del", "params": [["alice"], {}], "id": 0}
    handler = _fake_read("POST", "/ipa/session/json", body)
    requests, _ = await run_handler(handler, target=None, params={}, sent=sent)

    assert check_requests("freeipa.user.show", requests) == [
        "freeipa.user.show is declared a read but sends POST /ipa/session/json user_del"
    ]


@pytest.mark.asyncio
async def test_a_graphql_mutation_sent_as_a_read_fails(sent: list[SentRequest]) -> None:
    body = {"query": "mutation { deleteProjectV2(input: {}) { clientMutationId } }"}
    handler = _fake_read("POST", "/graphql", body)
    requests, _ = await run_handler(handler, target=None, params={}, sent=sent)

    assert check_requests("gh.composite.project_view", requests) == [
        "gh.composite.project_view is declared a read but sends POST /graphql mutation"
    ]
