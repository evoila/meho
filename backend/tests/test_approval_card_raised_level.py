# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The approval card says when the level of a call was raised, and why.

* The line is read from the two levels of the card and from the connector:
  no line when the levels are equal, when one is missing or unknown.
* A call that a high-risk target raises to ``destructive`` waits, also when
  its operation has no preview; only an Admin approves it; the card says
  "Raised: the target is high risk" and the audit row of the request names
  the same reason. The same call on a plain target shows no line.
* A change of a target is raised because it works inside MEHO.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.connectors.targets.ops import TARGETS_REGISTRY_CONNECTOR_ID
from meho_backplane.connectors.targets.update import (
    TARGETS_UPDATE_OP_ID,
    register_targets_update_operation,
)
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import ApprovalRequest, AuditLog
from meho_backplane.db.models import Target as TargetORM
from meho_backplane.operations import register_typed_operation
from meho_backplane.operations._preview import has_blast_radius_preview
from meho_backplane.operations.approval_queue import (
    ApprovalGroupForbiddenError,
    approve_request,
    resume_dispatch_after_approval,
)
from meho_backplane.operations.meta_tools import call_operation
from meho_backplane.ui.routes.approvals.raised_level import raise_reason, raised_line
from meho_backplane.ui.routes.approvals.render import project_request_to_view
from tests._hard_to_undo_helpers import TENANT, add_connector, finish, seed_target, start
from tests._people_behind_helpers import give_known_person

_CONNECTOR = "riskbox-1.x"
_OP = "riskbox.member.add"
_HIGH_RISK_LINE = "Raised: the target is high risk"
_INSIDE_MEHO_LINE = "Raised: inside MEHO"


def _embedding() -> AsyncMock:
    service = AsyncMock()
    service.encode_one.return_value = [0.1] * 384
    service.encode.return_value = [[0.1] * 384]
    service.dimension = 384
    return service


async def _handler(target: Any, params: dict[str, Any]) -> dict[str, Any]:
    del target, params
    return {"done": True}


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    start(monkeypatch)
    add_connector("riskbox", "1.x", "riskbox")
    yield
    finish()


async def _register_rights_change() -> None:
    """A ``dangerous`` change of rights of a made-up product, with no preview."""
    await register_typed_operation(
        product="riskbox",
        version="1.x",
        impl_id="riskbox",
        op_id=_OP,
        handler=_handler,
        summary="Add a member.",
        description="Adds one member to a group of a made-up product.",
        parameter_schema={"type": "object"},
        when_to_use=None,
        safety_level="dangerous",
        requires_approval=False,
        effect="change",
        changes_rights=True,
        credential="none",
        caller_address=False,
        runs_caller_code=False,
        turns_off_safeguard=False,
        interrupts_service=False,
        deletes=False,
        cannot_be_undone=False,
        embedding_service=_embedding(),
    )


def _person(sub: str, role: TenantRole = TenantRole.TENANT_ADMIN, *, web: bool = False) -> Operator:
    return Operator(
        sub=sub,
        name=None,
        email=None,
        raw_jwt="fixture-jwt-not-real",
        tenant_id=TENANT,
        tenant_role=role,
        web_session=web,
    )


async def _mark(target_id: uuid.UUID) -> None:
    async with get_sessionmaker()() as session, session.begin():
        row = await session.get(TargetORM, target_id)
        assert row is not None
        row.high_risk, row.high_risk_source = True, "admin"


async def _request(request_id: Any) -> ApprovalRequest:
    async with get_sessionmaker()() as session:
        row = await session.get(ApprovalRequest, uuid.UUID(str(request_id)))
    assert row is not None
    return row


async def _wait_reason(request: ApprovalRequest) -> str:
    async with get_sessionmaker()() as session:
        audit = (
            await session.execute(select(AuditLog).where(AuditLog.id == request.request_audit_id))
        ).scalar_one()
    return str(audit.payload["wait_reason"])


# ---------------------------------------------------------------------------
# The line, from the two levels and the connector
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("effect", "connector_id", "expected"),
    [
        (
            {"safety_level": "destructive", "registered_level": "dangerous"},
            "keycloak-26.x",
            "high_risk_target",
        ),
        (
            {"safety_level": "destructive", "registered_level": "caution"},
            TARGETS_REGISTRY_CONNECTOR_ID,
            "inside_meho",
        ),
        ({"safety_level": "destructive", "registered_level": "destructive"}, "keycloak-26.x", None),
        ({"safety_level": "dangerous", "registered_level": "destructive"}, "keycloak-26.x", None),
        ({"safety_level": "destructive"}, "keycloak-26.x", None),
        ({"registered_level": "dangerous"}, "keycloak-26.x", None),
        ({"safety_level": "extreme", "registered_level": "dangerous"}, "keycloak-26.x", None),
        ({"safety_level": "destructive", "registered_level": 3}, "keycloak-26.x", None),
        ({}, "keycloak-26.x", None),
        (None, None, None),
    ],
)
def test_the_reason_comes_from_the_two_levels_and_the_connector(
    effect: dict[str, Any] | None, connector_id: str | None, expected: str | None
) -> None:
    assert raise_reason(effect, connector_id) == expected


def test_each_reason_has_its_line() -> None:
    raised = {"safety_level": "destructive", "registered_level": "dangerous"}

    assert raised_line(raised, "keycloak-26.x") == _HIGH_RISK_LINE
    assert raised_line(raised, TARGETS_REGISTRY_CONNECTOR_ID) == _INSIDE_MEHO_LINE
    assert raised_line({"safety_level": "dangerous", "registered_level": "dangerous"}, "x") is None


# ---------------------------------------------------------------------------
# A call that the mark raises
# ---------------------------------------------------------------------------


async def test_a_call_raised_by_the_mark_waits_for_an_admin_and_the_card_says_why() -> None:
    await _register_rights_change()
    target_id = await seed_target("risk-box-01", product="riskbox", version="1.x")
    await _mark(target_id)
    args = {"connector_id": _CONNECTOR, "op_id": _OP, "target": "risk-box-01", "params": {}}

    call = await call_operation(_person("p-asker"), args)

    # The operation has no preview, and the raised call waits all the same.
    assert has_blast_radius_preview(_OP) is False
    assert call["status"] == "awaiting_approval", call
    request = await _request(call["extras"]["approval_request_id"])
    assert request.proposed_effect is not None
    assert request.proposed_effect["safety_level"] == "destructive"
    assert request.proposed_effect["registered_level"] == "dangerous"
    assert project_request_to_view(request)["level_raised"] == _HIGH_RISK_LINE
    assert "high_risk_target" in await _wait_reason(request)

    async with get_sessionmaker()() as session:
        with pytest.raises(ApprovalGroupForbiddenError):
            await approve_request(
                session, request.id, operator=_person("p-op", TenantRole.OPERATOR, web=True)
            )
        await session.rollback()
    admin = _person("p-admin", web=True)
    async with get_sessionmaker()() as session:
        approved = await approve_request(session, request.id, operator=admin)
        await session.commit()
    result = await resume_dispatch_after_approval(operator=admin, request=approved)
    assert result.status == "ok", result


async def test_the_same_call_on_a_plain_target_shows_no_line() -> None:
    await _register_rights_change()
    await seed_target("plain-box-01", product="riskbox", version="1.x")
    args = {"connector_id": _CONNECTOR, "op_id": _OP, "target": "plain-box-01", "params": {}}

    call = await call_operation(_person("p-asker"), args)

    assert call["status"] == "awaiting_approval", call
    request = await _request(call["extras"]["approval_request_id"])
    assert request.proposed_effect is not None
    assert request.proposed_effect["safety_level"] == "dangerous"
    assert project_request_to_view(request)["level_raised"] is None
    assert "high_risk_target" not in await _wait_reason(request)


async def test_a_change_of_a_target_is_raised_because_it_works_inside_meho() -> None:
    await register_targets_update_operation(embedding_service=_embedding())
    target_id = await seed_target("edited-box-01", product="riskbox", version="1.x")
    agent = Operator(
        sub="agent:card",
        name=None,
        email=None,
        raw_jwt="fixture-jwt-not-real",
        tenant_id=TENANT,
        tenant_role=TenantRole.TENANT_ADMIN,
        principal_kind=PrincipalKind.AGENT,
    )
    await give_known_person(agent)

    call = await call_operation(
        agent,
        {
            "connector_id": TARGETS_REGISTRY_CONNECTOR_ID,
            "op_id": TARGETS_UPDATE_OP_ID,
            "params": {"target_id": str(target_id), "notes": "new note"},
        },
    )

    assert call["status"] == "awaiting_approval", call
    request = await _request(call["extras"]["approval_request_id"])
    assert project_request_to_view(request)["level_raised"] == _INSIDE_MEHO_LINE
    assert "inside_meho" in await _wait_reason(request)
