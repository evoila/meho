# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A secret inside an address stays off a stored approval request.

A param can hold an address with a secret part: a user and password
before the host, or a query value under a secret name (``token=``). A
call with such a param keeps its params only in the encrypted one-time
store, so the stored row never holds the value: not while the call
waits, and not after it runs, is rejected or is withdrawn. The approved
run still gets the real value. A secret in a path segment is hidden
when the operation declares that param with
:func:`~meho_backplane.op_classes.declare_hidden_stored_param`.

Every made-up value is built from parts at run time.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from meho_backplane import op_classes
from meho_backplane.broadcast import reset_broadcast_client_for_testing
from meho_backplane.connectors import OperationResult
from meho_backplane.connectors.registry import clear_registry
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import ApprovalRequest
from meho_backplane.operations import dispatch, reset_dispatcher_caches
from meho_backplane.operations.approval_queue import (
    reject_request,
    resume_dispatch_after_approval,
    withdraw_request,
)
from meho_backplane.redaction.url_secret import holds_url_secret
from meho_backplane.settings import get_settings

from . import _approval_secret_dispatch_helpers as d
from . import _composite_wait_audit_helpers as h

_VALUE = "-".join(["made", "up", "address", "value", "4711"])
_USER = "-".join(["depot", "reader"])
_HOST = "depot.example.test"


def _with_login() -> str:
    return "https://" + _USER + ":" + _VALUE + "@" + _HOST + "/repo/index.xml"


def _with_query() -> str:
    return "https://" + _HOST + "/repo/index.xml?arch=x86&" + "token" + "=" + _VALUE


def _with_path() -> str:
    return "https://" + _HOST + "/" + _VALUE + "/repo/index.xml"


def _address_params() -> dict[str, dict[str, Any]]:
    return {
        "login": {"name": "depot", "location": _with_login()},
        "query": {"name": "depot", "location": _with_query()},
        "nested_list": {"name": "depot", "mirrors": [{"url": _with_query()}]},
    }


_ADDRESS_CASES = list(_address_params())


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
    d.failures_left[0] = 0
    yield
    d.received.clear()
    d.failures_left[0] = 0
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


@pytest.fixture
def path_param_declared(monkeypatch: pytest.MonkeyPatch) -> None:
    """The note operation declares its ``location`` param as hidden when stored."""
    monkeypatch.setitem(
        op_classes._HIDDEN_STORED_PARAMS,
        d.NOTE_OP_ID,
        ("location", lambda params: True, None),
    )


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


async def _end(request_id: UUID, how: str) -> None:
    if how == "run":
        approved = await h.approve(request_id)
        result: OperationResult = await resume_dispatch_after_approval(
            operator=h.operator(sub="op-approver"), request=approved, params=None
        )
        assert result.status == "ok", result.error
        return
    async with get_sessionmaker()() as s:
        if how == "reject":
            await reject_request(s, request_id, operator=h.operator(sub="op-approver"), reason="no")
        else:
            await withdraw_request(s, request_id, operator=h.operator(), reason="no")
        await s.commit()


def _stored_text(row: ApprovalRequest, *, with_card: bool) -> str:
    """The stored row as one text; without the card, only its params columns."""
    if with_card:
        return _row_text(row)
    return repr({"params": row.params, "parent": row.resume_parent})


async def _check_value_stays_off_the_row(
    params: dict[str, Any], how: str, *, with_card: bool = True
) -> None:
    row = await _wait(params)

    assert row.params is None
    assert row.execution_handle is not None
    assert _VALUE not in _stored_text(row, with_card=with_card)

    await _end(row.id, how)

    after = await h.request(row.id)
    assert after.params is None
    assert _VALUE not in _stored_text(after, with_card=with_card)
    if how == "run":
        assert d.received == [(d.NOTE_OP_ID, params)]
    else:
        assert d.received == []


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["run", "reject", "withdraw"])
@pytest.mark.parametrize("case", _ADDRESS_CASES)
async def test_a_secret_in_an_address_stays_off_the_stored_row(
    ops: None, case: str, how: str
) -> None:
    await _check_value_stays_off_the_row(_address_params()[case], how)


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["run", "reject", "withdraw"])
async def test_a_secret_in_a_path_of_a_declared_param_stays_off_the_stored_row(
    ops: None, path_param_declared: None, how: str
) -> None:
    # The card of a declared param is the connector's own: it shows what the
    # connector chose to show (a manifest with its secrets hidden).
    await _check_value_stays_off_the_row(
        {"name": "depot", "location": _with_path()}, how, with_card=False
    )


@pytest.mark.asyncio
async def test_an_address_without_a_secret_part_is_stored_as_sent(ops: None) -> None:
    params = {"name": "depot", "location": "https://" + _HOST + "/repo/index.xml?arch=x86"}

    row = await _wait(params)

    assert row.params == params
    assert row.execution_handle is None


@pytest.mark.parametrize("case", _ADDRESS_CASES)
def test_the_check_finds_each_address_form(case: str) -> None:
    assert holds_url_secret(_address_params()[case])


@pytest.mark.parametrize(
    "node",
    [
        {"location": "https://" + _HOST + "/repo?arch=x86"},
        {"location": "https://" + _HOST + "/repo?token=[REDACTED:url_secret]"},
        {"https://" + _USER + ":" + _VALUE + "@" + _HOST: "key, not a value"},
        {"count": 3, "flag": True, "none": None},
        "plain text without an address",
    ],
    ids=["plain_query", "placeholder", "key_only", "no_text", "plain_text"],
)
def test_the_check_skips_what_holds_no_secret_value(node: Any) -> None:
    assert not holds_url_secret(node)
