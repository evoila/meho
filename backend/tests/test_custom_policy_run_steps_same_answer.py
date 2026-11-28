# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A step of an approved run waits where a direct call and a child call wait.

With ``CUSTOM_POLICY`` on, one table of cases: each fixed rule and each
mark of an operation or of a call. Each case runs the same operation, at
level ``caution``, four ways, as the service login ``svc-probe-7``:

* ``direct``: a direct call under a standing grant made for it;
* ``runbook``: a step of a runbook run under a person's run approval that
  lists it (the run's change ticket is bound to the call);
* ``step``: a step of a multi-step operation, checked by the step gate,
  after a person approved the run;
* ``child``: a child call of a multi-step operation in the same kind of run.

The answer is "waits for its own approval" when the call does not run.
Each case gives one answer on all four ways, with one exception by design:
a standing grant made for an operation with the root shell mark covers a
direct call; no run approval covers it. The control case has no rule
and no mark: the grant, the run approval and the run's approval cover it.

All names and values are made up.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane import op_classes
from meho_backplane.auth.operator import PrincipalKind
from meho_backplane.connectors.registry import register_connector_v2
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import PermissionVerdict, RunApproval, ServicePrincipalGrant
from meho_backplane.operations._audit import work_ref_var
from meho_backplane.operations._lookup import lookup_descriptor
from meho_backplane.operations._validate import policy_gate
from meho_backplane.operations.wait_when_set import raise_descriptor_for_params
from tests import _composite_wait_audit_helpers as h
from tests import _custom_policy_remote_steps_helpers as r
from tests import _custom_policy_run_steps_helpers as c
from tests._custom_policy_run_steps_helpers import Step
from tests._people_behind_helpers import give_service_a_known_person

pytestmark = pytest.mark.asyncio

_WORK_REF = "change-probe-42"
_CALLER_ADDRESS = {
    "type": "object",
    "properties": {"host": {"type": "string", "x-meho-caller-address": True}},
}


def _mark(registry: str, value: Any) -> Callable[[pytest.MonkeyPatch], None]:
    """Set one registry of :mod:`meho_backplane.op_classes` for the test."""

    def _set(monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(op_classes, registry, value)

    return _set


@dataclass(frozen=True)
class Case:
    """One operation: its id, the facts of its stored row, the call's params, a code mark."""

    op_id: str
    facts: Mapping[str, Any] = field(default_factory=dict)
    params: Mapping[str, Any] = field(default_factory=dict)
    mark: Callable[[pytest.MonkeyPatch], None] | None = None
    waits: bool = True
    #: A standing grant made for the operation covers a direct call (the root shell mark).
    grant_covers: bool = False


_CASES = {
    "control-no-rule-no-mark": Case("probe.things.resize", waits=False),
    "target-rights": Case("probe.things.member_add", {"changes_rights": True}),
    "credential-class": Case("probe.things.token_read", {"op_class": "credential_read"}),
    "credential-capable": Case(
        "probe.things.key_make", mark=_mark("_CREDENTIAL_CAPABLE", {"probe.things.key_make"})
    ),
    "credential-params": Case(
        "probe.things.rotate",
        params={"rotate": True},
        mark=_mark("_CREDENTIAL_CHECKS", {"probe.things.rotate": lambda p: bool(p.get("rotate"))}),
    ),
    "caller-address": Case("probe.things.fetch", {"schema": _CALLER_ADDRESS}),
    "destructive-level": Case("probe.things.wipe", {"level": "destructive"}),
    "delete-name": Case("probe.things.delete"),
    "delete-verb": Case("DELETE:/probe/things/{id}"),
    "delete-tag": Case("probe.things.drop", {"tags": ["destructive"]}),
    "hard-to-undo": Case("probe.things.purge_old", {"hard_to_undo": "deletes"}),
    "delete-params": Case(
        "probe.things.sync",
        params={"prune": True},
        mark=_mark(
            "_DELETE_CHECKS",
            {"probe.things.sync": lambda p: "the sync deletes" if p.get("prune") else None},
        ),
    ),
    "rights-change": Case(c.RIGHTS.op_id),
    "policy-change": Case(c.POLICY.op_id),
    "root-shell": Case(c.ROOT_SHELL.op_id, grant_covers=True),
    "per-call-approval": Case(
        "probe.things.reboot", mark=_mark("_PER_CALL_APPROVAL", {"probe.things.reboot"})
    ),
    "always-wait-params": Case(
        "probe.things.reset",
        params={"force": True},
        mark=_mark("_WAIT_WHEN_SET", {"probe.things.reset": frozenset({"force"})}),
    ),
}
_PATHS = ("direct", "runbook", "step", "child")


@pytest.fixture(autouse=True)
def _state(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    yield from c.reset(monkeypatch)


@pytest.fixture
async def session() -> AsyncIterator[AsyncSession]:
    async with get_sessionmaker()() as s:
        yield s


@pytest.fixture
def stub_embedding_service() -> AsyncMock:
    service = AsyncMock()
    service.encode_one.return_value = h.EMBEDDING
    service.encode.return_value = [h.EMBEDDING]
    service.dimension = 384
    return service


def _facts(case: Case) -> dict[str, Any]:
    return {"level": "caution", "typed": True, **case.facts}


async def _gate_answer(step: Step, case: Case, *, runbook: bool) -> bool:
    """True when the gate makes the call wait under a grant (direct) or a run approval."""
    register_connector_v2(product="probe", version="1.x", impl_id="probe", cls=r._ProbeConnector)
    await give_service_a_known_person(h.TENANT_ID, c.SERVICE_SUB)
    now = datetime.now(UTC)
    async with get_sessionmaker()() as s, s.begin():
        s.add(r.probe_row(step, None, _facts(case)))
        if runbook:
            s.add(
                RunApproval(
                    tenant_id=h.TENANT_ID,
                    principal_sub=c.SERVICE_SUB,
                    work_ref=_WORK_REF,
                    entries=[{"connector_id": r.STEP_CONNECTOR, "op_id": step.op_id}],
                    reason="test: the runbook's steps",
                    requested_at=now,
                    expires_at=now + timedelta(hours=1),
                    approved_at=now,
                    approved_by_sub=c.APPROVER_SUB,
                )
            )
        else:
            s.add(
                ServicePrincipalGrant(
                    tenant_id=h.TENANT_ID,
                    principal_sub=c.SERVICE_SUB,
                    op_id=step.op_id,
                    connector_id=r.STEP_CONNECTOR,
                    target_id=None,
                    reason="test: the direct call",
                    created_by_sub="test-admin",
                )
            )
    descriptor = await lookup_descriptor(
        tenant_id=h.TENANT_ID, product="probe", version="1.x", impl_id="probe", op_id=step.op_id
    )
    assert descriptor is not None
    params = dict(case.params)
    raise_descriptor_for_params(descriptor, params)
    token = work_ref_var.set(_WORK_REF if runbook else None)
    try:
        verdict, _reason = await policy_gate(
            operator=h.operator(sub=c.SERVICE_SUB, principal_kind=PrincipalKind.SERVICE),
            descriptor=descriptor,
            target=None,
            connector_id=r.STEP_CONNECTOR,
            params=params,
            decide_only=True,
        )
    finally:
        work_ref_var.reset(token)
    return verdict is not PermissionVerdict.AUTO_EXECUTE


@pytest.mark.parametrize("path", _PATHS)
@pytest.mark.parametrize("case_id", list(_CASES))
async def test_on_each_way_of_calling_gives_the_same_answer(
    monkeypatch: pytest.MonkeyPatch,
    stub_embedding_service: AsyncMock,
    session: AsyncSession,
    case_id: str,
    path: str,
) -> None:
    case = _CASES[case_id]
    c.switch(monkeypatch, on=True)
    if case.mark is not None:
        case.mark(monkeypatch)
    step = Step(case.op_id, "caution", False)
    if path in ("direct", "runbook"):
        waits = await _gate_answer(step, case, runbook=path == "runbook")
    else:
        result = await r.run_remote(
            session,
            stub_embedding_service,
            step,
            _facts(case),
            None,
            child=path == "child",
            params=dict(case.params),
        )
        assert result.status in {"ok", "awaiting_approval", "denied"}, result
        waits = result.status != "ok"
    expected = case.waits and not (path == "direct" and case.grant_covers)
    assert waits is expected, (case_id, path)
