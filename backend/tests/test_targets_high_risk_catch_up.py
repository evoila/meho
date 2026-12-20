# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The start-up step that stores a high-risk mark a target did not get when saved.

``targets.high_risk_catch_up`` stores the marks MEHO's settings give to
live targets with no mark set. The test login address is
``https://keycloak.test/realms/meho``. Fixture values are made up.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any

import pytest
import respx
from fastapi.testclient import TestClient
from sqlalchemy import select

from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.connectors.targets.high_risk_ops import targets_unmark_high_risk
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AuditLog
from meho_backplane.db.models import Target as TargetORM
from meho_backplane.targets import high_risk, high_risk_catch_up
from meho_backplane.targets.caller_view import bound_target_view, caller_view_of
from meho_backplane.targets.high_risk_catch_up import (
    CATCH_UP_PATH,
    SettingsUnreadableError,
    catch_up_high_risk_marks,
    mark_unmarked,
)

from ._oidc_jwt_helpers import make_rsa_keypair, mock_discovery_and_jwks, public_jwks
from ._targets_helpers import (
    DEFAULT_TENANT_ID,
    _admin_token,
    _build_app,
    _empty_connector_registry,  # noqa: F401
    _insert_target,
    _isolated_jwks_cache,  # noqa: F401
    _settings_env,  # noqa: F401
)

_KEY = make_rsa_keypair("high-risk-catch-up-kid")
_LOGIN_HOST = "keycloak.test"
_OTHER_TENANT = uuid.UUID("99999999-8888-7777-6666-555555555555")


@pytest.fixture
def client() -> Iterator[TestClient]:
    yield TestClient(_build_app())


def _create(client: TestClient, **body: Any) -> None:
    headers = {"Authorization": f"Bearer {_admin_token(_KEY)}"}
    with respx.mock as mock_router:
        mock_discovery_and_jwks(mock_router, public_jwks(_KEY))
        response = client.post("/api/v1/targets", json=body, headers=headers)
    assert response.status_code == 201, response.text


async def _marks() -> dict[str, tuple[bool, str | None]]:
    async with get_sessionmaker()() as session:
        rows = (await session.scalars(select(TargetORM))).all()
    return {row.name: (row.high_risk, row.high_risk_source) for row in rows}


async def _run_step() -> list[str]:
    async with get_sessionmaker()() as session, session.begin():
        return sorted(row.name for row in await mark_unmarked(session))


async def _older_login_row() -> None:
    """MEHO's own login system, stored before the mark existed: no stored mark."""
    await _insert_target(
        name="old-login", product="keycloak", host=_LOGIN_HOST, extras={"managed_realm": "meho"}
    )


async def test_a_target_saved_while_settings_were_unreadable_gets_its_mark_at_the_next_start(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _older_login_row()
    with monkeypatch.context() as patch:
        patch.setattr(high_risk, "read_settings", lambda: None)
        _create(client, name="next-to-login", product="linux", host=_LOGIN_HOST)
    marks = await _marks()
    assert marks["next-to-login"] == (False, None)

    assert await catch_up_high_risk_marks() == 2

    marks = await _marks()
    assert marks["next-to-login"] == (True, "admin")
    assert marks["old-login"] == (True, "meho")
    async with get_sessionmaker()() as session:
        rows = (await session.scalars(select(AuditLog).where(AuditLog.path == CATCH_UP_PATH))).all()
    assert [row.tenant_id for row in rows] == [uuid.UUID(DEFAULT_TENANT_ID)]
    assert len(rows[0].payload["targets"]) == 2


async def test_a_target_that_is_not_meho_own_and_has_no_marked_peer_gets_no_mark() -> None:
    await _older_login_row()
    await _insert_target(name="far-away", product="linux", host="far-away.test")
    await _insert_target(name="other-keycloak", product="keycloak", host="kc-other.test")

    assert await _run_step() == ["old-login"]
    marks = await _marks()
    assert marks["far-away"] == (False, None)
    # A Keycloak target that is not MEHO's own stays high risk by default; that is not stored.
    assert marks["other-keycloak"] == (False, None)


async def test_a_second_tenant_at_the_same_host_gets_no_mark_from_the_first() -> None:
    await _older_login_row()
    await _insert_target(
        name="other-tenant-box", product="linux", host=_LOGIN_HOST, tenant_id=_OTHER_TENANT
    )

    assert await _run_step() == ["old-login"]
    assert (await _marks())["other-tenant-box"] == (False, None)


async def test_running_the_step_twice_changes_nothing_the_second_time() -> None:
    await _older_login_row()
    await _insert_target(name="next-to-login", product="linux", host=_LOGIN_HOST)

    assert await _run_step() == ["next-to-login", "old-login"]
    first = await _marks()
    assert await _run_step() == []
    assert await catch_up_high_risk_marks() == 0
    assert await _marks() == first


async def test_a_mark_reached_through_a_marked_target_is_stored_in_one_run() -> None:
    """``linked`` shares only its fqdn with a target that gets its mark in the same run."""
    await _insert_target(name="aaa-linked", product="linux", host="linked.test")
    await _insert_target(name="zzz-bridge", product="linux", host="bridge.test", fqdn="linked.test")
    await _insert_target(name="zzz-login", product="keycloak", host="bridge.test", fqdn=_LOGIN_HOST)

    assert await _run_step() == ["aaa-linked", "zzz-bridge", "zzz-login"]


async def test_the_step_fails_and_stores_nothing_while_the_settings_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _older_login_row()
    await _insert_target(name="db", product="postgres", host="far-away.test")
    monkeypatch.setattr(high_risk, "read_settings", lambda: None)

    with pytest.raises(SettingsUnreadableError):
        await _run_step()
    with pytest.raises(SettingsUnreadableError):
        await catch_up_high_risk_marks()
    assert set((await _marks()).values()) == {(False, None)}


async def test_the_step_leaves_a_lowered_target_and_a_deleted_target_as_they_are() -> None:
    from datetime import UTC, datetime

    await _older_login_row()
    await _insert_target(
        name="lowered",
        product="linux",
        host=_LOGIN_HOST,
        high_risk=False,
        high_risk_source="admin",
    )
    await _insert_target(
        name="deleted", product="linux", host=_LOGIN_HOST, deleted_at=datetime.now(UTC)
    )

    assert await _run_step() == ["old-login"]
    marks = await _marks()
    assert marks["lowered"] == (False, "admin")
    assert marks["deleted"] == (False, None)


async def test_the_step_never_takes_a_mark_off() -> None:
    await _insert_target(
        name="marked",
        product="linux",
        host="far-away.test",
        high_risk=True,
        high_risk_source="admin",
    )

    assert await _run_step() == []
    assert (await _marks())["marked"] == (True, "admin")


async def test_a_target_next_to_a_target_with_a_stored_mark_is_left_as_it_is() -> None:
    await _insert_target(name="no-source", product="linux", host=_LOGIN_HOST, high_risk=True)
    await _insert_target(name="next-to-it", product="linux", host=_LOGIN_HOST)

    assert await _run_step() == []
    marks = await _marks()
    assert marks["no-source"] == (True, None)
    assert marks["next-to-it"] == (False, None)
    assert await catch_up_high_risk_marks() == 0


async def test_a_mark_a_platform_admin_took_off_stays_off_after_the_step() -> None:
    await _insert_target(
        name="marked-peer",
        product="linux",
        host="shared.test",
        high_risk=True,
        high_risk_source="admin",
    )
    taken_off = await _insert_target(
        name="taken-off",
        product="linux",
        host="shared.test",
        high_risk=True,
        high_risk_source="admin",
    )
    platform_admin = Operator(
        sub="p-platform",
        name=None,
        email=None,
        raw_jwt="fixture-jwt-not-real",
        tenant_id=uuid.UUID(DEFAULT_TENANT_ID),
        tenant_role=TenantRole.TENANT_ADMIN,
        principal_kind=PrincipalKind.USER,
        platform_admin=True,
        web_session=True,
    )
    with bound_target_view(caller_view_of(platform_admin)):
        answer = await targets_unmark_high_risk(
            platform_admin, None, {"target_id": str(taken_off.id), "reason": "made-up test reason"}
        )
    assert answer["changed"] is True
    assert (await _marks())["taken-off"] == (False, None)

    assert await catch_up_high_risk_marks() == 0
    assert (await _marks())["taken-off"] == (False, None)


async def test_no_mark_is_stored_when_its_audit_row_cannot_be_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _older_login_row()
    await _insert_target(name="next-to-login", product="linux", host=_LOGIN_HOST)
    # A row with none of its required columns: the commit fails at the database.
    monkeypatch.setattr(high_risk_catch_up, "_audit_row", lambda *_: AuditLog(id=uuid.uuid4()))

    with pytest.raises(Exception, match=r"(?i)null|integrity"):
        await catch_up_high_risk_marks()

    assert set((await _marks()).values()) == {(False, None)}
    async with get_sessionmaker()() as session:
        rows = (await session.scalars(select(AuditLog).where(AuditLog.path == CATCH_UP_PATH))).all()
    assert rows == []
