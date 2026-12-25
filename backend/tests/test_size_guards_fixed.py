# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The nine size and depth guards are fixed, and an old variable changes none of them.

Each guard protects MEHO against one caller or one vendor answer that is too
big. Until v0.53.0 an install variable could set each one. These tests set the
old variables to a value that would have refused normal work, or that is no
number at all, and check that MEHO starts and works as with none of them set.
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Iterator
from uuid import uuid4

import httpx
import pytest
import respx
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from meho_backplane.connectors.adapters import http as http_adapter
from meho_backplane.connectors.result_handle_store import MAX_RECORD_BYTES, ResultHandleStore
from meho_backplane.operations.composite import (
    MAX_DEPTH,
    CompositeRecursionLimitExceeded,
    _check_composite_depth,
    composite_depth_var,
)
from meho_backplane.operations.jsonflux_reducer import JsonFluxReducer
from meho_backplane.removed_variables import REMOVED_VARIABLES
from meho_backplane.request_body_limit import MAX_BODY_BYTES, RequestBodyLimitMiddleware
from meho_backplane.settings import get_settings
from tests._result_store_helpers import MemoryValkey

#: Each old variable and the fixed value that took its place.
_GUARDS = {
    "COMPOSITE_MAX_DEPTH": 8,
    "DISPATCH_CONCURRENCY_SLOT_TTL_SECONDS": 3600,
    "HTTP_MAX_REQUEST_BODY_BYTES": 33_554_432,
    "MEHO_CONNECTOR_MAX_RESPONSE_BYTES": 104_857_600,
    "RESULT_HANDLE_MAX_RECORD_BYTES": 16_777_216,
    "RESULT_QUERY_EXECUTOR_WORKERS": 4,
    "RESULT_REDUCTION_MAX_DECODED_BYTES": 67_108_864,
    "RESULT_REDUCTION_MAX_DEPTH": 64,
    "RESULT_REDUCTION_MAX_NODES": 2_000_000,
}

_PRINT_THE_GUARDS = """
from meho_backplane.connectors.adapters.http import _MAX_RESPONSE_BYTES
from meho_backplane.connectors.result_handle_store import MAX_RECORD_BYTES
from meho_backplane.jsonflux.query.result_catalog import AdmissionGuard
from meho_backplane.operations._dispatch.call_checks import SLOT_TTL_SECONDS
from meho_backplane.operations.composite import MAX_DEPTH
from meho_backplane.operations.result_read_admission import get_result_read_executor
from meho_backplane.request_body_limit import MAX_BODY_BYTES
from meho_backplane.settings import get_settings

get_settings()
guard = AdmissionGuard()
print(
    MAX_DEPTH, SLOT_TTL_SECONDS, MAX_BODY_BYTES, _MAX_RESPONSE_BYTES, MAX_RECORD_BYTES,
    get_result_read_executor()._max_workers, guard.max_decoded_bytes, guard.max_depth,
    guard.max_nodes,
)
"""


@pytest.fixture(params=["1", "0", "-1", "", "not a number"])
def old_value(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """Every old variable is set to one value that used to break or refuse work."""
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    for name in _GUARDS:
        monkeypatch.setenv(name, request.param)
    get_settings.cache_clear()
    yield request.param
    get_settings.cache_clear()


@pytest.mark.parametrize("value", ["1", "not a number"])
def test_a_fresh_start_with_old_values_has_the_fixed_guards(value: str) -> None:
    """A new process, because one guard was read when its module was loaded."""
    env = {
        **os.environ,
        **dict.fromkeys(_GUARDS, value),
        "KEYCLOAK_ISSUER_URL": "https://keycloak.test/realms/meho",
        "KEYCLOAK_AUDIENCE": "meho-backplane",
        "VAULT_ADDR": "https://vault.test",
    }
    run = subprocess.run(
        [sys.executable, "-c", _PRINT_THE_GUARDS],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert run.returncode == 0, run.stderr[-2000:]
    printed = [int(word) for word in run.stdout.splitlines()[-1].split()]
    assert printed == list(_GUARDS.values())


@pytest.mark.parametrize("name", list(_GUARDS))
def test_the_start_warning_names_the_fixed_value(name: str) -> None:
    assert str(_GUARDS[name]) in REMOVED_VARIABLES[name]


@pytest.mark.usefixtures("old_value")
def test_a_two_mib_request_body_is_taken_and_a_too_big_one_refused() -> None:
    app = FastAPI()
    app.add_middleware(RequestBodyLimitMiddleware)

    @app.post("/echo")
    async def echo(request: Request) -> int:
        return len(await request.body())

    client = TestClient(app)
    taken = client.post("/echo", content=b"x" * (2 * 1024 * 1024))
    assert (taken.status_code, taken.json()) == (200, 2 * 1024 * 1024)

    # The length header alone is enough to refuse it, so no big body is sent.
    refused = client.post("/echo", headers={"content-length": str(MAX_BODY_BYTES + 1)})
    assert refused.status_code == 413


@pytest.mark.usefixtures("old_value")
async def test_a_normal_vendor_answer_is_read_and_a_too_big_one_refused() -> None:
    too_big = {"content-length": str(http_adapter._MAX_RESPONSE_BYTES + 1)}
    async with respx.mock(base_url="https://vendor.example.com") as mock:
        mock.get("/list").respond(200, json={"blob": "x" * 10_000})
        mock.get("/huge").respond(200, headers=too_big)
        async with httpx.AsyncClient(base_url="https://vendor.example.com") as client:
            answer = await http_adapter._read_capped_json_response(client, "GET", "/list")
            assert answer.json() == {"blob": "x" * 10_000}
            with pytest.raises(http_adapter.ResponseTooLargeError):
                await http_adapter._read_capped_json_response(client, "GET", "/huge")


@pytest.mark.usefixtures("old_value")
def test_a_multi_step_operation_goes_eight_levels_deep_and_no_deeper() -> None:
    token = composite_depth_var.set(MAX_DEPTH - 1)
    try:
        assert _check_composite_depth(parent_op_id="a.b", child_op_id="a.c") == MAX_DEPTH
        composite_depth_var.set(MAX_DEPTH)
        with pytest.raises(CompositeRecursionLimitExceeded):
            _check_composite_depth(parent_op_id="a.b", child_op_id="a.c")
    finally:
        composite_depth_var.reset(token)


@pytest.mark.usefixtures("old_value")
async def test_a_list_is_stored_whole_and_only_its_owner_reads_it() -> None:
    store = ResultHandleStore(MemoryValkey())  # type: ignore[arg-type]
    tenant = uuid4()
    rows = [{"n": n, "text": "x" * 200} for n in range(60)]
    context = {"op_id": "inventory.list", "operator_sub": "op-a", "tenant_id": str(tenant)}

    _, handle = await JsonFluxReducer(store=store).reduce({"results": rows}, None, context)

    assert handle is not None and handle.fetch_more.drill_in.available is True
    key = {"handle_id": handle.handle_id}
    mine = await store.fetch_rows(tenant_id=tenant, operator_sub="op-a", **key)
    assert mine is not None and mine.rows == rows
    assert await store.fetch_rows(tenant_id=uuid4(), operator_sub="op-a", **key) is None
    assert await store.fetch_rows(tenant_id=tenant, operator_sub="op-b", **key) is None


@pytest.mark.usefixtures("old_value")
async def test_a_document_over_the_record_limit_is_not_stored() -> None:
    client = MemoryValkey()
    stored = await ResultHandleStore(client).spill_document(  # type: ignore[arg-type]
        tenant_id=uuid4(),
        operator_sub="op-a",
        handle_id=uuid4(),
        op_id="inventory.read",
        document={"blob": "x" * MAX_RECORD_BYTES},
        ttl_seconds=60,
    )
    assert stored is False
    assert client.values == {}
