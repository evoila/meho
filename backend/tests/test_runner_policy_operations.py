# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A runner gets no work that ``approvals.operations`` of a policy file names.

The part lists operations that wait for a person on every call. A runner runs
its list with no person there, so such an operation:

* leaves the runner's list on its next poll, as a Sensor and as an item that
  a person wrote,
* is refused when a person writes the list, or creates or edits a Sensor for
  a runner, or imports a dashboard file that gives it to a check of a runner.

The entry counts from the install's file and from the tenant's own file,
never from the file of another tenant. An operation whose own row needs
approval is refused in a list too, and so is every operation while a stored
approvals part cannot be read.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
import respx
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from meho_backplane.checks.dashboard_file import DashboardImportRefusedError, import_dashboard
from meho_backplane.checks.dashboard_file_schemas import DashboardImportRequest
from meho_backplane.checks.runner_binding import SensorRunnerBindingError
from meho_backplane.checks.sensor_edit import SensorUpdate, edit_sensor
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import (
    CheckDashboard,
    EndpointDescriptor,
    Sensor,
    Tenant,
    TenantPolicy,
)
from meho_backplane.mcp.tools import sensors as sensor_tools
from meho_backplane.targets.caller_view import WHOLE_TENANT, bound_target_view

from ._oidc_jwt_helpers import mock_discovery_and_jwks, public_jwks
from ._targets_helpers import (
    _empty_connector_registry,  # noqa: F401  (autouse)
    _isolated_jwks_cache,  # noqa: F401  (autouse)
    _settings_env,  # noqa: F401  (autouse)
)
from .cross.test_gateway_assignment_api import (
    _OP_SAFE,
    _TARGET_NAME,
    _TENANT,
    _admin_token,
    _assignment_items,
    _assignment_row_count,
    _put_body,
    _safe_item,
    _seed_descriptor,
)
from .test_runner_checks_count import _KEY, _seed_sensor, _sensor
from .test_runner_checks_order import _file_sensor
from .test_runner_checks_refusals import (
    _evidence,
    _get_assignment,
    _seed_runnable_world,
    client,  # noqa: F401  (fixture)
    notices,  # noqa: F401  (fixture)
    switch_on,  # noqa: F401  (fixture)
)
from .test_runner_checks_rules import _admin, _create_args

_OTHER_TENANT = uuid.UUID("99999999-0000-0000-0000-000000000099")
_OP_OTHER = "check.other"

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("switch_on", "notices")]


#: An approvals part that names no level MEHO knows, so MEHO cannot read it.
_NOT_READABLE: dict[str, Any] = {"levels": {"no-such-level": "Admin"}}


async def _store_policy(
    tenant_id: uuid.UUID | None,
    op_id: str = _OP_SAFE,
    *,
    approvals: dict[str, Any] | None = None,
) -> None:
    """Store a policy that names *op_id*, or has *approvals*; ``None`` is the install's file."""
    if approvals is None:
        approvals = {"operations": [{"op_id": op_id, "approver": "Operator"}]}
    async with get_sessionmaker()() as session, session.begin():
        if tenant_id is not None and await session.get(Tenant, tenant_id) is None:
            session.add(Tenant(id=tenant_id, slug="other-tenant", name="Other"))
        session.add(
            TenantPolicy(
                tenant_id=tenant_id,
                document={"approvals": approvals},
                set_by_sub="fixture",
            )
        )


def _put(client: TestClient) -> Any:  # noqa: F811
    with respx.mock as mock_router:
        mock_discovery_and_jwks(mock_router, public_jwks(_KEY))
        return client.put(
            "/api/v1/checks/assignment/runner-a",
            json=_put_body(_safe_item()),
            headers={"Authorization": f"Bearer {_admin_token(_KEY)}"},
        )


def _refs(client: TestClient) -> set[str]:  # noqa: F811
    response = _get_assignment(client)
    assert response.status_code == 200
    return {item["check_ref"] for item in response.json()["items"]}


@pytest.mark.parametrize("scope", [None, _TENANT], ids=["install", "tenant"])
async def test_a_named_op_leaves_the_runners_list(
    client: TestClient,  # noqa: F811
    scope: uuid.UUID | None,
) -> None:
    await _seed_runnable_world()
    sensor_id = await _seed_sensor()
    assert _put(client).status_code == 200
    assert _refs(client) == {"chk-1", str(sensor_id)}

    await _store_policy(scope)

    assert _refs(client) == set()
    evidence = await _evidence(sensor_id)
    assert evidence["reason"] == "not_on_runner_list"
    assert evidence["why"] == "op_requires_approval"


@pytest.mark.parametrize(
    ("scope", "op_id"),
    [(_OTHER_TENANT, _OP_SAFE), (_TENANT, _OP_OTHER)],
    ids=["file-of-another-tenant", "another-operation"],
)
async def test_an_entry_that_is_not_about_this_op_and_tenant_changes_nothing(
    client: TestClient,  # noqa: F811
    scope: uuid.UUID,
    op_id: str,
) -> None:
    await _seed_runnable_world()
    sensor_id = await _seed_sensor()
    await _store_policy(scope, op_id)

    assert _put(client).status_code == 200
    assert _refs(client) == {"chk-1", str(sensor_id)}


@pytest.mark.parametrize("scope", [None, _TENANT], ids=["install", "tenant"])
async def test_a_list_with_a_named_op_is_refused_and_not_stored(
    client: TestClient,  # noqa: F811
    scope: uuid.UUID | None,
) -> None:
    await _seed_runnable_world()
    await _store_policy(scope)

    response = _put(client)

    assert response.status_code == 422
    assert response.json()["detail"][0]["type"] == "assignment_op_requires_approval"
    assert await _assignment_row_count() == 0


async def test_a_refused_list_keeps_the_stored_one(client: TestClient) -> None:  # noqa: F811
    await _seed_runnable_world()
    assert _put(client).status_code == 200
    before = await _assignment_items("runner-a")
    await _store_policy(_TENANT)

    assert _put(client).status_code == 422
    assert await _assignment_items("runner-a") == before


async def test_create_and_edit_refuse_a_named_op_for_a_runner() -> None:
    await _seed_runnable_world()
    await _seed_descriptor(op_id=_OP_OTHER)
    sensor_id = await _seed_sensor()
    await _store_policy(_TENANT, _OP_OTHER)

    with pytest.raises(Exception) as refused:
        await sensor_tools._create_handler(
            _admin(), _create_args(op_id=_OP_OTHER, runner_name="runner-a")
        )
    assert "sensor_runner_op_unsupported" in str(refused.value)
    with pytest.raises(SensorRunnerBindingError) as edit:
        await edit_sensor(_TENANT, sensor_id, SensorUpdate(op_id=_OP_OTHER), editor_sub="op-admin")
    assert "op_requires_approval" in str(edit.value)
    assert (await _sensor(sensor_id)).op_id == _OP_SAFE


async def test_a_list_with_an_op_whose_own_row_needs_approval_is_refused(
    client: TestClient,  # noqa: F811
) -> None:
    await _seed_runnable_world()
    async with get_sessionmaker()() as session:
        await session.execute(
            update(EndpointDescriptor)
            .where(EndpointDescriptor.op_id == _OP_SAFE)
            .values(requires_approval=True)
        )
        await session.commit()

    response = _put(client)

    assert response.status_code == 422
    assert response.json()["detail"][0]["type"] == "assignment_op_requires_approval"
    assert await _assignment_row_count() == 0


@pytest.mark.parametrize("scope", [None, _TENANT], ids=["install", "tenant"])
async def test_a_list_is_refused_while_a_stored_policy_cannot_be_read(
    client: TestClient,  # noqa: F811
    scope: uuid.UUID | None,
) -> None:
    await _seed_runnable_world()
    await _store_policy(scope, approvals=_NOT_READABLE)

    response = _put(client)

    assert response.status_code == 422
    assert response.json()["detail"][0]["type"] == "assignment_op_requires_approval"
    assert await _assignment_row_count() == 0


async def test_a_policy_of_another_tenant_that_cannot_be_read_changes_nothing(
    client: TestClient,  # noqa: F811
) -> None:
    await _seed_runnable_world()
    await _store_policy(_OTHER_TENANT, approvals=_NOT_READABLE)

    assert _put(client).status_code == 200
    assert _refs(client) == {"chk-1"}


async def _import_file_for_a_runner_check() -> uuid.UUID:
    """Import a file that gives the check ``site`` of runner-a another operation."""
    sensor = _file_sensor("site")
    await _seed_descriptor(op_id=sensor.op_id)
    sensor_id = await _seed_sensor(name="site")
    request = DashboardImportRequest.model_validate(
        {
            "file": {"dashboard": {"name": "site"}, "sensors": [sensor.model_dump()]},
            "target_map": {"site": _TARGET_NAME},
        }
    )
    with bound_target_view(WHOLE_TENANT):
        await import_dashboard(_TENANT, "op-admin", request)
    return sensor_id


@pytest.mark.parametrize("scope", [None, _TENANT], ids=["install", "tenant"])
async def test_a_dashboard_import_refuses_a_named_op_for_a_runner_check(
    scope: uuid.UUID | None,
) -> None:
    await _seed_runnable_world()
    await _store_policy(scope, _file_sensor("site").op_id)

    with pytest.raises(DashboardImportRefusedError) as refused:
        await _import_file_for_a_runner_check()

    (problem,) = refused.value.problems
    assert problem.kind == "dashboard_import_runner_cannot_run"
    assert "op_requires_approval" in problem.message
    async with get_sessionmaker()() as session:
        assert (await session.scalars(select(CheckDashboard))).all() == []
        assert list(await session.scalars(select(Sensor.op_id))) == [_OP_SAFE]


async def test_a_dashboard_import_ignores_the_file_of_another_tenant() -> None:
    await _seed_runnable_world()
    wanted = _file_sensor("site").op_id
    await _store_policy(_OTHER_TENANT, wanted)

    sensor_id = await _import_file_for_a_runner_check()

    assert (await _sensor(sensor_id)).op_id == wanted
