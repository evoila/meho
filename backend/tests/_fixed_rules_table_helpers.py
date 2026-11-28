# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Shared pieces of the table test of the fixed rules for every kind of caller.

A made-up connector ``tablebox-1.x`` with one typed operation per shape (a
name, a risk level, the approval flag and one sign), and one multi-step
operation whose only step is the shape under test
(:func:`step_handler`, checked by the real step gate). Each caller calls
through the real :func:`~meho_backplane.operations.dispatch`.

All names and values are made up.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock

from sqlalchemy import update

from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import ApprovalRequest, EndpointDescriptor
from meho_backplane.operations import dispatch, register_typed_operation
from meho_backplane.operations._request_preview import preview_dispatch
from meho_backplane.operations.caller_address import CALLER_ADDRESS_MARKER
from meho_backplane.operations.composite import enforce_subop_policy
from tests._hard_to_undo_helpers import add_connector

TENANT = uuid.UUID("00000000-0000-0000-0000-000000007123")
PRODUCT = "tablebox"
VERSION = "1.x"
CONNECTOR = f"{PRODUCT}-{VERSION}"
RUN_OP = "tablebox.composite.run_one_step"
LEVELS = ("safe", "caution", "dangerous", "destructive")
CALLERS = ("person_console", "person_token", "agent", "service")

#: The status of a ``destructive`` call that the gate let wait, refused after
#: the gate because the made-up operation states no blast radius.
AFTER_GATE = "denied_after_the_gate"
#: The answer of a call, from the least strict to the strictest.
RANK = {"ok": 0, "awaiting_approval": 1, "denied": 2, AFTER_GATE: 2}
#: The gate's verdict in the words of a call's status.
FROM_VERDICT = {"auto-execute": "ok", "needs-approval": "awaiting_approval", "deny": "denied"}


@dataclass(frozen=True)
class Shape:
    """One made-up operation: a name, a risk level, the approval flag and its signs."""

    name: str
    level: str
    ask: bool
    hard_to_undo: str | None = None
    changes_rights: bool = False
    method: str | None = None
    caller_address: bool = False

    @property
    def op_id(self) -> str:
        flag = "ask" if self.ask else "noask"
        if self.name.startswith(("POST:", "DELETE:")):
            return f"{self.name}/{self.level}-{flag}"
        return f"tablebox.{self.level}.{flag}.{self.name}"


#: The signs of the table: one shape with no sign, each delete name, the
#: HTTP verb ``DELETE``, ``hard_to_undo``, an address the caller gives, and
#: a change of rights in a target system. The level ``destructive`` is the
#: sign of its own fixed rule.
SIGNS: dict[str, dict[str, Any]] = {
    "box.resize": {},
    "box.delete": {},
    "box.destroy": {},
    "box.remove": {},
    "box.purge": {},
    "POST:/vswitch/{id}": {},
    "DELETE:/boxes/{id}": {},
    "box.wipe_verb": {"method": "DELETE"},
    "box.reset": {"hard_to_undo": "deletes"},
    "box.connect": {"caller_address": True},
    "member.add": {"changes_rights": True},
}

#: Every step of a multi-step run goes through this one shape.
CURRENT: list[Shape] = []
#: Every op that ran, in order.
RAN: list[str] = []


def shapes() -> list[Shape]:
    """Every shape of the table that the code can register."""
    found = []
    for name, signs in SIGNS.items():
        for level in LEVELS:
            for ask in (True, False):
                if level == "safe" and (signs.get("hard_to_undo") or signs.get("changes_rights")):
                    continue  # the code refuses these marks on a safe operation
                if level == "destructive" and not ask:
                    continue  # the code refuses a destructive operation without the flag
                found.append(Shape(name, level, ask, **signs))
    return found


async def _handler(target: Any, params: dict[str, Any]) -> dict[str, Any]:
    del target, params
    RAN.append("ran")
    return {"done": True}


async def step_handler(operator: Operator, target: Any, params: dict[str, Any]) -> Any:
    """The multi-step operation: its one step is :data:`CURRENT`, through the step gate."""
    del params
    [shape] = CURRENT
    gated = await enforce_subop_policy(
        operator=operator,
        connector_id=CONNECTOR,
        op_id=shape.op_id,
        safety_level=shape.level,
        requires_approval=shape.ask,
        target=target,
        params={},
    )
    if gated is not None:
        return gated
    RAN.append(shape.op_id)
    return {"done": True}


def _embedding() -> AsyncMock:
    embedding = AsyncMock()
    embedding.encode_one.return_value = [0.1] * 384
    embedding.encode.return_value = [[0.1] * 384]
    embedding.dimension = 384
    return embedding


async def register_all(table: list[Shape]) -> None:
    """Register the connector, each shape and the multi-step operation."""
    add_connector(PRODUCT, VERSION, PRODUCT)
    embedding = _embedding()
    for shape in table:
        schema: dict[str, Any] = {"type": "object"}
        if shape.caller_address:
            schema["properties"] = {"address": {"type": "string", CALLER_ADDRESS_MARKER: True}}
        await register_typed_operation(
            product=PRODUCT,
            version=VERSION,
            impl_id=PRODUCT,
            op_id=shape.op_id,
            handler=_handler,
            summary="Change a box.",
            description="Changes one box of a made-up product.",
            parameter_schema=schema,
            when_to_use=None,
            safety_level=shape.level,  # type: ignore[arg-type]
            requires_approval=shape.ask,
            hard_to_undo=shape.hard_to_undo,  # type: ignore[arg-type]
            changes_rights=shape.changes_rights,
            embedding_service=embedding,
        )
    async with get_sessionmaker()() as session, session.begin():
        verbs = [s.op_id for s in table if s.method]
        await session.execute(
            update(EndpointDescriptor)
            .where(EndpointDescriptor.op_id.in_(verbs))
            .values(method="DELETE", path="/boxes/{id}")
        )
        session.add(_run_row())


def _run_row() -> EndpointDescriptor:
    now = datetime.now(UTC)
    return EndpointDescriptor(
        id=uuid.uuid4(),
        tenant_id=None,
        product=PRODUCT,
        version=VERSION,
        impl_id=PRODUCT,
        op_id=RUN_OP,
        source_kind="composite",
        handler_ref="tests._fixed_rules_table_helpers.step_handler",
        summary="Run one step.",
        description="Runs one step of a made-up product.",
        tags=[],
        parameter_schema={"type": "object"},
        safety_level="safe",
        requires_approval=False,
        is_enabled=True,
        embedding=[0.1] * 384,
        created_at=now,
        updated_at=now,
    )


def caller(kind: str) -> Operator:
    """A caller of *kind*: a person in the web console or with a token, an agent, a service."""
    principal = {
        "agent": PrincipalKind.AGENT,
        "service": PrincipalKind.SERVICE,
    }.get(kind, PrincipalKind.USER)
    return Operator(
        sub=f"table-{kind}",
        raw_jwt="header.payload.signature",
        tenant_id=TENANT,
        tenant_role=TenantRole.OPERATOR,
        principal_kind=principal,
        client_id=f"table-{kind}" if principal is not PrincipalKind.USER else None,
        web_session=kind == "person_console",
    )


async def call(kind: str, op_id: str, preview_hash: str | None = None) -> tuple[str, str | None]:
    """*kind* calls *op_id* through the dispatcher: the status and the waiting request id.

    A caller sends the hash of the preview (*preview_hash*) with a
    ``destructive`` call, as the call contract asks.
    """
    result = await dispatch(
        operator=caller(kind),
        connector_id=CONNECTOR,
        op_id=op_id,
        target=None,
        params={},
        preview_hash=preview_hash,
    )
    extras = result.extras or {}
    if extras.get("error_code") == "blast_radius_required":
        return AFTER_GATE, None
    return result.status, extras.get("approval_request_id")


async def preview(kind: str, op_id: str) -> tuple[str, str | None]:
    """The answer the preview gives for the same call, as a call's status, and its hash."""
    envelope = await preview_dispatch(
        operator=caller(kind), connector_id=CONNECTOR, op_id=op_id, target=None, params={}
    )
    return FROM_VERDICT[envelope["policy_verdict"]], envelope.get("preview_hash")


async def request_rule(request_id: str) -> str | None:
    """The rule the waiting request names, as ``<source>:<rule id>``."""
    async with get_sessionmaker()() as session:
        request = await session.get(ApprovalRequest, uuid.UUID(request_id))
    assert request is not None
    rule = request.policy_rule or {}
    return f"{rule.get('source')}:{rule.get('rule_id')}" if rule else None
