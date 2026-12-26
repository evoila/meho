# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A runner gets no work that ``approvals.operations`` of a policy file names.

The part lists operations that wait for a person on every call. A runner runs
its list with no person there, so such an operation:

* leaves the runner's list on its next poll, as a Sensor and as an item that
  a person wrote,
* is refused when a person writes the list, or creates or edits a Sensor for
  a runner.

The entry counts from the install's file and from the tenant's own file,
never from the file of another tenant.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
import respx
from fastapi.testclient import TestClient

from meho_backplane.checks.runner_binding import SensorRunnerBindingError
from meho_backplane.checks.sensor_edit import SensorUpdate, edit_sensor
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import Tenant, TenantPolicy
from meho_backplane.mcp.tools import sensors as sensor_tools

from ._oidc_jwt_helpers import mock_discovery_and_jwks, public_jwks
from ._targets_helpers import (
    _empty_connector_registry,  # noqa: F401  (autouse)
    _isolated_jwks_cache,  # noqa: F401  (autouse)
    _settings_env,  # noqa: F401  (autouse)
)
from .cross.test_gateway_assignment_api import (
    _OP_SAFE,
    _TENANT,
    _admin_token,
    _assignment_items,
    _assignment_row_count,
    _put_body,
    _safe_item,
    _seed_descriptor,
)
from .test_runner_checks_count import _KEY, _seed_sensor, _sensor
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


async def _store_policy(tenant_id: uuid.UUID | None, op_id: str = _OP_SAFE) -> None:
    """Store a policy file that names *op_id*; ``None`` is the install's file."""
    async with get_sessionmaker()() as session, session.begin():
        if tenant_id is not None and await session.get(Tenant, tenant_id) is None:
            session.add(Tenant(id=tenant_id, slug="other-tenant", name="Other"))
        session.add(
            TenantPolicy(
                tenant_id=tenant_id,
                document={"approvals": {"operations": [{"op_id": op_id, "approver": "Operator"}]}},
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
