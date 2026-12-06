# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Three Hyper-V operations take a local path only; ``msad.ou.move`` is ``dangerous``.

* ``hyperv.disks.vhd.get``, ``hyperv.disks.vhd.chain`` and
  ``hyperv.export.vm``: the ``path`` input takes a local path on the host
  (a drive letter, a colon and a slash). The input form refuses a share
  path, a device path and a relative path, and each handler refuses them
  again before anything goes to the host. Each registered row keeps its
  risk level and its approval mark, and declares no address from the caller.
* ``msad.ou.move``: the moved object takes the inherited rights of its new
  parent. The row declares ``changes_rights=True`` and registers at
  ``dangerous`` with no approval mark, the level the rule table gives.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable, Iterator
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.connectors.hyperv import HypervConnector
from meho_backplane.connectors.hyperv.ops import LOCAL_PATH_PATTERN
from meho_backplane.connectors.hyperv.ops_disks import (
    hyperv_disks_vhd_chain,
    hyperv_disks_vhd_get,
)
from meho_backplane.connectors.hyperv.ops_export import hyperv_export_vm
from meho_backplane.db.models import EndpointDescriptor
from meho_backplane.operations._validate import _person_park_reason, validate_params
from meho_backplane.operations.attribute_rules import facts_of, lowest_level
from meho_backplane.operations.caller_address import has_caller_address
from meho_backplane.operations.typed_register import clear_typed_op_snapshot
from meho_backplane.policy.store import connector_id_of
from meho_backplane.settings import get_settings
from tests.approval_table import register_all_descriptors

_HYPERV = "hyperv-ssh-2022.x"
_MSAD = "msad-ssh-2022.x"

#: (op id, params besides ``path``, risk level, approval mark) of each Hyper-V row.
_HYPERV_ROWS = [
    ("hyperv.disks.vhd.get", {}, "safe", False),
    ("hyperv.disks.vhd.chain", {}, "safe", False),
    ("hyperv.export.vm", {"vm_name": "sql-01"}, "caution", False),
]

_LOCAL_PATHS = ["C:\\VMs\\sql-01\\disk0.vhdx", "d:/Exports", "E:\\"]
_REFUSED_PATHS = [
    "\\\\fileserver\\share\\disk0.vhdx",
    "//fileserver/share/disk0.vhdx",
    "\\\\?\\C:\\VMs\\disk0.vhdx",
    "\\\\?\\UNC\\fileserver\\share\\disk0.vhdx",
    "\\\\.\\PhysicalDrive0",
    "disk0.vhdx",
    "C:disk0.vhdx",
    " C:\\VMs\\disk0.vhdx",
]

Handler = Callable[..., Awaitable[dict[str, Any]]]
_HANDLERS: list[tuple[Handler, dict[str, Any]]] = [
    (hyperv_disks_vhd_get, {}),
    (hyperv_disks_vhd_chain, {}),
    (hyperv_export_vm, {"vm_name": "sql-01"}),
]


@pytest.fixture(autouse=True)
def _required_settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    monkeypatch.setenv("CUSTOM_POLICY", "false")
    get_settings.cache_clear()
    clear_typed_op_snapshot()
    yield
    clear_typed_op_snapshot()
    get_settings.cache_clear()


async def _row(connector_id: str, op_id: str) -> EndpointDescriptor:
    rows = [d for d in await register_all_descriptors() if d.tenant_id is None]
    return next(r for r in rows if connector_id_of(r) == connector_id and r.op_id == op_id)


@pytest.mark.asyncio
@pytest.mark.parametrize(("op_id", "other_params", "level", "approval"), _HYPERV_ROWS)
async def test_the_registered_hyperv_row_takes_a_local_path_and_keeps_its_level(
    op_id: str, other_params: dict[str, Any], level: str, approval: bool
) -> None:
    row = await _row(_HYPERV, op_id)
    schema = row.parameter_schema
    assert schema["properties"]["path"]["pattern"] == LOCAL_PATH_PATTERN
    assert row.caller_address is False
    assert not has_caller_address(schema)
    assert (row.safety_level, row.requires_approval) == (level, approval)
    assert lowest_level(facts_of(row)).level == level
    for path in _LOCAL_PATHS:
        assert validate_params(schema, {**other_params, "path": path}) == [], path
    for path in _REFUSED_PATHS:
        errors = validate_params(schema, {**other_params, "path": path})
        assert [e["validator"] for e in errors] == ["pattern"], path


@pytest.mark.parametrize(("handler", "other_params"), _HANDLERS)
@pytest.mark.parametrize("path", _REFUSED_PATHS)
async def test_the_hyperv_handler_refuses_a_path_that_is_not_local(
    handler: Handler, other_params: dict[str, Any], path: str
) -> None:
    connector = HypervConnector()
    run_mock = AsyncMock()
    with (
        patch.object(connector, "_run_command", run_mock),
        pytest.raises(ValueError, match="local"),
    ):
        await handler(connector, object(), {**other_params, "path": path})
    run_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_registered_msad_move_row_changes_rights_and_is_dangerous() -> None:
    row = await _row(_MSAD, "msad.ou.move")
    assert row.changes_rights is True
    assert (row.safety_level, row.requires_approval) == ("dangerous", False)
    assert lowest_level(facts_of(row)) == ("dangerous", "changes_rights")


@pytest.mark.asyncio
async def test_a_person_s_msad_move_in_the_web_interface_waits() -> None:
    row = await _row(_MSAD, "msad.ou.move")
    person = Operator(
        sub="person:web",
        name="Web Person",
        email=None,
        raw_jwt="<test-raw-jwt>",
        tenant_id=uuid.UUID("00000000-0000-0000-0000-00000000c0de"),
        tenant_role=TenantRole.OPERATOR,
        principal_kind=PrincipalKind.USER,
        web_session=True,
    )
    reason = _person_park_reason(person, row)
    assert reason is not None
    assert reason.startswith("safety_level=dangerous;")
