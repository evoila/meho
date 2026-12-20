# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Confirm the imported operations of a connector that are in no group.

* :func:`waiting_ungrouped` gives one line for these operations while one of
  them has an empty stored fact, with the same counts as a group line.
* Ticking the line stores the suggestion of each of them, in the same step
  as the ticked groups; the list read then shows no empty facts in no
  group. There is no group mark: one audit row names who, the connector and
  how many operations. No stored risk level goes down.
* A line that changed since the page was built, an agent login, and a role
  below Admin store nothing.
* A new import that changes the parameters of one of them empties its facts.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, update

from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AuditLog, EndpointDescriptor, OperationGroup
from meho_backplane.operations.ingest._internals import ConnectorScope
from meho_backplane.operations.ingest.group_attributes import (
    STORED_ANSWERS,
    AttributesNotConfirmableError,
    ConfirmNeedsTenantAdminError,
)
from meho_backplane.operations.ingest.imported_groups import imported_counts
from meho_backplane.operations.ingest.openapi import parse_openapi
from meho_backplane.operations.ingest.register_ingested import register_ingested_operations
from meho_backplane.operations.ingest.service import ReviewService
from meho_backplane.operations.ingest.ungrouped_confirm import (
    OP_CONFIRM_UNGROUPED_ATTRIBUTES,
    UngroupedConfirmNeedsPersonError,
    WaitingUngrouped,
    ungrouped_operations,
    waiting_ungrouped,
)
from meho_backplane.policy.level import level_in_force
from meho_backplane.settings import get_settings

_PRODUCT = "nogroupfixture"
_VERSION = "1.0"
_IMPL_ID = "nogroupfixture-rest"
_CONNECTOR_ID = f"{_IMPL_ID}-{_VERSION}"
_TENANT = uuid.UUID("00000000-0000-0000-0000-000000007891")
_SCOPE = ConnectorScope(product=_PRODUCT, version=_VERSION, impl_id=_IMPL_ID, tenant_id=_TENANT)
_LEVELS = ["safe", "caution", "dangerous", "destructive"]
_GROUPED = "GET:/grouped"
_LIST = "GET:/things"
_ADD = "POST:/things"


def _spec(add_param: bool = False) -> str:
    params = (
        "      parameters:\n"
        "        - {name: dryRun, in: query, required: false, schema: {type: boolean}}\n"
        if add_param
        else ""
    )
    return (
        "openapi: 3.0.3\n"
        'info: {title: Things, version: "1.0"}\n'
        "paths:\n"
        "  /things:\n"
        "    get:\n"
        "      operationId: listThings\n"
        "      summary: List things\n"
        '      responses: {"200": {description: The things.}}\n'
        "    post:\n"
        "      operationId: addThing\n"
        "      summary: Add a thing\n"
        f"{params}"
        '      responses: {"201": {description: The new thing.}}\n'
    )


@pytest.fixture(autouse=True)
def _settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def embedding() -> AsyncMock:
    service = AsyncMock()
    service.encode_one.return_value = [0.25] * 384
    service.encode.side_effect = lambda texts: [[0.25] * 384 for _ in texts]
    service.dimension = 384
    return service


def _operator(
    *, role: TenantRole = TenantRole.TENANT_ADMIN, kind: PrincipalKind = PrincipalKind.USER
) -> Operator:
    return Operator(
        sub="person-7891",
        name="Confirming Admin",
        email=None,
        raw_jwt="<test-raw-jwt>",
        tenant_id=_TENANT,
        tenant_role=role,
        principal_kind=kind,
        platform_admin=False,
    )


async def _import(embedding: AsyncMock, spec: str) -> None:
    """Import *spec*; the import puts its operations in no group."""
    async with get_sessionmaker()() as session, session.begin():
        await register_ingested_operations(
            product=_PRODUCT,
            version=_VERSION,
            impl_id=_IMPL_ID,
            spec_source="things.yaml",
            operations=parse_openapi("things.yaml", content=spec),
            tenant_id=_TENANT,
            session=session,
            embedding_service=embedding,
            register_shim=False,
            operator=_operator(),
        )


async def _seed(embedding: AsyncMock) -> None:
    """One group with one imported read, and two imported operations in no group."""
    async with get_sessionmaker()() as session, session.begin():
        group = OperationGroup(
            id=uuid.uuid4(),
            tenant_id=_TENANT,
            product=_PRODUCT,
            version=_VERSION,
            impl_id=_IMPL_ID,
            group_key="grouped",
            name="Grouped",
            when_to_use="Use for the grouped read.",
            review_status="staged",
        )
        session.add(group)
        session.add(
            EndpointDescriptor(
                tenant_id=_TENANT,
                product=_PRODUCT,
                version=_VERSION,
                impl_id=_IMPL_ID,
                op_id=_GROUPED,
                source_kind="ingested",
                method="GET",
                path="/grouped",
                summary="Grouped read",
                group_id=group.id,
                tags=["test"],
                parameter_schema={"type": "object"},
                safety_level="safe",
                requires_approval=False,
                is_enabled=True,
                deletes_at_import=False,
            )
        )
    await _import(embedding, _spec())
    async with get_sessionmaker()() as session, session.begin():
        await session.execute(
            update(EndpointDescriptor)
            .where(EndpointDescriptor.op_id == _LIST)
            .values(is_enabled=True, safety_level="caution")
        )


async def _line() -> WaitingUngrouped | None:
    async with get_sessionmaker()() as session:
        return await waiting_ungrouped(session, _SCOPE)


async def _rows() -> dict[str, EndpointDescriptor]:
    async with get_sessionmaker()() as session:
        found = await session.execute(
            select(EndpointDescriptor).where(EndpointDescriptor.product == _PRODUCT)
        )
        return {row.op_id: row for row in found.scalars()}


async def _audit_rows() -> list[AuditLog]:
    async with get_sessionmaker()() as session:
        found = await session.execute(
            select(AuditLog).where(AuditLog.path == OP_CONFIRM_UNGROUPED_ATTRIBUTES)
        )
        return list(found.scalars())


async def _confirm_line(
    check: str, *, operator: Operator | None = None, groups: dict[str, str] | None = None
) -> tuple[dict[str, int], int]:
    confirmed = await ReviewService(operator or _operator()).confirm_groups_as_suggested(
        _CONNECTOR_ID, groups or {}, tenant_id=_TENANT, ungrouped_check=check
    )
    return confirmed.groups, confirmed.ungrouped


@pytest.mark.asyncio
async def test_the_line_counts_the_operations_in_no_group(embedding: AsyncMock) -> None:
    await _seed(embedding)

    line = await _line()

    assert line is not None
    assert (line.imported_op_count, line.enabled_op_count, line.undeclared_op_count) == (2, 1, 2)
    assert (line.stores.read, line.stores.change, line.stores.deletes) == (1, 1, 0)
    assert line.confirmable
    async with get_sessionmaker()() as session:
        operations = await ungrouped_operations(session, _SCOPE)
    assert [(op.op_id, op.is_enabled, op.undeclared) for op in operations] == [
        (_LIST, True, True),
        (_ADD, False, True),
    ]
    assert [op.suggested.effect for op in operations] == ["read", "change"]


@pytest.mark.asyncio
async def test_ticking_the_line_stores_the_facts_and_the_list_read_shows_none_empty(
    embedding: AsyncMock,
) -> None:
    await _seed(embedding)
    line = await _line()
    assert line is not None

    groups, ungrouped = await _confirm_line(line.check)

    assert (groups, ungrouped) == ({}, 2)
    rows = await _rows()
    assert (rows[_LIST].effect, rows[_LIST].deletes) == ("read", False)
    assert (rows[_ADD].effect, rows[_ADD].deletes) == ("change", False)
    assert rows[_GROUPED].effect is None
    assert level_in_force(rows[_LIST], high_risk=False).level == "caution"
    for row in rows.values():
        level = level_in_force(row, high_risk=False).level
        assert _LEVELS.index(level) >= _LEVELS.index(row.safety_level), row.op_id
    assert await _line() is None
    async with get_sessionmaker()() as session:
        counts = await imported_counts(session, tenant_id=_TENANT, connector_id=_CONNECTOR_ID)
    [connector] = counts.connectors
    assert connector.ungrouped_imported_op_count == 2
    assert connector.ungrouped_undeclared_op_count == 0


@pytest.mark.asyncio
async def test_one_audit_row_names_who_the_connector_and_how_many(embedding: AsyncMock) -> None:
    await _seed(embedding)
    line = await _line()
    assert line is not None

    await _confirm_line(line.check)

    [audit] = await _audit_rows()
    assert audit.operator_sub == "person-7891"
    assert audit.occurred_at is not None
    assert audit.payload["connector_id"] == _CONNECTOR_ID
    assert audit.payload["operations_confirmed"] == 2
    assert audit.payload["as_suggested"] is True
    assert audit.payload["bulk"] is True


@pytest.mark.asyncio
async def test_a_group_and_the_line_are_stored_in_one_step(embedding: AsyncMock) -> None:
    from meho_backplane.operations.ingest.bulk_confirm import waiting_groups

    await _seed(embedding)
    line = await _line()
    assert line is not None
    async with get_sessionmaker()() as session:
        [group] = await waiting_groups(session, _SCOPE)

    groups, ungrouped = await _confirm_line(line.check, groups={"grouped": group.check})

    assert (groups, ungrouped) == ({"grouped": 1}, 2)
    assert {row.effect for row in (await _rows()).values()} == {"read", "change"}


@pytest.mark.asyncio
async def test_a_stale_line_stores_nothing_for_any_line(embedding: AsyncMock) -> None:
    from meho_backplane.operations.ingest.bulk_confirm import waiting_groups

    await _seed(embedding)
    async with get_sessionmaker()() as session:
        [group] = await waiting_groups(session, _SCOPE)
    line = await _line()
    assert line is not None
    async with get_sessionmaker()() as session, session.begin():
        await session.execute(
            update(EndpointDescriptor)
            .where(EndpointDescriptor.op_id == _ADD)
            .values(is_enabled=True)
        )

    with pytest.raises(AttributesNotConfirmableError, match="operations in no group changed"):
        await _confirm_line(line.check, groups={"grouped": group.check})

    assert {row.effect for row in (await _rows()).values()} == {None}
    assert await _audit_rows() == []


@pytest.mark.asyncio
async def test_an_agent_login_is_refused(embedding: AsyncMock) -> None:
    await _seed(embedding)
    line = await _line()
    assert line is not None

    with pytest.raises(UngroupedConfirmNeedsPersonError, match="the operations in no group"):
        await _confirm_line(line.check, operator=_operator(kind=PrincipalKind.AGENT))

    assert {row.effect for row in (await _rows()).values()} == {None}


@pytest.mark.asyncio
async def test_an_operator_of_the_tenant_is_refused(embedding: AsyncMock) -> None:
    await _seed(embedding)
    line = await _line()
    assert line is not None

    with pytest.raises(ConfirmNeedsTenantAdminError):
        await _confirm_line(line.check, operator=_operator(role=TenantRole.OPERATOR))

    assert {row.effect for row in (await _rows()).values()} == {None}


@pytest.mark.asyncio
async def test_nothing_ticked_is_refused() -> None:
    with pytest.raises(AttributesNotConfirmableError, match="tick at least one line"):
        await ReviewService(_operator()).confirm_groups_as_suggested(
            _CONNECTOR_ID, {}, tenant_id=_TENANT
        )


@pytest.mark.asyncio
async def test_an_unknown_delete_answer_has_no_tick_box_and_is_refused(
    embedding: AsyncMock,
) -> None:
    await _seed(embedding)
    async with get_sessionmaker()() as session, session.begin():
        await session.execute(
            update(EndpointDescriptor)
            .where(EndpointDescriptor.op_id == _ADD)
            .values(deletes_at_import=None)
        )
    line = await _line()
    assert line is not None
    assert line.unknown_deletes == (_ADD,)
    assert line.why_not_confirmable == (
        "Needs a new import of the API file: MEHO does not know whether 1 operation delete."
    )

    with pytest.raises(AttributesNotConfirmableError, match=r"POST:/things\. Import the API"):
        await _confirm_line(line.check)

    assert {row.effect for row in (await _rows()).values()} == {None}


@pytest.mark.asyncio
async def test_a_new_import_that_changes_one_of_them_empties_its_facts(
    embedding: AsyncMock,
) -> None:
    await _seed(embedding)
    line = await _line()
    assert line is not None
    await _confirm_line(line.check)

    await _import(embedding, _spec(add_param=True))

    rows = await _rows()
    assert rows[_ADD].group_id is None
    assert rows[_ADD].effect is None
    assert rows[_LIST].effect == "read"
    line = await _line()
    assert line is not None
    assert line.undeclared_op_count == 1


@pytest.mark.asyncio
async def test_operations_of_another_tenant_are_not_counted_or_stored(
    embedding: AsyncMock,
) -> None:
    await _seed(embedding)
    other = uuid.UUID("00000000-0000-0000-0000-000000007892")
    async with get_sessionmaker()() as session, session.begin():
        session.add(
            EndpointDescriptor(
                tenant_id=other,
                product=_PRODUCT,
                version=_VERSION,
                impl_id=_IMPL_ID,
                op_id=_LIST,
                source_kind="ingested",
                method="GET",
                path="/things",
                summary="Other tenant",
                group_id=None,
                tags=["test"],
                parameter_schema={"type": "object"},
                safety_level="safe",
                requires_approval=False,
                is_enabled=True,
                deletes_at_import=False,
            )
        )
    line = await _line()
    assert line is not None
    assert line.imported_op_count == 2

    await _confirm_line(line.check)

    async with get_sessionmaker()() as session:
        effect = await session.scalar(
            select(EndpointDescriptor.effect).where(EndpointDescriptor.tenant_id == other)
        )
    assert effect is None


@pytest.mark.asyncio
async def test_a_connector_with_no_group_row_is_confirmed(embedding: AsyncMock) -> None:
    await _import(embedding, _spec())
    async with get_sessionmaker()() as session:
        assert list((await session.execute(select(OperationGroup))).scalars()) == []
    line = await _line()
    assert line is not None

    groups, ungrouped = await _confirm_line(line.check)

    assert (groups, ungrouped) == ({}, 2)
    rows = await _rows()
    assert (rows[_LIST].effect, rows[_ADD].effect) == ("read", "change")
    async with get_sessionmaker()() as session:
        counts = await imported_counts(session, tenant_id=_TENANT, connector_id=_CONNECTOR_ID)
    [connector] = counts.connectors
    assert connector.ungrouped_undeclared_op_count == 0


@pytest.mark.asyncio
async def test_an_old_page_after_a_parameter_change_stores_nothing(embedding: AsyncMock) -> None:
    await _seed(embedding)
    old = await _line()
    assert old is not None

    await _import(embedding, _spec(add_param=True))

    rows = await _rows()
    assert {row.effect for row in rows.values()} == {None}
    with pytest.raises(AttributesNotConfirmableError, match="changed since this page was built"):
        await _confirm_line(old.check)

    assert {row.effect for row in (await _rows()).values()} == {None}
    assert await _audit_rows() == []
    new = await _line()
    assert new is not None
    assert new.check != old.check


@pytest.mark.asyncio
async def test_an_operation_with_stored_facts_keeps_them(embedding: AsyncMock) -> None:
    await _seed(embedding)
    kept = dict.fromkeys(STORED_ANSWERS, False) | {"effect": "change"}
    async with get_sessionmaker()() as session, session.begin():
        await session.execute(
            update(EndpointDescriptor).where(EndpointDescriptor.op_id == _LIST).values(kept)
        )
    line = await _line()
    assert line is not None
    assert (line.imported_op_count, line.undeclared_op_count, line.kept_op_count) == (2, 1, 1)
    assert (line.stores.read, line.stores.change) == (0, 1)

    groups, ungrouped = await _confirm_line(line.check)

    assert (groups, ungrouped) == ({}, 1)
    rows = await _rows()
    assert {name: getattr(rows[_LIST], name) for name in STORED_ANSWERS} == kept
    assert rows[_ADD].effect == "change"
    [audit] = await _audit_rows()
    assert audit.payload["operations_confirmed"] == 1
