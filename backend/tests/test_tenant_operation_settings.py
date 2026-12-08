# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Each tenant turns a built-in operation on or off for itself (#5029).

A built-in operation's ``is_enabled`` flag is the install default. A
:class:`~meho_backplane.db.models.TenantOperationSetting` row changes the
answer for one tenant only. These tests check that dispatch,
``search_operations`` and ``list_operation_groups`` all read the tenant's
setting first, that another tenant is not affected, that a start or an
update keeps the settings, and that every change writes one audit row.
"""

from __future__ import annotations

import itertools
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
import respx
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import delete, select, update

from meho_backplane.api.v1.connector_tenant_settings import router as tenant_settings_router
from meho_backplane.audit import AuditMiddleware
from meho_backplane.auth.jwt import clear_jwks_cache
from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import (
    AuditEventClass,
    AuditLog,
    EndpointDescriptor,
    OperationGroup,
    TenantOperationSetting,
)
from meho_backplane.middleware import RequestContextMiddleware
from meho_backplane.operations import dispatch
from meho_backplane.operations._lookup import parse_connector_id
from meho_backplane.operations.ingest.service import ReviewService
from meho_backplane.operations.meta_tools import list_operation_groups, search_operations
from meho_backplane.operations.tenant_operation_settings import (
    OP_TENANT_OPERATION_SETTING,
    TenantOwnsConnectorError,
    list_operation_settings,
    set_group_setting,
    set_operation_setting,
)
from meho_backplane.operations.typed_register import register_typed_operation
from meho_backplane.settings import get_settings
from tests._oidc_jwt_helpers import (
    make_rsa_keypair,
    mint_token,
    mock_discovery_and_jwks,
    public_jwks,
)

_TENANT_A = UUID("00000000-0000-0000-0000-00000000a029")
_TENANT_B = UUID("00000000-0000-0000-0000-00000000b029")

_PRODUCT = "acme"
_VERSION = "2"
_IMPL_ID = "acme-ops"
_CONNECTOR_ID = "acme-ops-2"
_GROUP = "widgets"
_LIST_OP = "acme.widget.list"
_COUNT_OP = "acme.widget.count"


@pytest.fixture(autouse=True)
def _required_settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def embedding_service(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    service = AsyncMock()
    service.encode_one.return_value = [0.1] * 384
    service.encode.return_value = [[0.1] * 384]
    service.dimension = 384
    monkeypatch.setattr(
        "meho_backplane.operations._search.get_embedding_service",
        lambda: service,
    )
    return service


async def _widget_handler(
    operator: Operator,
    target: Any,
    params: dict[str, Any],
) -> dict[str, Any]:
    """Module-level typed handler; needs no target."""
    return {"ok": True}


def _operator(tenant_id: UUID, *, role: TenantRole = TenantRole.TENANT_ADMIN) -> Operator:
    return Operator(
        sub=f"admin-{tenant_id.hex[-4:]}",
        name="Test Admin",
        email=None,
        raw_jwt="<test-raw-jwt>",
        tenant_id=tenant_id,
        tenant_role=role,
    )


async def _register(embedding_service: AsyncMock) -> None:
    """Register the two built-in typed ops (what every start does)."""
    for op_id in (_LIST_OP, _COUNT_OP):
        await register_typed_operation(
            product=_PRODUCT,
            version=_VERSION,
            impl_id=_IMPL_ID,
            op_id=op_id,
            handler=_widget_handler,
            summary=f"widget op {op_id}",
            description="Widget operation.",
            parameter_schema={"type": "object"},
            when_to_use="Widget operations.",
            group_key=_GROUP,
            embedding_service=embedding_service,
        )


async def _set_install_default(op_id: str, enabled: bool) -> None:
    async with get_sessionmaker()() as session, session.begin():
        await session.execute(
            update(EndpointDescriptor)
            .where(EndpointDescriptor.op_id == op_id, EndpointDescriptor.tenant_id.is_(None))
            .values(is_enabled=enabled)
        )


async def _call(tenant_id: UUID, op_id: str) -> Any:
    return await dispatch(
        operator=_operator(tenant_id),
        connector_id=_CONNECTOR_ID,
        op_id=op_id,
        target=None,
        params={},
    )


async def _found(tenant_id: UUID) -> set[str]:
    result = await search_operations(
        _operator(tenant_id), {"connector_id": _CONNECTOR_ID, "query": "widget op"}
    )
    return {hit["op_id"] for hit in result["hits"]}


async def _groups(tenant_id: UUID) -> dict[str, int]:
    result = await list_operation_groups(_operator(tenant_id), {"connector_id": _CONNECTOR_ID})
    return {group["group_key"]: group["enabled_op_count"] for group in result["groups"]}


async def _set(tenant_id: UUID, op_id: str, enabled: bool | None) -> Any:
    return await set_operation_setting(
        _operator(tenant_id),
        tenant_id=tenant_id,
        connector_id=_CONNECTOR_ID,
        op_id=op_id,
        enabled=enabled,
    )


async def _audit_rows() -> list[AuditLog]:
    async with get_sessionmaker()() as session:
        rows = await session.execute(
            select(AuditLog).where(AuditLog.path == OP_TENANT_OPERATION_SETTING)
        )
        return list(rows.scalars().all())


@pytest.mark.asyncio
async def test_tenant_turns_an_op_off_other_tenant_still_uses_it(
    embedding_service: AsyncMock,
) -> None:
    await _register(embedding_service)

    item = await _set(_TENANT_A, _LIST_OP, False)
    assert (item.default_enabled, item.tenant_enabled, item.enabled) == (True, False, False)

    refused = await _call(_TENANT_A, _LIST_OP)
    assert refused.status == "error"
    assert refused.extras["error_code"] == "unknown_op"
    allowed = await _call(_TENANT_B, _LIST_OP)
    assert allowed.status == "ok", allowed.error

    assert await _found(_TENANT_A) == {_COUNT_OP}
    assert await _found(_TENANT_B) == {_LIST_OP, _COUNT_OP}
    assert await _groups(_TENANT_A) == {_GROUP: 1}
    assert await _groups(_TENANT_B) == {_GROUP: 2}


@pytest.mark.asyncio
async def test_tenant_turns_on_an_op_that_is_off_by_default(
    embedding_service: AsyncMock,
) -> None:
    await _register(embedding_service)
    await _set_install_default(_COUNT_OP, False)

    await _set(_TENANT_A, _COUNT_OP, True)

    allowed = await _call(_TENANT_A, _COUNT_OP)
    assert allowed.status == "ok", allowed.error
    refused = await _call(_TENANT_B, _COUNT_OP)
    assert refused.status == "error"
    assert refused.extras["error_code"] == "unknown_op"
    assert await _found(_TENANT_A) == {_LIST_OP, _COUNT_OP}
    assert await _found(_TENANT_B) == {_LIST_OP}


@pytest.mark.asyncio
async def test_group_off_hides_the_group_for_that_tenant_only(
    embedding_service: AsyncMock,
) -> None:
    await _register(embedding_service)

    items = await set_group_setting(
        _operator(_TENANT_A),
        tenant_id=_TENANT_A,
        connector_id=_CONNECTOR_ID,
        group_key=_GROUP,
        enabled=False,
    )

    assert {item.op_id: item.enabled for item in items} == {_LIST_OP: False, _COUNT_OP: False}
    assert await _groups(_TENANT_A) == {}
    assert await _found(_TENANT_A) == set()
    found_in_group = await search_operations(
        _operator(_TENANT_A),
        {"connector_id": _CONNECTOR_ID, "query": "widget op", "group": _GROUP},
    )
    assert found_in_group["hits"] == []
    assert await _groups(_TENANT_B) == {_GROUP: 2}
    assert len(await _audit_rows()) == 1


@pytest.mark.asyncio
async def test_back_to_install_default_removes_the_setting(
    embedding_service: AsyncMock,
) -> None:
    await _register(embedding_service)
    await _set(_TENANT_A, _LIST_OP, False)

    item = await _set(_TENANT_A, _LIST_OP, None)

    assert (item.tenant_enabled, item.enabled) == (None, True)
    assert (await _call(_TENANT_A, _LIST_OP)).status == "ok"
    listed = await list_operation_settings(tenant_id=_TENANT_A, connector_id=_CONNECTOR_ID)
    assert listed.items == []


@pytest.mark.asyncio
async def test_start_and_update_keep_the_tenant_settings(
    embedding_service: AsyncMock,
) -> None:
    await _register(embedding_service)
    await _set(_TENANT_A, _LIST_OP, False)

    # A start registers every built-in op again.
    await _register(embedding_service)
    assert (await _call(_TENANT_A, _LIST_OP)).status == "error"

    # An update may delete and write the built-in rows again.
    async with get_sessionmaker()() as session, session.begin():
        await session.execute(
            delete(EndpointDescriptor).where(EndpointDescriptor.product == _PRODUCT)
        )
    await _register(embedding_service)

    refused = await _call(_TENANT_A, _LIST_OP)
    assert refused.extras["error_code"] == "unknown_op"
    assert (await _call(_TENANT_B, _LIST_OP)).status == "ok"
    listed = await list_operation_settings(tenant_id=_TENANT_A, connector_id=_CONNECTOR_ID)
    assert [(item.op_id, item.tenant_enabled) for item in listed.items] == [(_LIST_OP, False)]


@pytest.mark.asyncio
async def test_each_change_writes_one_audit_row(embedding_service: AsyncMock) -> None:
    await _register(embedding_service)

    await _set(_TENANT_A, _LIST_OP, False)
    await _set(_TENANT_A, _LIST_OP, False)  # no change, no row
    await _set(_TENANT_A, _LIST_OP, None)

    rows = await _audit_rows()
    assert len(rows) == 2
    payloads = sorted((row.payload["tenant_enabled"] is None, row.payload["op_id"]) for row in rows)
    assert payloads == [(False, _LIST_OP), (True, _LIST_OP)]
    assert all(row.payload["target_tenant_id"] == str(_TENANT_A) for row in rows)


async def _rows_that_ran() -> list[AuditLog]:
    async with get_sessionmaker()() as session:
        rows = await session.execute(
            select(AuditLog).where(
                AuditLog.path == OP_TENANT_OPERATION_SETTING,
                AuditLog.event_class == AuditEventClass.OPERATION_EXECUTION,
            )
        )
        return list(rows.scalars().all())


@pytest.mark.asyncio
async def test_op_switch_is_a_config_change(embedding_service: AsyncMock) -> None:
    """Off, on and back to the default are settings changes, not runs (#5864)."""
    await _register(embedding_service)

    await _set(_TENANT_A, _LIST_OP, False)
    await _set(_TENANT_A, _LIST_OP, True)
    await _set(_TENANT_A, _LIST_OP, None)

    rows = await _audit_rows()
    assert len(rows) == 3
    assert {row.event_class for row in rows} == {AuditEventClass.CONFIG_CHANGE}
    assert {row.payload["op_id"] for row in rows} == {_LIST_OP}
    assert await _rows_that_ran() == []


@pytest.mark.asyncio
async def test_group_switch_is_a_config_change(embedding_service: AsyncMock) -> None:
    """The one row of a group switch is a settings change too (#5864)."""
    await _register(embedding_service)

    for enabled in (False, None):
        await set_group_setting(
            _operator(_TENANT_A),
            tenant_id=_TENANT_A,
            connector_id=_CONNECTOR_ID,
            group_key=_GROUP,
            enabled=enabled,
        )

    rows = await _audit_rows()
    assert len(rows) == 2
    assert {row.event_class for row in rows} == {AuditEventClass.CONFIG_CHANGE}
    assert {row.payload["group_key"] for row in rows} == {_GROUP}
    assert await _rows_that_ran() == []


@pytest.mark.asyncio
async def test_tenant_with_its_own_copy_is_refused(embedding_service: AsyncMock) -> None:
    await _register(embedding_service)
    async with get_sessionmaker()() as session, session.begin():
        builtin = (
            await session.execute(
                select(EndpointDescriptor).where(EndpointDescriptor.op_id == _LIST_OP)
            )
        ).scalar_one()
        copy = EndpointDescriptor(
            tenant_id=_TENANT_A,
            product=_PRODUCT,
            version=_VERSION,
            impl_id=_IMPL_ID,
            op_id=_LIST_OP,
            source_kind="typed",
            handler_ref=builtin.handler_ref,
            parameter_schema={"type": "object"},
            is_enabled=True,
        )
        session.add(copy)

    with pytest.raises(TenantOwnsConnectorError):
        await _set(_TENANT_A, _LIST_OP, False)
    async with get_sessionmaker()() as session:
        assert (await session.execute(select(TenantOperationSetting))).first() is None


@pytest.mark.asyncio
async def test_review_payload_shows_default_and_tenant_setting(
    embedding_service: AsyncMock,
) -> None:
    await _register(embedding_service)
    await _set(_TENANT_A, _LIST_OP, False)

    payload_a = await ReviewService(_operator(_TENANT_A)).get_review_payload(
        _CONNECTOR_ID, _TENANT_A
    )
    payload_b = await ReviewService(_operator(_TENANT_B)).get_review_payload(
        _CONNECTOR_ID, _TENANT_B
    )

    ops_a = {op.op_id: (op.is_enabled, op.tenant_enabled) for op in payload_a.groups[0].ops}
    ops_b = {op.op_id: (op.is_enabled, op.tenant_enabled) for op in payload_b.groups[0].ops}
    assert ops_a == {_LIST_OP: (True, False), _COUNT_OP: (True, None)}
    assert ops_b == {_LIST_OP: (True, None), _COUNT_OP: (True, None)}


# ---------------------------------------------------------------------------
# The REST routes act on the connector that a call runs
# ---------------------------------------------------------------------------

_KEY = make_rsa_keypair("kid-tenant-settings-calls")


def _api(method: str, connector_id: str, path: str = "", body: dict[str, Any] | None = None) -> Any:
    """Call a REST route of the tenant settings over HTTP, as an Admin of ``_TENANT_A``."""
    app = FastAPI()
    app.add_middleware(AuditMiddleware)
    app.add_middleware(RequestContextMiddleware)
    app.include_router(tenant_settings_router)
    token = mint_token(_KEY, sub="api-admin", tenant_id=str(_TENANT_A), tenant_role="tenant_admin")
    clear_jwks_cache()
    with respx.mock as mock_router:
        mock_discovery_and_jwks(mock_router, public_jwks(_KEY))
        return TestClient(app).request(
            method,
            f"/api/v1/connectors/{connector_id}/tenant-settings{path}",
            headers={"Authorization": f"Bearer {token}"},
            json=body,
        )


async def _copy_of_the_list_op(triple: tuple[str, str, str], *, enabled: bool = True) -> None:
    """Store a built-in copy of ``_LIST_OP`` under *triple*, with the handler of the test."""
    product, version, impl_id = triple
    async with get_sessionmaker()() as session, session.begin():
        registered = (
            await session.execute(
                select(EndpointDescriptor).where(
                    EndpointDescriptor.op_id == _LIST_OP, EndpointDescriptor.impl_id == _IMPL_ID
                )
            )
        ).scalar_one()
        session.add(
            EndpointDescriptor(
                tenant_id=None,
                product=product,
                version=version,
                impl_id=impl_id,
                op_id=_LIST_OP,
                source_kind="typed",
                handler_ref=registered.handler_ref,
                parameter_schema={"type": "object"},
                is_enabled=enabled,
            )
        )


async def _call_of(connector_id: str, tenant_id: UUID = _TENANT_A) -> Any:
    return await dispatch(
        operator=_operator(tenant_id),
        connector_id=connector_id,
        op_id=_LIST_OP,
        target=None,
        params={},
    )


async def _stored_settings() -> set[tuple[str, str, bool]]:
    """Every stored tenant setting: ``(implementation, version, enabled)``."""
    async with get_sessionmaker()() as session:
        rows = await session.execute(
            select(
                TenantOperationSetting.impl_id,
                TenantOperationSetting.version,
                TenantOperationSetting.enabled,
            )
        )
        return set(rows.tuples().all())


@pytest.mark.asyncio
async def test_a_tenant_with_a_group_and_no_operation_of_its_own_turns_a_built_in_operation_off(
    embedding_service: AsyncMock,
) -> None:
    await _register(embedding_service)
    async with get_sessionmaker()() as session, session.begin():
        session.add(
            OperationGroup(
                tenant_id=_TENANT_A,
                product=_PRODUCT,
                version=_VERSION,
                impl_id=_IMPL_ID,
                group_key=_GROUP,
                name="Widgets",
                when_to_use="Widget operations.",
                review_status="enabled",
            )
        )

    # The tenant has no operation row of its own, so a call runs the built-in operation.
    before = await _call(_TENANT_A, _LIST_OP)
    off = _api("PUT", _CONNECTOR_ID, f"/operations/{_LIST_OP}", {"enabled": False})
    after = await _call(_TENANT_A, _LIST_OP)
    group_off = _api("PUT", _CONNECTOR_ID, f"/groups/{_GROUP}", {"enabled": False})
    after_group = await _call(_TENANT_A, _COUNT_OP)
    listed = _api("GET", _CONNECTOR_ID)

    assert before.status == "ok", before.error
    assert off.status_code == 200, off.text
    assert (after.status, after.extras["error_code"]) == ("error", "unknown_op")
    assert group_off.status_code == 200, group_off.text
    assert (after_group.status, after_group.extras["error_code"]) == ("error", "unknown_op")
    assert listed.status_code == 200, listed.text
    assert {item["op_id"]: item["enabled"] for item in listed.json()["items"]} == {
        _LIST_OP: False,
        _COUNT_OP: False,
    }
    assert (await _call(_TENANT_B, _LIST_OP)).status == "ok"


@pytest.mark.parametrize(
    "connector_id", ["acme-ops-2", "acme-rest-1.2", "acme-robot-ops-3.x", "acme-9.0.1"]
)
@pytest.mark.asyncio
async def test_a_rest_write_changes_the_operation_that_a_call_of_the_same_id_runs(
    embedding_service: AsyncMock, connector_id: str
) -> None:
    await _register(embedding_service)
    triple = parse_connector_id(connector_id)
    if connector_id != _CONNECTOR_ID:
        await _copy_of_the_list_op(triple)
    # The same operation on another connector of the product, which stays as it is.
    await _copy_of_the_list_op(("acme", "8", "acme-other"))

    off = _api("PUT", connector_id, f"/operations/{_LIST_OP}", {"enabled": False})
    call_after_off = await _call_of(connector_id)
    stored_after_off = await _stored_settings()
    on = _api("PUT", connector_id, f"/operations/{_LIST_OP}", {"enabled": True})
    call_after_on = await _call_of(connector_id)

    assert off.status_code == 200, off.text
    assert (call_after_off.status, call_after_off.extras["error_code"]) == ("error", "unknown_op")
    assert stored_after_off == {(triple[2], triple[1], False)}
    assert on.status_code == 200, on.text
    assert call_after_on.status == "ok", call_after_on.error
    assert await _stored_settings() == {(triple[2], triple[1], True)}
    assert (await _call_of("acme-other-8")).status == "ok"
    assert (await _call_of(connector_id, _TENANT_B)).status == "ok"


@pytest.mark.asyncio
async def test_a_rest_write_for_an_id_with_two_stored_readings_is_refused_and_names_both(
    embedding_service: AsyncMock,
) -> None:
    await _register(embedding_service)
    connector_id = "acme-robot-2026-04"
    # A call reads the id as implementation "acme-robot-2026", version "04".
    await _copy_of_the_list_op(("acme", "04", "acme-robot-2026"))
    # The review drawer reads it as implementation "acme-robot", version "2026-04".
    await _copy_of_the_list_op(("acme", "2026-04", "acme-robot"))

    one = _api("PUT", connector_id, f"/operations/{_LIST_OP}", {"enabled": False})
    group = _api("PUT", connector_id, f"/groups/{_GROUP}", {"enabled": False})
    listed = _api("GET", connector_id)
    call = await _call_of(connector_id)

    for refused in (one, group, listed):
        assert refused.status_code == 409, refused.text
        detail = refused.json()["detail"]
        assert detail["detail"] == "connector_id_ambiguous"
        for part in ("'acme-robot-2026'", "'04'", "'acme-robot'", "'2026-04'"):
            assert part in detail["message"]
    assert await _stored_settings() == set()
    assert await _audit_rows() == []
    # The operation that a call of the id runs is as it was.
    assert call.status == "ok", call.error


@pytest.mark.asyncio
async def test_a_rest_write_for_two_stored_connectors_with_one_id_text_is_refused(
    embedding_service: AsyncMock,
) -> None:
    await _register(embedding_service)
    connector_id = "acme-2-2026-04"
    # Two stored connectors: "acme-2" with version "2026-04", and "acme-2-2026"
    # with version "04". The id text of both is "acme-2-2026-04".
    await _copy_of_the_list_op(("acme", "2026-04", "acme-2"))
    await _copy_of_the_list_op(("acme", "04", "acme-2-2026"))

    one = _api("PUT", connector_id, f"/operations/{_LIST_OP}", {"enabled": False})
    group = _api("PUT", connector_id, f"/groups/{_GROUP}", {"enabled": False})
    listed = _api("GET", connector_id)
    call = await _call_of(connector_id)

    for refused in (one, group, listed):
        assert refused.status_code == 409, refused.text
        detail = refused.json()["detail"]
        assert detail["detail"] == "connector_id_ambiguous"
        for part in ("'acme-2'", "'2026-04'", "'acme-2-2026'", "'04'"):
            assert part in detail["message"]
    # Neither connector changed, and the call runs as it did.
    assert await _stored_settings() == set()
    assert await _audit_rows() == []
    assert call.status == "ok", call.error


#: Parts of a generated connector: names and versions with dashes, dots and digits.
#: The empty version is a connector with no version: its id is its name.
_NAMES = ("acme", "acme-2", "acme-2-2026", "acme.2")
_VERSIONS = ("04", "2026-04", "2026.04", "2-2026-04", "")


def id_text(connector: tuple[str, str]) -> str:
    """The id text of a stored connector ``(name, version)``."""
    name, version = connector
    return f"{name}-{version}" if version else name


def stored_triple(connector: tuple[str, str]) -> tuple[str, str, str]:
    """The ``(product, version, impl_id)`` a connector ``(name, version)`` is stored under.

    A connector with no version is stored under its name as the product,
    with no version and no implementation.
    """
    name, version = connector
    if not version:
        return name, "", ""
    return name.split("-", 1)[0], version, name


def connector_pairs() -> list[tuple[tuple[str, str], tuple[str, str]]]:
    """Every pair of generated connectors whose id texts are equal or differ by one sign."""

    def close(one: str, other: str) -> bool:
        return len(one) == len(other) and sum(a != b for a, b in zip(one, other, strict=True)) < 2

    connectors = list(itertools.product(_NAMES, _VERSIONS))
    return [
        (one, other)
        for one, other in itertools.combinations(connectors, 2)
        if close(id_text(one), id_text(other))
    ]


def expected_answer(
    connector_id: str, stored: tuple[tuple[str, str], ...]
) -> tuple[str, tuple[str, str, str] | None]:
    """What every reader of *connector_id* must answer, and the connector it then means.

    ``refused``: two or more of the *stored* connectors have this id text.
    ``this one``: one has it, and it is the connector a call of the id reads.
    ``not found``: any other case.
    """
    named = [connector for connector in stored if id_text(connector) == connector_id]
    if len(named) > 1:
        return "refused", None
    called = parse_connector_id(connector_id)
    if named and stored_triple(named[0]) == called:
        return "this one", called
    return "not found", None


def _pair_id(pair: tuple[tuple[str, str], tuple[str, str]]) -> str:
    return " + ".join(f"{name}@{version}" for name, version in pair)


@pytest.mark.parametrize("pair", connector_pairs(), ids=_pair_id)
@pytest.mark.asyncio
async def test_the_rest_routes_and_a_call_agree_on_every_generated_connector_id(
    embedding_service: AsyncMock, pair: tuple[tuple[str, str], tuple[str, str]]
) -> None:
    await _register(embedding_service)
    for connector in pair:
        await _copy_of_the_list_op(stored_triple(connector))

    for connector_id in dict.fromkeys(id_text(connector) for connector in pair):
        answer, called = expected_answer(connector_id, pair)
        before = await _call_of(connector_id)
        write = _api("PUT", connector_id, f"/operations/{_LIST_OP}", {"enabled": False})
        listed = _api("GET", connector_id)
        after = await _call_of(connector_id)
        stored = await _stored_settings()

        if answer == "this one":
            # The write changed the connector that the call runs, and only that one.
            assert called is not None
            assert (write.status_code, listed.status_code) == (200, 200), write.text
            assert [item["op_id"] for item in listed.json()["items"]] == [_LIST_OP]
            assert before.status == "ok", before.error
            assert (after.status, after.extras["error_code"]) == ("error", "unknown_op")
            assert stored == {(called[2], called[1], False)}
            back = _api("PUT", connector_id, f"/operations/{_LIST_OP}", {"enabled": None})
            assert back.status_code == 200, back.text
            continue
        code = 409 if answer == "refused" else 404
        assert (write.status_code, listed.status_code) == (code, code), (answer, write.text)
        if answer == "refused":
            for refused in (write, listed):
                detail = refused.json()["detail"]
                assert detail["detail"] == "connector_id_ambiguous"
                for name, version in pair:
                    assert repr(name) in detail["message"]
                    assert repr(version) in detail["message"]
        else:
            # A call of the id finds no connector either.
            assert before.status == "error"
        # Nothing is stored, and the call answers as it did.
        assert stored == set()
        assert (after.status, after.extras.get("error_code")) == (
            before.status,
            before.extras.get("error_code"),
        )
