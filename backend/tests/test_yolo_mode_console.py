# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Test mode (``YOLO_MODE``) in the web console.

* With test mode off, the robot login gets the approval sign-in challenge,
  as every other login does.
* With test mode on, the robot login approves without the approval
  sign-in. The decision audit row carries ``test_mode_robot: true`` in
  ``approval_auth`` and the rule ``test_mode:robot_approval``. Every other
  login still gets the challenge.
* With test mode on, a robot login with the Reader role is refused, as a
  Reader is.
* The red banner is on the console page only while test mode is on.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any
from unittest.mock import AsyncMock

import pytest
import respx
from sqlalchemy import select

from meho_backplane.auth.operator import TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import ApprovalRequestStatus, AuditLog
from meho_backplane.settings import get_settings
from meho_backplane.yolo_mode import TEST_MODE_BANNER, TEST_MODE_ROBOT_RULE
from tests.test_ui_approvals import (
    _REQUESTER_SUB,
    _REVIEWER_SUB,
    _TENANT_A,
    _assert_sign_in_asked,
    _authenticated_client,
    _bff_env,
    _dispatch_result,
    _operator,
    _post_decision,
    _request_status,
    _seed_destructive_request,
    _seed_request,
    _seed_session_sync,
    _seed_tenant,
)

__all__ = ["_bff_env"]

_ROBOT_SUB = "robot-approver"
#: Ten days: far older than any approval sign-in limit.
_OLD_SIGN_IN = 10 * 24 * 3600


def _turn_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("YOLO_MODE", "true")
    monkeypatch.setenv("YOLO_MODE_ROBOT_SUB", _ROBOT_SUB)
    get_settings.cache_clear()


def _decision_payload(request_id: uuid.UUID) -> dict[str, Any]:
    """The payload of the request's ``approval.decision`` audit row."""

    async def _do() -> dict[str, Any]:
        async with get_sessionmaker()() as session:
            rows = (
                await session.execute(
                    select(AuditLog.payload).where(AuditLog.path == "approval.decision")
                )
            ).scalars()
            for payload in rows:
                if payload.get("approval_request_id") == str(request_id):
                    return dict(payload)
        raise AssertionError("no approval.decision audit row")

    return asyncio.run(_do())


def _pending() -> uuid.UUID:
    _seed_tenant(_TENANT_A, "tenant-a")
    return _seed_request(tenant_id=_TENANT_A, principal_sub=_REQUESTER_SUB)


def test_test_mode_off_robot_gets_the_sign_in_challenge() -> None:
    rid = _pending()
    robot = _operator(tenant_id=_TENANT_A, sub=_ROBOT_SUB, sign_in_age=_OLD_SIGN_IN)
    resume_mock = AsyncMock(return_value=_dispatch_result())

    response = _post_decision(robot, rid, resume_mock=resume_mock)

    _assert_sign_in_asked(response, rid, resume_mock)


@pytest.mark.parametrize("level", ["observe", "required"])
def test_test_mode_on_robot_approves_without_the_approval_sign_in(
    monkeypatch: pytest.MonkeyPatch, level: str
) -> None:
    monkeypatch.setenv("APPROVAL_SIGN_IN_LEVEL", level)
    _turn_on(monkeypatch)
    rid = _pending()
    robot = _operator(tenant_id=_TENANT_A, sub=_ROBOT_SUB, sign_in_age=_OLD_SIGN_IN)
    resume_mock = AsyncMock(return_value=_dispatch_result())

    response = _post_decision(robot, rid, resume_mock=resume_mock)

    assert response.status_code == 200, response.text  # type: ignore[attr-defined]
    assert "Request approved" in response.text  # type: ignore[attr-defined]
    assert _request_status(rid) == ApprovalRequestStatus.APPROVED.value
    resume_mock.assert_awaited_once()
    payload = _decision_payload(rid)
    assert payload["approval_auth"]["test_mode_robot"] is True
    assert payload["approval_auth"]["channel"] == "web"
    assert payload["approval_auth"]["auth_time"] == robot.auth_time
    assert payload["rule"] == TEST_MODE_ROBOT_RULE


def test_test_mode_on_robot_approves_destructive_requests_one_after_another(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The one-use rule of a ``destructive`` approve is a sign-in rule: the robot skips it."""
    _turn_on(monkeypatch)
    _seed_tenant(_TENANT_A, "tenant-a")
    robot = _operator(tenant_id=_TENANT_A, sub=_ROBOT_SUB, sign_in_age=_OLD_SIGN_IN)
    robot = robot.model_copy(update={"tenant_role": TenantRole.TENANT_ADMIN})
    for _ in range(2):
        rid = _seed_destructive_request()
        response = _post_decision(robot, rid)
        assert response.status_code == 200, response.text  # type: ignore[attr-defined]
        assert _request_status(rid) == ApprovalRequestStatus.APPROVED.value


def test_test_mode_on_another_person_still_gets_the_challenge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _turn_on(monkeypatch)
    rid = _pending()
    person = _operator(tenant_id=_TENANT_A, sub=_REVIEWER_SUB, sign_in_age=_OLD_SIGN_IN)
    resume_mock = AsyncMock(return_value=_dispatch_result())

    response = _post_decision(person, rid, resume_mock=resume_mock)

    _assert_sign_in_asked(response, rid, resume_mock)


def test_test_mode_on_another_person_records_no_robot_mark(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _turn_on(monkeypatch)
    rid = _pending()
    person = _operator(tenant_id=_TENANT_A, sub=_REVIEWER_SUB, sign_in_age=30)

    response = _post_decision(person, rid)

    assert response.status_code == 200, response.text  # type: ignore[attr-defined]
    payload = _decision_payload(rid)
    assert "test_mode_robot" not in payload["approval_auth"]
    assert "rule" not in payload


def test_test_mode_on_reader_robot_is_refused_as_a_reader(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _turn_on(monkeypatch)
    rid = _pending()
    robot = _operator(
        tenant_id=_TENANT_A, sub=_ROBOT_SUB, role=TenantRole.READ_ONLY, approver=False
    )
    resume_mock = AsyncMock(return_value=_dispatch_result())

    response = _post_decision(robot, rid, resume_mock=resume_mock)

    assert response.status_code == 200, response.text  # type: ignore[attr-defined]
    body = response.text  # type: ignore[attr-defined]
    assert "403" in body
    assert "approver capability" in body
    assert _request_status(rid) == ApprovalRequestStatus.PENDING.value
    resume_mock.assert_not_awaited()


@pytest.mark.parametrize("on", [False, True])
def test_banner_only_while_test_mode_is_on(monkeypatch: pytest.MonkeyPatch, on: bool) -> None:
    if on:
        _turn_on(monkeypatch)
    _seed_tenant(_TENANT_A, "tenant-a")
    session_id = _seed_session_sync(tenant_id=_TENANT_A)

    with respx.mock(assert_all_called=False):
        response = _authenticated_client(session_id).get("/ui/approvals")

    assert response.status_code == 200, response.text
    assert ("data-yolo-banner" in response.text) is on
    assert (TEST_MODE_BANNER in response.text) is on
    if on:
        assert 'class="alert alert-error rounded-none" role="alert" data-yolo-banner' in (
            response.text
        )
