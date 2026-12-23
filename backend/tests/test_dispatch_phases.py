# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The phases of a dispatch, each with a bad case, and what the dispatcher keeps around them.

The dispatcher runs the phase modules of
:mod:`meho_backplane.operations._dispatch` in order. These tests check what
the split could break:

* another tenant's operation is not found, with one audit row for the caller;
* a name PostgreSQL cannot take, an empty name and a wrong verdict are refused;
* whatever a phase raises, the slot is given back and the values the caller's
  audit row uses are put back;
* the found call never shows its params in a log line;
* a function that moved is not on the dispatcher any more, so a test that
  still replaces it there fails instead of testing nothing.
"""

from __future__ import annotations

import ast
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.auth.principal_block import PrincipalBlockUnavailableError
from meho_backplane.connectors import OperationResult
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AuditLog, EndpointDescriptor, PermissionVerdict
from meho_backplane.operations import dispatcher
from meho_backplane.operations._audit import policy_decision_var, reveal_secret_var
from meho_backplane.operations._dispatch import (
    connector_step,
    find_operation,
    policy_step,
    reduce_answer,
)
from meho_backplane.operations.composite import approved_run_var
from meho_backplane.operations.reducer import PassThroughReducer
from meho_backplane.settings import get_settings

_TENANT_A = uuid.UUID("00000000-0000-0000-0000-00000000a253")
_TENANT_B = uuid.UUID("00000000-0000-0000-0000-00000000b253")
_CONNECTOR = "phasedemo-1.0"
_OP = "phasedemo.thing.read"
_CANARY = "made-up-secret-t253"


def _operator(tenant_id: uuid.UUID = _TENANT_A) -> Operator:
    return Operator(
        sub=f"phase-{tenant_id.hex[-4:]}",
        raw_jwt="x",
        tenant_id=tenant_id,
        tenant_role=TenantRole.OPERATOR,
    )


async def _module_handler(operator: Operator, target: Any, params: dict[str, Any]) -> Any:
    """A typed handler that needs no target."""
    del operator, target
    return {"seen": sorted(params)}


@pytest.fixture(autouse=True)
def _settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
async def tenant_a_operation() -> AsyncIterator[None]:
    """One operation that only tenant A has."""
    now = datetime.now(UTC)
    async with get_sessionmaker()() as session:
        session.add(
            EndpointDescriptor(
                id=uuid.uuid4(),
                tenant_id=_TENANT_A,
                product="phasedemo",
                version="1.0",
                impl_id="phasedemo",
                op_id=_OP,
                source_kind="typed",
                handler_ref=f"{__name__}._module_handler",
                summary="fixture",
                description="fixture",
                tags=[],
                parameter_schema={"type": "object"},
                safety_level="safe",
                requires_approval=False,
                is_enabled=True,
                created_at=now,
                updated_at=now,
            )
        )
        await session.commit()
    yield


async def _find(
    operator: Operator, *, op_id: str = _OP, connector_id: str = _CONNECTOR, **changes: Any
) -> find_operation.FoundCall | OperationResult:
    call: dict[str, Any] = {
        "target": None,
        "params": {"password": _CANARY},
        "params_hash": "h" * 64,
        "approved": False,
        "started": 0.0,
    }
    call.update(changes)
    return await find_operation.find_operation(
        operator=operator, connector_id=connector_id, op_id=op_id, **call
    )


async def _rows(tenant_id: uuid.UUID) -> list[AuditLog]:
    async with get_sessionmaker()() as session:
        found = await session.execute(select(AuditLog).where(AuditLog.tenant_id == tenant_id))
        return list(found.scalars().all())


# --- phase 1: find the operation -----------------------------------------


@pytest.mark.usefixtures("tenant_a_operation")
async def test_only_the_tenant_that_has_the_operation_finds_it() -> None:
    mine = await _find(_operator(_TENANT_A))
    theirs = await _find(_operator(_TENANT_B))

    assert isinstance(mine, find_operation.FoundCall)
    assert (mine.op_id, mine.connector_id) == (_OP, _CONNECTOR)
    assert mine.descriptor.tenant_id == _TENANT_A
    assert isinstance(theirs, OperationResult)
    assert theirs.extras["error_code"] in {"unknown_op", "unknown_connector"}
    # The refusal is on the caller's own audit log, and nothing on the other's.
    assert await _rows(_TENANT_A) == []
    (row,) = await _rows(_TENANT_B)
    assert row.operator_sub == _operator(_TENANT_B).sub
    assert _CANARY not in repr(row.payload)


@pytest.mark.usefixtures("tenant_a_operation")
async def test_a_found_call_never_shows_its_params() -> None:
    call = await _find(_operator())

    assert isinstance(call, find_operation.FoundCall)
    assert call.params == {"password": _CANARY}
    assert _CANARY not in repr(call)
    assert _CANARY not in f"{call}"


@pytest.mark.parametrize(
    ("connector_id", "op_id", "code"),
    [
        ("phasedemo\x00-1.0", _OP, "unknown_connector"),
        (_CONNECTOR, "phasedemo.\x00", "unknown_op"),
        (_CONNECTOR, "phasedemo.\ud800", "unknown_op"),
    ],
    ids=["nul-connector", "nul-op", "lone-surrogate-op"],
)
async def test_a_name_the_database_cannot_take_is_refused_before_any_lookup(
    monkeypatch: pytest.MonkeyPatch, connector_id: str, op_id: str, code: str
) -> None:
    lookup = AsyncMock()
    monkeypatch.setattr(find_operation, "lookup_descriptor", lookup)

    refused = await _find(_operator(), connector_id=connector_id, op_id=op_id)

    assert isinstance(refused, OperationResult)
    assert refused.status == "error"
    assert refused.extras["error_code"] == code
    assert "\x00" not in repr(refused.model_dump(mode="json"))
    lookup.assert_not_awaited()


@pytest.mark.usefixtures("tenant_a_operation")
async def test_an_empty_operation_name_is_not_found() -> None:
    refused = await _find(_operator(), op_id="")

    assert isinstance(refused, OperationResult)
    assert refused.status == "error"


# --- phases 2 to 5, around a stored operation -----------------------------


@pytest.fixture
def released(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """The call takes a slot; the returned mock is the call that gives it back."""
    monkeypatch.setattr(
        dispatcher, "stop_before_gate", AsyncMock(return_value=(None, "slot-of-t253"))
    )
    release = AsyncMock()
    monkeypatch.setattr(dispatcher, "release_dispatch_slot", release)
    return release


def _gate(monkeypatch: pytest.MonkeyPatch, **answer: Any) -> None:
    monkeypatch.setattr(policy_step, "policy_gate", AsyncMock(**answer))


async def _dispatch(operator: Operator | None = None) -> OperationResult:
    return await dispatcher.dispatch(
        operator=operator or _operator(), connector_id=_CONNECTOR, op_id=_OP, target=None, params={}
    )


@pytest.mark.usefixtures("tenant_a_operation")
async def test_a_call_that_passes_every_phase_runs_and_gives_its_slot_back(
    monkeypatch: pytest.MonkeyPatch, released: AsyncMock
) -> None:
    _gate(monkeypatch, return_value=(PermissionVerdict.AUTO_EXECUTE, None))

    result = await _dispatch()

    assert result.status == "ok", result
    released.assert_awaited_once_with("slot-of-t253")


@pytest.mark.usefixtures("tenant_a_operation")
@pytest.mark.parametrize("verdict", [None, "auto-execute", SimpleNamespace(value="new")])
async def test_a_verdict_that_is_not_a_known_yes_never_runs(
    monkeypatch: pytest.MonkeyPatch, released: AsyncMock, verdict: Any
) -> None:
    run = AsyncMock()
    monkeypatch.setattr(dispatcher, "_execute_and_audit", run)
    _gate(monkeypatch, return_value=(verdict, None))

    result = await _dispatch()

    assert result.status == "denied"
    run.assert_not_awaited()
    (row,) = await _rows(_TENANT_A)
    assert row.policy_decision == PermissionVerdict.DENY.value
    released.assert_awaited_once_with("slot-of-t253")


@pytest.mark.usefixtures("tenant_a_operation")
async def test_a_block_list_that_cannot_be_read_refuses_the_call_with_a_row(
    monkeypatch: pytest.MonkeyPatch, released: AsyncMock
) -> None:
    run = AsyncMock()
    monkeypatch.setattr(dispatcher, "_execute_and_audit", run)
    _gate(monkeypatch, side_effect=PrincipalBlockUnavailableError("db down"))

    result = await _dispatch()

    assert result.status == "error"
    assert result.extras["error_code"] == "principal_block_check_unavailable"
    run.assert_not_awaited()
    assert len(await _rows(_TENANT_A)) == 1
    released.assert_awaited_once_with("slot-of-t253")


@pytest.mark.usefixtures("tenant_a_operation")
@pytest.mark.parametrize("phase", ["decide_call", "resolve_connector", "refuse_changed_target"])
async def test_a_phase_that_raises_leaves_nothing_behind(
    monkeypatch: pytest.MonkeyPatch, released: AsyncMock, phase: str
) -> None:
    """The caller may itself be a multi-step operation: its own values must come back."""
    _gate(monkeypatch, return_value=(PermissionVerdict.AUTO_EXECUTE, None))
    monkeypatch.setattr(dispatcher, phase, AsyncMock(side_effect=RuntimeError("phase broke")))
    run = AsyncMock()
    monkeypatch.setattr(dispatcher, "_execute_and_audit", run)
    decision = policy_decision_var.set("the-parent's")
    reveal = reveal_secret_var.set(True)
    try:
        with pytest.raises(RuntimeError, match="phase broke"):
            await _dispatch()
        assert policy_decision_var.get() == "the-parent's"
        assert reveal_secret_var.get() is True
        assert approved_run_var.get() is False
    finally:
        policy_decision_var.reset(decision)
        reveal_secret_var.reset(reveal)
    run.assert_not_awaited()
    released.assert_awaited_once_with("slot-of-t253")


@pytest.mark.usefixtures("tenant_a_operation")
async def test_a_slot_that_cannot_be_given_back_does_not_change_the_answer(
    monkeypatch: pytest.MonkeyPatch, released: AsyncMock
) -> None:
    _gate(monkeypatch, return_value=(PermissionVerdict.AUTO_EXECUTE, None))
    released.side_effect = RuntimeError("store down")

    assert (await _dispatch()).status == "ok"


@pytest.mark.usefixtures("tenant_a_operation")
async def test_a_target_check_that_fails_refuses_the_call(monkeypatch: pytest.MonkeyPatch) -> None:
    call = await _find(_operator())
    assert isinstance(call, find_operation.FoundCall)
    target = SimpleNamespace(id=uuid.uuid4(), name="t", product="phasedemo", tenant_id=_TENANT_A)
    with_target = find_operation.FoundCall(
        **{name: getattr(call, name) for name in call.__slots__} | {"target": target}
    )
    monkeypatch.setattr(connector_step, "forget_target_if_changed", AsyncMock())
    monkeypatch.setattr(
        connector_step,
        "check_target_unchanged_before_handler",
        AsyncMock(side_effect=RuntimeError(_CANARY)),
    )

    refused = await connector_step.refuse_changed_target(with_target, None)

    assert refused is not None
    assert refused.status == "error"
    assert refused.extras["error_code"] == "target_freshness_check_failed"
    assert _CANARY not in repr(refused.model_dump(mode="json"))
    assert await connector_step.refuse_changed_target(call, None) is None  # no target, no check


# --- what stays on the dispatcher ----------------------------------------


@pytest.mark.usefixtures("tenant_a_operation")
async def test_the_reducer_on_the_dispatcher_is_the_one_a_call_uses(
    monkeypatch: pytest.MonkeyPatch, released: AsyncMock
) -> None:
    """Connector packages replace it there, so the phases read it at each call."""

    class _Marked(PassThroughReducer):
        async def reduce(self, *_args: Any, **_kwargs: Any) -> Any:
            return {"from": "the replaced reducer"}, None

    _gate(monkeypatch, return_value=(PermissionVerdict.AUTO_EXECUTE, None))
    reducer = _Marked()
    monkeypatch.setattr(dispatcher, "_DEFAULT_REDUCER", reducer)

    result = await _dispatch()

    assert reduce_answer.default_reducer() is reducer
    assert result.result == {"from": "the replaced reducer"}


@pytest.mark.parametrize(
    "name",
    [
        "_handle_http_status_error",
        "_handle_needs_approval",
        "_resolve_connector_instance",
        "_run_branch_with_error_handling",
        "audit_safe",
        "lookup_descriptor",
        "policy_gate",
        "validate_params",
    ],
)
def test_a_moved_function_cannot_be_replaced_on_the_dispatcher(name: str) -> None:
    """Such a patch would test nothing: the phases do not read the dispatcher's copy."""
    assert not hasattr(dispatcher, name)


def test_no_phase_module_imports_the_dispatcher_when_it_loads() -> None:
    """The dispatcher imports the phases, so the other way round would be a circle."""
    package = Path(find_operation.__file__).parent
    modules = sorted(package.glob("*.py"))
    assert len(modules) > 10
    for path in modules:
        for node in ast.parse(path.read_text(encoding="utf-8")).body:
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [f"{node.module}.{alias.name}" for alias in node.names]
            else:
                continue
            assert not [n for n in names if n.startswith("meho_backplane.operations.dispatcher")], (
                f"{path.name} imports the dispatcher when it loads"
            )
