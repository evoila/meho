# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``vault.kv.read_hidden`` returns key names and metadata, never a value.

* The answer holds no value, also for an entry whose value looks like a
  password.
* A call with ``reveal_secret`` is refused with ``invalid_params``.
* It registers as a ``safe`` read.
* The answer is built only from an allow-list with checked types. Anything
  else in Vault's answer is an error for the whole call: never a partly
  filled answer, never an empty read. Only a deleted or destroyed version
  gives no keys.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from sqlalchemy import select

from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.connectors.base import Connector
from meho_backplane.connectors.registry import clear_registry, register_connector_v2
from meho_backplane.connectors.schemas import FingerprintResult, ProbeResult
from meho_backplane.connectors.vault import ops_kv_read_hidden
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import EndpointDescriptor
from meho_backplane.operations import dispatch, reset_dispatcher_caches
from meho_backplane.settings import get_settings

_PASSWORD = "Pa55-word-" + "0123456789abcdef"
_PAYLOAD: dict[str, Any] = {
    "data": {
        "data": {"password": _PASSWORD, "username": "root", "api_key": "sk-" + "x" * 30},
        "metadata": {
            "version": 4,
            "created_time": "2026-12-01T10:00:00Z",
            "deletion_time": "",
            "destroyed": False,
            "custom_metadata": {"note": _PASSWORD},
        },
    }
}


@pytest.fixture(autouse=True)
def _required_settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    reset_dispatcher_caches()
    clear_registry()
    yield
    reset_dispatcher_caches()
    clear_registry()
    get_settings.cache_clear()


def _operator() -> Operator:
    return Operator(
        sub="read-hidden-test",
        name="Test Operator",
        email=None,
        raw_jwt="<test-raw-jwt>",
        tenant_id=UUID("00000000-0000-0000-0000-000000007301"),
        tenant_role=TenantRole.OPERATOR,
        principal_kind=PrincipalKind.USER,
    )


@pytest.fixture
def vault(monkeypatch: pytest.MonkeyPatch) -> None:
    """The handler reads ``_PAYLOAD`` from a stand-in Vault client."""
    client = SimpleNamespace(
        secrets=SimpleNamespace(
            kv=SimpleNamespace(v2=SimpleNamespace(read_secret_version=lambda **_: _PAYLOAD))
        )
    )

    @asynccontextmanager
    async def _client(operator: Operator, target: Any) -> AsyncIterator[Any]:
        yield client

    monkeypatch.setattr(ops_kv_read_hidden, "vault_client_for_target", _client)
    monkeypatch.setattr(ops_kv_read_hidden, "enforce_tenant_scope", lambda *a, **k: None)


class _VaultConnector(Connector):
    product = "vault"
    version = "1.x"
    impl_id = "vault"

    async def fingerprint(self, target: Any, operator: Operator | None = None) -> FingerprintResult:
        raise NotImplementedError

    async def probe(self, target: Any) -> ProbeResult:
        raise NotImplementedError


async def _register() -> None:
    register_connector_v2(product="vault", version="", impl_id="", cls=_VaultConnector)
    embedding = AsyncMock()
    embedding.encode_one.return_value = [0.1] * 384
    await ops_kv_read_hidden.register_vault_kv_read_hidden_operation(
        when_to_use="Work with KV v2 secrets.", embedding_service=embedding
    )


def test_the_answer_holds_key_names_and_metadata_but_no_value() -> None:
    answer = ops_kv_read_hidden.hidden_answer(_PAYLOAD)
    assert answer == {
        "keys": ["api_key", "password", "username"],
        "version": 4,
        "created_time": "2026-12-01T10:00:00Z",
        "deletion_time": "",
        "destroyed": False,
    }
    text = json.dumps(answer)
    assert _PASSWORD not in text
    assert "root" not in text
    assert "sk-" not in text


#: A value that must never reach an answer or an error.
_MARKER = "marker-" + "7749"

_GOOD_METADATA: dict[str, Any] = {
    "version": 2,
    "created_time": "2026-12-01T10:00:00Z",
    "deletion_time": "",
    "destroyed": False,
}

#: Malformed forms of every part: null, a list, a nested object, a wrong type.
_BAD_FORMS: list[Any] = [None, [_MARKER], {"inner": _MARKER}, 7749]


#: For each metadata field, values of a wrong type.
_WRONG_TYPES: dict[str, list[Any]] = {
    "version": ["7749", True, 2.5],
    "created_time": [7749, False],
    "deletion_time": [7749, True],
    "destroyed": [0, "false", _MARKER],
}


def _payload(**parts: Any) -> dict[str, Any]:
    data: dict[str, Any] = {"data": {"user": _MARKER}, "metadata": dict(_GOOD_METADATA)}
    for name, value in parts.items():
        if name in _GOOD_METADATA:
            data["metadata"][name] = value
        else:
            data[name] = value
    return {"data": data}


def _bad_cases() -> list[Any]:
    cases: list[Any] = [pytest.param(form, id=f"payload-{i}") for i, form in enumerate(_BAD_FORMS)]
    cases += [pytest.param({"data": form}, id=f"data-{i}") for i, form in enumerate(_BAD_FORMS)]
    cases += [
        pytest.param(_payload(metadata=form), id=f"metadata-{i}")
        for i, form in enumerate(_BAD_FORMS)
    ]
    # data.data is a map; its values are never read, so only a map with a
    # key that is no text is a bad map.
    cases += [
        pytest.param(_payload(data=form), id=f"data.data-{i}")
        for i, form in enumerate(_BAD_FORMS)
        if not isinstance(form, dict) and form is not None
    ]
    # A missing data.data is accepted only for a version marked as deleted.
    cases.append(pytest.param(_payload(data=None), id="data.data-null-not-deleted"))
    cases.append(pytest.param({"data": {"metadata": dict(_GOOD_METADATA)}}, id="data.data-gone"))
    cases.append(pytest.param(_payload(data={7749: _MARKER}), id="data.data-key-no-text"))
    for field in _GOOD_METADATA:
        forms = [None, [_MARKER], {"inner": _MARKER}, *_WRONG_TYPES[field]]
        cases += [
            pytest.param(_payload(**{field: form}), id=f"{field}-{i}")
            for i, form in enumerate(forms)
        ]
        cases += [
            pytest.param(_payload(data=None, **{field: form}), id=f"{field}-{i}-on-deleted")
            for i, form in enumerate(forms)
        ]
        missing = _payload()
        del missing["data"]["metadata"][field]
        cases.append(pytest.param(missing, id=f"{field}-missing"))
    return cases


@pytest.mark.parametrize("payload", _bad_cases())
def test_an_answer_of_another_shape_is_an_error_for_the_whole_call(payload: Any) -> None:
    with pytest.raises(ops_kv_read_hidden.VaultKvAnswerShapeError) as caught:
        ops_kv_read_hidden.hidden_answer(payload)
    assert _MARKER not in str(caught.value)


@pytest.mark.parametrize(
    ("deleted", "keys"),
    [
        ({"deletion_time": "2026-12-02T10:00:00Z"}, []),
        ({"destroyed": True}, []),
    ],
)
def test_only_a_deleted_or_destroyed_version_may_have_no_data(
    deleted: dict[str, Any], keys: list[str]
) -> None:
    answer = ops_kv_read_hidden.hidden_answer(_payload(data=None, **deleted))
    assert answer == {**_GOOD_METADATA, **deleted, "keys": keys}


def test_the_answer_holds_only_the_allow_list() -> None:
    payload = _payload()
    payload["data"]["metadata"]["custom_metadata"] = {"note": _MARKER}
    payload["data"]["extra"] = _MARKER
    payload["extra"] = _MARKER
    answer = ops_kv_read_hidden.hidden_answer(payload)
    assert answer == {**_GOOD_METADATA, "keys": ["user"]}
    assert _MARKER not in json.dumps(answer)


@pytest.mark.usefixtures("vault")
async def test_a_call_returns_no_value() -> None:
    await _register()
    result = await dispatch(
        operator=_operator(),
        connector_id="vault-1.x",
        op_id="vault.kv.read_hidden",
        target=None,
        params={"path": "app/db"},
    )
    assert result.status == "ok", result.error
    text = result.model_dump_json()
    assert _PASSWORD not in text
    assert "password" in text


async def test_a_call_on_an_answer_of_another_shape_is_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = {"data": {"data": [_PASSWORD], "metadata": {"version": 1}}}
    client = SimpleNamespace(
        secrets=SimpleNamespace(
            kv=SimpleNamespace(v2=SimpleNamespace(read_secret_version=lambda **_: payload))
        )
    )

    @asynccontextmanager
    async def _client(operator: Operator, target: Any) -> AsyncIterator[Any]:
        yield client

    monkeypatch.setattr(ops_kv_read_hidden, "vault_client_for_target", _client)
    monkeypatch.setattr(ops_kv_read_hidden, "enforce_tenant_scope", lambda *a, **k: None)
    await _register()
    result = await dispatch(
        operator=_operator(),
        connector_id="vault-1.x",
        op_id="vault.kv.read_hidden",
        target=None,
        params={"path": "app/db"},
    )
    assert result.status == "error"
    assert result.result is None
    assert _PASSWORD not in result.model_dump_json()


@pytest.mark.usefixtures("vault")
@pytest.mark.parametrize("reveal", [True, False])
async def test_a_call_with_reveal_secret_is_refused_with_invalid_params(reveal: bool) -> None:
    await _register()
    result = await dispatch(
        operator=_operator(),
        connector_id="vault-1.x",
        op_id="vault.kv.read_hidden",
        target=None,
        params={"path": "app/db", "reveal_secret": reveal},
    )
    assert result.status == "error"
    assert result.extras["error_code"] == "invalid_params"
    assert _PASSWORD not in result.model_dump_json()


async def test_it_registers_as_a_safe_read() -> None:
    await _register()
    async with get_sessionmaker()() as session:
        row = (
            await session.execute(
                select(EndpointDescriptor).where(
                    EndpointDescriptor.op_id == "vault.kv.read_hidden",
                    EndpointDescriptor.tenant_id.is_(None),
                )
            )
        ).scalar_one()
    assert (row.safety_level, row.requires_approval, row.effect) == ("safe", False, "read")
