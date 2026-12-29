# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A topology refresh that cannot read its target says what to fix.

The connector of these tests raises the error a real one raises. The real
refresh service, REST route, console route and MCP tool run on top of it.
Each case checks four things: the status and code, that no text of the
error reaches the answer, the log or an audit row, that the graph stays as
it was, and that a failure of MEHO's own is still a 500.
"""

from __future__ import annotations

import asyncio
import html
import json
import ssl
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, ClassVar
from unittest.mock import patch

import asyncssh
import httpx
import hvac.exceptions
import pytest
from fastapi import HTTPException
from kubernetes_asyncio.client.exceptions import ApiException
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from tenacity import wait_none

from meho_backplane.auth.jwt import clear_jwks_cache
from meho_backplane.auth.operator import PrincipalKind
from meho_backplane.auth.principal_block import (
    PrincipalBlockedStepError,
    PrincipalBlockUnavailableError,
)
from meho_backplane.auth.vault import VaultUnreachableError
from meho_backplane.connectors._shared.authenticated_tls import InsecureTransportError
from meho_backplane.connectors._shared.dial_guard import DialHostUnresolvedError
from meho_backplane.connectors._shared.url_safety import UnsafePathSegmentError
from meho_backplane.connectors._shared.vault_creds import (
    OperatorTokenRequiredError,
    SecretRefScopeError,
    TargetSecretForbiddenError,
    TargetSecretNotFoundError,
    TargetSecretReadFailedError,
    TargetSecretUnconfiguredError,
    VaultCredentialsReadError,
)
from meho_backplane.connectors._shared.vcf_auth import ConnectorAuthError
from meho_backplane.connectors.adapters import http as http_adapter
from meho_backplane.connectors.adapters.http import HttpConnector
from meho_backplane.connectors.adapters.ssh import (
    ConnectorLoginRequiredError,
    SshHostKeyUnpinnedError,
    SshTargetChangedError,
)
from meho_backplane.connectors.base import Connector, ConnectorUpstreamError
from meho_backplane.connectors.resolver import AmbiguousConnectorResolution, NoMatchingConnector
from meho_backplane.connectors.schemas import NodeHint, TopologyHints
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AuditLog, GraphNode, Target
from meho_backplane.mcp.server import (
    McpInternalError,
    McpInvalidParamsError,
    McpPermissionDeniedError,
)
from meho_backplane.mcp.tools.topology_refresh import _refresh_handler
from meho_backplane.operations._handler_resolve import (
    get_or_create_connector_instance,
    reset_connector_instance_cache,
)
from meho_backplane.operations._target_freshness import TargetChangedDuringCallError
from meho_backplane.settings import get_settings
from meho_backplane.targets.caller_view import WHOLE_TENANT, bound_target_view
from meho_backplane.targets.ssrf_guard import TargetDestinationBlockedError
from meho_backplane.topology.refresh import refresh_target_topology
from meho_backplane.topology.refresh_errors import (
    DISCOVERY_FAILED_NOTE,
    refresh_failure,
)

from .conftest import keep_log_events
from .test_connectors_http_other_host_tls import _make_ca, _server_context
from .test_topology_refresh_read_scope import (
    _AGENT,
    _OTHER_TENANT_ID,
    _PERSON,
    _PRODUCT,
    _TENANT_ID,
    _bff_env,  # noqa: F401  (autouse fixture)
    _console_refresh,
    _env,  # noqa: F401  (autouse fixture)
    _grant,
    _operator,
    _register_target,
    _rest_refresh,
)

_SECRET = "Made-Up-Pa55-for-B184"
_REF = f"tenants/{_TENANT_ID}/box"
_URL = f"https://root:{_SECRET}@box.example.test/api?token={_SECRET}"


class _FailingConnector(Connector):
    """Raises ``error`` when it reads the target, else reports one VM."""

    product = _PRODUCT
    error: ClassVar[Callable[[], Exception] | None] = None
    calls: ClassVar[int] = 0

    async def fingerprint(self, target: Any) -> Any:  # pragma: no cover - unused
        raise NotImplementedError

    async def probe(self, target: Any) -> Any:  # pragma: no cover - unused
        raise NotImplementedError

    async def execute(
        self, target: Any, op_id: str, params: dict[str, Any]
    ) -> Any:  # pragma: no cover - unused
        raise NotImplementedError

    async def discover_topology(self, target: Any) -> TopologyHints:
        type(self).calls += 1
        if type(self).error is not None:
            raise type(self).error()
        return TopologyHints(
            discovered_at=datetime.now(UTC),
            nodes=(NodeHint(kind="vm", name=f"vm-of-{target.name}"),),
        )


@pytest.fixture(autouse=True)
def _failing_connector(_env: None) -> Iterator[None]:  # noqa: F811
    _FailingConnector.error = None
    _FailingConnector.calls = 0
    with patch("meho_backplane.topology.refresh.resolve_connector", return_value=_FailingConnector):
        yield


def _raised_from(outer: Exception, cause: BaseException) -> Exception:
    outer.__cause__ = cause
    return outer


def _untrusted_certificate() -> ssl.SSLCertVerificationError:
    return ssl.SSLCertVerificationError(1, f"CERTIFICATE_VERIFY_FAILED {_SECRET}")


def _http_error(status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", _URL)
    response = httpx.Response(status, request=request, text=f'{{"password": "{_SECRET}"}}')
    return httpx.HTTPStatusError(f"{status} for {_URL}", request=request, response=response)


def _auth_error() -> ConnectorAuthError:
    return ConnectorAuthError(f"login with {_SECRET} failed", status_code=401, cause="login")


#: name -> (the error of the connector, status, code, a word of the text)
_CASES: dict[str, tuple[Callable[[], Exception], int, str, str]] = {
    # TLS
    "untrusted certificate": (
        lambda: _raised_from(httpx.ConnectError(_SECRET), _untrusted_certificate()),
        502,
        "connector_tls_verify_failed",
        "tls_ca_pin",
    ),
    "untrusted certificate behind a connector error": (
        lambda: _raised_from(RuntimeError(_SECRET), _untrusted_certificate()),
        502,
        "connector_tls_verify_failed",
        "tls_ca_pin",
    ),
    "certificate check turned off": (
        lambda: InsecureTransportError("the target turns the certificate check off"),
        424,
        "connector_insecure_transport",
        "certificate check off",
    ),
    # Scope and rights
    "secret outside the tenant folder": (
        lambda: TargetSecretForbiddenError(
            target_name="box", secret_ref=_REF, refused_by="tenant_scope"
        ),
        424,
        "connector_vault_forbidden",
        "secret",
    ),
    "secret reference the caller may not name": (
        lambda: SecretRefScopeError(
            param="secret_ref", secret_ref=f"tenants/{_SECRET}", reason="outside the tenant"
        ),
        424,
        "target_credentials_unreadable",
        "outside the tenant",
    ),
    "read refused": (lambda: _http_error(403), 502, "connector_http_403", "right to read"),
    "kubernetes read refused": (
        lambda: ApiException(status=403, reason=_SECRET),
        502,
        "connector_http_403",
        "right to read",
    ),
    "blocked login": (
        lambda: PrincipalBlockedStepError(unavailable=False),
        403,
        "policy_denied",
        "blocked",
    ),
    "address MEHO may not call": (
        lambda: TargetDestinationBlockedError("the address is not allowed"),
        424,
        "target_address_refused",
        "not allowed",
    ),
    "certificate check turned off, behind a connector error": (
        lambda: _raised_from(
            RuntimeError(_SECRET),
            InsecureTransportError("the target turns the certificate check off"),
        ),
        424,
        "connector_insecure_transport",
        "certificate check off",
    ),
    "blocked login behind a connector error": (
        lambda: _raised_from(RuntimeError(_SECRET), PrincipalBlockedStepError(unavailable=False)),
        403,
        "policy_denied",
        "blocked",
    ),
    # Credentials
    "no login on the target": (
        lambda: TargetSecretUnconfiguredError(target_name="box"),
        424,
        "target_no_login",
        "no login configured",
    ),
    "no secret in Vault": (
        lambda: TargetSecretNotFoundError(target_name="box", secret_ref=_REF),
        424,
        "target_secret_not_found",
        "Store the credential",
    ),
    "missing secret behind a connector error": (
        lambda: _raised_from(
            RuntimeError(_SECRET), TargetSecretNotFoundError(target_name="box", secret_ref=_REF)
        ),
        424,
        "target_secret_not_found",
        "Store the credential",
    ),
    "field missing in the secret": (
        lambda: VaultCredentialsReadError("target 'box' has no field 'username'"),
        424,
        "target_credentials_unreadable",
        "no field 'username'",
    ),
    "no token of a person for the secret": (
        lambda: OperatorTokenRequiredError("target 'box' needs the login of a person"),
        424,
        "target_credentials_unreadable",
        "needs the login of a person",
    ),
    "login refused": (_auth_error, 502, "connector_auth_failed", "refused MEHO's login"),
    "login refused with 401": (
        lambda: _http_error(401),
        502,
        "connector_auth_failed",
        "refused MEHO's login",
    ),
    "ssh login refused": (
        lambda: asyncssh.PermissionDenied(_SECRET),
        502,
        "connector_auth_failed",
        "refused MEHO's login",
    ),
    "vault cannot be reached": (
        lambda: VaultUnreachableError(_SECRET),
        502,
        "secret_store_error",
        "secret store",
    ),
    "vault read cut off": (
        lambda: TargetSecretReadFailedError(target_name="box", cause=TimeoutError(_SECRET)),
        502,
        "secret_store_error",
        "secret store",
    ),
    "vault server error": (
        lambda: hvac.exceptions.InternalServerError(_SECRET),
        502,
        "secret_store_error",
        "secret store",
    ),
    # Other preconditions
    "no pinned host key": (
        lambda: SshHostKeyUnpinnedError("box"),
        424,
        "ssh_host_key_unpinned",
        "known_hosts",
    ),
    "no pinned host key, behind a connector error": (
        lambda: _raised_from(RuntimeError(_SECRET), SshHostKeyUnpinnedError("box")),
        424,
        "ssh_host_key_unpinned",
        "known_hosts",
    ),
    "target changed meanwhile, behind a connector error": (
        lambda: _raised_from(RuntimeError(_SECRET), TargetChangedDuringCallError()),
        424,
        "target_changed",
        "Run it again",
    ),
    "no login of a person": (
        lambda: ConnectorLoginRequiredError(_SECRET),
        424,
        "connector_login_required",
        "Give the caller a login",
    ),
    "target changed meanwhile": (
        lambda: SshTargetChangedError("box"),
        424,
        "target_changed",
        "Run it again",
    ),
    "setting not supported": (
        lambda: NotImplementedError(_SECRET),
        424,
        "connector_unsupported",
        "auth_model",
    ),
    # The target did not answer, or not with what the connector needs
    "unknown host name": (
        lambda: DialHostUnresolvedError("the name has no address"),
        502,
        "target_name_unresolved",
        "DNS",
    ),
    "timeout": (
        lambda: httpx.ReadTimeout(_SECRET),
        502,
        "connector_unreachable",
        "did not answer in time",
    ),
    "connection refused": (
        lambda: ConnectionRefusedError(_SECRET),
        502,
        "connector_unreachable",
        "no connection",
    ),
    "server error of the target": (
        lambda: _http_error(503),
        502,
        "connector_error",
        "HTTP status 503",
    ),
    "answer with a status of another client": (
        lambda: ConnectorUpstreamError(_SECRET, http_status=500, upstream_message=_SECRET),
        502,
        "connector_error",
        "HTTP status 500",
    ),
    "a sentence the connector wrote itself": (
        lambda: UnsafePathSegmentError("dot_segment"),
        502,
        "connector_error",
        "a URL path part is not safe to send",
    ),
    "answer in the wrong shape": (
        lambda: ValueError(f"expected a list, got {_SECRET}"),
        502,
        "connector_error",
        "ValueError",
    ),
    "empty error": (RuntimeError, 502, "connector_error", "RuntimeError"),
}


async def _graph() -> list[tuple[uuid.UUID, str, bool]]:
    async with get_sessionmaker()() as session:
        rows = (await session.execute(select(GraphNode).order_by(GraphNode.name))).scalars()
        return [(row.tenant_id, row.name, row.last_seen is not None) for row in rows]


async def _audit_text() -> str:
    async with get_sessionmaker()() as session:
        rows = (await session.execute(select(AuditLog))).scalars().all()
        return json.dumps([[row.method, row.path, row.payload] for row in rows], default=str)


@pytest.mark.parametrize("case", _CASES)
def test_rest_answers_what_to_fix_and_keeps_the_graph(case: str) -> None:
    error, status, code, word = _CASES[case]
    asyncio.run(_register_target("box"))
    assert _rest_refresh("box", sub=_PERSON, kind=None).status_code == 200
    before = asyncio.run(_graph())
    audit_before = asyncio.run(_audit_text())
    assert [name for _, name, _ in before] == ["vm-of-box"]
    _FailingConnector.error = error
    clear_jwks_cache()  # the next sign-in has a new key

    with keep_log_events() as logs:
        response = _rest_refresh("box", sub=_PERSON, kind=None)

    assert response.status_code == status, response.text
    detail = response.json()["detail"]
    assert detail["error"] == code
    assert word in detail["message"]
    assert "did not change" in detail["message"]
    assert _SECRET not in response.text
    assert _SECRET not in json.dumps(logs, default=str)
    [line] = [log for log in logs if log["event"] == "topology_refresh_failed"]
    assert (line["error_code"], line["status_code"]) == (code, status)
    assert asyncio.run(_graph()) == before
    assert asyncio.run(_audit_text()) == audit_before


@pytest.mark.parametrize("case", ["untrusted certificate", "no secret in Vault", "login refused"])
def test_console_shows_what_to_fix(case: str) -> None:
    error, status, code, word = _CASES[case]
    asyncio.run(_register_target("box"))
    _FailingConnector.error = error

    response = _console_refresh("box", sub=_PERSON, kind=None)

    assert response.status_code == status, response.text
    assert response.headers["content-type"].startswith("text/html")
    assert response.headers["x-meho-fragment"] == "refresh-error"
    assert 'data-test="refresh-failed"' in response.text
    assert f'data-error-code="{code}"' in response.text
    assert word in html.unescape(response.text)
    assert _SECRET not in response.text


@pytest.mark.parametrize(
    ("raised", "status", "code"),
    [
        (NoMatchingConnector("no connector for 'scopetopo'"), 422, "no_matching_connector"),
        (
            AmbiguousConnectorResolution("tie", candidates=[("p", "1", "a"), ("p", "1", "b")]),
            409,
            "ambiguous_connector",
        ),
    ],
)
def test_console_shows_a_missing_or_ambiguous_connector(
    raised: Exception, status: int, code: str
) -> None:
    asyncio.run(_register_target("box"))
    with patch("meho_backplane.topology.refresh.resolve_connector", side_effect=raised):
        response = _console_refresh("box", sub=_PERSON, kind=None)

    assert response.status_code == status, response.text
    assert f'data-error-code="{code}"' in response.text


@pytest.mark.parametrize(
    ("case", "kind"),
    [
        ("untrusted certificate", McpInternalError),
        ("no secret in Vault", McpInvalidParamsError),
        ("blocked login", McpPermissionDeniedError),
    ],
)
async def test_mcp_tool_gives_the_same_code(
    case: str, kind: type[Exception], monkeypatch: pytest.MonkeyPatch
) -> None:
    error, _, code, word = _CASES[case]
    monkeypatch.setenv("TOPOLOGY_ESTATE_GRAPH", "true")
    get_settings.cache_clear()
    await _register_target("box")
    _FailingConnector.error = error

    with pytest.raises(kind) as caught, bound_target_view(WHOLE_TENANT):
        await _refresh_handler(_operator(_PERSON, PrincipalKind.USER), {"target": "box"})

    assert type(caught.value) is kind
    assert str(caught.value).startswith(f"{code}: ")
    assert word in str(caught.value)
    assert caught.value.data["error"] == code
    assert _SECRET not in json.dumps([str(caught.value), caught.value.data])


@pytest.mark.parametrize("case", ["no secret in Vault", "secret outside the tenant folder"])
def test_an_agent_does_not_see_where_the_secret_is(case: str) -> None:
    error, status, code, _ = _CASES[case]
    asyncio.run(_register_target("box"))
    asyncio.run(_grant("auto-execute"))
    _FailingConnector.error = error

    response = _rest_refresh("box", sub=_AGENT, kind="agent")

    assert response.status_code == status, response.text
    assert response.json()["detail"]["error"] == code
    assert _REF not in response.text


def test_an_agent_does_not_see_the_text_of_a_credential_error() -> None:
    asyncio.run(_register_target("box"))
    asyncio.run(_grant("auto-execute"))
    _FailingConnector.error = lambda: VaultCredentialsReadError(f"bad reference {_REF}")

    response = _rest_refresh("box", sub=_AGENT, kind="agent")

    assert response.status_code == 424, response.text
    assert response.json()["detail"]["error"] == "target_credentials_unreadable"
    assert _REF not in response.text


async def _register_in_the_other_tenant(name: str) -> uuid.UUID:
    async with get_sessionmaker()() as session, session.begin():
        target = Target(
            id=uuid.uuid4(),
            tenant_id=_OTHER_TENANT_ID,
            name=name,
            aliases=[],
            product=_PRODUCT,
            host="other-tenant.example.test",
        )
        session.add(target)
        session.add(
            GraphNode(
                tenant_id=_OTHER_TENANT_ID,
                target_id=target.id,
                kind="vm",
                name="vm-of-the-other-tenant",
                discovered_by=_PRODUCT,
                last_seen=datetime.now(UTC),
            )
        )
        return target.id


def test_a_target_of_another_tenant_is_not_found_and_never_read() -> None:
    asyncio.run(_register_in_the_other_tenant("theirs"))
    _FailingConnector.error = _CASES["untrusted certificate"][0]

    response = _rest_refresh("theirs", sub=_PERSON, kind=None)

    assert response.status_code == 404, response.text
    assert "other-tenant.example.test" not in response.text
    assert _FailingConnector.calls == 0


def test_a_failure_names_only_the_target_of_the_caller() -> None:
    """Both tenants have a target with this name; the answer is about the caller's."""
    asyncio.run(_register_target("box"))
    other_id = asyncio.run(_register_in_the_other_tenant("box"))
    before = asyncio.run(_graph())
    _FailingConnector.error = _CASES["untrusted certificate"][0]

    with keep_log_events() as logs:
        response = _rest_refresh("box", sub=_PERSON, kind=None)

    assert response.status_code == 502, response.text
    assert "box.example.test" in response.text
    assert "other-tenant.example.test" not in response.text
    assert str(other_id) not in json.dumps(logs, default=str)
    assert asyncio.run(_graph()) == before


def test_a_failure_of_mehos_own_database_is_not_blamed_on_the_target() -> None:
    """The reconcile fails on a connection error, not the read of the target."""
    asyncio.run(_register_target("box"))
    broken = OperationalError("INSERT", {}, ConnectionRefusedError("database is down"))

    with (
        patch("meho_backplane.topology.refresh._apply_reconcile", side_effect=broken),
        pytest.raises(OperationalError),
    ):
        _rest_refresh("box", sub=_PERSON, kind=None)


def _unreadable_block_list() -> Exception:
    return PrincipalBlockedStepError(unavailable=True)


@pytest.mark.parametrize(
    "error",
    [
        _unreadable_block_list,
        PrincipalBlockUnavailableError,
        lambda: _raised_from(RuntimeError(_SECRET), _unreadable_block_list()),
    ],
    ids=["a step", "the check", "behind a connector error"],
)
def test_an_unreadable_block_list_is_never_a_blocked_login(
    error: Callable[[], Exception],
) -> None:
    """The app answers this type with 503 ``principal_block_check_unavailable``."""
    asyncio.run(_register_target("box"))
    _FailingConnector.error = error

    with pytest.raises(PrincipalBlockUnavailableError):
        _rest_refresh("box", sub=_PERSON, kind=None)

    assert asyncio.run(_graph()) == []


@pytest.mark.parametrize(
    "error",
    [_unreadable_block_list(), HTTPException(503, detail="made up")],
    ids=["block list", "an answer MEHO chose"],
)
@pytest.mark.parametrize("wrapped", [False, True])
async def test_a_failure_of_mehos_own_gets_no_answer(error: Exception, wrapped: bool) -> None:
    target = await _register_target("box")
    raised = _raised_from(RuntimeError(_SECRET), error) if wrapped else error
    raised.add_note(DISCOVERY_FAILED_NOTE)
    operator = _operator(_PERSON, PrincipalKind.USER)

    assert await refresh_failure(raised, target=target, operator=operator) is None


async def test_an_error_from_outside_the_read_gets_no_answer() -> None:
    target = await _register_target("box")
    operator = _operator(_PERSON, PrincipalKind.USER)

    assert await refresh_failure(OSError(_SECRET), target=target, operator=operator) is None


def _certificate_error_of_the_read() -> httpx.ConnectError:
    error = _raised_from(httpx.ConnectError(_SECRET), _untrusted_certificate())
    error.add_note(DISCOVERY_FAILED_NOTE)
    assert isinstance(error, httpx.ConnectError)
    return error


@pytest.mark.parametrize(
    "presented", [None, {"issuer": "CN=new-ca", "subject": "CN=box", "sha256": "AB:CD"}]
)
async def test_an_old_ca_pin_is_named_as_the_reason(presented: dict[str, str] | None) -> None:
    target = await _register_target("box")
    target.tls_ca_pin = "made-up-pin"
    with patch(
        "meho_backplane.operations._dispatch.http_errors.probe_presented_leaf",
        return_value=presented,
    ):
        failure = await refresh_failure(
            _certificate_error_of_the_read(),
            target=target,
            operator=_operator(_PERSON, PrincipalKind.USER),
        )

    assert failure is not None
    assert (failure.status_code, failure.error) == (502, "connector_tls_verify_failed")
    assert "does not match the tls_ca_pin" in failure.message
    assert failure.extras["presented_certificate"] == presented
    assert _SECRET not in str(failure) and "made-up-pin" not in str(failure)


class _HttpsConnector(HttpConnector):
    """A connector as the real ones are, which signs in at ``login_url`` first."""

    product = _PRODUCT
    names_its_logins = True
    login_url: ClassVar[str] = ""

    async def auth_headers(self, target: Any, operator: Any) -> dict[str, str]:
        return {}

    async def fingerprint(self, target: Any, operator: Any = None) -> Any:
        raise NotImplementedError

    async def probe(self, target: Any) -> Any:
        raise NotImplementedError

    async def execute(self, target: Any, op_id: str, params: dict[str, Any]) -> Any:
        raise NotImplementedError

    async def discover_topology(self, target: Any, *, operator: Any = None) -> TopologyHints:
        await self._get_json(target, type(self).login_url, operator=operator)
        raise AssertionError("the certificate check passed")


@pytest.mark.parametrize("host", ["login.example.test", "box.example.test"])
async def test_a_bad_certificate_names_the_host_that_showed_it(
    host: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A real handshake: a sign-in host is not blamed on the settings of the target."""

    async def _public(host: str, port: int | None = None) -> None:
        del host, port

    monkeypatch.setattr(http_adapter, "_pin_target_addresses", lambda *_a, **_k: ["127.0.0.1"])
    monkeypatch.setattr(http_adapter, "assert_public_destination_async", _public)
    monkeypatch.setattr(HttpConnector._request_json.retry, "wait", wait_none())
    server = await asyncio.start_server(
        lambda _reader, writer: writer.close(),
        "127.0.0.1",
        0,
        ssl=_server_context(_make_ca("meho-test-unknown-ca"), host, tmp_path),
    )
    port = server.sockets[0].getsockname()[1]
    target = await _register_target("box")
    own = host == target.host
    target.port = port if own else 443
    operator = _operator(_PERSON, PrincipalKind.USER)
    monkeypatch.setattr(_HttpsConnector, "login_url", f"https://{host}:{port}/token")
    reset_connector_instance_cache()
    try:
        with (
            patch(
                "meho_backplane.topology.refresh.resolve_connector", return_value=_HttpsConnector
            ),
            patch(
                "meho_backplane.topology.refresh_errors.resolve_connector",
                return_value=_HttpsConnector,
            ),
        ):
            with pytest.raises(httpx.ConnectError) as caught:
                await refresh_target_topology(target, operator)
            failure = await refresh_failure(caught.value, target=target, operator=operator)
    finally:
        await get_or_create_connector_instance(_HttpsConnector).aclose()
        reset_connector_instance_cache()
        server.close()
        await server.wait_closed()

    assert failure is not None
    assert (failure.status_code, failure.error) == (502, "connector_tls_verify_failed")
    assert failure.extras["host"] == host
    assert host in failure.message
    assert ("tls_ca_pin" in failure.message) is own
