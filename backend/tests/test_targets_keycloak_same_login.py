# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A Keycloak target under another name or address that serves MEHO's login keys.

``meho_backplane.targets.keycloak_same_login`` reads the public key list of
MEHO's own login realm (``meho``, from ``https://keycloak.test/realms/meho``)
and the list of the same realm on the target, at the root and at ``/auth``.
A key in both lists marks the target as MEHO's own login system. The check
fails closed: a Keycloak target counts as high risk unless a check of its
address now proved other keys.

The register and change routes run as the web console runs them (at once).
"""

from __future__ import annotations

import base64
import time
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
import respx
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from meho_backplane.api.v1 import targets as targets_api
from meho_backplane.auth import jwt
from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.auth.principal_block import PrincipalBlockedStepError
from meho_backplane.connectors.base import Connector
from meho_backplane.connectors.registry import register_connector_v2
from meho_backplane.connectors.schemas import (
    AuthModel,
    FingerprintResult,
    OperationResult,
    ProbeResult,
)
from meho_backplane.connectors.targets.ops import TARGETS_REGISTRY_CONNECTOR_ID, targets_register
from meho_backplane.connectors.targets.probe import (
    TARGETS_PROBE_OP_ID,
    register_targets_probe_operation,
)
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import TARGET_PROBE_RESULT_COLUMNS, AuditLog
from meho_backplane.db.models import Target as TargetORM
from meho_backplane.operations.meta_tools import call_operation
from meho_backplane.targets import keycloak_same_login
from meho_backplane.targets.high_risk import (
    high_risk_view,
    is_high_risk,
    mark_after_write,
    mark_meho_own,
)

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

Answer = Callable[[], httpx.Response]
#: What a host answers for the key list: at the root, and at ``/auth``.
Routes = dict[str, tuple[Answer, Answer]]


def _certs_url(host: str, path: str = "", scheme: str = "https") -> str:
    return f"{scheme}://{host}{path}/realms/meho/protocol/openid-connect/certs"


def _keys(*keys: Any) -> Answer:
    return lambda: httpx.Response(200, json=public_jwks(*keys))


def _body(status: int, **kwargs: Any) -> Answer:
    return lambda: httpx.Response(status, **kwargs)


def _unreachable() -> httpx.Response:
    raise httpx.ConnectError("connection refused")


_NO_REALM = _body(404, json={"error": "Realm does not exist"})
_SAME = (_keys(_OTHER_KEY, _LOGIN_KEY), _NO_REALM)
_OTHER = (_keys(_OTHER_KEY), _NO_REALM)
_DOWN: tuple[Answer, Answer] = (_unreachable, _unreachable)


def _mock(router: respx.MockRouter, routes: Routes, scheme: str = "https") -> None:
    mock_discovery_and_jwks(router, public_jwks(_LOGIN_KEY))
    for host, answers in routes.items():
        for path, answer in zip(("", "/auth"), answers, strict=True):
            router.get(_certs_url(host, path, scheme)).mock(side_effect=lambda _r, a=answer: a())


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
    with respx.mock as mock_router:
        _mock(mock_router, routes or {})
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


def _create(client: TestClient, body: dict[str, Any], answers: tuple[Answer, Answer]) -> Any:
    response, sent = _call(client, "POST", "/api/v1/targets", body, {body["host"]: answers})
    assert response.status_code == 201, response.text
    return response.json(), sent


async def _stored(name: str) -> TargetORM | None:
    async with get_sessionmaker()() as session:
        query = select(TargetORM).where(TargetORM.name == name)
        return (await session.execute(query)).scalar_one_or_none()


def _row(**more: Any) -> TargetORM:
    """A Keycloak target row in memory, at ``https://kc-alias.test``."""
    values: dict[str, Any] = {
        "id": uuid.uuid4(),
        "tenant_id": uuid.UUID(DEFAULT_TENANT_ID),
        "name": "kc",
        "product": "keycloak",
        "host": _ALIAS,
        "port": None,
        "fqdn": None,
        "tls_server_name": None,
        "verify_tls": True,
        "tls_ca_pin": None,
        "extras": {},
        "high_risk": False,
        "high_risk_source": None,
        "login_keys_other_address": None,
        "login_keys_checked_at": None,
        "login_keys_check_number": 0,
    }
    return TargetORM(**{**values, **more})


async def _check(row: TargetORM, routes: Routes) -> str | None:
    with respx.mock as mock_router:
        _mock(mock_router, routes)
        return await keycloak_same_login.check_login_keys(row)


# --- 1. What the target answered, and the verdict ------------------------------

_LOOK_ALIKE = make_rsa_keypair("meho-login-kid")
_OTHER_JWK = public_jwks(_OTHER_KEY)["keys"][0]
#: The three 404 answers of a real Keycloak (the chart's image): a realm it does
#: not have, a path outside ``KC_HTTP_RELATIVE_PATH``, and ``/auth`` at the root.
_HTML_404 = _body(404, html="<html><body><h1>Resource not found</h1></body></html>")
_NO_METHOD_404 = _body(404, json={"error": "Unable to find matching target resource method"})


def _one_key(**changed: Any) -> Answer:
    return _body(200, json={"keys": [{**_OTHER_JWK, **changed}]})


def _with_leading_zero(jwk: dict[str, Any]) -> dict[str, Any]:
    """The same RSA key, its modulus written with one more leading zero byte."""
    raw = base64.urlsafe_b64decode(jwk["n"] + "=" * (-len(jwk["n"]) % 4))
    return {**jwk, "n": base64.urlsafe_b64encode(b"\x00" + raw).rstrip(b"=").decode()}


_LOGIN_JWK = public_jwks(_LOGIN_KEY)["keys"][0]


#: (what the target answered at the root and at ``/auth``, the result).
#: Only ``other_login_keys`` is low risk; every other row is high risk.
_ANSWERS: dict[str, tuple[tuple[Answer, Answer], str]] = {
    "same-keys-at-root": (_SAME, "same_login_keys"),
    "same-keys-under-auth": ((_NO_REALM, _keys(_LOGIN_KEY)), "same_login_keys"),
    "other-keys-at-root-same-under-auth": (
        (_keys(_OTHER_KEY), _keys(_LOGIN_KEY)),
        "same_login_keys",
    ),
    "other-keys-at-root": (_OTHER, "other_login_keys"),
    "other-keys-under-auth": ((_NO_REALM, _keys(_OTHER_KEY)), "other_login_keys"),
    "same-key-id-other-key": ((_keys(_LOOK_ALIKE), _NO_REALM), "other_login_keys"),
    "no-realm-at-either-path": ((_NO_REALM, _NO_REALM), "other_login_keys"),
    "no-realm-at-root-plain-404-under-auth": ((_NO_REALM, _NO_METHOD_404), "other_login_keys"),
    "other-keys-at-root-html-404-under-auth": ((_keys(_OTHER_KEY), _HTML_404), "other_login_keys"),
    "html-404-at-root-other-keys-under-auth": ((_HTML_404, _keys(_OTHER_KEY)), "other_login_keys"),
    "plain-404-at-both-paths": ((_HTML_404, _NO_METHOD_404), "not_checked"),
    "same-keys-at-root-unreadable-body-under-auth": (
        (_keys(_LOGIN_KEY), _body(200, text="not json")),
        "same_login_keys",
    ),
    "same-keys-at-root-no-connection-under-auth": (
        (_keys(_LOGIN_KEY), _unreachable),
        "same_login_keys",
    ),
    "same-key-in-another-encoding": (
        (_body(200, json={"keys": [_with_leading_zero(_LOGIN_JWK)]}), _NO_REALM),
        "same_login_keys",
    ),
    "same-key-next-to-an-entry-without-id": (
        (_body(200, json={"keys": [_LOGIN_JWK, {**_OTHER_JWK, "kid": ""}]}), _NO_REALM),
        "same_login_keys",
    ),
    "key-that-cannot-be-decoded": ((_one_key(n="!!not-base64!!"), _NO_REALM), "not_checked"),
    "key-too-short": ((_one_key(n="AQAB"), _NO_REALM), "not_checked"),
    "key-type-is-a-list": ((_one_key(kty=["RSA"]), _NO_REALM), "not_checked"),
    "key-id-is-a-list": ((_one_key(kid=["other-kid"]), _NO_REALM), "not_checked"),
    "key-part-is-a-number": ((_one_key(e=65537), _NO_REALM), "not_checked"),
    "ec-key-off-the-curve": (
        (_one_key(kty="EC", crv="P-256", x="AQAB", y="AQAB"), _NO_REALM),
        "not_checked",
    ),
    "no-connection": (_DOWN, "not_checked"),
    "server-error": ((_body(503), _NO_REALM), "not_checked"),
    "other-keys-and-server-error-under-auth": ((_keys(_OTHER_KEY), _body(503)), "not_checked"),
    "no-key-list": ((_body(200, json={"no": "keys"}), _NO_REALM), "not_checked"),
    "empty-key-list": ((_body(200, json={"keys": []}), _NO_REALM), "not_checked"),
    "broken-key-entry": ((_body(200, json={"keys": [None]}), _NO_REALM), "not_checked"),
    "other-key-and-broken-entry": (
        (_body(200, json={"keys": [_OTHER_JWK, None]}), _NO_REALM),
        "not_checked",
    ),
    "key-without-id": (
        (_body(200, json={"keys": [{**_OTHER_JWK, "kid": ""}]}), _NO_REALM),
        "not_checked",
    ),
    "not-json": ((_body(200, text="<html></html>"), _NO_REALM), "not_checked"),
}


@pytest.mark.parametrize(("answers", "result"), list(_ANSWERS.values()), ids=list(_ANSWERS))
async def test_only_proved_other_keys_is_low_risk(
    answers: tuple[Answer, Answer], result: str
) -> None:
    row = _row()

    assert await _check(row, {_ALIAS: answers}) == result

    assert is_high_risk(row) is (result != "other_login_keys")
    assert row.high_risk is (result == "same_login_keys")
    proved_for = "https://kc-alias.test" if result == "other_login_keys" else None
    assert row.login_keys_other_address == proved_for
    assert (row.login_keys_checked_at is not None) is (result == "other_login_keys")


async def test_an_unreadable_entry_in_meho_own_list_never_proves_other_keys() -> None:
    # MEHO's own list: its login key, and an entry for a second key it cannot read.
    second = public_jwks(make_rsa_keypair("meho-second-kid"))["keys"][0]
    own = {"keys": [_LOGIN_JWK, {**second, "n": "!!"}]}
    row = _row()

    with respx.mock as mock_router:
        _mock(mock_router, {_ALIAS: (_body(200, json={"keys": [second]}), _NO_REALM)})
        mock_discovery_and_jwks(mock_router, own)
        assert await keycloak_same_login.check_login_keys(row) == "not_checked"

    assert is_high_risk(row) is True


async def test_meho_keys_are_read_fresh_not_from_the_login_cache() -> None:
    # The cache holds a retired key; MEHO's login address serves the new one.
    jwt._jwks_cache = public_jwks(_OTHER_KEY)
    jwt._jwks_fetched_at = time.monotonic()
    row = _row()

    assert await _check(row, {_ALIAS: (_keys(_LOGIN_KEY), _NO_REALM)}) == "same_login_keys"
    assert is_high_risk(row) is True


async def test_a_failed_check_after_a_proof_clears_the_proof() -> None:
    row = _row()
    await _check(row, {_ALIAS: _OTHER})
    assert is_high_risk(row) is False

    assert await _check(row, {_ALIAS: _DOWN}) == "not_checked"
    assert (row.login_keys_other_address, is_high_risk(row)) == (None, True)


async def test_a_new_keycloak_target_before_any_check_is_high_risk() -> None:
    row = await _insert_target(name="new-kc", product="keycloak", host=_ALIAS)

    assert row.login_keys_other_address is None
    assert is_high_risk(row) is True
    assert high_risk_view(row) == (True, "meho")
    linux = _row(product="linux")
    assert is_high_risk(linux) is False


# --- 2. The address ------------------------------------------------------------


@pytest.mark.parametrize(
    "change",
    [
        {"host": _SECOND},
        {"port": 8443},
        {"extras": {"scheme": "http"}},
        {"tls_server_name": "kc-cert.test"},
    ],
    ids=["host", "port", "scheme", "tls-server-name"],
)
async def test_a_proof_holds_only_for_the_address_it_was_made_for(change: dict[str, Any]) -> None:
    row = _row()
    await _check(row, {_ALIAS: _OTHER})
    assert is_high_risk(row) is False

    moved = _row(
        **change,
        login_keys_other_address=row.login_keys_other_address,
        login_keys_checked_at=row.login_keys_checked_at,
    )

    assert is_high_risk(moved) is True
    assert high_risk_view(moved) == (True, "meho")


async def test_a_register_sends_no_credential(client: TestClient) -> None:
    created, sent = _create(client, _keycloak("alias", _ALIAS), _SAME)

    assert (created["high_risk"], created["high_risk_source"]) == (True, "meho")
    assert [request.url.path for request in sent] == [
        "/realms/meho/protocol/openid-connect/certs",
        "/auth/realms/meho/protocol/openid-connect/certs",
    ]
    assert all("authorization" not in request.headers for request in sent)


async def test_the_check_uses_the_target_tls_server_name(client: TestClient) -> None:
    _, sent = _create(client, _keycloak("alias", _ALIAS, tls_server_name="kc-cert.test"), _SAME)

    assert sent[0].extensions.get("sni_hostname") == "kc-cert.test"
    row = await _stored("alias")
    assert row is not None
    assert row.high_risk is True


async def test_a_host_change_to_a_host_that_cannot_be_checked_is_high_risk(
    client: TestClient,
) -> None:
    _create(client, _keycloak("kc", _ALIAS), _OTHER)

    response, _ = _call(client, "PATCH", "/api/v1/targets/kc", {"host": _SECOND}, {_SECOND: _DOWN})

    assert response.status_code == 200, response.text
    row = await _stored("kc")
    assert row is not None
    assert (row.high_risk, row.login_keys_other_address) == (False, None)
    assert is_high_risk(row) is True


async def test_a_host_change_runs_the_check_again(client: TestClient) -> None:
    _create(client, _keycloak("kc", _ALIAS), _OTHER)

    response, sent = _call(
        client, "PATCH", "/api/v1/targets/kc", {"host": _SECOND}, {_SECOND: _SAME}
    )

    assert response.status_code == 200, response.text
    assert {request.url.host for request in sent} == {_SECOND}
    row = await _stored("kc")
    assert row is not None
    assert (row.high_risk, row.high_risk_source) == (True, "meho")


async def test_a_scheme_change_runs_the_check_again(client: TestClient) -> None:
    _create(client, _keycloak("kc", _ALIAS), _OTHER)
    extras = {"managed_realm": "apps", "scheme": "http"}

    with respx.mock as mock_router:
        _mock(mock_router, {_ALIAS: _SAME}, scheme="http")
        response = client.patch(
            "/api/v1/targets/kc",
            json={"extras": extras},
            headers={"Authorization": f"Bearer {_admin_token(_LOGIN_KEY)}"},
        )

    assert response.status_code == 200, response.text
    row = await _stored("kc")
    assert row is not None
    assert (row.high_risk, row.high_risk_source) == (True, "meho")


async def test_a_change_of_other_fields_keeps_the_proof(client: TestClient) -> None:
    _create(client, _keycloak("kc", _ALIAS), _OTHER)

    response, sent = _call(client, "PATCH", "/api/v1/targets/kc", {"aliases": ["kc-two"]}, {})

    assert response.status_code == 200, response.text
    assert sent == []
    row = await _stored("kc")
    assert row is not None
    assert (row.login_keys_other_address, is_high_risk(row)) == ("https://kc-alias.test", False)
    assert row.login_keys_checked_at is not None


async def test_an_fqdn_change_runs_the_check_again(client: TestClient) -> None:
    _create(client, _keycloak("kc", _ALIAS), _OTHER)

    response, sent = _call(
        client, "PATCH", "/api/v1/targets/kc", {"fqdn": "kc-other.test"}, {_ALIAS: _SAME}
    )

    assert response.status_code == 200, response.text
    assert {request.url.host for request in sent} == {_ALIAS}
    row = await _stored("kc")
    assert row is not None
    assert (row.high_risk, row.high_risk_source) == (True, "meho")


async def test_a_stored_scheme_of_the_wrong_type_never_stops_a_change(
    client: TestClient,
) -> None:
    body = {"name": "web", "product": "linux", "host": "web.test", "extras": {"scheme": ["x"]}}
    created, _ = _call(client, "POST", "/api/v1/targets", body)
    assert created.status_code == 201, created.text

    response, sent = _call(client, "PATCH", "/api/v1/targets/web", {"notes": "a note"})

    assert response.status_code == 200, response.text
    assert sent == []


async def test_a_keycloak_target_with_a_scheme_of_the_wrong_type_is_high_risk() -> None:
    row = _row(extras={"scheme": ["x"]})

    assert await _check(row, {_ALIAS: _OTHER}) == "not_checked"
    assert is_high_risk(row) is True


async def test_a_mark_from_the_check_stays_after_a_host_change(client: TestClient) -> None:
    _create(client, _keycloak("kc", _ALIAS), _SAME)

    _call(client, "PATCH", "/api/v1/targets/kc", {"host": _SECOND}, {_SECOND: _OTHER})

    row = await _stored("kc")
    assert row is not None
    assert (row.high_risk, row.high_risk_source) == (True, "meho")


async def test_another_product_is_never_checked(client: TestClient) -> None:
    response, sent = _call(
        client,
        "POST",
        "/api/v1/targets",
        {"name": "web", "product": "linux", "host": _ALIAS},
        {_ALIAS: _SAME},
    )

    assert response.status_code == 201, response.text
    assert sent == []
    row = await _stored("web")
    assert row is not None
    assert (row.high_risk, row.login_keys_other_address) == (False, None)


# --- 3. A blocked login at register ---------------------------------------------


async def test_a_block_refusal_at_register_stores_no_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _blocked(target: Any, realm: str, path: str) -> Any:
        raise PrincipalBlockedStepError(unavailable=False)

    monkeypatch.setattr(keycloak_same_login, "_target_key_list", _blocked)

    with respx.mock as mock_router, pytest.raises(PrincipalBlockedStepError):
        _mock(mock_router, {})
        await targets_register(_agent(), None, _keycloak("kc", _ALIAS))

    assert await _stored("kc") is None


# --- 4. The probe and its audit row ---------------------------------------------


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


def _agent() -> Operator:
    return Operator(
        sub="agent-1",
        name=None,
        email=None,
        raw_jwt="fixture-jwt-not-real",
        tenant_id=uuid.UUID(DEFAULT_TENANT_ID),
        tenant_role=TenantRole.OPERATOR,
        principal_kind=PrincipalKind.AGENT,
    )


async def _probe(name: str = "kc") -> dict[str, Any]:
    params = {"connector_id": TARGETS_REGISTRY_CONNECTOR_ID, "op_id": TARGETS_PROBE_OP_ID}
    return await call_operation(_agent(), {**params, "params": {"name": name}})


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

    result = await _probe()

    assert result["status"] == "ok", result
    assert [payload.get("login_keys") for payload in await _probe_audit_payloads()] == [named]
    row = await _stored("kc")
    assert row is not None
    assert row.high_risk is (same is True)
    assert (row.login_keys_other_address is not None) is (same is False)
    assert is_high_risk(row) is (same is not False)


@pytest.mark.usefixtures("_probe_op")
async def test_the_probe_checks_the_keys_also_when_the_credential_check_answers_422(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _missing_field(t: Any, operator: Any) -> None:
        raise HTTPException(status_code=422, detail="the credential has no such field")

    monkeypatch.setattr(keycloak_same_login, "same_login_keys", _answer(True))
    monkeypatch.setattr(targets_api, "check_secret_field_map_sources", _missing_field)
    await _insert_target(name="kc", product="keycloak", host=_ALIAS)

    result = await _probe()

    assert result["status"] != "ok", result
    assert [payload.get("login_keys") for payload in await _probe_audit_payloads()] == [
        "same_login_keys"
    ]


@pytest.mark.usefixtures("_probe_op")
async def test_a_probe_result_never_lands_on_an_address_changed_while_it_ran(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _host_changes_meanwhile(target: Any) -> bool:
        async with get_sessionmaker()() as session, session.begin():
            moved = update(TargetORM).where(TargetORM.name == "kc").values(host=_SECOND)
            await session.execute(moved)
        return False

    monkeypatch.setattr(keycloak_same_login, "same_login_keys", _host_changes_meanwhile)
    await _insert_target(name="kc", product="keycloak", host=_ALIAS)

    assert (await _probe())["status"] == "ok"

    row = await _stored("kc")
    assert row is not None
    assert (row.host, row.login_keys_other_address) == (_SECOND, "https://kc-alias.test")
    assert is_high_risk(row) is True


@pytest.mark.usefixtures("_probe_op")
async def test_a_probe_path_that_does_not_run_the_key_check_first_is_refused() -> None:
    row = await _insert_target(name="kc", product="keycloak", host=_ALIAS)

    with pytest.raises(HTTPException) as refused:
        await targets_api.probe_and_store_fingerprint(
            AsyncMock(), row, operator=_agent(), store_target_errors=True
        )

    assert (refused.value.status_code, refused.value.detail) == (
        409,
        "The target changed while the probe started. Run the probe again.",
    )


async def test_a_probe_ends_when_the_key_check_cannot_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _no_database() -> Any:
        raise RuntimeError("the database does not answer")

    monkeypatch.setattr("meho_backplane.db.engine.get_sessionmaker", _no_database)

    with pytest.raises(HTTPException) as refused:
        await keycloak_same_login.probe_login_keys(_row())

    assert refused.value.status_code == 503
    assert "could not start the login key check" in str(refused.value.detail)


# --- 5. Any change of the row during the key read --------------------------------


#: Columns whose stored values a database rule limits: another allowed value.
_ALLOWED_CHANGE: dict[str, Any] = {
    "auth_model": AuthModel.PER_USER.value,
    "high_risk_source": "admin",
}


def _changed_value(old: Any, python_type: type) -> Any:
    """Another value of the column's type; a type this table does not know fails the test."""
    changed: dict[type, Callable[[Any], Any]] = {
        str: lambda value: f"{value or ''}-changed",
        bool: lambda value: not value,
        int: lambda value: (value or 0) + 1,
        datetime: lambda value: datetime.now(UTC),
        dict: lambda value: {"changed": True},
        list: lambda value: ["changed"],
        uuid.UUID: lambda value: uuid.uuid4(),
    }
    assert python_type in changed, f"no changed value for the column type {python_type}"
    return changed[python_type](old)


#: Every target column that is not a probe result; ``id`` cannot change.
_CHANGED_COLUMNS = sorted(
    column.key
    for column in TargetORM.__mapper__.column_attrs
    if column.key not in TARGET_PROBE_RESULT_COLUMNS | {"id"}
)
#: A change that takes the row away from the caller ends with a 404, not the 409.
_ROW_GONE = {"tenant_id", "deleted_at"}


@pytest.mark.usefixtures("_probe_op")
@pytest.mark.parametrize("column", _CHANGED_COLUMNS)
async def test_any_change_of_the_row_during_the_key_read_ends_the_probe(column: str) -> None:
    row = await _insert_target(name="kc", product="keycloak", host=_ALIAS)
    committed: list[str] = []

    async def _change_then_answer(request: httpx.Request) -> httpx.Response:
        async with get_sessionmaker()() as session, session.begin():
            live = await session.get(TargetORM, row.id)
            assert live is not None
            python_type = TargetORM.__mapper__.columns[column].type.python_type
            value = _ALLOWED_CHANGE.get(column) or _changed_value(
                getattr(live, column), python_type
            )
            setattr(live, column, value)
        committed.append(column)
        return httpx.Response(200, json=public_jwks(_OTHER_KEY))

    with respx.mock as mock_router:
        mock_discovery_and_jwks(mock_router, public_jwks(_LOGIN_KEY))
        mock_router.get(_certs_url(_ALIAS)).mock(side_effect=_change_then_answer)
        mock_router.get(_certs_url(_ALIAS, "/auth")).mock(side_effect=lambda _r: _NO_REALM())
        result = await _probe()

    assert committed == [column]  # the change itself was stored
    assert result["status"] != "ok", result
    expected = "not found" if column in _ROW_GONE else "The target changed while the probe started"
    assert expected in str(result), result
    async with get_sessionmaker()() as session:
        after = await session.get(TargetORM, row.id)
    assert after is not None
    assert (after.fingerprint, after.login_keys_other_address) == (None, None)
    if column not in _ROW_GONE:
        assert [payload.get("login_keys") for payload in await _probe_audit_payloads()] == [
            "not_checked"
        ]


@pytest.mark.usefixtures("_probe_op")
async def test_an_admin_mark_set_during_the_key_read_ends_the_probe() -> None:
    row = await _insert_target(name="kc", product="keycloak", host=_ALIAS)

    async def _mark_then_answer(request: httpx.Request) -> httpx.Response:
        async with get_sessionmaker()() as session, session.begin():
            live = await session.get(TargetORM, row.id)
            assert live is not None
            live.high_risk, live.high_risk_source = True, "admin"
        return httpx.Response(200, json=public_jwks(_OTHER_KEY))

    with respx.mock as mock_router:
        mock_discovery_and_jwks(mock_router, public_jwks(_LOGIN_KEY))
        mock_router.get(_certs_url(_ALIAS)).mock(side_effect=_mark_then_answer)
        mock_router.get(_certs_url(_ALIAS, "/auth")).mock(side_effect=lambda _r: _NO_REALM())
        result = await _probe()

    assert "The target changed while the probe started" in str(result), result
    assert [payload.get("login_keys") for payload in await _probe_audit_payloads()] == [
        "not_checked"
    ]
    async with get_sessionmaker()() as session:
        after = await session.get(TargetORM, row.id)
    assert after is not None
    assert (after.high_risk, after.high_risk_source, after.fingerprint) == (True, "admin", None)


@pytest.mark.usefixtures("_probe_op")
async def test_a_probe_leaves_an_admin_mark_as_it_is() -> None:
    row = await _insert_target(
        name="kc", product="keycloak", host=_ALIAS, high_risk=True, high_risk_source="admin"
    )

    with respx.mock as mock_router:
        _mock(mock_router, {_ALIAS: _SAME})
        result = await _probe()

    assert result["status"] == "ok", result
    assert [payload.get("login_keys") for payload in await _probe_audit_payloads()] == [
        "same_login_keys"
    ]
    async with get_sessionmaker()() as session:
        after = await session.get(TargetORM, row.id)
    assert after is not None
    assert (after.high_risk, after.high_risk_source) == (True, "admin")


# --- 6. The stricter mark wins, for every writer ----------------------------------

#: The stored mark before the writer runs, and the mark after it.
_MARK_STATES = {
    "no-mark": ((False, None), (True, "meho")),
    "meho-mark": ((True, "meho"), (True, "meho")),
    "admin-high-risk": ((True, "admin"), (True, "admin")),
    "admin-source-without-high-risk": ((False, "admin"), (True, "meho")),
}


async def _probe_writer(mark: tuple[bool, str | None]) -> tuple[bool, str | None]:
    row = await _insert_target(
        name="kc", product="keycloak", host=_ALIAS, high_risk=mark[0], high_risk_source=mark[1]
    )
    with respx.mock as mock_router:
        _mock(mock_router, {_ALIAS: _SAME})
        assert (await _probe())["status"] == "ok"
    async with get_sessionmaker()() as session:
        after = await session.get(TargetORM, row.id)
    assert after is not None
    return after.high_risk, after.high_risk_source


async def _register_writer(mark: tuple[bool, str | None]) -> tuple[bool, str | None]:
    # A target at MEHO's own login address, as register marks it after the write.
    row = _row(host="keycloak.test", high_risk=mark[0], high_risk_source=mark[1])
    async with get_sessionmaker()() as session:
        await mark_after_write(session, row)
    return row.high_risk, row.high_risk_source


async def _change_writer(mark: tuple[bool, str | None]) -> tuple[bool, str | None]:
    # The change path keeps the mark of MEHO's own component before it changes the row.
    row = _row(host="keycloak.test", high_risk=mark[0], high_risk_source=mark[1])
    mark_meho_own(row)
    return row.high_risk, row.high_risk_source


async def _key_check_writer(mark: tuple[bool, str | None]) -> tuple[bool, str | None]:
    row = _row(high_risk=mark[0], high_risk_source=mark[1])
    assert await _check(row, {_ALIAS: _SAME}) == "same_login_keys"
    return row.high_risk, row.high_risk_source


_WRITERS = {
    "probe": _probe_writer,
    "register": _register_writer,
    "change": _change_writer,
    "in-request-key-check": _key_check_writer,
}


@pytest.mark.usefixtures("_probe_op")
@pytest.mark.parametrize("state", list(_MARK_STATES))
@pytest.mark.parametrize("writer", list(_WRITERS))
async def test_meho_never_weakens_an_admin_mark(writer: str, state: str) -> None:
    before, after = _MARK_STATES[state]

    assert await _WRITERS[writer](before) == after
