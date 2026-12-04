# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A Keycloak target under another name or address that serves MEHO's login keys.

``meho_backplane.targets.keycloak_same_login`` reads the public key list of
MEHO's own login realm (``meho``, from ``https://keycloak.test/realms/meho``)
and the list of the same realm on the target. A key in both lists marks the
target as MEHO's own login system. Until the check has run, a Keycloak
target counts as high risk.

The register and change routes run as the web console runs them (at once).
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
import respx
from fastapi.testclient import TestClient
from sqlalchemy import select

from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.connectors.base import Connector
from meho_backplane.connectors.registry import register_connector_v2
from meho_backplane.connectors.schemas import FingerprintResult, OperationResult, ProbeResult
from meho_backplane.connectors.targets.ops import TARGETS_REGISTRY_CONNECTOR_ID
from meho_backplane.connectors.targets.probe import (
    TARGETS_PROBE_OP_ID,
    register_targets_probe_operation,
)
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AuditLog
from meho_backplane.db.models import Target as TargetORM
from meho_backplane.operations.meta_tools import call_operation
from meho_backplane.targets import keycloak_same_login
from meho_backplane.targets.high_risk import high_risk_view, is_high_risk

from ._oidc_jwt_helpers import (
    DEFAULT_TENANT_ID,
    make_rsa_keypair,
    mock_discovery_and_jwks,
    public_jwks,
)
from ._targets_helpers import (
    _admin_token,
    _build_app,
    _empty_connector_registry,  # noqa: F401
    _insert_target,
    _isolated_jwks_cache,  # noqa: F401
    _settings_env,  # noqa: F401
)

_LOGIN_KEY = make_rsa_keypair("meho-login-kid")
_OTHER_KEY = make_rsa_keypair("other-kid")
_ALIAS = "kc-alias.test"
_SECOND = "kc-second.test"

Routes = dict[str, httpx.Response | Exception]


def _certs_url(host: str) -> str:
    return f"https://{host}/realms/meho/protocol/openid-connect/certs"


def _same_keys() -> httpx.Response:
    return httpx.Response(200, json=public_jwks(_OTHER_KEY, _LOGIN_KEY))


def _other_keys() -> httpx.Response:
    return httpx.Response(200, json=public_jwks(_OTHER_KEY))


def _unreachable() -> Exception:
    return httpx.ConnectError("connection refused")


@pytest.fixture
def client() -> Iterator[TestClient]:
    yield TestClient(_build_app())


def _call(
    client: TestClient, method: str, path: str, body: Any = None, routes: Routes | None = None
) -> tuple[httpx.Response, list[httpx.Request]]:
    """Send one request; *routes* answers the key lists of the target hosts.

    Returns the answer and the requests MEHO sent to the target hosts.
    """
    headers = {"Authorization": f"Bearer {_admin_token(_LOGIN_KEY)}"}
    sent: list[httpx.Request] = []
    with respx.mock as mock_router:
        mock_discovery_and_jwks(mock_router, public_jwks(_LOGIN_KEY))
        for host, answer in (routes or {}).items():
            route = mock_router.get(_certs_url(host))
            if isinstance(answer, Exception):
                route.mock(side_effect=answer)
            else:
                route.mock(return_value=answer)
        response = client.request(method, path, json=body, headers=headers)
        sent = [
            call.request for call in mock_router.calls if call.request.url.host != "keycloak.test"
        ]
    return response, sent


def _keycloak(name: str, host: str, **more: Any) -> dict[str, Any]:
    return {
        "name": name,
        "product": "keycloak",
        "host": host,
        "extras": {"managed_realm": "apps"},
        **more,
    }


def _create(client: TestClient, body: dict[str, Any], answer: httpx.Response | Exception) -> Any:
    response, sent = _call(client, "POST", "/api/v1/targets", body, {body["host"]: answer})
    assert response.status_code == 201, response.text
    return response.json(), sent


async def _stored(name: str) -> TargetORM:
    async with get_sessionmaker()() as session:
        row = (await session.execute(select(TargetORM).where(TargetORM.name == name))).scalar_one()
    return row


# --- 1. Same login keys ---------------------------------------------------------


async def test_a_target_that_serves_a_key_of_meho_login_realm_is_marked(
    client: TestClient,
) -> None:
    created, sent = _create(client, _keycloak("alias", _ALIAS), _same_keys())

    assert (created["high_risk"], created["high_risk_source"]) == (True, "meho")
    row = await _stored("alias")
    assert (row.high_risk, row.high_risk_source) == (True, "meho")
    assert row.login_keys_checked_at is not None
    assert len(sent) == 1
    assert "authorization" not in sent[0].headers


async def test_the_check_uses_the_target_tls_server_name(client: TestClient) -> None:
    _, sent = _create(
        client, _keycloak("alias", _ALIAS, tls_server_name="kc-cert.test"), _same_keys()
    )

    assert sent[0].extensions.get("sni_hostname") == "kc-cert.test"
    assert (await _stored("alias")).high_risk is True


# --- 2. Other login keys --------------------------------------------------------


async def test_a_target_with_that_realm_and_other_keys_is_not_marked(client: TestClient) -> None:
    created, _ = _create(client, _keycloak("other", _ALIAS), _other_keys())

    assert (created["high_risk"], created["high_risk_source"]) == (False, None)
    row = await _stored("other")
    assert (row.high_risk, row.high_risk_source) == (False, None)
    assert row.login_keys_checked_at is not None
    assert is_high_risk(row) is False


async def test_the_same_key_id_with_another_key_is_not_the_same_key(client: TestClient) -> None:
    look_alike = make_rsa_keypair("meho-login-kid")
    answer = httpx.Response(200, json=public_jwks(look_alike))

    _create(client, _keycloak("other", _ALIAS), answer)

    row = await _stored("other")
    assert row.high_risk is False
    assert row.login_keys_checked_at is not None


# --- 3. No such realm -----------------------------------------------------------


async def test_a_target_without_that_realm_is_not_marked_and_is_checked(
    client: TestClient,
) -> None:
    _create(client, _keycloak("other", _ALIAS), httpx.Response(404, json={"error": "x"}))

    row = await _stored("other")
    assert (row.high_risk, row.login_keys_checked_at is not None) == (False, True)
    assert is_high_risk(row) is False


# --- 4. Cannot be reached -------------------------------------------------------


@pytest.mark.parametrize(
    "answer",
    [_unreachable(), httpx.Response(503), httpx.Response(200, json={"no": "keys"})],
    ids=["no-connection", "server-error", "no-key-list"],
)
async def test_a_target_that_cannot_be_checked_still_counts_as_high_risk(
    client: TestClient, answer: httpx.Response | Exception
) -> None:
    created, _ = _create(client, _keycloak("far", _ALIAS), answer)

    assert (created["high_risk"], created["high_risk_source"]) == (True, "meho")
    row = await _stored("far")
    assert (row.high_risk, row.login_keys_checked_at) == (False, None)
    assert is_high_risk(row) is True


# --- 5. Before any check --------------------------------------------------------


async def test_a_new_keycloak_target_before_any_check_is_high_risk() -> None:
    row = await _insert_target(name="new-kc", product="keycloak", host=_ALIAS)

    assert row.login_keys_checked_at is None
    assert is_high_risk(row) is True
    assert high_risk_view(row) == (True, "meho")
    checked = SimpleNamespace(
        product="keycloak",
        host=_ALIAS,
        fqdn=None,
        tls_server_name=None,
        high_risk=False,
        login_keys_checked_at=datetime.now(UTC),
    )
    assert is_high_risk(checked) is False
    linux = SimpleNamespace(**{**vars(checked), "product": "linux", "login_keys_checked_at": None})
    assert is_high_risk(linux) is False


# --- 6. A host change -----------------------------------------------------------


async def test_a_host_change_resets_the_check(client: TestClient) -> None:
    _create(client, _keycloak("kc", _ALIAS), _other_keys())
    assert (await _stored("kc")).login_keys_checked_at is not None

    response, _ = _call(
        client, "PATCH", "/api/v1/targets/kc", {"host": _SECOND}, {_SECOND: _unreachable()}
    )

    assert response.status_code == 200, response.text
    row = await _stored("kc")
    assert (row.high_risk, row.login_keys_checked_at) == (False, None)
    assert is_high_risk(row) is True


async def test_a_host_change_runs_the_check_again(client: TestClient) -> None:
    _create(client, _keycloak("kc", _ALIAS), _other_keys())

    response, sent = _call(
        client, "PATCH", "/api/v1/targets/kc", {"host": _SECOND}, {_SECOND: _same_keys()}
    )

    assert response.status_code == 200, response.text
    assert [request.url.host for request in sent] == [_SECOND]
    row = await _stored("kc")
    assert (row.high_risk, row.high_risk_source) == (True, "meho")


async def test_a_change_of_other_fields_keeps_the_check(client: TestClient) -> None:
    _create(client, _keycloak("kc", _ALIAS), _other_keys())
    before = (await _stored("kc")).login_keys_checked_at

    response, sent = _call(client, "PATCH", "/api/v1/targets/kc", {"aliases": ["kc-two"]}, {})

    assert response.status_code == 200, response.text
    assert sent == []
    assert (await _stored("kc")).login_keys_checked_at == before


async def test_a_mark_from_the_check_stays_after_a_host_change(client: TestClient) -> None:
    _create(client, _keycloak("kc", _ALIAS), _same_keys())

    _call(client, "PATCH", "/api/v1/targets/kc", {"host": _SECOND}, {_SECOND: _other_keys()})

    row = await _stored("kc")
    assert (row.high_risk, row.high_risk_source) == (True, "meho")


async def test_another_product_is_never_checked(client: TestClient) -> None:
    response, sent = _call(
        client,
        "POST",
        "/api/v1/targets",
        {"name": "web", "product": "linux", "host": _ALIAS},
        {_ALIAS: _same_keys()},
    )

    assert response.status_code == 201, response.text
    assert sent == []
    row = await _stored("web")
    assert (row.high_risk, row.login_keys_checked_at) == (False, None)


# --- 7. The probe and its audit row ---------------------------------------------


@pytest_asyncio.fixture
async def _probe_op(_empty_connector_registry: None) -> AsyncIterator[None]:  # noqa: F811
    service = AsyncMock()
    service.encode_one.return_value = [0.1] * 384
    service.encode.return_value = [[0.1] * 384]
    service.dimension = 384
    await register_targets_probe_operation(embedding_service=service)

    class _FakeKeycloak(Connector):
        product = "keycloak"

        async def probe(self, target: Any) -> ProbeResult:
            raise NotImplementedError

        async def fingerprint(self, target: Any, operator: Any = None) -> FingerprintResult:  # type: ignore[override]
            return FingerprintResult(
                vendor="Keycloak",
                product="keycloak",
                version="26.1.0",
                reachable=True,
                probed_at=datetime(2026, 12, 1, tzinfo=UTC),
                probe_method="realm",
            )

        async def execute(self, target: Any, op_id: str, params: dict[str, Any]) -> OperationResult:  # type: ignore[override]
            raise NotImplementedError

    register_connector_v2(
        product="keycloak", version="26.x", impl_id="keycloak-fake", cls=_FakeKeycloak
    )
    yield


def _answer(same: bool | None) -> Callable[[Any], Any]:
    async def _same_login_keys(target: Any) -> bool | None:
        return same

    return _same_login_keys


async def _probe_audit_payloads() -> list[dict[str, Any]]:
    async with get_sessionmaker()() as session:
        rows = (await session.execute(select(AuditLog))).scalars().all()
    payloads = [row.payload or {} for row in rows]
    return [payload for payload in payloads if payload.get("op_id") == TARGETS_PROBE_OP_ID]


@pytest.mark.usefixtures("_probe_op")
@pytest.mark.parametrize(
    ("same", "named"),
    [(True, "same_login_keys"), (False, "other_login_keys"), (None, "not_checked")],
)
async def test_the_probe_runs_the_check_and_its_audit_row_names_the_result(
    monkeypatch: pytest.MonkeyPatch, same: bool | None, named: str
) -> None:
    monkeypatch.setattr(keycloak_same_login, "same_login_keys", _answer(same))
    await _insert_target(name="kc", product="keycloak", host=_ALIAS)
    operator = Operator(
        sub="agent-1",
        name=None,
        email=None,
        raw_jwt="fixture-jwt-not-real",
        tenant_id=uuid.UUID(DEFAULT_TENANT_ID),
        tenant_role=TenantRole.OPERATOR,
        principal_kind=PrincipalKind.AGENT,
    )

    result = await call_operation(
        operator,
        {
            "connector_id": TARGETS_REGISTRY_CONNECTOR_ID,
            "op_id": TARGETS_PROBE_OP_ID,
            "params": {"name": "kc"},
        },
    )

    assert result["status"] == "ok", result
    assert [payload.get("login_keys") for payload in await _probe_audit_payloads()] == [named]
    row = await _stored("kc")
    assert row.high_risk is (same is True)
    assert (row.login_keys_checked_at is not None) is (same is not None)
