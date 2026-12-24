# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The seven limits of large answers are fixed in the code.

Older releases read them from install variables. An install can still set
them, also to a value that once stopped the start. Then every limit stays
as it is in the code, for every tenant, and the start writes one warning
for each variable.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from unittest.mock import AsyncMock

import pytest

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.connectors.schemas import OperationResult
from meho_backplane.jsonflux.query.contract import ResultQuerySpec
from meho_backplane.operations import result_query as rq
from meho_backplane.operations.meta_tools import call_operation
from meho_backplane.removed_variables import check_removed_variables
from meho_backplane.settings import get_settings
from tests._result_store_helpers import MemoryResultStore

_TENANTS = pytest.mark.parametrize(
    "tenant",
    [
        uuid.UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"),
        uuid.UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"),
    ],
    ids=["tenant-a", "tenant-b"],
)

#: Each old variable, set to a value that would show if MEHO still read it.
_VARIABLES = {
    "JSONFLUX_SAMPLE_BYTE_BUDGET": "1",
    "RESULT_COMPLETE_RESPONSE_WIRE_MAX_BYTES": "4096",
    "RESULT_HANDLE_MAX_SPILL_ROWS": "1",
    "RESULT_QUERY_MAX_OUTPUT_BYTES": "1",
    "RESULT_QUERY_MAX_OUTPUT_ROWS": "5",
    "RESULT_QUERY_RESPONSE_WIRE_MAX_BYTES": "1",
    "RESULT_QUERY_TIMEOUT_SECONDS": "1",
}


@pytest.fixture(autouse=True)
def _old_variables_still_set(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    for name, value in _VARIABLES.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _operator(tenant: uuid.UUID) -> Operator:
    return Operator(
        sub="op-1",
        name="Alice",
        email=None,
        raw_jwt="raw.jwt.token",
        tenant_id=tenant,
        tenant_role=TenantRole.OPERATOR,
    )


def test_the_values_are_the_old_defaults_and_hold_the_receipt() -> None:
    from meho_backplane import answer_limits as limits

    assert limits.SAMPLE_BYTES == 4096
    assert limits.STORED_ROWS == 10_000
    assert limits.COMPLETE_ANSWER_WIRE_BYTES == 262_144
    assert limits.QUERY_ROWS == 500
    assert limits.QUERY_BYTES == 262_144
    assert limits.QUERY_WIRE_BYTES == 2_097_152
    assert limits.QUERY_SECONDS == 10
    # The receipt of a finished call must always fit.
    assert limits.COMPLETE_ANSWER_WIRE_BYTES >= limits.COMPLETE_ANSWER_WIRE_FLOOR_BYTES


@pytest.mark.parametrize("value", ["", " ", "0", "-1", "not a number", "1e999"])
def test_a_bad_old_value_does_not_stop_the_start(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    """Each variable is named once in a warning, and the settings load."""
    for name in _VARIABLES:
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    get_settings()
    assert [name for name in check_removed_variables() if name in _VARIABLES] == list(_VARIABLES)


@_TENANTS
async def test_a_query_returns_up_to_500_rows(
    monkeypatch: pytest.MonkeyPatch, tenant: uuid.UUID
) -> None:
    """600 stored rows give 500, and the answer says that rows are missing."""
    store = MemoryResultStore()
    store.seed_any_handle(operator_sub="op-1", rows=[{"id": i} for i in range(600)])
    monkeypatch.setattr(rq, "get_result_handle_store", lambda: store)
    result = await rq.run_result_query(_operator(tenant), uuid.uuid4(), ResultQuerySpec())
    assert result["rows"] == [{"id": i} for i in range(500)]
    assert result["truncated"] is True


async def _call(monkeypatch: pytest.MonkeyPatch, tenant: uuid.UUID, size: int) -> dict[str, object]:
    ran = OperationResult(
        status="ok",
        op_id="vault.kv.list",
        result={"text": "x" * size},
        duration_ms=1.0,
        audit_id=uuid.uuid4(),
    )
    monkeypatch.setattr(
        "meho_backplane.operations.meta_tools.dispatch", AsyncMock(return_value=ran)
    )
    return await call_operation(
        _operator(tenant),
        {"connector_id": "vault-1.x", "op_id": "vault.kv.list", "target": None, "params": {}},
    )


@_TENANTS
async def test_a_complete_answer_of_100000_bytes_is_sent_whole(
    monkeypatch: pytest.MonkeyPatch, tenant: uuid.UUID
) -> None:
    answer = await _call(monkeypatch, tenant, 100_000)
    assert (answer["status"], answer["delivery"]) == ("ok", "complete")
    assert answer["result"] == {"text": "x" * 100_000}


async def test_an_answer_over_the_limit_still_says_it_is_not_complete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    answer = await _call(monkeypatch, uuid.UUID(int=1), 200_000)
    assert (answer["status"], answer["delivery"]) == ("ok", "unavailable")
    assert answer["result"] is None
    assert answer["audit_id"] is not None
