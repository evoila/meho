# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Rules around the policy model that have one test each (release 0.50).

* ``meho policy explain`` says "refused" where the real call is refused for
  who asks: an agent login, a hosted agent run and a service login that ask
  for a change of the policy or a sign-out of every tool. ``policy.op_edit``
  and ``policy.op_remove_override`` are registered too.
* An "approval on" edit of one operation is stored as a raise to
  ``destructive``, for an operation that declares all its facts and for an
  imported one. After it no call of the operation runs with no person: the
  gate answers "wait", and the call needs the hash of a preview, as every
  call of an operation that an admin raised to ``destructive`` does.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from sqlalchemy import select

from meho_backplane.auth.delegation import actor_delegation
from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import EndpointDescriptor, OperationPolicyOverride, PermissionVerdict
from meho_backplane.operations._lookup import lookup_descriptor
from meho_backplane.operations._validate import policy_gate
from meho_backplane.operations.meta_tools import call_operation
from meho_backplane.operations.typed_register import clear_typed_op_snapshot
from meho_backplane.policy.explain import CallQuestion, explain_call
from meho_backplane.policy.stamp import take_rule
from meho_backplane.policy.store import connector_id_of
from meho_backplane.settings import get_settings
from tests._confirmed_facts import confirmed_facts
from tests._hard_to_undo_helpers import (
    TENANT,
    add_connector,
    finish,
    seed_target,
    service_client,
    start,
)
from tests._oidc_jwt_helpers import mint_token
from tests.approval_table import register_all_descriptors
from tests.test_policy_switch_cells import _CONNECTOR, _FACTS, _PRODUCT, _caller, _op_id, _register

_REFUSED_FOR_WHO_ASKS = (
    "policy.apply",
    "policy.classify",
    "policy.op_edit",
    "policy.op_remove_override",
    "tools.sign_out",
)


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    start(monkeypatch)
    add_connector(_PRODUCT["product"], _PRODUCT["version"], _PRODUCT["impl_id"])
    yield
    finish()


def _asker(kind: str) -> Operator:
    """An Operator: an agent login, a service login, or the person of a hosted agent run."""
    base: dict[str, Any] = {
        "sub": f"explain-{kind}",
        "raw_jwt": "header.payload.signature",
        "tenant_id": TENANT,
        "tenant_role": TenantRole.OPERATOR,
        "token_checked": True,
    }
    if kind == "agent":
        return Operator(**base, principal_kind=PrincipalKind.AGENT, client_id="agent:explain")
    if kind == "service":
        return Operator(**base, principal_kind=PrincipalKind.SERVICE, client_id="svc-explain")
    return Operator(**base, web_session=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["agent", "service", "hosted"])
async def test_explain_says_refused_where_the_call_is_refused_for_who_asks(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    monkeypatch.setenv("CUSTOM_POLICY", "true")
    monkeypatch.setenv("POLICY_CLASSIFICATION", "true")
    get_settings.cache_clear()
    clear_typed_op_snapshot()
    try:
        rows = await register_all_descriptors()
    finally:
        clear_typed_op_snapshot()
    by_op = {row.op_id: row for row in rows if row.tenant_id is None}
    assert set(_REFUSED_FOR_WHO_ASKS) <= set(by_op)

    for op_id in _REFUSED_FOR_WHO_ASKS:
        row = by_op[op_id]
        question = CallQuestion(
            asker=_asker(kind), me=True, connector_id=connector_id_of(row), op_id=op_id
        )
        descriptor = await lookup_descriptor(
            tenant_id=TENANT,
            product=row.product,
            version=row.version,
            impl_id=row.impl_id,
            op_id=op_id,
        )
        assert descriptor is not None
        if kind == "hosted":
            with actor_delegation("agent:explain"):
                answer = await explain_call(question)
                verdict, _ = await policy_gate(
                    operator=question.asker,
                    descriptor=descriptor,
                    target=None,
                    connector_id=question.connector_id,
                    params={},
                )
        else:
            answer = await explain_call(question)
            verdict, _ = await policy_gate(
                operator=question.asker,
                descriptor=descriptor,
                target=None,
                connector_id=question.connector_id,
                params={},
            )
        # Explain gives the answer of the real gate, and the refusal names its own rule.
        assert verdict is PermissionVerdict.DENY, (op_id, kind)
        stamp = take_rule()
        assert stamp is not None and stamp.label() == "gate:requester_check", (op_id, kind)
        assert answer.answer == "deny", (op_id, kind, answer.today)


async def _imported_row() -> None:
    """One imported change with confirmed facts: ``caution``, so it runs in the web console."""
    async with get_sessionmaker()() as session, session.begin():
        session.add(
            EndpointDescriptor(
                **_PRODUCT,
                op_id="POST:/boxes",
                source_kind="ingested",
                method="POST",
                path="/boxes",
                summary="Make a box.",
                description="Makes one box.",
                safety_level="caution",
                requires_approval=False,
                parameter_schema={"type": "object"},
                is_enabled=True,
                **confirmed_facts("POST"),
            )
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("op_id", [_op_id("caution"), "POST:/boxes"], ids=["declared", "imported"])
async def test_an_approval_on_edit_is_a_raise_to_destructive_and_no_call_runs_alone(
    op_id: str,
) -> None:
    await _register(_op_id("caution"), "caution", **_FACTS["caution"])
    await _imported_row()
    await seed_target("cell-box-01", product="cellbox", version="1.x")
    person = _caller("person", "Admin")
    body = {"connector_id": _CONNECTOR, "op_id": op_id, "target": "cell-box-01", "params": {}}
    if op_id == _op_id("caution"):
        # Without the edit a person in the web console runs the ``caution`` call at once.
        before = await call_operation(person, body)
        assert before["status"] == "ok", before

    # The edit goes over the real route, with an Admin's token.
    async with service_client() as (ac, key):
        token = mint_token(
            key,
            sub="person-admin",
            tenant_role=TenantRole.TENANT_ADMIN.value,
            tenant_id=str(TENANT),
        )
        edited = await ac.patch(
            f"/api/v1/connectors/{_CONNECTOR}/operations/{op_id}",
            json={"requires_approval": True, "reason": "needs a second look"},
            headers={"Authorization": f"Bearer {token}"},
        )
    assert edited.status_code == 200, edited.text

    async with get_sessionmaker()() as session:
        (stored,) = (await session.scalars(select(OperationPolicyOverride))).all()
    assert (stored.safety_level, stored.requires_approval) == ("destructive", None)

    descriptor = await lookup_descriptor(tenant_id=TENANT, **_PRODUCT, op_id=op_id)
    assert descriptor is not None
    for column in ("person", "personal_agent", "service_agent"):
        verdict, reason = await policy_gate(
            operator=_caller(column, "Admin"),
            descriptor=descriptor,
            target=None,
            connector_id=_CONNECTOR,
            params={},
            decide_only=True,
        )
        assert verdict is PermissionVerdict.NEEDS_APPROVAL, (column, reason)
        stamp = take_rule()
        assert stamp is not None and stamp.label() == "model:destructive_waits"

    # The real call: it does not run. The operation has no preview that shows what else
    # is affected, so it cannot run at ``destructive``, and the refusal says so.
    # (The made-up connector runs no imported operation, so only the declared one is called.)
    if op_id == _op_id("caution"):
        after = await call_operation(person, body)
        assert after["status"] == "denied", after
        assert "has no preview that shows what else is affected" in after["error"]
