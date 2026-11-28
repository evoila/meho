# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A step whose operation is hard to undo waits for a service login, as a direct call does.

A service login runs a multi-step operation whose one step is an operation
that is hard to undo (``hard_to_undo``), at level ``caution`` and with no
approval flag. The step declares none of that: the step gate reads it from
the stored row. The service login holds a standing grant of the step, made
with the switch ``CUSTOM_POLICY`` off, or a run approval that lists it.

* With the switch off, the grant or the run approval covers the step, as
  on main.
* With the switch on, the step waits for a person, the same as a direct
  call of the operation: no grant use and no run approval use is written,
  and the waiting request names the rule ``floor:delete_waits``.

All names and values are made up.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AuditLog, RunApproval, ServicePrincipalGrant
from meho_backplane.operations import reset_dispatcher_caches
from meho_backplane.operations._audit import work_ref_var
from tests import _fixed_rules_table_helpers as t
from tests._hard_to_undo_helpers import custom_policy, finish, start
from tests._sandbox_mode_helpers import grant_use_rows, seed_grant_row

pytestmark = pytest.mark.asyncio

_STEP = t.Shape("box.reset", "caution", False, hard_to_undo="deletes")
_SERVICE = "table-service"
_WORK_REF = "run-7123"


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    start(monkeypatch)
    reset_dispatcher_caches()
    t.CURRENT[:] = [_STEP]
    t.RAN.clear()
    yield
    reset_dispatcher_caches()
    t.CURRENT.clear()
    t.RAN.clear()
    finish()


async def _run_approval() -> uuid.UUID:
    approval_id = uuid.uuid4()
    now = datetime.now(UTC)
    async with get_sessionmaker()() as session, session.begin():
        session.add(
            RunApproval(
                id=approval_id,
                tenant_id=t.TENANT,
                principal_sub=_SERVICE,
                work_ref=_WORK_REF,
                entries=[{"connector_id": t.CONNECTOR, "op_id": _STEP.op_id}],
                reason="test: reset the box in this run",
                requested_at=now,
                expires_at=now + timedelta(hours=1),
                approved_at=now,
                approved_by_sub="person-approver",
            )
        )
    return approval_id


async def _run_approval_uses(approval_id: uuid.UUID) -> int:
    async with get_sessionmaker()() as session:
        rows = await session.scalars(select(AuditLog).where(AuditLog.path == "approval.decision"))
        return sum(1 for row in rows if row.payload.get("run_approval_id") == str(approval_id))


async def _answers(how: str) -> dict[str, tuple[str, str | None]]:
    """The step and the direct call, run by the service login under *how*."""
    token = work_ref_var.set(_WORK_REF if how == "run_approval" else None)
    try:
        step = await t.call("service", t.RUN_OP)
        direct = await t.call("service", _STEP.op_id)
    finally:
        work_ref_var.reset(token)
    return {
        name: (status, await t.request_rule(request_id) if request_id else None)
        for name, (status, request_id) in (("step", step), ("direct", direct))
    }


@pytest.mark.parametrize("how", ["standing_grant", "run_approval"])
async def test_a_hard_to_undo_step_waits_like_a_direct_call_with_the_switch_on(
    monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    custom_policy(monkeypatch, on=False)
    await t.register_all([_STEP])
    grant_id = await seed_grant_row(
        model=ServicePrincipalGrant,
        tenant_id=t.TENANT,
        principal_sub=_SERVICE,
        op_id=_STEP.op_id,
        connector_id=t.CONNECTOR,
    )
    approval_id = await _run_approval()
    if how == "run_approval":
        async with get_sessionmaker()() as session, session.begin():
            grant = await session.get(ServicePrincipalGrant, grant_id)
            assert grant is not None
            grant.revoked_at = datetime.now(UTC)

    off = await _answers(how)
    uses_off = len(await grant_use_rows(grant_id)) + await _run_approval_uses(approval_id)
    custom_policy(monkeypatch, on=True)
    on = await _answers(how)
    uses_on = len(await grant_use_rows(grant_id)) + await _run_approval_uses(approval_id)

    assert off == {"step": ("ok", None), "direct": ("ok", None)}, off
    assert uses_off == 2
    assert on == {
        "step": ("awaiting_approval", "floor:delete_waits"),
        "direct": ("awaiting_approval", "floor:delete_waits"),
    }, on
    assert uses_on == uses_off
    assert [_STEP.op_id, "ran"] == t.RAN
