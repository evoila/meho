# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""With ``CUSTOM_POLICY`` on, each step of an approved run asks the fixed rules.

The whole path: a service login calls a multi-step operation. Its first
step waits for a person. A person approves it, and the run goes on under
that approval (``resume_dispatch_after_approval``). Then the run reaches
the step under test, as a step of the step gate
(:func:`~meho_backplane.operations.composite.enforce_subop_policy`) or as a
child call (``dispatch_child``). The tests read the stored approval
requests and the audit rows. The cases that depend on how the approver
signed in go through the approve routes:
``test_custom_policy_run_steps_routes.py`` and
``test_custom_policy_run_steps_console_rights.py``.

A person approves only the first step, so the step under test is not on
that approval's card: it waits for its own approval in both switch states.
The stored reason names the rule that holds first.

With the switch on:

* a step whose operation has only the plain "always ask" mark waits
  because it is not on the card;
* a step that a fixed rule covers (a delete name, a change of rights, a
  credential call, a call to an address the caller gives, a stored
  ``destructive`` tag or ``DELETE`` verb) waits for its own approval, also
  when only the stored row of a step-gate step says so;
* a root-shell step and a step an override made wait still wait, also an
  override row of the caller's tenant;
* for a step-gate step, the facts of the built-in row and of the caller's
  tenant's own row both count (cases R1 to R4).

Each test that asserts a wait also reads the step's own ``approval.request``
audit row (``own.request_audit_id``): it names the step and its request.

With the switch off, the step rule reads no stored row.

All names and values are made up.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import EndpointDescriptor, OperationPolicyOverride
from meho_backplane.operations import _validate, run_step_rules
from meho_backplane.operations.approval_queue import resume_dispatch_after_approval
from meho_backplane.operations.caller_address import CALLER_ADDRESS_MARKER
from meho_backplane.operations.op_policy import (
    OpKey,
    OpPolicyEditError,
    PolicyEditResult,
    apply_policy_edit,
    remove_override,
)
from tests import _composite_wait_audit_helpers as h
from tests import _custom_policy_remote_steps_helpers as r
from tests import _custom_policy_run_steps_helpers as c
from tests._custom_policy_run_steps_helpers import Step

pytestmark = pytest.mark.asyncio

_PLAIN = Step("probe.things.label", "safe", True)
_PLAIN_CAUTION = Step("probe.things.label", "caution", True)
_DELETE_NAME = Step("probe.things.delete", "dangerous", False)
_CREDENTIAL = Step("vault.token.create", "safe", False)
_OVERRIDDEN = Step("probe.things.resize", "safe", False)
_CALLER_ADDRESS = Step("probe.things.fetch", "dangerous", False)
_TAGGED = Step("probe.things.zap", "dangerous", False)
_DELETE_VERB = Step("probe.things.drop", "dangerous", False)
_OTHER_TENANT = UUID("00000000-0000-0000-0000-0000000000f6")
_ADDRESS_SCHEMA = {
    "type": "object",
    "properties": {"url": {"type": "string", CALLER_ADDRESS_MARKER: True}},
}
_BOTH_PATHS = pytest.mark.parametrize("child", [False, True], ids=["step", "child-call"])
_BOTH_STATES = pytest.mark.parametrize("on", [True, False], ids=["switch-on", "switch-off"])


@pytest.fixture(autouse=True)
def _state(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    # The stand-in steps take no params: the real operation's params check is not under test.
    monkeypatch.delitem(_validate._PARAMS_CHECKS, "vault.token.create", raising=False)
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


async def _run_step(
    session: AsyncSession,
    stub: AsyncMock,
    step: Step,
    *,
    child: bool = False,
    approver_role: TenantRole = TenantRole.OPERATOR,
    **stored: Any,
) -> Any:
    """Register *step*, start the run, approve its first step, and let the run go on."""
    await c.register(session, stub, step, child=child, **stored)
    return await _start_and_resume(child=child, approver_role=approver_role)


async def _start_and_resume(*, child: bool, approver_role: TenantRole) -> Any:
    """Start the run, approve its first step as *approver_role*, and let the run go on."""
    request_id = await c.start_run(c.run_op(child=child))
    request = await h.approve(request_id, sub=c.APPROVER_SUB, role=approver_role)
    return await resume_dispatch_after_approval(
        operator=c.token_approver().model_copy(update={"tenant_role": approver_role}),
        request=request,
        params=None,
    )


async def _waits(result: Any, step: Step, *, child: bool) -> None:
    assert result.status == "awaiting_approval", result.error
    own = await c.assert_waits(step, child=child)
    assert str(own.id) == result.extras["approval_request_id"]
    h.assert_wait_row((await h.rows(c.run_op(child=child)))[-1], result)


@_BOTH_PATHS
async def test_on_a_step_with_only_the_plain_mark_not_on_the_card_waits(
    monkeypatch: pytest.MonkeyPatch,
    stub_embedding_service: AsyncMock,
    session: AsyncSession,
    child: bool,
) -> None:
    c.switch(monkeypatch, on=True)
    # The Admin approved only the first step: the step is not on that card.
    result = await _run_step(
        session, stub_embedding_service, _PLAIN, child=child, approver_role=TenantRole.TENANT_ADMIN
    )
    await _waits(result, _PLAIN, child=child)


@_BOTH_PATHS
async def test_off_a_step_with_the_plain_mark_waits(
    monkeypatch: pytest.MonkeyPatch,
    stub_embedding_service: AsyncMock,
    session: AsyncSession,
    child: bool,
) -> None:
    c.switch(monkeypatch, on=False)
    result = await _run_step(session, stub_embedding_service, _PLAIN, child=child)
    await _waits(result, _PLAIN, child=child)


@pytest.mark.parametrize(
    "step", [_DELETE_NAME, c.RIGHTS, c.POLICY, _CREDENTIAL, c.ROOT_SHELL], ids=lambda s: s.op_id
)
@_BOTH_PATHS
async def test_on_a_step_a_fixed_rule_or_the_root_shell_mark_covers_waits(
    monkeypatch: pytest.MonkeyPatch,
    stub_embedding_service: AsyncMock,
    session: AsyncSession,
    step: Step,
    child: bool,
) -> None:
    c.switch(monkeypatch, on=True)
    result = await _run_step(session, stub_embedding_service, step, child=child)
    await _waits(result, step, child=child)


@pytest.mark.parametrize(
    ("step", "child"),
    [
        (_DELETE_NAME, False),
        (c.RIGHTS, False),
        (c.ROOT_SHELL, False),
        (_DELETE_NAME, True),
        (c.ROOT_SHELL, True),
    ],
    ids=["step-delete", "step-rights", "step-root-shell", "child-delete", "child-root-shell"],
)
async def test_off_the_same_steps_wait_for_their_own_approval(
    monkeypatch: pytest.MonkeyPatch,
    stub_embedding_service: AsyncMock,
    session: AsyncSession,
    step: Step,
    child: bool,
) -> None:
    c.switch(monkeypatch, on=False)
    result = await _run_step(session, stub_embedding_service, step, child=child)
    await _waits(result, step, child=child)


@_BOTH_STATES
async def test_a_credential_step_waits_in_both_switch_states(
    monkeypatch: pytest.MonkeyPatch,
    stub_embedding_service: AsyncMock,
    session: AsyncSession,
    on: bool,
) -> None:
    c.switch(monkeypatch, on=on)
    result = await _run_step(session, stub_embedding_service, _CREDENTIAL)
    await _waits(result, _CREDENTIAL, child=False)


# -- the stored facts of the step's operation ------------------------------------

#: The stored rows of cases 3 and 4: the step, and what its stored row holds.
_STORED_CASES = [
    pytest.param(_CALLER_ADDRESS, {"schema": _ADDRESS_SCHEMA}, id="caller-address"),
    pytest.param(_TAGGED, {"tags": ["destructive"]}, id="destructive-tag"),
    pytest.param(_DELETE_VERB, {"method": "DELETE"}, id="delete-verb"),
]


@pytest.mark.parametrize(("step", "stored"), _STORED_CASES)
@_BOTH_PATHS
async def test_on_a_step_whose_stored_row_a_fixed_rule_covers_waits(
    monkeypatch: pytest.MonkeyPatch,
    stub_embedding_service: AsyncMock,
    session: AsyncSession,
    step: Step,
    stored: dict[str, Any],
    child: bool,
) -> None:
    c.switch(monkeypatch, on=True)
    result = await _run_step(
        session, stub_embedding_service, step, child=child, stored=True, **stored
    )
    await _waits(result, step, child=child)


class _Reads:
    """Counts the reads of a step's stored rows by the step rule, and the rows it gets."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.reads: list[str] = []
        self.rows: list[tuple[EndpointDescriptor, list[EndpointDescriptor]]] = []
        real_read = run_step_rules._stored_step_rows
        real_rows = run_step_rules.step_rule_rows

        async def _read(step: EndpointDescriptor, tenant_id: Any) -> Any:
            if step.op_id != h.STEP_A:
                self.reads.append(step.op_id)
            return await real_read(step, tenant_id)

        async def _rows(step: EndpointDescriptor, tenant_id: Any) -> list[EndpointDescriptor]:
            copies = await real_rows(step, tenant_id)
            if step.op_id != h.STEP_A:
                self.rows.append((step, copies))
            return copies

        monkeypatch.setattr(run_step_rules, "_stored_step_rows", _read)
        monkeypatch.setattr(run_step_rules, "step_rule_rows", _rows)


@pytest.mark.parametrize(("step", "stored"), _STORED_CASES)
async def test_off_the_step_rule_reads_no_stored_row_and_the_step_waits(
    monkeypatch: pytest.MonkeyPatch,
    stub_embedding_service: AsyncMock,
    session: AsyncSession,
    step: Step,
    stored: dict[str, Any],
) -> None:
    c.switch(monkeypatch, on=False)
    reads = _Reads(monkeypatch)
    result = await _run_step(session, stub_embedding_service, step, stored=True, **stored)
    assert reads.reads == []
    [(row, copies)] = reads.rows
    assert copies == [row]
    assert copies[0] is row
    await _waits(result, step, child=False)


@pytest.mark.parametrize(("step", "stored"), _STORED_CASES)
async def test_on_the_stored_facts_go_only_into_the_copy_the_step_rule_reads(
    monkeypatch: pytest.MonkeyPatch,
    stub_embedding_service: AsyncMock,
    session: AsyncSession,
    step: Step,
    stored: dict[str, Any],
) -> None:
    c.switch(monkeypatch, on=True)
    reads = _Reads(monkeypatch)
    result = await _run_step(session, stub_embedding_service, step, stored=True, **stored)
    assert reads.reads == [step.op_id]
    [(row, [copy])] = reads.rows
    assert copy is not row
    assert (row.parameter_schema, row.method, row.tags) == ({}, None, None)
    assert copy.parameter_schema == stored.get("schema", {"type": "object"})
    assert copy.method == stored.get("method")
    assert copy.tags == stored.get("tags", [])
    _, own = await c.requests()
    assert own.proposed_effect["safety_level"] == step.safety_level
    await _waits(result, step, child=False)


# -- override rows -----------------------------------------------------------------


async def _override(step: Step, *, tenant_id: UUID | None = None, **fields: Any) -> None:
    async with get_sessionmaker()() as s, s.begin():
        s.add(
            OperationPolicyOverride(
                tenant_id=tenant_id,
                product="vault",
                version="1.x",
                impl_id="vault",
                op_id=step.op_id,
                set_by_sub="admin-a",
                **fields,
            )
        )


@_BOTH_STATES
@_BOTH_PATHS
async def test_a_step_an_override_made_wait_still_waits(
    monkeypatch: pytest.MonkeyPatch,
    stub_embedding_service: AsyncMock,
    session: AsyncSession,
    on: bool,
    child: bool,
) -> None:
    c.switch(monkeypatch, on=on)
    await _override(_OVERRIDDEN, requires_approval=True)
    result = await _run_step(session, stub_embedding_service, _OVERRIDDEN, child=child)
    await _waits(result, _OVERRIDDEN, child=child)


@_BOTH_PATHS
async def test_on_a_plain_mark_step_with_an_override_flag_too_still_waits(
    monkeypatch: pytest.MonkeyPatch,
    stub_embedding_service: AsyncMock,
    session: AsyncSession,
    child: bool,
) -> None:
    c.switch(monkeypatch, on=True)
    await _override(_PLAIN, requires_approval=True)
    result = await _run_step(session, stub_embedding_service, _PLAIN, child=child)
    await _waits(result, _PLAIN, child=child)


@pytest.mark.parametrize(
    ("tenant_id", "waits"),
    [(h.TENANT_ID, True), (_OTHER_TENANT, False)],
    ids=["override-of-the-caller-s-tenant", "override-of-another-tenant"],
)
@_BOTH_PATHS
async def test_on_a_plain_mark_step_with_a_tenant_override_flag(
    monkeypatch: pytest.MonkeyPatch,
    stub_embedding_service: AsyncMock,
    session: AsyncSession,
    tenant_id: UUID,
    waits: bool,
    child: bool,
) -> None:
    c.switch(monkeypatch, on=True)
    await _override(_PLAIN_CAUTION, tenant_id=tenant_id, requires_approval=True)
    # The Admin approved only the first step: the step is not on that card.
    # The override of the caller's tenant names its own rule.
    result = await _run_step(
        session,
        stub_embedding_service,
        _PLAIN_CAUTION,
        child=child,
        approver_role=TenantRole.TENANT_ADMIN,
    )
    await _waits(result, _PLAIN_CAUTION, child=child)
    own = await c.own_request_row((await c.requests())[-1])
    rule = "requires_approval" if waits else "not_on_the_approval_card"
    assert own.payload["wait_reason"] == c.STEP_RULE_WAIT.format(rule)


@_BOTH_STATES
@_BOTH_PATHS
async def test_a_step_an_override_raised_to_destructive_is_denied(
    monkeypatch: pytest.MonkeyPatch,
    stub_embedding_service: AsyncMock,
    session: AsyncSession,
    on: bool,
    child: bool,
) -> None:
    c.switch(monkeypatch, on=on)
    await _override(_OVERRIDDEN, safety_level="destructive")
    result = await _run_step(session, stub_embedding_service, _OVERRIDDEN, child=child)
    assert result.status == "denied", result
    assert c.ran == [h.STEP_A]
    assert len(await c.requests()) == 1
    step_rows = await h.rows(_OVERRIDDEN.op_id)
    assert [r.payload["result_status"] for r in step_rows] == ["denied"]


async def _admin_turns_approval_on(
    step: Step, *, install_wide: bool = False
) -> OperationPolicyOverride | None:
    """An admin turns approval on for *step*; returns the stored override row.

    A tenant admin edits for the tenant; with *install_wide* a platform admin
    edits for the whole install.
    """
    admin = Operator(
        sub="admin-a",
        raw_jwt="header.payload.signature",
        tenant_id=h.TENANT_ID,
        tenant_role=TenantRole.TENANT_ADMIN,
        platform_admin=install_wide,
        principal_kind=PrincipalKind.USER,
    )
    async with get_sessionmaker()() as s, s.begin():
        row = (
            await s.execute(
                select(EndpointDescriptor).where(
                    EndpointDescriptor.op_id == step.op_id, EndpointDescriptor.tenant_id.is_(None)
                )
            )
        ).scalar_one()
        await apply_policy_edit(
            s,
            row=row,
            scope_tenant_id=None if install_wide else h.TENANT_ID,
            operator=admin,
            safety_level=None,
            requires_approval=True,
            reason="test: approval on",
            person_present=True,
            tighten_only=False,
            max_age_seconds=300,
        )
    async with get_sessionmaker()() as s:
        return (
            await s.execute(
                select(OperationPolicyOverride).where(OperationPolicyOverride.op_id == step.op_id)
            )
        ).scalar_one_or_none()


@_BOTH_STATES
@_BOTH_PATHS
async def test_an_admin_s_approval_on_for_a_plain_mark_step_keeps_the_step_from_running(
    monkeypatch: pytest.MonkeyPatch,
    stub_embedding_service: AsyncMock,
    session: AsyncSession,
    on: bool,
    child: bool,
) -> None:
    """The edit is stored as a raise to ``destructive``, with either state of the switch.

    A ``destructive`` step runs only with its preview, as a step whose level
    an admin raised by hand does. This run sends none, so the step is
    refused under an Admin's run approval, and nothing of it runs.
    """
    c.switch(monkeypatch, on=on)
    await c.register(session, stub_embedding_service, _PLAIN_CAUTION, child=child, stored=True)
    stored = await _admin_turns_approval_on(_PLAIN_CAUTION)
    assert stored is not None
    assert (stored.safety_level, stored.requires_approval) == ("destructive", None)
    result = await _start_and_resume(child=child, approver_role=TenantRole.TENANT_ADMIN)
    assert result.status == "denied", result
    assert result.extras["error_code"] == "preview_binding_required"
    assert _PLAIN_CAUTION.op_id not in c.ran


@_BOTH_STATES
@_BOTH_PATHS
async def test_an_install_wide_approval_on_reaches_a_tenant_copy_with_the_plain_mark(
    monkeypatch: pytest.MonkeyPatch,
    stub_embedding_service: AsyncMock,
    session: AsyncSession,
    on: bool,
    child: bool,
) -> None:
    """The built-in row is ``destructive``; the tenant's own copy has the plain mark.

    The platform admin's edit is stored as a raise to ``destructive``, with
    either state of the switch. So the tenant's step and child call need
    their preview, and are refused under an Admin's run approval.
    """
    c.switch(monkeypatch, on=on)
    stored: list[OperationPolicyOverride | None] = []

    async def _edit() -> None:
        stored.append(await _admin_turns_approval_on(_PLAIN_CAUTION, install_wide=True))

    result = await r.run_remote(
        session,
        stub_embedding_service,
        _PLAIN_CAUTION,
        {"level": "destructive", "typed": True},
        {"typed": True},
        child=child,
        approver_role=TenantRole.TENANT_ADMIN,
        before_start=_edit,
    )
    [override] = stored
    assert override is not None
    assert (override.tenant_id, override.safety_level, override.requires_approval) == (
        None,
        "destructive",
        None,
    )
    # The raise makes the step ``destructive``, which is refused without a
    # preview: the step does not run.
    assert result.status == "denied", result
    assert result.extras["error_code"] == "preview_binding_required"
    assert _PLAIN_CAUTION.op_id not in c.ran


async def _platform_admin_removes(
    step: Step, *, reason: str | None, person_present: bool
) -> PolicyEditResult:
    """A platform admin removes the install-wide override of *step*."""
    admin = Operator(
        sub="admin-a",
        raw_jwt="header.payload.signature",
        tenant_id=h.TENANT_ID,
        tenant_role=TenantRole.TENANT_ADMIN,
        platform_admin=True,
        principal_kind=PrincipalKind.USER,
    )
    async with get_sessionmaker()() as s, s.begin():
        row = (
            await s.execute(
                select(EndpointDescriptor).where(
                    EndpointDescriptor.op_id == step.op_id, EndpointDescriptor.tenant_id.is_(None)
                )
            )
        ).scalar_one()
        return await remove_override(
            s,
            key=OpKey.of(row),
            scope_tenant_id=None,
            operator=admin,
            reason=reason,
            person_present=person_present,
            max_age_seconds=300,
        )


@_BOTH_STATES
async def test_a_stale_removal_of_the_install_wide_approval_on_is_refused(
    monkeypatch: pytest.MonkeyPatch,
    stub_embedding_service: AsyncMock,
    session: AsyncSession,
    on: bool,
) -> None:
    """With the switch on, removing the override for a plain-mark tenant copy needs the checks.

    A removal with a stale sign-in and no reason is refused, and the
    override stays. The edit is stored as a raise to ``destructive`` with
    either state of the switch, so the child call needs its preview and is
    refused.
    """
    c.switch(monkeypatch, on=on)
    stored: list[OperationPolicyOverride | None] = []

    async def _edit_then_remove() -> None:
        stored.append(await _admin_turns_approval_on(_PLAIN_CAUTION, install_wide=True))
        if on:
            with pytest.raises(OpPolicyEditError):
                await _platform_admin_removes(_PLAIN_CAUTION, reason=None, person_present=False)

    result = await r.run_remote(
        session,
        stub_embedding_service,
        _PLAIN_CAUTION,
        {"level": "destructive", "typed": True},
        {"typed": True},
        child=True,
        approver_role=TenantRole.TENANT_ADMIN,
        before_start=_edit_then_remove,
    )
    [override] = stored
    async with get_sessionmaker()() as s:
        left = (
            await s.execute(
                select(OperationPolicyOverride).where(
                    OperationPolicyOverride.op_id == _PLAIN_CAUTION.op_id
                )
            )
        ).scalar_one_or_none()
    assert override is not None
    assert left is not None
    assert (left.tenant_id, left.safety_level, left.requires_approval) == (
        None,
        "destructive",
        None,
    )
    assert result.status == "denied", result
    assert result.extras["error_code"] == "preview_binding_required"


async def test_a_fresh_removal_with_a_reason_of_the_install_wide_approval_on_passes(
    monkeypatch: pytest.MonkeyPatch,
    stub_embedding_service: AsyncMock,
    session: AsyncSession,
) -> None:
    """With the switch on, a platform admin with a fresh sign-in and a reason may remove it.

    The built-in row is ``dangerous`` with approval on, so no fixed rule
    holds it. The removal names the tenant whose copy loses approval. The
    child call then waits for its own approval: the Admin approved only the
    first step, so the child call is not on that card.
    """
    c.switch(monkeypatch, on=True)
    removed: list[PolicyEditResult] = []

    async def _edit_then_remove() -> None:
        assert await _admin_turns_approval_on(_PLAIN_CAUTION, install_wide=True) is not None
        removed.append(
            await _platform_admin_removes(
                _PLAIN_CAUTION, reason="test: approval back to the code", person_present=True
            )
        )

    result = await r.run_remote(
        session,
        stub_embedding_service,
        _PLAIN_CAUTION,
        {"level": "dangerous", "typed": True},
        {"typed": True},
        child=True,
        approver_role=TenantRole.TENANT_ADMIN,
        before_start=_edit_then_remove,
    )
    [done] = removed
    assert done.approval_ended_for_tenants == (h.TENANT_ID,)
    assert result.status == "awaiting_approval", result.error
    assert c.ran == [h.STEP_A]


# -- a built-in row and the tenant's own row of a step-gate step ------------------

_FETCH = Step("POST:/probe/things/{id}/fetch", "dangerous", False)
_ZAP = Step("POST:/probe/things/{id}/zap", "dangerous", False)


_ADDRESS = {"schema": _ADDRESS_SCHEMA}
_DESTRUCTIVE = {"tags": ["destructive"]}
_NO_MARK: dict[str, Any] = {}
#: Cases R1 to R4: the step, the facts of the built-in row and of the tenant's
#: own row, and whether the step waits with the switch on.
_TWO_ROW_CASES = [
    pytest.param(_FETCH, _ADDRESS, _NO_MARK, True, id="R1-address-on-the-built-in-row"),
    pytest.param(_FETCH, _NO_MARK, _ADDRESS, True, id="R2-address-on-the-tenant-row"),
    pytest.param(_ZAP, _DESTRUCTIVE, _NO_MARK, True, id="R3-destructive-on-the-built-in-row"),
    pytest.param(_ZAP, _NO_MARK, _DESTRUCTIVE, True, id="R3-destructive-on-the-tenant-row"),
    pytest.param(_FETCH, _NO_MARK, _NO_MARK, False, id="R4-no-mark"),
]


@pytest.mark.parametrize(("step", "built_in", "tenant_row", "waits_on"), _TWO_ROW_CASES)
@_BOTH_STATES
async def test_the_facts_of_the_built_in_row_and_the_tenant_row_both_count(
    monkeypatch: pytest.MonkeyPatch,
    stub_embedding_service: AsyncMock,
    session: AsyncSession,
    step: Step,
    built_in: dict[str, Any],
    tenant_row: dict[str, Any],
    waits_on: bool,
    on: bool,
) -> None:
    """An Admin approves the first step; the step is not on that card and waits.

    With the switch on, a fact of either row names its fixed rule in the
    stored reason. Otherwise the reason is that the step is not on the card.
    """
    c.switch(monkeypatch, on=on)
    reads = _Reads(monkeypatch)
    result = await r.run_remote(
        session,
        stub_embedding_service,
        step,
        built_in,
        tenant_row,
        approver_role=TenantRole.TENANT_ADMIN,
    )
    if on:
        assert reads.reads == [step.op_id]
        [(_, copies)] = reads.rows
        assert len(copies) == 2
    else:
        assert reads.reads == []
    assert result.status == "awaiting_approval", result.error
    own = await c.assert_waits(step, child=False, run_op_id=r.REMOTE_RUN)
    reason = (await c.own_request_row(own)).payload["wait_reason"]
    assert ("(floor:" in reason) is (on and waits_on), reason
