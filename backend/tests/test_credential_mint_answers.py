# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Every operation of the class ``credential_mint`` answers without a secret value.

The test goes over every op id that MEHO classes as ``credential_mint``: the
pins in :mod:`meho_backplane.broadcast.events` and the classes the built-in
connectors declare. For each one it registers a stand-in operation with that
op id. Its handler plays the target: it answers with a made-up secret under
the field names vendors use for a new credential. The call waits for
approval, a second person approves it and it runs in the background. Then no
part of the secret is in:

* the answer of a direct call, also with ``reveal_secret: true``,
* the stored run result,
* the approval request (its card and its stored result),
* any audit row.

So the dispatcher shows the answer of such an operation in the default view,
like every other answer, also when its handler returns the value.
"""

from __future__ import annotations

import json
import secrets
import uuid
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from meho_backplane import op_classes
from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.broadcast.events import _CREDENTIAL_MINT_OPS, classify_op
from meho_backplane.connectors.base import Connector
from meho_backplane.connectors.registry import (
    _eager_import_connectors,
    clear_registry,
    register_connector_v2,
)
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import ApprovalRequest, AuditLog, OperationRun
from meho_backplane.operations import _preview, _validate, dispatch, reset_dispatcher_caches
from meho_backplane.operations.approval_queue import approve_request
from meho_backplane.operations.approved_reveal import (
    WAITING_FOR_REQUESTER,
    run_approved_call_for_requester,
    waits_for_requester,
)
from meho_backplane.operations.operation_run_service import OperationRunService
from meho_backplane.operations.typed_register import register_typed_operation
from meho_backplane.settings import get_settings

_eager_import_connectors()

#: Every op id MEHO classes as ``credential_mint``.
MINT_OPS: tuple[str, ...] = tuple(
    sorted(
        {op for op, cls in op_classes._DECLARED.items() if cls == "credential_mint"}
        | set(_CREDENTIAL_MINT_OPS)
    )
)

_TENANT_ID = uuid.UUID("00000000-0000-0000-0000-00000000a11d")
_PRODUCT = "mintcheck"
_CONNECTOR_ID = f"{_PRODUCT}-1.x"


class _StandInConnector(Connector):
    product = _PRODUCT
    version = "1.x"
    impl_id = _PRODUCT

    async def fingerprint(self, target: Any, operator: Any = None) -> Any:  # type: ignore[override]
        raise NotImplementedError

    async def probe(self, target: Any) -> Any:
        raise NotImplementedError

    async def execute(self, target: Any, op_id: str, params: dict[str, Any]) -> Any:  # type: ignore[override]
        raise NotImplementedError


@pytest.fixture(autouse=True)
def _settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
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


def _operator(sub: str) -> Operator:
    return Operator(
        sub=sub,
        name=None,
        email=None,
        raw_jwt="fake.jwt.value",
        tenant_id=_TENANT_ID,
        tenant_role=TenantRole.OPERATOR,
        self_approver=sub == "approver",
    )


def _vendor_answer(secret: str) -> dict[str, Any]:
    """What a target answers when it makes a credential: the value under its usual names."""
    return {
        "id": 7,
        "name": "made-up-credential",
        "secret": secret,
        "token": secret,
        "client_token": secret,
        "secret_id": secret,
        "password": secret,
        "auth": {"client_token": secret, "accessor": "made-up-accessor"},
    }


#: What the stand-in target answers with, and the calls it got. Set per test.
_TARGET: dict[str, Any] = {"secret": "", "calls": []}


async def _stand_in_handler(operator: Operator, target: Any, params: dict[str, Any]) -> Any:
    del operator, target, params
    _TARGET["calls"].append("call")
    return _vendor_answer(_TARGET["secret"])


async def _register_stand_in(op_id: str, secret: str, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Register *op_id* on the stand-in connector; return the list of handler calls."""
    calls: list[str] = []
    monkeypatch.setitem(_TARGET, "secret", secret)
    monkeypatch.setitem(_TARGET, "calls", calls)
    # The stand-in takes no params: the op's own params check, card preview and
    # Vault permission check are for the real operation.
    monkeypatch.delitem(_validate._PARAMS_CHECKS, op_id, raising=False)
    monkeypatch.delitem(_preview._PREVIEW_BUILDERS, op_id, raising=False)
    monkeypatch.delitem(_preview._PERMISSION_PREFLIGHTS, op_id, raising=False)
    register_connector_v2(product=_PRODUCT, version="", impl_id="", cls=_StandInConnector)
    embedding = AsyncMock()
    embedding.encode_one.return_value = [0.1] * 384
    await register_typed_operation(
        product=_PRODUCT,
        version="1.x",
        impl_id=_PRODUCT,
        op_id=op_id,
        handler=_stand_in_handler,
        summary="Make a made-up credential.",
        description="Stand-in that answers with a made-up new credential.",
        parameter_schema={"type": "object", "additionalProperties": False},
        when_to_use=None,
        safety_level="dangerous",
        requires_approval=True,
        embedding_service=embedding,
    )
    return calls


def _parts(secret: str) -> list[str]:
    """The secret and its two halves: no part of it may show."""
    half = len(secret) // 2
    return [secret, secret[:half], secret[half:]]


def _assert_no_part(secret: str, blob: str, where: str) -> None:
    for part in _parts(secret):
        assert part not in blob, f"a part of the new secret is in {where}"


async def _audit_blob() -> str:
    async with get_sessionmaker()() as session:
        rows = (await session.execute(select(AuditLog))).scalars().all()
    return json.dumps([[row.payload, row.raw_payload] for row in rows], default=str)


async def _row_blob(model: Any, key: uuid.UUID) -> str:
    async with get_sessionmaker()() as session:
        row = await session.get(model, key)
        assert row is not None
        columns = {c.key: getattr(row, c.key, None) for c in model.__mapper__.column_attrs}
    return json.dumps(columns, default=str)


def test_the_list_holds_the_operations_of_every_kind() -> None:
    assert {
        "vault.token.create",
        "vault.token.create_and_store",
        "vault.auth.approle.generate_secret_id",
        "harbor.robot.create",
    } <= set(MINT_OPS)
    assert all(classify_op(op_id) == "credential_mint" for op_id in MINT_OPS)


@pytest.mark.parametrize("reveal", [False, True])
@pytest.mark.parametrize("op_id", MINT_OPS)
async def test_a_direct_call_answers_without_the_new_secret(
    op_id: str, reveal: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A person's ``reveal_secret: true`` on the value page gets no new credential."""
    secret = f"made-up-{secrets.token_hex(16)}"
    calls = await _register_stand_in(op_id, secret, monkeypatch)

    result = await dispatch(
        operator=_operator("requester").model_copy(update={"web_session": True}),
        connector_id=_CONNECTOR_ID,
        op_id=op_id,
        target=None,
        params={"reveal_secret": True} if reveal else {},
        _approved=True,
        console_value_page=reveal,
    )

    assert calls == ["call"]
    assert result.status == "ok", result
    assert result.result["id"] == 7
    _assert_no_part(secret, json.dumps(result.model_dump(mode="json")), "the answer")
    _assert_no_part(secret, await _audit_blob(), "the audit rows")


@pytest.mark.parametrize("op_id", MINT_OPS)
async def test_an_approved_background_run_keeps_no_new_secret(
    op_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = f"made-up-{secrets.token_hex(16)}"
    calls = await _register_stand_in(op_id, secret, monkeypatch)

    parked = await dispatch(
        operator=_operator("requester"),
        connector_id=_CONNECTOR_ID,
        op_id=op_id,
        target=None,
        params={},
    )
    assert parked.status == "awaiting_approval", parked
    request_id = uuid.UUID(parked.extras["approval_request_id"])
    async with get_sessionmaker()() as session:
        request = await approve_request(session, request_id, operator=_operator("approver"))
        await session.commit()
    service = OperationRunService()
    run_id = await service.submit_approval_resume(_operator("approver"), request, params=None)
    await service._store[run_id].task
    run_blob = await _row_blob(OperationRun, run_id)

    if waits_for_requester(request):
        # An operation whose answer has a field only the caller gets: the
        # approval runs nothing, and the one who asked runs it once.
        assert calls == []
        assert f'"status": "{WAITING_FOR_REQUESTER}"' in run_blob
        ran = await run_approved_call_for_requester(
            _operator("requester"), request_id, connector_id=_CONNECTOR_ID, op_id=op_id
        )
        assert ran.status == "ok", ran
    else:
        assert '"status": "ok"' in run_blob
    assert calls == ["call"]
    _assert_no_part(secret, run_blob, "the stored run result")
    _assert_no_part(secret, await _row_blob(ApprovalRequest, request_id), "the approval request")
    _assert_no_part(secret, await _audit_blob(), "the audit rows")
