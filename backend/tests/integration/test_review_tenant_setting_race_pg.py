# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Real-PostgreSQL check: a tenant setting from the review drawer is one step.

The tenant switches of the console review drawer (one operation in a group,
one operation in no group, a whole group) take the lock an import of the
connector holds until its commit. Then, in the same transaction, they find
the copy, check the row, and store the setting with its audit row. So an
import commits before the write reads the copies, or after the write
commits, never in between:

* A tenant import that holds the lock when the write starts makes the
  write wait. A write that names no copy then sees two copies and is
  refused. A write that names the install-wide copy is refused too,
  because the tenant has its own copy by then. Neither stores a setting or
  an audit row.
* An import of another tenant's copy makes the write wait too. The write
  then stores for the install-wide copy, the only copy of its tenant.

A switch of one operation also sends the state its row showed. The write
compares it with the stored state in the same transaction, with a row lock
on the install-wide row of the operation.

Every writer of a tenant setting takes that row lock before it reads the
stored setting: the drawer and the two REST writes. So a REST write and a
drawer switch of one operation run one after the other:

* A REST write that starts after the drawer compared the state waits for
  the drawer's commit, and then stores its value. The setting of the REST
  write is the stored one.
* A drawer switch that starts while a REST write holds the lock waits for
  it. It then compares with the state the REST write stored, and is refused
  because that is not the state its page showed.

Each test opens two sessions, one for the write and one for the import, as
the tests of the copy picker do. SQLite runs one write at a time and has no
advisory lock, so this check needs a real PostgreSQL.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, text, update

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import (
    AuditLog,
    EndpointDescriptor,
    Tenant,
    TenantOperationSetting,
)
from meho_backplane.operations import tenant_operation_settings as settings_module
from meho_backplane.operations._lookup import lookup_descriptor, parse_connector_id
from meho_backplane.operations.ingest import AmbiguousConnectorScopeError
from meho_backplane.operations.ingest.api_schemas import SpecSource
from meho_backplane.operations.ingest.pipeline import IngestionPipelineService
from meho_backplane.operations.ingest.service import ReviewService
from meho_backplane.operations.tenant_operation_settings import (
    OP_TENANT_OPERATION_SETTING,
    ShownSetting,
    TenantOwnsConnectorError,
    TenantSettingChangedError,
    set_group_setting,
    set_operation_setting,
)
from tests.integration.test_review_pick_copy_race_pg import (
    _GROUPED,
    _LOOSE,
    _SPEC,
    _TENANT,
    _VERSION,
    _GroupingModel,
    _hold_the_import_after_its_lock,
    _only_install_copy,
    _person,
    _product,
    _refused_while_an_import_holds_the_lock,
    _wait_for_a_waiting_lock,
)

_OTHER_TENANT = uuid.UUID("33333333-3333-3333-3333-333333333333")

#: The three tenant switches: the operation (none for the whole group) and the group of the row.
_SWITCHES = [
    pytest.param(_GROUPED, "items", id="operation-in-a-group"),
    pytest.param(_LOOSE, None, id="operation-in-no-group"),
    pytest.param(None, "items", id="group"),
]


def _write(
    connector_id: str, op_id: str | None, group_key: str | None, prefer: Any
) -> Awaitable[None]:
    """The tenant switch of the drawer, by an Admin of the tenant.

    A switch of one operation sends what its row shows after the import: the
    install default is off, and the tenant has no setting.
    """
    shown = None if op_id is None else ShownSetting(default_enabled=False, tenant_enabled=None)
    return ReviewService(_person(platform_admin=False)).set_shown_tenant_setting(
        connector_id,
        op_id=op_id,
        group_key=group_key,
        enabled=False,
        prefer=prefer,
        shown=shown,
    )


async def _stored(connector_id: str) -> tuple[dict[str, bool], int]:
    """The tenant settings of the connector, and the number of audit rows of such a write."""
    async with get_sessionmaker()() as session:
        settings = await session.execute(
            select(TenantOperationSetting.op_id, TenantOperationSetting.enabled).where(
                TenantOperationSetting.tenant_id == _TENANT,
                TenantOperationSetting.product == _product(connector_id),
            )
        )
        audit = await session.execute(
            select(AuditLog).where(AuditLog.path == OP_TENANT_OPERATION_SETTING)
        )
        rows = [
            row
            for row in audit.scalars()
            if (row.payload or {}).get("connector_id") == connector_id
        ]
        return dict(settings.tuples().all()), len(rows)


@pytest.mark.parametrize(("op_id", "group_key"), _SWITCHES)
async def test_a_tenant_switch_that_names_no_copy_waits_and_refuses_the_second_copy(
    pg_engine: None, monkeypatch: pytest.MonkeyPatch, op_id: str | None, group_key: str | None
) -> None:
    connector_id = await _only_install_copy()

    refused = await _refused_while_an_import_holds_the_lock(
        monkeypatch, _product(connector_id), _write(connector_id, op_id, group_key, None)
    )

    assert isinstance(refused, AmbiguousConnectorScopeError)
    assert await _stored(connector_id) == ({}, 0)


@pytest.mark.parametrize(("op_id", "group_key"), _SWITCHES)
async def test_a_tenant_switch_of_the_install_copy_waits_and_refuses_a_new_tenant_copy(
    pg_engine: None, monkeypatch: pytest.MonkeyPatch, op_id: str | None, group_key: str | None
) -> None:
    connector_id = await _only_install_copy()

    refused = await _refused_while_an_import_holds_the_lock(
        monkeypatch, _product(connector_id), _write(connector_id, op_id, group_key, "builtin")
    )

    assert isinstance(refused, TenantOwnsConnectorError)
    assert await _stored(connector_id) == ({}, 0)


async def _import_for_the_other_tenant(product: str) -> None:
    """Import the API file as the copy of another tenant."""
    async with get_sessionmaker()() as session, session.begin():
        if await session.get(Tenant, _OTHER_TENANT) is None:
            session.add(Tenant(id=_OTHER_TENANT, slug="tenant-other", name="Tenant other"))
    embedding = AsyncMock()
    embedding.encode_one.return_value = [0.25] * 384
    embedding.encode.side_effect = lambda texts: [[0.25] * 384 for _ in texts]
    embedding.dimension = 384
    model = _GroupingModel()
    importer = Operator(
        sub="importer-other",
        name="Person",
        email=None,
        raw_jwt="<test-raw-jwt>",
        tenant_id=_OTHER_TENANT,
        tenant_role=TenantRole.TENANT_ADMIN,
        platform_admin=False,
    )
    await IngestionPipelineService(
        importer,
        sessionmaker=get_sessionmaker(),
        embedding_service=embedding,
        llm_client_factory=lambda: model,
    ).ingest(
        product=product,
        version=_VERSION,
        impl_id=f"{product}-rest",
        specs=[SpecSource(uri="items.yaml", content=_SPEC)],
        tenant_id=_OTHER_TENANT,
    )


@pytest.mark.parametrize(("op_id", "group_key"), _SWITCHES)
async def test_a_tenant_switch_waits_for_another_tenants_import_and_stores_for_the_install_copy(
    pg_engine: None, monkeypatch: pytest.MonkeyPatch, op_id: str | None, group_key: str | None
) -> None:
    connector_id = await _only_install_copy()
    locked, go_on = _hold_the_import_after_its_lock(monkeypatch)
    importing = asyncio.create_task(_import_for_the_other_tenant(_product(connector_id)))
    await asyncio.wait_for(locked.wait(), timeout=30)

    writing = asyncio.ensure_future(_write(connector_id, op_id, group_key, None))
    await _wait_for_a_waiting_lock()
    assert not writing.done()
    assert await _stored(connector_id) == ({}, 0)
    go_on.set()
    await importing
    await writing

    # The other tenant's copy is no copy of this tenant: the install-wide copy is the only one.
    assert await _stored(connector_id) == ({op_id or _GROUPED: False}, 1)


# ---------------------------------------------------------------------------
# A REST write and a drawer switch of one operation
# ---------------------------------------------------------------------------


async def _on_by_default_and_on_for_the_tenant() -> str:
    """A connector whose operation in a group is on by default and on for the tenant."""
    connector_id = await _only_install_copy()
    async with get_sessionmaker()() as session, session.begin():
        await session.execute(
            update(EndpointDescriptor)
            .where(
                EndpointDescriptor.tenant_id.is_(None),
                EndpointDescriptor.product == _product(connector_id),
                EndpointDescriptor.op_id == _GROUPED,
            )
            .values(is_enabled=True)
        )
    await _rest_write(connector_id, True)
    return connector_id


def _rest_write(connector_id: str, enabled: bool | None, *, group: bool = False) -> Awaitable[Any]:
    """The write behind a REST route of the tenant settings: one operation, or its group."""
    person = _person(platform_admin=False, sub="rest-admin")
    if group:
        return set_group_setting(
            person, tenant_id=_TENANT, connector_id=connector_id, group_key="items", enabled=enabled
        )
    return set_operation_setting(
        person, tenant_id=_TENANT, connector_id=connector_id, op_id=_GROUPED, enabled=enabled
    )


def _drawer_use_the_install_default(connector_id: str) -> Awaitable[None]:
    """The drawer click "Use the install default" on a row that shows: default on, tenant on."""
    return ReviewService(_person(platform_admin=False)).set_shown_tenant_setting(
        connector_id,
        op_id=_GROUPED,
        group_key="items",
        enabled=None,
        prefer=None,
        shown=ShownSetting(default_enabled=True, tenant_enabled=True),
    )


def _hold_the_first_write_before_it_stores(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[asyncio.Event, asyncio.Event]:
    """Stop the first write of a tenant setting after its checks, right before it stores.

    Returns two events: the first is set when that write has read and
    compared the stored state; the write goes on when the test sets the
    second. Every later write runs without a stop.
    """
    real = settings_module._apply
    checked = asyncio.Event()
    go_on = asyncio.Event()

    async def _apply(session: Any, **kwargs: Any) -> list[str]:
        if not checked.is_set():
            checked.set()
            await go_on.wait()
        return await real(session, **kwargs)

    monkeypatch.setattr(settings_module, "_apply", _apply)
    return checked, go_on


async def _wait_for_a_waiting_row_lock() -> None:
    """Return once a session waits for a row lock another session holds."""
    for _ in range(400):
        async with get_sessionmaker()() as session:
            waiting = (
                await session.execute(
                    text(
                        "SELECT count(*) FROM pg_locks "
                        "WHERE locktype IN ('transactionid', 'tuple') AND NOT granted"
                    )
                )
            ).scalar_one()
        if waiting:
            return
        await asyncio.sleep(0.025)
    raise AssertionError("no session waits for the row lock of the operation")


async def _callable_for_the_tenant(connector_id: str) -> bool:
    """Whether a call of the operation by the tenant finds it switched on."""
    product, version, impl_id = parse_connector_id(connector_id)
    found = await lookup_descriptor(
        tenant_id=_TENANT, product=product, version=version, impl_id=impl_id, op_id=_GROUPED
    )
    return found is not None


@pytest.mark.parametrize("group", [False, True], ids=["operation-route", "group-route"])
async def test_a_rest_write_after_the_check_of_a_drawer_switch_waits_and_its_off_stays(
    pg_engine: None, monkeypatch: pytest.MonkeyPatch, group: bool
) -> None:
    connector_id = await _on_by_default_and_on_for_the_tenant()
    assert await _callable_for_the_tenant(connector_id)
    checked, go_on = _hold_the_first_write_before_it_stores(monkeypatch)

    drawer = asyncio.ensure_future(_drawer_use_the_install_default(connector_id))
    await asyncio.wait_for(checked.wait(), timeout=30)
    rest = asyncio.ensure_future(_rest_write(connector_id, False, group=group))
    await _wait_for_a_waiting_row_lock()
    assert not rest.done()
    go_on.set()
    await drawer
    await rest

    # The REST write came last, so its "off" is the stored setting.
    settings, _audit_rows = await _stored(connector_id)
    assert settings == {_GROUPED: False}
    assert not await _callable_for_the_tenant(connector_id)


async def test_a_drawer_switch_that_waits_for_a_rest_write_is_refused_with_the_new_state(
    pg_engine: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    connector_id = await _on_by_default_and_on_for_the_tenant()
    assert await _callable_for_the_tenant(connector_id)
    _settings_before, audit_before = await _stored(connector_id)
    checked, go_on = _hold_the_first_write_before_it_stores(monkeypatch)

    rest = asyncio.ensure_future(_rest_write(connector_id, False))
    await asyncio.wait_for(checked.wait(), timeout=30)
    drawer = asyncio.ensure_future(_drawer_use_the_install_default(connector_id))
    await _wait_for_a_waiting_row_lock()
    assert not drawer.done()
    go_on.set()
    await rest
    refused = (await asyncio.gather(drawer, return_exceptions=True))[0]

    # The drawer compared with what the REST write stored: not the state its page showed.
    assert isinstance(refused, TenantSettingChangedError)
    settings, audit_after = await _stored(connector_id)
    assert settings == {_GROUPED: False}
    assert audit_after == audit_before + 1
    assert not await _callable_for_the_tenant(connector_id)
