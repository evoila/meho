# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""With ``CUSTOM_POLICY`` on, a risk level / approval edit in the web console is ``policy.op_edit``.

Each case signs in to the web console (a signed token stored in a
``web_session`` row) and sends the edit of the review drawer
(``PATCH /ui/connectors/registry/{connector_id}/operations/{op_id}``):

* an Admin's edit with a fresh sign-in runs at once; its audit row names
  ``default:policy_change.admin_in_web_console``;
* with a sign-in that is too old it waits for an Admin's click, and the
  row shows the panel with the request id;
* a platform admin turns approval off with a reason at once; a tenant
  Admin's "approval off" is refused, as today;
* an edit of only the description asks for no operation;
* a policy file import in the console's Run window keeps the rule of a
  change of rights;
* the row says why a call waits and what each button stores.

With the switch off the console edit is as before. Drives the production
``meho_backplane.main:app``. DB is the autouse per-test SQLite +
``alembic upgrade head``.
"""

from __future__ import annotations

import json
import math
import time
import uuid
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest
import respx
from fastapi.testclient import TestClient
from sqlalchemy import select

from meho_backplane.connectors.policy.apply import POLICY_APPLY_OP_ID
from meho_backplane.connectors.policy.op_edit import (
    POLICY_OP_EDIT_OP_ID,
    register_policy_op_edit_operations,
)
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import OperationPolicyOverride
from meho_backplane.operations.typed_register import register_typed_operation
from meho_backplane.policy.service import build_plan
from meho_backplane.ui.auth import SESSION_COOKIE_NAME
from meho_backplane.ui.auth.session_store import create_session
from meho_backplane.ui.csrf import CSRF_COOKIE_NAME, CSRF_HEADER_NAME, mint_csrf_token
from meho_backplane.ui.routes.operations import routes as operations_routes

from . import _agent_rules_helpers as a
from . import _install_limits_helpers as h
from ._install_limits_helpers import (
    client_fixture,  # noqa: F401
    embedding_fixture,  # noqa: F401
    switch_on_fixture,  # noqa: F401
)
from ._oidc_jwt_helpers import make_rsa_keypair, mock_discovery_and_jwks, public_jwks
from ._targets_helpers import (
    _empty_connector_registry,  # noqa: F401
    _isolated_jwks_cache,  # noqa: F401
    _settings_env,  # noqa: F401
)

_KEY = make_rsa_keypair("kid-opedit-console")
_CONNECTOR = "opeditc-1.x"
_RESTART = "opeditc.vm.restart"  # caution, no approval in code
_STOP = "opeditc.vm.stop"  # dangerous, approval in code
_RESET = "opeditc.vm.reset"  # caution, the code's plain approval mark
_POLICY_RULE = "default:policy_change.admin_in_web_console"
_RIGHTS_RULE = "default:rights_change.admin_in_web_console"
_WAITS = "This change waits for an Admin's approval"
_OLD = 2 * 60 * 60


async def _handler(target: Any, params: dict[str, Any]) -> dict[str, Any]:
    return {"ran": True}


async def _setup(embedding: AsyncMock) -> None:
    await register_policy_op_edit_operations(embedding_service=embedding)
    for op_id, level, approval in (
        (_RESTART, "caution", False),
        (_STOP, "dangerous", True),
        (_RESET, "caution", True),
    ):
        await register_typed_operation(
            product="opeditc",
            version="1.x",
            impl_id="opeditc",
            op_id=op_id,
            handler=_handler,
            summary="Fixture operation.",
            description="Fixture operation.",
            parameter_schema={"type": "object", "properties": {}},
            group_key="vm",
            when_to_use="Fixture group.",
            safety_level=level,
            requires_approval=approval,
            embedding_service=embedding,
        )


async def _sign_in(client: TestClient, sub: str, *, platform_admin: bool, age: int) -> str:
    """Sign *sub* in to the web console *age* seconds ago; return the CSRF token."""
    signed_in = h.token(
        _KEY,
        sub=sub,
        platform_admin=platform_admin,
        extra_claims={
            "auth_time": int(time.time()) - age,
            "acr": "1",
            "sid": str(uuid.uuid4()),
            "azp": "meho-web",
        },
    )
    async with get_sessionmaker()() as session, session.begin():
        web = await create_session(
            session,
            operator_sub=sub,
            tenant_id=h.TENANT,
            access_token=signed_in,
            refresh_token="refresh-token",
            lifetime=timedelta(hours=1),
        )
    csrf = mint_csrf_token(str(web.id))
    client.cookies.set(SESSION_COOKIE_NAME, str(web.id))
    client.cookies.set(CSRF_COOKIE_NAME, csrf)
    return csrf


async def _console_edit(
    client: TestClient,
    op_id: str,
    data: dict[str, str],
    *,
    sub: str = "admin-a",
    platform_admin: bool = False,
    age: int = 0,
) -> Any:
    """Send one edit of the review drawer as *sub*, signed in *age* seconds ago."""
    csrf = await _sign_in(client, sub, platform_admin=platform_admin, age=age)
    try:
        return client.patch(
            f"/ui/connectors/registry/{_CONNECTOR}/operations/{op_id}",
            data=data,
            headers={CSRF_HEADER_NAME: csrf},
        )
    finally:
        client.cookies.clear()


async def _group_body(client: TestClient, *, platform_admin: bool) -> str:
    csrf = await _sign_in(client, "admin-a", platform_admin=platform_admin, age=0)
    try:
        page = client.get(
            f"/ui/connectors/registry/{_CONNECTOR}/review/groups/vm",
            headers={CSRF_HEADER_NAME: csrf},
        )
    finally:
        client.cookies.clear()
    assert page.status_code == 200, page.text
    return page.text


async def _overrides(op_id: str) -> list[OperationPolicyOverride]:
    async with get_sessionmaker()() as session:
        rows = await session.execute(
            select(OperationPolicyOverride).where(OperationPolicyOverride.op_id == op_id)
        )
        return list(rows.scalars())


async def _edit_run_rules() -> list[str | None]:
    return [row.policy_rule for row in await h.audit_rows("DISPATCH", POLICY_OP_EDIT_OP_ID)]


# ---------------------------------------------------------------------------
# A risk level or approval edit
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.usefixtures("switch_on")
async def test_an_admins_raise_with_a_fresh_sign_in_runs_at_once(
    client: TestClient, embedding: AsyncMock
) -> None:
    await _setup(embedding)
    with respx.mock as r:
        mock_discovery_and_jwks(r, public_jwks(_KEY))
        page = await _console_edit(client, _RESTART, {"safety_level": "dangerous"})
    assert page.status_code == 200, page.text
    assert "data-review-op-row" in page.text
    (override,) = await _overrides(_RESTART)
    assert (override.tenant_id, override.safety_level) == (h.TENANT, "dangerous")
    assert await h.requests() == []
    assert await _edit_run_rules() == [_POLICY_RULE]
    (row,) = await h.audit_rows("DISPATCH", POLICY_OP_EDIT_OP_ID)
    assert (row.operator_sub, row.policy_decision) == ("admin-a", "auto-execute")


@pytest.mark.asyncio
@pytest.mark.usefixtures("switch_on")
async def test_the_same_raise_with_an_old_sign_in_waits_and_runs_after_a_click(
    client: TestClient, embedding: AsyncMock
) -> None:
    await _setup(embedding)
    with respx.mock as r:
        mock_discovery_and_jwks(r, public_jwks(_KEY))
        page = await _console_edit(client, _RESTART, {"safety_level": "dangerous"}, age=_OLD)
        assert page.status_code == 202, page.text
        assert _WAITS in page.text
        (request,) = await h.pending_requests()
        assert request.op_id == POLICY_OP_EDIT_OP_ID
        assert f'data-approval-request-id="{request.id}"' in page.text
        assert await _overrides(_RESTART) == []

        clicked = await h.console_approve(
            client, _KEY, request.id, sub="admin-b", platform_admin=False
        )
        assert clicked.status_code == 200, clicked.text
    (override,) = await _overrides(_RESTART)
    assert (override.tenant_id, override.safety_level) == (h.TENANT, "dangerous")
    assert await h.pending_requests() == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("switch_on")
async def test_a_platform_admins_approval_off_with_a_reason_runs_at_once(
    client: TestClient, embedding: AsyncMock
) -> None:
    await _setup(embedding)
    with respx.mock as r:
        mock_discovery_and_jwks(r, public_jwks(_KEY))
        page = await _console_edit(
            client,
            _STOP,
            {"requires_approval": "false", "reason": "read-only in practice"},
            sub="platform-a",
            platform_admin=True,
        )
    assert page.status_code == 200, page.text
    (override,) = await _overrides(_STOP)
    assert override.requires_approval is False
    assert override.reason == "read-only in practice"
    assert await h.requests() == []
    assert await _edit_run_rules() == [_POLICY_RULE]


@pytest.mark.asyncio
@pytest.mark.usefixtures("switch_on")
async def test_a_tenant_admins_approval_off_is_refused_as_today(
    client: TestClient, embedding: AsyncMock
) -> None:
    await _setup(embedding)
    with respx.mock as r:
        mock_discovery_and_jwks(r, public_jwks(_KEY))
        page = await _console_edit(
            client, _STOP, {"requires_approval": "false", "reason": "read-only in practice"}
        )
    assert page.status_code == 403, page.text
    assert "Edit rejected" in page.text
    assert "approval_off_needs_platform_admin" in page.text
    assert await _overrides(_STOP) == []
    assert await h.requests() == []
    assert await _edit_run_rules() == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("switch_on")
async def test_a_description_alone_runs_at_once_and_asks_for_no_operation(
    client: TestClient, embedding: AsyncMock
) -> None:
    await _setup(embedding)
    with respx.mock as r:
        mock_discovery_and_jwks(r, public_jwks(_KEY))
        page = await _console_edit(
            client,
            _RESTART,
            {"custom_description": "New text."},
            sub="platform-a",
            platform_admin=True,
            age=_OLD,
        )
    assert page.status_code == 200, page.text
    assert 'value="New text."' in page.text
    assert await h.requests() == []
    assert await _edit_run_rules() == []
    assert await _overrides(_RESTART) == []


@pytest.mark.asyncio
async def test_with_the_switch_off_the_console_raise_is_as_before(
    client: TestClient, embedding: AsyncMock
) -> None:
    await _setup(embedding)
    with respx.mock as r:
        mock_discovery_and_jwks(r, public_jwks(_KEY))
        page = await _console_edit(client, _RESTART, {"safety_level": "dangerous"}, age=_OLD)
        body = await _group_body(client, platform_admin=False)
    assert page.status_code == 200, page.text
    (override,) = await _overrides(_RESTART)
    assert override.safety_level == "dangerous"
    assert await h.requests() == []
    assert await _edit_run_rules() == []
    assert "data-op-approval" not in body
    assert "approval: off" in body


# ---------------------------------------------------------------------------
# A policy file import in the console's Run window
# ---------------------------------------------------------------------------


async def _console_import(client: TestClient, *, age: int) -> Any:
    async with get_sessionmaker()() as session:
        plan = await build_plan(
            session,
            scope="tenant",
            tenant_id=h.TENANT,
            content=a.FILE_A.encode(),
            custom_policy=True,
        )
    params = {
        "scope": "tenant",
        "file": a.FILE_A,
        "file_sha256": plan.file_sha256,
        "based_on": plan.based_on,
    }
    csrf = await _sign_in(client, "tenant-admin-a", platform_admin=False, age=age)
    try:
        return client.post(
            "/ui/operations/call",
            data={
                "connector_id": h.CONNECTOR,
                "op_id": POLICY_APPLY_OP_ID,
                "params": json.dumps(params),
            },
            headers={CSRF_HEADER_NAME: csrf},
            follow_redirects=False,
        )
    finally:
        client.cookies.clear()


@pytest.mark.asyncio
@pytest.mark.usefixtures("switch_on")
@pytest.mark.parametrize("old", [False, True], ids=["fresh-sign-in", "old-sign-in"])
async def test_a_console_import_keeps_the_rule_of_a_change_of_rights(
    client: TestClient, embedding: AsyncMock, monkeypatch: pytest.MonkeyPatch, old: bool
) -> None:
    # The Run window answers when the background run ends, however slow the machine is.
    monkeypatch.setattr(operations_routes, "ANSWER_WAIT_SECONDS", math.inf)
    await h.setup_ops(embedding)
    await a.set_limit("dangerous")
    with respx.mock as r:
        mock_discovery_and_jwks(r, public_jwks(_KEY))
        page = await _console_import(client, age=_OLD if old else 0)
    assert page.status_code == 200, page.text
    if old:
        assert await a.stored_tenant() is None
        (request,) = await h.pending_requests()
        assert request.op_id == POLICY_APPLY_OP_ID
        return
    assert await a.stored_tenant() is not None
    assert await h.requests() == []
    rules = [row.policy_rule for row in await h.audit_rows("DISPATCH", POLICY_APPLY_OP_ID)]
    assert rules == [_RIGHTS_RULE]


# ---------------------------------------------------------------------------
# What the row shows and offers
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.usefixtures("switch_on")
async def test_the_row_says_why_a_call_waits_and_what_each_button_stores(
    client: TestClient, embedding: AsyncMock
) -> None:
    await _setup(embedding)
    with respx.mock as r:
        mock_discovery_and_jwks(r, public_jwks(_KEY))
        tenant = await _group_body(client, platform_admin=False)
        platform = await _group_body(client, platform_admin=True)
    reset_row = tenant.split(f'data-op-id="{_RESET}"', 1)[1].split("</li>", 1)[0]
    assert "A call waits for approval: its level is dangerous." in reset_row
    assert ">Turn approval on</button>" in reset_row
    assert "Only a platform admin can turn approval off." in reset_row
    assert 'data-control-form="approval_off"' not in reset_row
    restart_row = tenant.split(f'data-op-id="{_RESTART}"', 1)[1].split("</li>", 1)[0]
    assert "A call waits for approval" not in restart_row
    assert "Only a platform admin" not in restart_row
    platform_reset = platform.split(f'data-op-id="{_RESET}"', 1)[1].split("</li>", 1)[0]
    assert 'data-control-form="approval_off"' in platform_reset
    assert ">Turn approval off</button>" in platform_reset


@pytest.mark.asyncio
@pytest.mark.usefixtures("switch_on")
async def test_a_platform_admin_turns_approval_off_for_a_plain_mark_in_one_step(
    client: TestClient, embedding: AsyncMock
) -> None:
    await _setup(embedding)
    with respx.mock as r:
        mock_discovery_and_jwks(r, public_jwks(_KEY))
        page = await _console_edit(
            client,
            _RESET,
            {"requires_approval": "false", "reason": "safe to run twice"},
            sub="platform-a",
            platform_admin=True,
        )
    assert page.status_code == 200, page.text
    (override,) = await _overrides(_RESET)
    assert override.requires_approval is False
    assert "A call waits for approval" not in page.text
    assert "approval: off." in page.text
