# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The step journal puts each mark on the entry of the step it belongs to.

Two ``dispatch_child`` steps of one multi-step operation can run at the same
time. When a person's approval lets a credential read go ahead, the
"cleared by a person" mark goes on that read's own entry, not on the entry
that was started last. The class of a step's row is checked the same way in
``test_op_class_stored_mint_reveal_and_ran_row.py``.

Fixture values are made up.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from typing import Any

import pytest

from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.connectors import OperationResult
from meho_backplane.operations.composite import get_dispatch_child
from meho_backplane.operations.composite_steps import (
    STEP_RUN_AGAIN,
    STEP_STARTED,
    child_step_entry,
    composite_step_journal,
    mark_child_cleared_by_person,
)
from meho_backplane.settings import get_settings

_CONNECTOR = "vault-1.x"
_COMPOSITE = "widget.multi.step"
_READ = "vault.kv.read"
_LIST = "vault.kv.list"


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _operator() -> Operator:
    return Operator(
        sub="person-a",
        raw_jwt="header.payload.signature",
        tenant_id=uuid.UUID("11111111-2222-3333-4444-555555555555"),
        tenant_role=TenantRole.OPERATOR,
        principal_kind=PrincipalKind.USER,
        token_checked=True,
    )


def _child() -> Any:
    async def stand_in_dispatch(**kwargs: Any) -> OperationResult:
        op_id = kwargs["op_id"]
        if op_id == _READ:
            # The other step starts first, so its entry is the last one.
            await list_started.wait()
            mark_child_cleared_by_person(op_id)
        else:
            list_started.set()
        return OperationResult(status="ok", op_id=op_id, result={"made": "up"}, duration_ms=0.0)

    list_started = asyncio.Event()
    return get_dispatch_child(
        dispatch=stand_in_dispatch,
        parent_operator=_operator(),
        parent_target=None,
        parent_audit_id=uuid.uuid4(),
        parent_op_id=_COMPOSITE,
    )


@pytest.mark.asyncio
async def test_a_read_a_person_cleared_is_marked_on_its_own_entry_when_steps_overlap() -> None:
    with composite_step_journal(_COMPOSITE) as journal:
        child = _child()
        await asyncio.gather(
            child(connector_id=_CONNECTOR, op_id=_READ, params={"path": "app/one"}),
            child(connector_id=_CONNECTOR, op_id=_LIST, params={"path": "app/"}),
        )

    by_op = {entry["op_id"]: entry for entry in journal.entries}
    assert journal.entries[-1]["op_id"] == _LIST
    # A resume does not send the cleared read again ...
    assert by_op[_READ]["status"] == STEP_STARTED
    # ... and the other read, which went ahead with no person, keeps its mark.
    assert by_op[_LIST]["status"] == STEP_RUN_AGAIN


def test_a_mark_with_no_bound_step_changes_no_entry() -> None:
    with composite_step_journal(_COMPOSITE) as journal:
        journal.start(_CONNECTOR, _READ, None, {}, may_send_again=True)
        mark_child_cleared_by_person(_READ)

    assert [entry["status"] for entry in journal.entries] == [STEP_RUN_AGAIN]


@pytest.mark.parametrize(
    ("op_id", "status"),
    [(_READ, STEP_STARTED), (_LIST, STEP_RUN_AGAIN), ("", STEP_RUN_AGAIN)],
    ids=["same_op", "other_op", "empty_op"],
)
def test_a_mark_for_another_op_id_leaves_the_bound_entry_as_it_is(op_id: str, status: str) -> None:
    with composite_step_journal(_COMPOSITE) as journal:
        entry = journal.start(_CONNECTOR, _READ, None, {}, may_send_again=True)
        with child_step_entry(journal, entry):
            mark_child_cleared_by_person(op_id)

    assert entry["status"] == status


def test_an_entry_of_an_outer_run_is_not_marked_while_an_inner_run_is_current() -> None:
    with composite_step_journal(_COMPOSITE) as outer:
        entry = outer.start(_CONNECTOR, _READ, None, {}, may_send_again=True)
        with child_step_entry(outer, entry), composite_step_journal("widget.inner.step"):
            mark_child_cleared_by_person(_READ)

    assert entry["status"] == STEP_RUN_AGAIN
