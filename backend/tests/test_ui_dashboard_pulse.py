# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The four counts at the top of the Overview page (``/ui/dashboard/pulse``)."""

from __future__ import annotations

import asyncio
import re
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
import respx
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError
from structlog.testing import capture_logs

from meho_backplane.auth.operator import Operator, PrincipalKind
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AuditEventClass, AuditLog, RunApproval
from meho_backplane.operations.run_approvals import RunApprovalService
from meho_backplane.ui.routes import dashboard, dashboard_pulse
from meho_backplane.ui.routes.dashboard_pulse import PulseTile, read_pulse
from tests._console_app import console_app_guard
from tests.conftest import DEFAULT_TENANT_ID
from tests.test_ui_approvals import (
    _TENANT_A,
    _TENANT_B,
    _authenticated_client,
    _bff_env,
    _operator,
    _seed_request,
    _seed_tenant,
)
from tests.test_ui_chassis_smoke import _mock_oidc_metadata, _seed_role_session

__all__ = ["_bff_env", "console_app_guard"]

_URL = "/ui/dashboard/pulse"
#: The tenant of the signed tokens of :func:`_seed_role_session`.
_TENANT_C = uuid.UUID(DEFAULT_TENANT_ID)
_NOW = datetime.now(UTC)
#: What a database driver could put in its error text.
_SECRET = "made-up-password-41c7"


def _store(*rows: Any) -> None:
    async def _do() -> None:
        async with get_sessionmaker()() as session, session.begin():
            session.add_all(rows)

    asyncio.run(_do())


def _run(tenant_id: uuid.UUID, **columns: Any) -> RunApproval:
    values: dict[str, Any] = {
        "tenant_id": tenant_id,
        "principal_sub": "automation",
        "work_ref": f"gh:example/ops#{uuid.uuid4().int % 10_000}",
        "entries": [{"connector_id": "vmware-rest-9.0", "op_id": "vm.power.on"}],
        "reason": "nightly",
        "requested_at": _NOW,
        "expires_at": _NOW + timedelta(hours=8),
    }
    return RunApproval(id=uuid.uuid4(), **(values | columns))


def _ran(
    tenant_id: uuid.UUID,
    status_code: int = 500,
    *,
    sub: str = "agent-1",
    age: timedelta = timedelta(minutes=5),
    event_class: AuditEventClass = AuditEventClass.OPERATION_EXECUTION,
) -> AuditLog:
    return AuditLog(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        operator_sub=sub,
        method="DISPATCH",
        path="vm.power.on",
        status_code=status_code,
        request_id=uuid.uuid4(),
        duration_ms=1,
        occurred_at=_NOW - age,
        payload={},
        event_class=event_class,
    )


def _tiles(operator: Operator) -> dict[str, PulseTile]:
    return {tile.key: tile for tile in asyncio.run(read_pulse(operator))}


def _counts(operator: Operator) -> dict[str, str]:
    return {key: tile.value for key, tile in _tiles(operator).items()}


@pytest.fixture(autouse=True)
def _tenants(_bff_env: None) -> None:
    _seed_tenant(_TENANT_A, "tenant-a")
    _seed_tenant(_TENANT_B, "tenant-b")


def test_an_empty_tenant_has_nothing_to_do() -> None:
    tiles = _tiles(_operator(tenant_id=_TENANT_A))
    assert {tile.tone for tile in tiles.values()} == {"quiet"}
    assert _counts(_operator(tenant_id=_TENANT_A)) == {
        "approvals": "0",
        "run-approvals": "0",
        "failed": "0",
        "checks": "—",
    }


def test_the_counts_are_of_one_tenant_only() -> None:
    for _ in range(2):
        _seed_request(tenant_id=_TENANT_A)
    _seed_request(tenant_id=_TENANT_A, status_value="approved", decided_at=_NOW)
    _store(_run(_TENANT_A), _ran(_TENANT_A), _ran(_TENANT_A), _ran(_TENANT_A))

    tiles = _tiles(_operator(tenant_id=_TENANT_A))
    assert [(t.value, t.detail, t.tone) for t in tiles.values()][:3] == [
        ("2", "2 requests wait for a decision", "attention"),
        ("1", "1 run waits for a decision", "attention"),
        ("3", "In the last 24 hours", "problem"),
    ]
    assert set(_counts(_operator(tenant_id=_TENANT_B)).values()) == {"0", "—"}


def test_only_a_run_approval_that_still_waits_counts() -> None:
    _store(
        _run(_TENANT_A),
        _run(_TENANT_A, approved_at=_NOW, approved_by_sub="op"),
        _run(_TENANT_A, revoked_at=_NOW),
        _run(_TENANT_A, ended_at=_NOW),
        _run(_TENANT_A, expired_at=_NOW),
        _run(_TENANT_A, requested_at=_NOW - timedelta(days=2), expires_at=_NOW - timedelta(days=1)),
        _run(_TENANT_B),
    )
    service = RunApprovalService()
    listed = asyncio.run(service.list_(_TENANT_A, status="pending"))
    assert asyncio.run(service.count_pending(_TENANT_A)) == len(listed) == 1


def test_only_an_operation_that_failed_in_the_last_day_counts() -> None:
    _store(
        _ran(_TENANT_A),
        *(_ran(_TENANT_A, code) for code in (200, 202, 401, 403)),
        _ran(_TENANT_A, age=timedelta(hours=25)),
        _ran(_TENANT_A, event_class=AuditEventClass.LEGACY_REQUEST),
    )
    assert _counts(_operator(tenant_id=_TENANT_A))["failed"] == "1"


def test_more_failures_than_the_limit_say_so(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dashboard_pulse, "_FAILED_LIMIT", 2)
    _store(_ran(_TENANT_A), _ran(_TENANT_A))
    assert _counts(_operator(tenant_id=_TENANT_A))["failed"] == "2"
    _store(_ran(_TENANT_A))
    assert _counts(_operator(tenant_id=_TENANT_A))["failed"] == "2+"


def test_a_service_login_counts_its_own_failures_only() -> None:
    _store(_ran(_TENANT_A, sub="robot"), _ran(_TENANT_A, sub="somebody-else"))
    robot = _operator(tenant_id=_TENANT_A, sub="robot").model_copy(
        update={"principal_kind": PrincipalKind.SERVICE}
    )
    assert _counts(robot)["failed"] == "1"


@pytest.mark.parametrize(
    ("states", "value", "detail", "tone"),
    [
        (["ok"], "0", "The one dashboard is OK", "quiet"),
        (["ok", "ok"], "0", "All 2 OK", "quiet"),
        (["ok", "skip"], "0", "1 of 2 OK, the others are skipped", "quiet"),
        (["ok", "unknown"], "1", "1 without an answer, of 2", "attention"),
        (["degraded", "ok"], "1", "1 degraded, of 2", "attention"),
        (
            ["critical", "degraded", "unknown", "ok"],
            "3",
            "1 critical, 1 degraded, 1 without an answer, of 4",
            "problem",
        ),
        # The bad one is on the last page of the list.
        (["ok"] * 401 + ["critical"], "1", "1 critical, of 402", "problem"),
        (["ok"] * 400, "0", "All 400 OK", "quiet"),
    ],
)
def test_the_checks_tile(
    monkeypatch: pytest.MonkeyPatch, states: list[str], value: str, detail: str, tone: str
) -> None:
    async def _list(_self: object, tenant_id: uuid.UUID, *, limit: int, offset: int) -> list[Any]:
        assert tenant_id == _TENANT_A
        return [SimpleNamespace(state=state) for state in states[offset : offset + limit]]

    monkeypatch.setattr(dashboard_pulse.CheckDashboardAdminService, "list_", _list)
    tile = _tiles(_operator(tenant_id=_TENANT_A))["checks"]
    assert (tile.value, tile.detail, tile.tone) == (value, detail, tone)


@contextmanager
def _signed_in(role: str) -> Iterator[TestClient]:
    """A console session in the third tenant, with a real signed token of *role*."""
    _seed_tenant(_TENANT_C, "tenant-c")
    _seed_request(tenant_id=_TENANT_C)
    session_id, keys = _seed_role_session(role)
    with respx.mock(assert_all_called=False) as router:
        _mock_oidc_metadata(router, jwks=keys)
        yield _authenticated_client(session_id)


@pytest.mark.parametrize(
    "error", [OperationalError("SELECT", {}, Exception(_SECRET)), TimeoutError(_SECRET)]
)
def test_a_count_that_cannot_be_read_is_unknown_and_never_0(
    error: Exception, caplog: pytest.LogCaptureFixture
) -> None:
    with (
        _signed_in("operator") as client,
        patch.object(dashboard_pulse, "query_audit", AsyncMock(side_effect=error)),
        capture_logs() as logs,
    ):
        answer = client.get(_URL)
    assert answer.status_code == 200, answer.text
    tiles = dict(re.findall(r'data-pulse="([^"]+)"\s+data-tone="([^"]+)"', answer.text))
    assert tiles == {
        "approvals": "attention",
        "run-approvals": "quiet",
        "failed": "unknown",
        "checks": "quiet",
    }
    assert "MEHO could not read this" in answer.text
    assert [log["tile"] for log in logs if log["event"] == "dashboard_pulse_read_failed"] == [
        "failed"
    ]
    assert _SECRET not in answer.text + caplog.text + str(logs)


def test_the_page_has_the_counts_and_the_address_they_refresh_from(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(dashboard, "lands_on_settings", AsyncMock(return_value=False))
    with _signed_in("tenant_admin") as client:
        page = client.get("/ui/")
    assert page.status_code == 200
    assert f'data-refresh-url="{_URL}"' in page.text
    assert "1 request waits for a decision" in page.text


def test_a_reader_gets_no_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dashboard, "lands_on_settings", AsyncMock(return_value=False))
    with _signed_in("read_only") as client:
        page, part = client.get("/ui/"), client.get(_URL)
    assert page.status_code == 200
    assert "dashboard-pulse" not in page.text
    assert part.status_code == 403
    assert "data-pulse" not in part.text


def test_the_counts_need_a_session() -> None:
    answer = _authenticated_client(uuid.uuid4()).get(_URL)
    assert answer.status_code == 302
    assert answer.headers["location"].startswith("/ui/auth/login")
