# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A refusal that MEHO stores names fields and kinds, never a sent value or map key.

* The params schema check: a map key that the schema does not declare is one
  fixed mark (``<key>``) in every answer, also in the answer of a new call.
* An async run stores its whole answer: it holds no such key either.
* ``targets.register`` refuses a machine login's credential path without
  quoting it, also in the audit row.
* The PEM check of ``tls_ca_pin`` keeps the parser's text: that text holds
  no part of the input.
* A map key with a lone surrogate gets an answer that can be sent.

Every test value is made up at run time.
"""

from __future__ import annotations

import json
import secrets
import uuid
from typing import Any

import pytest
from fastapi.testclient import TestClient

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.connectors.targets.ops import (
    TARGETS_REGISTER_OP_ID,
    TARGETS_REGISTRY_CONNECTOR_ID,
    TARGETS_REMOVE_OP_ID,
)
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import OperationRun, PermissionVerdict
from meho_backplane.db.models import Target as TargetORM
from meho_backplane.input_refusal import FixedMessageError
from meho_backplane.mcp.schemas import INVALID_PARAMS
from meho_backplane.operations import dispatcher
from meho_backplane.operations._dispatch import policy_step
from meho_backplane.operations._validate import validate_params
from meho_backplane.operations.operation_run import OperationRunNotFoundError
from meho_backplane.operations.operation_run_service import OperationRunService
from meho_backplane.targets.schemas import validate_ca_pin_pem
from tests.mcp_test_fixtures import (
    OPERATOR_TENANT_ID,
    isolated_registry,  # noqa: F401 — pytest-discovered autouse fixture
    required_settings_env,  # noqa: F401 — pytest-discovered autouse fixture
)
from tests.test_targets_model_refusal_stores_no_value import (
    _mcp_client,  # noqa: F401 — pytest-discovered fixture
    _registered_ops,  # noqa: F401 — pytest-discovered autouse fixture
    _stored_text,
    _target,  # noqa: F401 — pytest-discovered fixture
)
from tests.test_targets_register_machine_secret_ref import _service_operator


def _made() -> str:
    return f"zz{secrets.token_hex(6)}"


_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "name": {"type": "string"},
        "labels": {"type": "object", "additionalProperties": {"type": "integer"}},
        "spec": {
            "type": "object",
            "properties": {"size": {"type": "integer"}},
            "additionalProperties": False,
        },
    },
    "additionalProperties": False,
}


# ------------------------------------------------------- the params schema check


def test_a_schema_refusal_holds_a_mark_for_a_nested_key() -> None:
    key = f"token_{_made()}"

    (entry,) = validate_params(_SCHEMA, {"labels": {"a": 1, key: "x"}})

    assert entry["path"] == "$.labels.<key>"
    assert entry["validator"] == "type"
    assert key not in json.dumps(entry)


def test_a_schema_refusal_holds_a_mark_for_an_undeclared_key() -> None:
    nested, top = f"n_{_made()}", f"t_{_made()}"

    entries = validate_params(_SCHEMA, {"name": "a", "spec": {"size": 1, nested: 2}, top: 3})

    text = json.dumps(entries)
    assert text.count("undeclared property: <key> (") == 2
    assert {entry["path"] for entry in entries} == {"$", "$.spec"}
    assert nested not in text
    assert top not in text


def test_a_schema_refusal_keeps_a_declared_name() -> None:
    entries = validate_params(_SCHEMA, {"name": 7, "spec": {"size": "x"}})

    assert {entry["path"] for entry in entries} == {"$.name", "$.spec.size"}


def test_a_lone_surrogate_key_is_a_mark_and_the_answer_can_be_sent() -> None:
    (entry,) = validate_params(_SCHEMA, {"labels": {"\ud800" + _made(): "x"}})

    assert entry["path"] == "$.labels.<key>"
    json.dumps(entry, ensure_ascii=False).encode("utf-8")


# ------------------------------------------- an async run stores its whole answer


def _admin(tenant_id: uuid.UUID) -> Operator:
    return Operator(
        sub="person:async",
        name="Person",
        email=None,
        raw_jwt="fixture-jwt-not-real",
        tenant_id=tenant_id,
        tenant_role=TenantRole.TENANT_ADMIN,
    )


async def test_an_async_run_stores_no_key_the_caller_sent(
    _target: TargetORM,  # noqa: F811
) -> None:
    made = _made()
    operator = _admin(OPERATOR_TENANT_ID)
    service = OperationRunService()

    run_id = await service.submit_call(
        operator,
        {
            "connector_id": TARGETS_REGISTRY_CONNECTOR_ID,
            "op_id": TARGETS_REMOVE_OP_ID,
            "params": {"target_id": str(_target.id), f"api_{made}": 1},
        },
    )
    await service._store[run_id].task

    async with get_sessionmaker()() as session:
        run = await session.get(OperationRun, run_id)
    assert run is not None
    stored = " ".join(repr(getattr(run, c.key)) for c in run.__table__.columns)
    assert "undeclared property: <key> (" in stored
    assert made not in stored
    assert made not in await _stored_text()
    # A second tenant does not read the stored answer at all.
    with pytest.raises(OperationRunNotFoundError):
        await service.poll(_admin(uuid.uuid4()), run_id)


# ----------------------------- targets.register: a machine login's credential path


async def test_a_refused_machine_secret_ref_is_stored_without_the_path(
    _target: TargetORM,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    made = _made()

    async def _runs_at_once(**_: Any) -> tuple[PermissionVerdict, str | None]:
        return PermissionVerdict.AUTO_EXECUTE, None

    monkeypatch.setattr(policy_step, "policy_gate", _runs_at_once)

    result = await dispatcher.dispatch(
        operator=_service_operator(),
        connector_id=TARGETS_REGISTRY_CONNECTOR_ID,
        op_id=TARGETS_REGISTER_OP_ID,
        target=None,
        params={
            "name": "new-01",
            "product": "postgres",
            "host": "93.184.216.34",
            "secret_ref": f"tenants/{OPERATOR_TENANT_ID}/{made}",
        },
    )

    text = json.dumps(result.model_dump(mode="json"), default=str)
    assert result.status == "error", text
    assert "secret_ref_not_own" in text
    assert made not in text
    stored = await _stored_text()
    assert "secret_ref_not_own" in stored
    assert made not in stored


# ------------------------------------------------------------ the PEM check


_MARK = "MARKzq9"


@pytest.mark.parametrize(
    "pin",
    [
        f"-----BEGIN CERTIFICATE-----\n{_MARK}!!!\n-----END CERTIFICATE-----\n",
        f"-----BEGIN {_MARK}-----\nAAAA\n-----END {_MARK}-----\n",
        f"-----BEGIN CERTIFICATE {_MARK}-----\nAAAA\n-----END CERTIFICATE-----\n",
        f"{_MARK}\n-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----\n",
        f"café {_MARK}",
    ],
    ids=["bad-base64", "marker-header", "marker-in-begin-line", "text-outside", "not-ascii"],
)
def test_the_pem_parser_text_holds_no_part_of_the_pin(pin: str) -> None:
    with pytest.raises(FixedMessageError) as caught:
        validate_ca_pin_pem(pin)

    assert "tls_ca_pin is not a valid PEM certificate bundle" in str(caught.value)
    assert _MARK.lower() not in str(caught.value).lower()


# ------------------------------------------ a lone surrogate key through MCP


async def test_a_lone_surrogate_key_through_mcp_stores_no_surrogate(
    _target: TargetORM,  # noqa: F811
    _mcp_client: TestClient,  # noqa: F811
) -> None:
    made = _made()
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": "meho_targets_register",
            "arguments": {
                "name": "new-01",
                "product": "ssh",
                "host": "93.184.216.34",
                "extras": {"\ud800" + made: {"\ud800": 1}},
                "secret_field_map": {"\ud800" + made: 7},
            },
        },
    }

    response = _mcp_client.post(
        "/mcp",
        content=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
    )

    assert response.status_code == 200, response.text
    assert response.json()["error"]["code"] == INVALID_PARAMS, response.text
    stored = await _stored_text()
    assert "\ud800" not in stored
    assert "\\ud800" not in stored
    assert made not in stored
