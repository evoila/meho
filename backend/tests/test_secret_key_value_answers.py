# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A secret in a ``key=value`` text or a YAML value with spaces stays out of every answer.

A safe read returns files, each with a text. Through the REST door and the
MCP door, the caller does not get the made-up secret and the audit row does
not keep it:

* a secret-named ``key=value`` / ``key = value`` line (``.env``, INI,
  properties);
* a secret-named YAML field whose value has a space, also quoted: the whole
  value is hidden, not only its first word;
* a secret-named ``key=value`` in the middle of the sentence of an error,
  in the error answer and in the audit row.

Each call runs once for each of two tenants: each audit row belongs to the
caller's tenant, and neither holds the secret.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator, Iterator
from typing import Any, Final
from unittest.mock import AsyncMock

import pytest
import structlog
from fastapi.testclient import TestClient
from sqlalchemy import inspect, select
from structlog.testing import capture_logs

from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.connectors.base import Connector
from meho_backplane.connectors.registry import clear_registry, register_connector_v2
from meho_backplane.connectors.schemas import FingerprintResult, ProbeResult
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AuditLog
from meho_backplane.main import app
from meho_backplane.mcp.auth import verify_mcp_jwt_and_bind
from meho_backplane.middleware import verify_jwt_and_bind
from meho_backplane.operations import register_typed_operation, reset_dispatcher_caches
from meho_backplane.retrieval.embedding import EMBEDDING_DIMENSION
from tests.mcp_test_fixtures import (
    OPERATOR_TENANT_ID,
    build_operator,
    isolated_registry,
    post_mcp,
    required_settings_env,
)

__all__ = ["isolated_registry", "required_settings_env"]

#: Made-up secret words. None of them can stand in an id or a hash.
_SECRET: Final = "made" + "UpWombatSecret"
_SHORT: Final = "Wq7" + "zX"
_FIRST, _SECOND, _THIRD = "longish" + "value123", "Kestrel" + "Wing", "Tail" + "Wind"
_WORDS: Final = (_SECRET, _SHORT, _FIRST, _SECOND, _THIRD)
_SPACED: Final = f"{_FIRST} {_SECOND} {_THIRD}"

_CONNECTOR_ID: Final = "sample-1.x"
_READ_OP: Final = "sample.files.list"
_FAIL_OP: Final = "sample.file.apply"

#: The forms of the made-up read: the file text the connector returns.
_FORMS: Final[dict[str, str]] = {
    "dbPassword=": f"dbPassword={_SECRET}\nhost=db-1\n",
    "short password=": f"password={_SHORT}\nhost=db-1\n",
    "aws_secret_access_key = ": f"[default]\naws_secret_access_key = {_SECRET}\nregion = eu-1\n",
    "jwtSecret=": f"jwtSecret={_SECRET}\n",
    "encryptionKey=": f"encryptionKey={_SECRET}\n",
    "value holds =": f"dbPassword={_SECRET}=={_SECRET}\n",
    "yaml with spaces": f"db:\n  password: {_SPACED}\n",
    "quoted yaml with spaces": f'db:\n  password: "{_SPACED}"\n',
    "quoted env line with spaces": f'DB_PASSWORD="{_SPACED}"\n',
    "ini line with spaces": f"[db]\ndb_password = {_SPACED}\n",
    "escaped quote in a quoted value": f'password="{_FIRST}\\" {_SECRET}"\n',
    "quoted and plain parts glued": f'dbPassword="{_FIRST}"{_SECRET} run\n',
    "unclosed quote before a key": f'dbPassword="{_FIRST}\njwtSecret="{_SECRET}"\n',
    "unclosed yaml quote before a key": f'password: "{_FIRST}\njwtSecret: {_SECRET}\n',
    "parts glued after DB_PASSWORD": f'DB_PASSWORD="{_FIRST}"{_SECRET} run\n',
    "escaped space after password": f"password={_FIRST}\\ {_SECRET} run\n",
    "single quote after a backslash": f"password='{_FIRST}\\' jwtSecret='{_SECRET}'\n",
    "leading comma": f"dbPassword=,{_SECRET}\n",
    "literal tab escape": f"dbPassword=\\t{_SECRET}\n",
    "unclosed quote glued to a value": f'password={_FIRST}"{_SECRET} run\n',
    "unclosed single quote glued": f'DB_PASSWORD="{_FIRST}"\'{_SECRET} run\n',
    "second key after DB_PASSWORD": f"DB_PASSWORD={_FIRST} jwtSecret={_SECRET} psql\n",
    "second key after a hidden word": f"PGUSER=app password={_FIRST} jwtSecret={_SECRET} psql\n",
}

#: The text of the made-up read, set by each test.
_FILE_TEXT: list[str] = [""]


class _Caller:
    operator: Operator = build_operator(TenantRole.OPERATOR, scopes=frozenset())


class _SampleStub(Connector):
    product = "sample"
    version = "1.x"
    impl_id = "sample"

    async def fingerprint(self, target: Any, operator: Any = None) -> FingerprintResult:  # type: ignore[override]
        raise NotImplementedError

    async def probe(self, target: Any) -> ProbeResult:  # type: ignore[override]
        raise NotImplementedError


async def _list_files(operator: Operator, target: Any, params: dict[str, Any]) -> dict[str, Any]:
    return {"files": [{"path": "/etc/app/app.env", "text": _FILE_TEXT[0]}]}


#: The error sentence of the failing operation; each test sets it.
_ERROR_PAIR: list[str] = [""]


async def _apply_file(operator: Operator, target: Any, params: dict[str, Any]) -> dict[str, Any]:
    raise RuntimeError(f"could not apply the file: {_ERROR_PAIR[0]} host=db-1")


def _embedding_service() -> AsyncMock:
    service = AsyncMock()
    service.encode_one.return_value = [0.0] * EMBEDDING_DIMENSION
    service.encode.return_value = [[0.0] * EMBEDDING_DIMENSION]
    service.dimension = EMBEDDING_DIMENSION
    return service


async def _register() -> None:
    register_connector_v2(product="sample", version="", impl_id="", cls=_SampleStub)
    for op_id, handler in ((_READ_OP, _list_files), (_FAIL_OP, _apply_file)):
        await register_typed_operation(
            product="sample",
            version="1.x",
            impl_id="sample",
            op_id=op_id,
            handler=handler,
            summary="Read the app files.",
            description="Read the app files.",
            parameter_schema={"type": "object", "properties": {}, "additionalProperties": False},
            safety_level="safe",
            requires_approval=False,
            when_to_use=None,
            embedding_service=_embedding_service(),
        )


@pytest.fixture
def client() -> Iterator[TestClient]:
    async def _caller() -> Operator:
        op = _Caller.operator
        structlog.contextvars.bind_contextvars(operator_sub=op.sub, tenant_id=str(op.tenant_id))
        return op

    app.dependency_overrides[verify_jwt_and_bind] = _caller
    app.dependency_overrides[verify_mcp_jwt_and_bind] = _caller
    try:
        with TestClient(app) as test_client:
            yield test_client
    finally:
        app.dependency_overrides.pop(verify_jwt_and_bind, None)
        app.dependency_overrides.pop(verify_mcp_jwt_and_bind, None)


@pytest.fixture
async def ops(client: TestClient) -> AsyncIterator[None]:
    """The made-up operations, registered after the app started."""
    clear_registry()
    reset_dispatcher_caches()
    await _register()
    yield
    clear_registry()
    reset_dispatcher_caches()


#: Two service logins, each in its own tenant.
_TENANTS: Final = (OPERATOR_TENANT_ID, uuid.UUID("00000000-0000-0000-0000-00000000b123"))


def _service(tenant_id: uuid.UUID) -> Operator:
    return build_operator(TenantRole.OPERATOR, scopes=frozenset()).model_copy(
        update={
            "principal_kind": PrincipalKind.SERVICE,
            "sub": f"service-{tenant_id.hex[-4:]}",
            "tenant_id": tenant_id,
        }
    )


def _rest(client: TestClient, op_id: str) -> str:
    response = client.post(
        "/api/v1/operations/call",
        json={"connector_id": _CONNECTOR_ID, "op_id": op_id, "params": {}},
    )
    assert response.status_code == 200, response.text
    return response.text


def _mcp(client: TestClient, op_id: str) -> str:
    response = post_mcp(
        client,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "call_operation",
                "arguments": {"connector_id": _CONNECTOR_ID, "op_id": op_id, "params": {}},
            },
        },
    )
    assert response.status_code == 200, response.text
    return json.dumps(json.loads(response.json()["result"]["content"][0]["text"]))


_DOORS = pytest.mark.parametrize("door", [_rest, _mcp], ids=["rest", "mcp"])


def _shown(blob: str) -> list[str]:
    return [word for word in _WORDS if word in blob]


async def _rows(op_id: str) -> list[AuditLog]:
    async with get_sessionmaker()() as session:
        query = select(AuditLog).where(AuditLog.path == op_id)
        return list((await session.scalars(query)).all())


def _call_for_each_tenant(client: TestClient, door: Any, op_id: str) -> list[str]:
    answers = []
    for tenant_id in _TENANTS:
        _Caller.operator = _service(tenant_id)
        answers.append(door(client, op_id))
    return answers


async def _assert_audit_rows_hold_no_secret(op_id: str) -> list[AuditLog]:
    rows = await _rows(op_id)
    assert sorted(str(row.tenant_id) for row in rows) == sorted(str(t) for t in _TENANTS)
    for row in rows:
        # Every column of the row: the payload, the raw payload, the error.
        columns = {attr.key: getattr(row, attr.key) for attr in inspect(row).mapper.column_attrs}
        stored = json.dumps(columns, default=str)
        assert _shown(stored) == [], stored
    return rows


@_DOORS
@pytest.mark.parametrize("form", list(_FORMS))
@pytest.mark.usefixtures("ops")
async def test_the_caller_and_the_audit_row_never_get_the_secret(
    client: TestClient, door: Any, form: str
) -> None:
    _FILE_TEXT[0] = _FORMS[form]

    with capture_logs() as logs:
        answers = _call_for_each_tenant(client, door, _READ_OP)

    for answer in answers:
        assert '"ok"' in answer, answer
        assert _shown(answer) == [], answer
    assert _shown(json.dumps(logs, default=str)) == []
    await _assert_audit_rows_hold_no_secret(_READ_OP)


@_DOORS
@pytest.mark.usefixtures("ops")
async def test_a_text_with_no_secret_named_field_comes_back_as_it_is(
    client: TestClient, door: Any
) -> None:
    text = "host=db-1\nport = 5432\nnote: a = b, x == y\nurl=https://db.example/?a=1\n"
    _FILE_TEXT[0] = text

    answer = door(client, _READ_OP)

    assert json.dumps(text) in answer, answer


@_DOORS
@pytest.mark.parametrize(
    ("pair", "shown"),
    [
        (f"dbPassword={_SECRET}", "dbPassword=[REDACTED:param_name]"),
        (f"dbPassword = {_SECRET}", "dbPassword = [REDACTED:param_name]"),
        (f'DB_PASSWORD="{_FIRST}"{_SECRET}', "DB_[REDACTED:api_key]"),
        (
            f"password='{_FIRST}\\' jwtSecret={_SECRET}",
            "[REDACTED:api_key] jwtSecret=[REDACTED:param_name]",
        ),
        (f"dbPassword=,{_SECRET}", "dbPassword=[REDACTED:param_name]"),
    ],
    ids=["no-space", "spaces-around", "glued-parts", "single-quote-backslash", "leading-comma"],
)
@pytest.mark.usefixtures("ops")
async def test_an_error_sentence_with_a_secret_named_pair_hides_only_the_value(
    client: TestClient, door: Any, pair: str, shown: str
) -> None:
    _ERROR_PAIR[0] = pair
    with capture_logs() as logs:
        answers = _call_for_each_tenant(client, door, _FAIL_OP)

    for answer in answers:
        assert '"error"' in answer, answer
        assert _shown(answer) == [], answer
        # The rest of the sentence stays readable, and the key with it.
        assert f"could not apply the file: {shown} host=db-1" in answer
    assert _shown(json.dumps(logs, default=str)) == []
    await _assert_audit_rows_hold_no_secret(_FAIL_OP)


@_DOORS
@pytest.mark.parametrize("key", ["encryptionKey", "token"])
@pytest.mark.usefixtures("ops")
async def test_an_error_with_a_json_text_hides_the_key_after_an_escaped_line_break(
    client: TestClient, door: Any, key: str
) -> None:
    # The error holds a JSON text; its line break is the two characters ``\\n``.
    _ERROR_PAIR[0] = json.dumps({"log": f"dbPassword={_FIRST}\n{key}={_SECRET}\n"})
    with capture_logs() as logs:
        answers = _call_for_each_tenant(client, door, _FAIL_OP)

    for answer in answers:
        assert '"error"' in answer, answer
        assert _shown(answer) == [], answer
        assert key in answer
    assert _shown(json.dumps(logs, default=str)) == []
    await _assert_audit_rows_hold_no_secret(_FAIL_OP)


@_DOORS
@pytest.mark.parametrize(
    "pair",
    [
        json.dumps({"log": f"host=db\tencryptionKey={_SECRET}"}),
        f'level=error msg="could not apply: dbPassword={_SECRET} host=db"',
    ],
    ids=["after-a-plain-key-and-a-tab", "inside-a-quoted-plain-value"],
)
@pytest.mark.usefixtures("ops")
async def test_an_error_hides_a_secret_inside_or_after_the_value_of_a_plain_key(
    client: TestClient, door: Any, pair: str
) -> None:
    _ERROR_PAIR[0] = pair
    with capture_logs() as logs:
        answers = _call_for_each_tenant(client, door, _FAIL_OP)

    for answer in answers:
        assert '"error"' in answer, answer
        assert _shown(answer) == [], answer
        assert "=[REDACTED:param_name]" in answer
    assert _shown(json.dumps(logs, default=str)) == []
    await _assert_audit_rows_hold_no_secret(_FAIL_OP)
