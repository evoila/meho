# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Who runs the two approval sign-in set-up operations in MEHO's own login realm.

The operations are ``keycloak.authflow.ensure_approval_flow`` (the ``meho
doctor`` fix of the approval sign-in line names it) and
``keycloak.authflow.ensure_approval_touch``. The calls go through the full
call path (``dispatch``) against a fake Keycloak:

* every call waits, also the one of a platform admin in the web console with
  a fresh sign-in, for the first set-up and for a later run;
* one platform admin is enough: the one who asked approves it (#7651). A
  tenant Admin who is not a platform admin never approves it, and a
  platform admin who works in another tenant does not find it.

Fixture values are made up.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Iterator
from typing import Any

import pytest

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.connectors.keycloak import KeycloakConnector
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import ApprovalRequestStatus
from meho_backplane.operations import dispatch
from meho_backplane.operations._handler_resolve import _CONNECTOR_INSTANCE_CACHE, _HANDLER_CACHE
from meho_backplane.operations.approval_queue import (
    ApprovalNotFoundError,
    ApprovalRoleFloorError,
    ApprovePolicy,
    approve_request,
)
from meho_backplane.operations.approval_rights import approve_right
from meho_backplane.operations.approval_sign_in_writes import approval_sign_in_check
from meho_backplane.operations.grant_approval import may_make_alone
from meho_backplane.targets.caller_view import WHOLE_TENANT, bound_target_view
from meho_backplane.targets.resolver import resolve_target
from tests._fresh_sign_in_proof import fresh_proof
from tests.test_keycloak_login_realm_every_write import _FakeKeycloak
from tests.test_rights_change_console_run import (
    _CONNECTOR_ID,
    _TARGET_NAME,
    _TENANT_ID,
    _requests,
    _required_settings_env,  # noqa: F401 -- autouse fixture: pins the env these tests need
    keycloak,  # noqa: F401 -- fixture: registers the Keycloak operations
)

_FLOW_OP = "keycloak.authflow.ensure_approval_flow"
_TOUCH_OP = "keycloak.authflow.ensure_approval_touch"
#: (operation, params): the CLI approval client, the console client.
_OPS: list[tuple[str, dict[str, Any]]] = [
    (_FLOW_OP, {"client_id": "meho-cli-approve"}),
    (_TOUCH_OP, {"client_id": "meho-web"}),
    (_FLOW_OP, {}),
    (_TOUCH_OP, {}),
]
_IDS = ["flow", "touch", "flow-no-params", "touch-no-params"]
_OTHER_TENANT = uuid.UUID("00000000-0000-0000-0000-00000000b324")


def _admin(sub: str, *, platform_admin: bool = True, web: bool = True) -> Operator:
    return Operator(
        sub=sub,
        raw_jwt="<approval-flow-raw-jwt>",
        tenant_id=_TENANT_ID,
        tenant_role=TenantRole.TENANT_ADMIN,
        platform_admin=platform_admin,
        web_session=web,
        acr="1",
        auth_time=int(time.time()) - 5,
    )


@pytest.fixture
def runs(
    keycloak: KeycloakConnector,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[list[dict[str, Any]]]:
    """A fake Keycloak behind the connector; the list of the runs of the operation."""
    calls: list[dict[str, Any]] = []
    fake = _FakeKeycloak().connector()
    for name in (
        "_get_admin_json",
        "_get_admin_list",
        "_find_group",
        "_find_user_uuid",
        "_find_client_uuid",
        "_find_realm_role",
    ):
        setattr(keycloak, name, getattr(fake, name))

    async def authflow_ensure_approval_flow(
        self: Any, operator: Any, target: Any, params: dict[str, Any]
    ) -> dict[str, Any]:
        calls.append(params)
        return {}

    async def authflow_ensure_approval_touch(
        self: Any, operator: Any, target: Any, params: dict[str, Any]
    ) -> dict[str, Any]:
        calls.append(params)
        return {}

    # MEHO finds a handler by its name, so each stand-in keeps the real name.
    for handler in (authflow_ensure_approval_flow, authflow_ensure_approval_touch):
        monkeypatch.setattr(KeycloakConnector, handler.__name__, handler)
    _HANDLER_CACHE.clear()
    assert _CONNECTOR_INSTANCE_CACHE[KeycloakConnector] is keycloak
    yield calls
    _HANDLER_CACHE.clear()


async def _call(operator: Operator, op_id: str, params: dict[str, Any]) -> dict[str, Any]:
    async with get_sessionmaker()() as session:
        with bound_target_view(WHOLE_TENANT):
            target = await resolve_target(session, _TENANT_ID, _TARGET_NAME)
    result = await dispatch(
        operator=operator, connector_id=_CONNECTOR_ID, op_id=op_id, target=target, params=params
    )
    dumped: dict[str, Any] = result.model_dump(mode="json")
    return dumped


async def _approve(request_id: Any, approver: Operator, params: dict[str, Any]) -> None:
    async with get_sessionmaker()() as session:
        await approve_request(
            session, request_id, operator=approver, params=params, approval_auth=fresh_proof()
        )
        await session.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize(("op_id", "params"), _OPS, ids=_IDS)
async def test_a_platform_admin_s_own_call_in_the_web_console_waits(
    runs: list[dict[str, Any]], op_id: str, params: dict[str, Any]
) -> None:
    result = await _call(_admin("platform-admin-a"), op_id, params)

    assert result["status"] == "awaiting_approval", result
    assert runs == []
    (request,) = await _requests()
    assert request.status == ApprovalRequestStatus.PENDING.value
    assert approval_sign_in_check(request) is True
    assert may_make_alone(_admin("platform-admin-a"), request) is False


@pytest.mark.asyncio
@pytest.mark.parametrize(("op_id", "params"), _OPS, ids=_IDS)
async def test_asked_with_a_token_the_platform_admin_who_asked_approves_it(
    runs: list[dict[str, Any]], op_id: str, params: dict[str, Any]
) -> None:
    """One platform admin is enough (#7651); a tenant admin is still refused."""
    asker = _admin("platform-admin-a", web=False)

    result = await _call(asker, op_id, params)

    assert result["status"] == "awaiting_approval", result
    assert runs == []
    (request,) = await _requests()
    tenant_admin = _admin("tenant-admin-b", platform_admin=False)
    assert approve_right(tenant_admin, request, policy=ApprovePolicy()).may_approve is False
    with pytest.raises(ApprovalRoleFloorError):
        await _approve(request.id, tenant_admin, params)
    (request,) = await _requests()
    assert request.status == ApprovalRequestStatus.PENDING.value

    elsewhere = _admin("platform-admin-c").model_copy(update={"tenant_id": _OTHER_TENANT})
    with pytest.raises(ApprovalNotFoundError):
        await _approve(request.id, elsewhere, params)

    asker_in_console = _admin("platform-admin-a")
    assert approve_right(asker_in_console, request, policy=ApprovePolicy()).may_approve is True
    await _approve(request.id, asker_in_console, params)
    (request,) = await _requests()
    assert request.status == ApprovalRequestStatus.APPROVED.value
