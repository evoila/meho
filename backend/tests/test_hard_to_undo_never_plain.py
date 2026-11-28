# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""With ``CUSTOM_POLICY`` on, an operation that is hard to undo never has the plain mark.

Two made-up operations with the code's own approval mark, at level
``caution``: one with ``hard_to_undo`` and one with no sign. They differ
only in that field, so the test fails when ``has_plain_mark`` does not
read it.

* Looked up as for a direct call (``lookup_descriptor``), the operation
  that is hard to undo is not plain; the other one is.
* As a step of a multi-step operation, the step check reads the stored row
  (``step_rule_rows``), so the step is not plain either.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.db.models import EndpointDescriptor
from meho_backplane.operations import reset_dispatcher_caches, run_step_rules
from meho_backplane.operations._lookup import lookup_descriptor
from meho_backplane.operations.op_policy import has_plain_mark
from tests._hard_to_undo_helpers import TENANT, custom_policy, finish, register_op, start

pytestmark = pytest.mark.asyncio

_UNDO = "undo.widget.reset"
_PLAIN = "undo.widget.resize"


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    start(monkeypatch)
    custom_policy(monkeypatch, on=True)
    reset_dispatcher_caches()
    yield
    reset_dispatcher_caches()
    finish()


async def _looked_up(op_id: str) -> EndpointDescriptor:
    row = await lookup_descriptor(
        tenant_id=TENANT, product="undo", version="1.0", impl_id="undo-api", op_id=op_id
    )
    assert row is not None
    return row


def _step(op_id: str) -> EndpointDescriptor:
    """The in-memory row a step gate builds: only what the step declares."""
    return EndpointDescriptor(
        product="undo",
        version="1.0",
        impl_id="undo-api",
        op_id=op_id,
        source_kind="composite",
        safety_level="caution",
        requires_approval=True,
        parameter_schema={},
    )


async def _step_is_plain(op_id: str) -> bool:
    caller = Operator(
        sub="svc-plain",
        raw_jwt="header.payload.signature",
        tenant_id=TENANT,
        tenant_role=TenantRole.OPERATOR,
        principal_kind=PrincipalKind.SERVICE,
    )
    rows = await run_step_rules.step_rule_rows(_step(op_id), TENANT)
    return all([await run_step_rules._only_plain_mark(row, caller) for row in rows])


async def test_hard_to_undo_is_never_plain_as_a_call_or_as_a_step() -> None:
    await register_op(_UNDO, "deletes")
    await register_op(_PLAIN, None)

    assert not has_plain_mark(await _looked_up(_UNDO))
    assert has_plain_mark(await _looked_up(_PLAIN))
    assert not await _step_is_plain(_UNDO)
    assert await _step_is_plain(_PLAIN)
