# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A call that is a change because of its params, at the console call form.

The same rule and the same two stand-in operations as
``test_reader_change_by_params.py``: a ``safe`` read whose connector marks a
call with the key ``secret`` in its params as a credential call, and a
write at ``caution`` with no approval flag. The ``params`` field of the form
is JSON text. Text that is not JSON, a value that is not a JSON object and
JSON nested too deep for the parser are params the role check cannot read,
so only what does not depend on the params decides. The form also sends
its fields (``params_mode=form``): the role check reads them the same way as
the call. MEHO stores nothing and runs nothing for a Reader. An Operator
keeps its answers.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, update

from meho_backplane import op_classes
from meho_backplane.auth.operator import TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import EndpointDescriptor, OperationRun
from meho_backplane.op_classes import declare_credential_check
from tests.test_reader_change_by_params import PARAMS_READ, PARAMS_WRITE, secret_in_params
from tests.test_reader_change_refused_console import (
    _BODY,
    _approval_requests,
    _nested,
    reader,  # noqa: F401 - pytest fixture
)
from tests.test_ui_operations import (
    _TENANT_A,
    _bff_env,
    _client_with_role_and_csrf,
    _csrf_headers,
    _patch_call_operation,
    _seed_group_and_op,
    _seed_tenant,
    _wait_for_the_answer,
)

__all__ = ["_bff_env", "_wait_for_the_answer"]

_SECRET = json.dumps({"path": "x", "secret": "made-up"})


@pytest.fixture
def stand_ins() -> Iterator[None]:
    """The two stand-in operations, looked up by the call form."""
    declare_credential_check(PARAMS_READ, secret_in_params)
    for op_id, level in ((PARAMS_READ, "safe"), (PARAMS_WRITE, "caution")):
        _seed_group_and_op(
            tenant_id=None,
            product="vault",
            version="1.x",
            impl_id="vault",
            group_key=f"group-{op_id}",
            group_name=f"Group {op_id}",
            op_id=op_id,
            safety_level=level,
            requires_approval=False,
        )
    yield
    op_classes._CREDENTIAL_CHECKS.pop(PARAMS_READ, None)


def _form(op_id: str, params: str) -> dict[str, str]:
    return {"connector_id": "vault-1.x", "op_id": op_id, "target": "", "params": params}


#: (op_id, ``params`` text) -> ``None`` when a Reader gets the code and the
#: sentence; else the call goes on, and the answer is the same as an
#: Operator's: (status, the answer holds "Cannot run", calls that reached
#: the stand-in).
_READER_CASES: dict[str, tuple[str, str, tuple[int, bool, int] | None]] = {
    "read with secret": (PARAMS_READ, _SECRET, None),
    "read with no params": (PARAMS_READ, "{}", (200, False, 1)),
    "read with a path": (PARAMS_READ, '{"path": "x"}', (200, False, 1)),
    "read with broken JSON": (PARAMS_READ, "{", (400, True, 0)),
    "read with a list": (PARAMS_READ, '["secret"]', (400, True, 0)),
    "read with a string": (PARAMS_READ, '"secret"', (400, True, 0)),
    "read with a number": (PARAMS_READ, "7", (400, True, 0)),
    "read nested 100,000 levels": (PARAMS_READ, _nested(100_000), (422, False, 0)),
    "write with broken JSON": (PARAMS_WRITE, "{", None),
    "write with a list": (PARAMS_WRITE, '["secret"]', None),
    "write with a string": (PARAMS_WRITE, '"secret"', None),
    "write with a number": (PARAMS_WRITE, "7", None),
    "write nested 100,000 levels": (PARAMS_WRITE, _nested(100_000), None),
}


@pytest.mark.parametrize("case", list(_READER_CASES))
@pytest.mark.usefixtures("_wait_for_the_answer", "stand_ins")
def test_a_reader_console_call_is_a_change_by_its_params_as_at_the_gate(
    monkeypatch: pytest.MonkeyPatch,
    reader: tuple[TestClient, str],  # noqa: F811
    case: str,
) -> None:
    client, csrf = reader
    received = _patch_call_operation(monkeypatch, {"status": "ok", "result": {}, "extras": {}})
    op_id, params, expected = _READER_CASES[case]

    response = client.post(
        "/ui/operations/call", headers=_csrf_headers(csrf), data=_form(op_id, params)
    )

    if expected is None:
        assert (response.status_code, response.json()) == (403, _BODY)
        assert received == []
    else:
        answer = (response.status_code, "Cannot run" in response.text, len(received))
        assert answer == expected, response.text[:300]
    assert _approval_requests() == 0


#: (op_id, ``params`` text) -> (status, the answer holds "Cannot run",
#: calls that reached the stand-in). An Operator's answers.
_OPERATOR_CASES: dict[str, tuple[str, str, tuple[int, bool, int]]] = {
    "write with no params": (PARAMS_WRITE, "{}", (200, False, 1)),
    "write with secret": (PARAMS_WRITE, _SECRET, (200, False, 1)),
    "read with secret": (PARAMS_READ, _SECRET, (200, False, 1)),
    "read with broken JSON": (PARAMS_READ, "{", (400, True, 0)),
    "write with a list": (PARAMS_WRITE, '["secret"]', (400, True, 0)),
    "write with a string": (PARAMS_WRITE, '"secret"', (400, True, 0)),
    "write with a number": (PARAMS_WRITE, "7", (400, True, 0)),
    "write nested 100,000 levels": (PARAMS_WRITE, _nested(100_000), (422, False, 0)),
}


@pytest.mark.parametrize("case", list(_OPERATOR_CASES))
@pytest.mark.usefixtures("_wait_for_the_answer", "stand_ins")
def test_an_operator_console_call_with_the_same_params_keeps_its_answer(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    received = _patch_call_operation(monkeypatch, {"status": "ok", "result": {}, "extras": {}})
    op_id, params, expected = _OPERATOR_CASES[case]
    client, mock, csrf = _client_with_role_and_csrf(
        tenant_id=_TENANT_A, operator_sub="operator-person", role=TenantRole.OPERATOR
    )

    with mock:
        response = client.post(
            "/ui/operations/call", headers=_csrf_headers(csrf), data=_form(op_id, params)
        )

    answer = (response.status_code, "Cannot run" in response.text, len(received))
    assert answer == expected, response.text[:300]
    assert _approval_requests() == 0


#: The fields of the "form" view: a secret by its name, a marked secret
#: reference, and a param that makes the call wait.
_FIELDS_SCHEMA = {
    "type": "object",
    "properties": {
        "path": {"type": "string"},
        "secret": {"type": "string"},
        "login_ref": {"type": "string", "x-meho-secret-ref": True},
        "port": {"type": "integer"},
    },
}

#: Case -> (op_id, the fields of the form) and the answer of a Reader, as in
#: ``_READER_CASES``.
_FIELD_CASES: dict[str, tuple[str, dict[str, str], tuple[int, bool, int] | None]] = {
    "a credential call by its params": (PARAMS_READ, {"p:/secret": "made-up"}, None),
    "a secret reference": (PARAMS_READ, {"p:/login_ref": "made/up"}, None),
    "a param that waits": (PARAMS_READ, {"p:/port": "8443"}, None),
    "a plain read": (PARAMS_READ, {"p:/path": "x"}, (200, False, 1)),
    "a read with nothing filled in": (PARAMS_READ, {"p:/secret": ""}, (200, False, 1)),
    "a read with a wrong field": (PARAMS_READ, {"p:/port": "many"}, (400, True, 0)),
    "a read with an unknown field": (PARAMS_READ, {"p:/gone": "x"}, (400, True, 0)),
    "a write with a wrong field": (PARAMS_WRITE, {"p:/port": "many"}, None),
    "a write": (PARAMS_WRITE, {"p:/path": "x"}, None),
}


def _stored_runs() -> int:
    async def _count() -> int:
        async with get_sessionmaker()() as session:
            query = select(func.count()).select_from(OperationRun)
            return int((await session.execute(query)).scalar_one())

    return asyncio.run(_count())


@pytest.fixture
def with_fields(stand_ins: None) -> Iterator[None]:
    """The stand-in operations with inputs, one of which makes a call wait."""

    async def _do() -> None:
        async with get_sessionmaker()() as session, session.begin():
            await session.execute(
                update(EndpointDescriptor).values(parameter_schema=_FIELDS_SCHEMA)
            )

    asyncio.run(_do())
    before = op_classes._WAIT_WHEN_SET.copy()
    op_classes.declare_wait_when_set(PARAMS_READ, ["port"])
    yield
    op_classes._WAIT_WHEN_SET.clear()
    op_classes._WAIT_WHEN_SET.update(before)


@pytest.mark.parametrize("case", list(_FIELD_CASES))
@pytest.mark.usefixtures("_wait_for_the_answer", "with_fields")
def test_a_reader_cannot_ask_for_a_change_with_the_fields_of_the_form(
    monkeypatch: pytest.MonkeyPatch,
    reader: tuple[TestClient, str],  # noqa: F811
    case: str,
) -> None:
    client, csrf = reader
    received = _patch_call_operation(monkeypatch, {"status": "ok", "result": {}, "extras": {}})
    op_id, fields, expected = _FIELD_CASES[case]
    # The closed JSON view says something harmless: it must not count.
    data = {**_form(op_id, "{}"), "params_mode": "form", **fields}

    response = client.post("/ui/operations/call", headers=_csrf_headers(csrf), data=data)

    if expected is None:
        assert (response.status_code, response.json()) == (403, _BODY)
        assert (received, _stored_runs()) == ([], 0)
    else:
        answer = (response.status_code, "Cannot run" in response.text, len(received))
        assert answer == expected, response.text[:300]
    assert _approval_requests() == 0
