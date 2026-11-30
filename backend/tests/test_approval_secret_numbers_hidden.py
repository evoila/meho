# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A number under a secret name is hidden like a text on a waiting call.

The stored approval card (``proposed_effect.params_echo``) and the stored
params use one rule: a number under a name that names the secret itself is
hidden, and the call keeps its params only in the encrypted one-time store.
A number under the name of a setting stays readable. Each test runs the
real path (dispatch, wait) against a stand-in target with made-up values
and reads every column of the stored row.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from meho_backplane.broadcast import events, reset_broadcast_client_for_testing
from meho_backplane.connectors.registry import clear_registry
from meho_backplane.db.models import ApprovalRequest
from meho_backplane.operations import dispatch, reset_dispatcher_caches
from meho_backplane.operations._preview import _scrub_secret_param_keys
from meho_backplane.operations.approval_queue import holds_secret_named_value
from meho_backplane.settings import get_settings

from . import _approval_secret_dispatch_helpers as d
from . import _composite_wait_audit_helpers as h

_NUMBER = 731948265
_CARD_MARKER = "***REDACTED***"


def _shared_rule_names() -> list[str]:
    """One name for each word and each word pair of the shared name rule."""
    words = events._SECRET_NAME_TOKENS_ANYWHERE | events._SECRET_NAME_TOKENS_FINAL
    pairs = (
        events._SECRET_NAME_TOKEN_PAIRS
        | events._SECRET_NAME_FINAL_TOKEN_PAIRS
        | events._SECRET_KEY_FINAL_TOKEN_PAIRS
    )
    names = sorted(words) + sorted(f"{first}_{second}" for first, second in pairs)
    copies = ["password_confirm", "password_1", "passwordNew", "secret_old", "token_1"]
    return [*names, "adminPassword", *copies]


_SECRET_NAMES = _shared_rule_names()

#: A number in each SNMP place where ``community`` names the community string.
_COMMUNITY_PARAMS: dict[str, dict[str, Any]] = {
    "under_snmp_key": {"snmp": {"community": _NUMBER}},
    "next_to_snmp_field": {"snmp_version": "v2c", "community": _NUMBER},
    "in_snmp_list": {"snmpCommunities": [{"community": _NUMBER}]},
    "name_value_pair": {"settings": [{"name": "community", "value": _NUMBER}]},
}

#: Names that hold a secret word but name a plain setting.
_PLAIN_SETTINGS: dict[str, Any] = {
    "password_max_age_days": 90,
    "password_length": 16,
    "secret_id_ttl": 600,
    "token_ttl": 3600,
    "token_num_uses": 5,
    "bind_secret_id": True,
    "password_set": False,
    "token": None,
}


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    monkeypatch.setenv("BROADCAST_REDIS_URL", "redis://broadcast.test:6379")
    get_settings.cache_clear()
    reset_broadcast_client_for_testing()
    reset_dispatcher_caches()
    clear_registry()
    d.received.clear()
    yield
    d.received.clear()
    reset_dispatcher_caches()
    clear_registry()
    get_settings.cache_clear()
    reset_broadcast_client_for_testing()


@pytest.fixture
async def ops() -> AsyncIterator[None]:
    embedding = AsyncMock()
    embedding.encode_one.return_value = h.EMBEDDING
    embedding.encode.return_value = [h.EMBEDDING]
    embedding.dimension = 384
    await d.register_note_op(embedding)
    yield


async def _wait(params: dict[str, Any]) -> ApprovalRequest:
    result = await dispatch(
        operator=h.operator(),
        connector_id=h.CONNECTOR_ID,
        op_id=d.NOTE_OP_ID,
        target=None,
        params=params,
    )
    assert result.status == "awaiting_approval", result.error
    return await h.request(UUID(result.extras["approval_request_id"]))


def _row_text(row: ApprovalRequest) -> str:
    """Every column of the stored row, as one text."""
    columns = ApprovalRequest.__table__.columns
    return "\n".join(f"{c.name}={getattr(row, c.name)!r}" for c in columns)


def _card_echo(row: ApprovalRequest) -> Any:
    assert isinstance(row.proposed_effect, dict)
    return row.proposed_effect["params_echo"]


@pytest.mark.asyncio
@pytest.mark.parametrize("name", _SECRET_NAMES)
async def test_a_number_under_a_secret_name_is_off_the_card_and_the_row(
    ops: None, name: str
) -> None:
    row = await _wait({"vm": "vm-42", name: _NUMBER})

    assert row.params is None
    assert row.execution_handle is not None
    assert _card_echo(row) == {"vm": "vm-42", name: _CARD_MARKER}
    assert str(_NUMBER) not in _row_text(row)


@pytest.mark.asyncio
@pytest.mark.parametrize("params", _COMMUNITY_PARAMS.values(), ids=_COMMUNITY_PARAMS.keys())
async def test_a_number_as_an_snmp_community_is_off_the_card_and_the_row(
    ops: None, params: dict[str, Any]
) -> None:
    row = await _wait(params)

    assert row.params is None
    assert row.execution_handle is not None
    assert _CARD_MARKER in repr(_card_echo(row))
    assert str(_NUMBER) not in _row_text(row)


@pytest.mark.asyncio
async def test_a_plain_setting_under_a_secret_word_stays_readable(ops: None) -> None:
    params = {"vm": "vm-42", "community": 7, **_PLAIN_SETTINGS}

    row = await _wait(params)

    assert row.params == params
    assert row.execution_handle is None
    assert _card_echo(row) == params


@pytest.mark.parametrize("name", _SECRET_NAMES)
def test_the_card_and_the_stored_params_use_one_rule(name: str) -> None:
    params = {name: _NUMBER}

    assert holds_secret_named_value(params)
    assert _scrub_secret_param_keys(params) == {name: _CARD_MARKER}


def test_a_plain_setting_is_kept_by_both_rules() -> None:
    assert not holds_secret_named_value(_PLAIN_SETTINGS)
    assert _scrub_secret_param_keys(_PLAIN_SETTINGS) == _PLAIN_SETTINGS


@pytest.mark.parametrize(
    "params",
    [{"secret_old": _NUMBER}, {"token_1": _NUMBER}, {"extras": {"client_secret_old": _NUMBER}}],
    ids=["secret_old", "token_1", "nested_client_secret_old"],
)
def test_a_copy_of_a_secret_counts_as_a_secret_name(params: dict[str, Any]) -> None:
    assert holds_secret_named_value(params)
    assert str(_NUMBER) not in repr(_scrub_secret_param_keys(params))


def test_a_text_under_a_copy_of_a_secret_is_hidden() -> None:
    params = {"secret_old": "made-up-text"}

    assert holds_secret_named_value(params)
    assert _scrub_secret_param_keys(params) == {"secret_old": _CARD_MARKER}


#: ``true`` and ``false`` under a name whose single last word names the secret.
_SECRET_FLAGS: list[tuple[str, bool]] = [
    ("password", True),
    ("password", False),
    ("client_secret", True),
    ("password_1", True),
    ("password_confirm", False),
]

#: ``true`` and ``false`` under the name of a setting.
_PLAIN_FLAGS: list[tuple[str, bool]] = [
    ("bind_secret_id", True),
    ("password_set", False),
    ("secret_id_ttl", True),
    ("token_ttl_1", True),
]


@pytest.mark.parametrize(("name", "flag"), _SECRET_FLAGS)
def test_a_flag_under_a_secret_name_is_hidden_by_both_rules(name: str, flag: bool) -> None:
    params = {name: flag}

    assert holds_secret_named_value(params)
    assert _scrub_secret_param_keys(params) == {name: _CARD_MARKER}


@pytest.mark.parametrize(("name", "flag"), _PLAIN_FLAGS)
def test_a_flag_under_a_setting_name_is_kept_by_both_rules(name: str, flag: bool) -> None:
    params = {name: flag}

    assert not holds_secret_named_value(params)
    assert _scrub_secret_param_keys(params) == params


@pytest.mark.asyncio
@pytest.mark.parametrize(("name", "flag"), _SECRET_FLAGS)
async def test_a_flag_under_a_secret_name_is_off_the_card_and_the_row(
    ops: None, name: str, flag: bool
) -> None:
    row = await _wait({"vm": "vm-42", name: flag})

    assert row.params is None
    assert row.execution_handle is not None
    assert _card_echo(row) == {"vm": "vm-42", name: _CARD_MARKER}


@pytest.mark.asyncio
@pytest.mark.parametrize(("name", "flag"), _PLAIN_FLAGS)
async def test_a_flag_under_a_setting_name_stays_on_the_card_and_the_row(
    ops: None, name: str, flag: bool
) -> None:
    params = {"vm": "vm-42", name: flag}

    row = await _wait(params)

    assert row.params == params
    assert row.execution_handle is None
    assert _card_echo(row) == params
