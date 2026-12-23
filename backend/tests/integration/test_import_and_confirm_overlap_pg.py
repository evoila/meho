# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Real-Postgres check: an import and a confirmation of one group at the same moment.

Each test opens two sessions. One runs an import step, the other confirms
the group. The confirmation holds its locks until the test commits it, so
the import step waits for it on purpose. Both requests must finish without a
database error, and the import must see the confirmation it waited for:

* the import and the confirmation take their locks in the same order (the
  group first, then its operations), so they never block each other;
* the import reads the group's mark and the stored answers under the lock
  of the group, so its audit row names the right person and value before;
* reading who confirmed a group and clearing that mark is one step;
* the grouping step reads the mark under the same lock before it gives the
  group the pack's mark;
* the step that puts an operation into a group locks the groups first, so
  it waits for an import that holds them;
* the console step that confirms many groups locks their operations before
  it checks them, so an edit of an operation that comes in during the step
  waits, and then sees the confirmed group;
* the console step that confirms the operations in no group takes the lock
  of the connector that the import takes, also when the connector has no
  group, so the import reads the facts that step stored, also when its
  session already holds the operation.
"""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AuditLog, EndpointDescriptor, OperationGroup
from meho_backplane.operations.ingest import bulk_confirm as bulk_confirm_module
from meho_backplane.operations.ingest import register_ingested as register_ingested_module
from meho_backplane.operations.ingest._internals import ConnectorScope
from meho_backplane.operations.ingest._llm_grouping_internals import (
    ASSIGN_OPS_SYSTEM_PROMPT,
    PROPOSE_GROUPS_SYSTEM_PROMPT,
)
from meho_backplane.operations.ingest._upsert import build_upsert_context, upsert_one_operation
from meho_backplane.operations.ingest.bulk_confirm import (
    confirm_groups_as_suggested,
    waiting_groups,
)
from meho_backplane.operations.ingest.declared_attributes import (
    AttributesOverlayEntry,
    DeclaredAttributes,
)
from meho_backplane.operations.ingest.group_attributes import (
    OP_IMPORT_CHANGED_CONFIRMED_ANSWERS,
    ImportNeedsOperatorError,
    confirm_group,
    lock_connector_groups,
    refresh_group_marks,
    unconfirm_group,
)
from meho_backplane.operations.ingest.llm_groups import run_llm_grouping
from meho_backplane.operations.ingest.openapi import parse_openapi
from meho_backplane.operations.ingest.register_ingested import register_ingested_operations
from meho_backplane.operations.ingest.schemas import EndpointDescriptorProto
from meho_backplane.operations.ingest.ungrouped_confirm import (
    confirm_ungrouped_as_suggested,
    ungrouped_operations,
    waiting_ungrouped,
)

from .conftest import pg_engine  # noqa: F401 — pytest-discovered fixture

_VERSION = "1.0"
_IMPL_ID = "example-rest"
_SOURCE = "items.yaml"
_LIST = "GET:/items"
_ADD = "POST:/items"
_TENANT = uuid.UUID("11111111-1111-1111-1111-111111111111")


def _docker_socket_present() -> bool:
    return Path("/var/run/docker.sock").exists() or os.environ.get("DOCKER_HOST") is not None


pytestmark = pytest.mark.skipif(
    not _docker_socket_present(),
    reason="Docker socket unavailable in this sandbox; runs in CI where Postgres is provisioned.",
)


def _spec(*, list_filter: bool) -> str:
    """A small API. *list_filter* adds a query parameter, so the list operation changed."""
    params = (
        "      parameters:\n"
        "        - {name: filter, in: query, required: false, schema: {type: string}}\n"
        if list_filter
        else ""
    )
    return (
        "openapi: 3.0.3\n"
        'info: {title: Items, version: "1.0"}\n'
        "paths:\n"
        "  /items:\n"
        "    get:\n"
        "      operationId: listItems\n"
        "      summary: List items\n"
        f"{params}"
        '      responses: {"200": {description: The items.}}\n'
        "    post:\n"
        "      operationId: addItem\n"
        "      summary: Add an item\n"
        '      responses: {"201": {description: The new item.}}\n'
    )


def _operations(*, list_filter: bool) -> list[EndpointDescriptorProto]:
    return parse_openapi(_SOURCE, spec_source=_SOURCE, content=_spec(list_filter=list_filter))


def _embedding() -> AsyncMock:
    service = AsyncMock()
    service.encode_one.return_value = [0.25] * 384
    service.encode.side_effect = lambda texts: [[0.25] * 384 for _ in texts]
    service.dimension = 384
    return service


def _operator() -> Operator:
    return Operator(
        sub="importer",
        name="Importer",
        email=None,
        raw_jwt="<test-raw-jwt>",
        tenant_id=_TENANT,
        tenant_role=TenantRole.TENANT_ADMIN,
    )


def _answers(*, deletes: bool) -> dict[str, DeclaredAttributes]:
    return {
        op_id: DeclaredAttributes.model_validate(
            {
                "effect": "change",
                "credential": None,
                "changes_rights": False,
                "caller_address": False,
                "cannot_be_undone": False,
                "runs_caller_code": False,
                "turns_off_safeguard": False,
                "interrupts_service": False,
                "deletes": deletes,
            }
        )
        for op_id in (_LIST, _ADD)
    }


async def _seed(product: str, *, confirmed_by: str | None) -> uuid.UUID:
    """Import the API, put both operations into one group, and confirm it.

    The confirmation stores ``deletes=False``. With *confirmed_by* ``None``
    the mark is cleared again, so the answers are stored but nobody holds
    the group.
    """
    await register_ingested_operations(
        product=product,
        version=_VERSION,
        impl_id=_IMPL_ID,
        spec_source=_SOURCE,
        operations=_operations(list_filter=False),
        embedding_service=_embedding(),
        register_shim=False,
    )
    group_id = uuid.uuid4()
    async with get_sessionmaker()() as session:
        session.add(
            OperationGroup(
                id=group_id,
                tenant_id=None,
                product=product,
                version=_VERSION,
                impl_id=_IMPL_ID,
                group_key="items",
                name="Items",
                when_to_use="Use for items.",
                review_status="staged",
            )
        )
        await session.flush()
        await session.execute(
            update(EndpointDescriptor)
            .where(EndpointDescriptor.product == product)
            .values(group_id=group_id)
        )
        group = await session.get_one(OperationGroup, group_id)
        await confirm_group(
            session,
            group,
            confirmed_by=confirmed_by or "seed",
            now=datetime(2026, 1, 1, tzinfo=UTC),
            answers=_answers(deletes=False),
        )
        if confirmed_by is None:
            await unconfirm_group(session, group_id)
        await session.commit()
    return group_id


async def _confirm_as(session: AsyncSession, group_id: uuid.UUID, person: str) -> None:
    """A second person confirms the group with ``deletes=True``. The caller commits."""
    group = await session.get_one(OperationGroup, group_id)
    await confirm_group(
        session,
        group,
        confirmed_by=person,
        now=datetime(2026, 1, 2, tzinfo=UTC),
        answers=_answers(deletes=True),
    )


async def _wait_until_a_request_waits_for_a_lock() -> None:
    async with get_sessionmaker()() as probe:
        for _ in range(200):
            waiting = await probe.scalar(
                text(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE wait_event_type = 'Lock' AND datname = current_database()"
                )
            )
            # pg_stat_activity is read once per transaction: end it to see new waits.
            await probe.rollback()
            if waiting:
                return
            await asyncio.sleep(0.05)
    raise AssertionError("no request waits for a lock")


async def _in_session(work: Callable[[AsyncSession], Awaitable[Any]]) -> Any:
    async with get_sessionmaker()() as session:
        found = await work(session)
        await session.commit()
        return found


async def _upsert(session: AsyncSession, product: str, proto: EndpointDescriptorProto) -> None:
    ctx = build_upsert_context(
        tenant_id=None,
        product=product,
        version=_VERSION,
        impl_id=_IMPL_ID,
        spec_source=_SOURCE,
        proto=proto,
        now=datetime.now(UTC),
    )
    await upsert_one_operation(session, ctx, embedding_service=_embedding())


async def _group(product: str) -> OperationGroup:
    async with get_sessionmaker()() as session:
        found = await session.execute(
            select(OperationGroup).where(OperationGroup.product == product)
        )
        group: OperationGroup = found.scalar_one()
        return group


async def _import_audit_rows() -> list[AuditLog]:
    async with get_sessionmaker()() as session:
        found = await session.execute(
            select(AuditLog).where(AuditLog.path == OP_IMPORT_CHANGED_CONFIRMED_ANSWERS)
        )
        return list(found.scalars())


async def test_import_then_confirmation_both_finish(
    pg_engine: None,  # noqa: F811 — fixture
) -> None:
    """The import wrote one operation; the confirmation starts; the import writes the next."""
    product = f"example-{uuid.uuid4().hex[:8]}"
    group_id = await _seed(product, confirmed_by="person-a")
    unchanged_list, unchanged_add = _operations(list_filter=False)
    changed_add = unchanged_add.model_copy(
        update={"parameter_schema": {"type": "object", "properties": {"q": {"type": "string"}}}}
    )

    async with get_sessionmaker()() as importer:
        await _upsert(importer, product, unchanged_list)
        confirmation = asyncio.create_task(
            _in_session(lambda session: _confirm_as(session, group_id, "person-b"))
        )
        try:
            await _wait_until_a_request_waits_for_a_lock()
            await _upsert(importer, product, changed_add)
            await importer.commit()
        finally:
            await confirmation

    group = await _group(product)
    assert group.attributes_confirmed_by == "person-b"


async def test_confirmation_then_import_both_finish(
    pg_engine: None,  # noqa: F811 — fixture
) -> None:
    """The confirmation holds the group; the import waits for it and then finishes."""
    product = f"example-{uuid.uuid4().hex[:8]}"
    group_id = await _seed(product, confirmed_by="person-a")
    unchanged_list, unchanged_add = _operations(list_filter=False)
    changed_add = unchanged_add.model_copy(
        update={"parameter_schema": {"type": "object", "properties": {"q": {"type": "string"}}}}
    )

    async def run_import(session: AsyncSession) -> None:
        await _upsert(session, product, unchanged_list)
        await _upsert(session, product, changed_add)

    async with get_sessionmaker()() as confirmer:
        await _confirm_as(confirmer, group_id, "person-b")
        importing = asyncio.create_task(_in_session(run_import))
        try:
            await _wait_until_a_request_waits_for_a_lock()
            await confirmer.commit()
        finally:
            await importing

    group = await _group(product)
    assert group.attributes_confirmed_by is None
    assert group.attributes_confirmed_at is None


async def test_import_audit_names_the_confirmation_it_waited_for(
    pg_engine: None,  # noqa: F811 — fixture
) -> None:
    """The import clears the mark of person-b and names person-b's value before."""
    product = f"example-{uuid.uuid4().hex[:8]}"
    group_id = await _seed(product, confirmed_by="person-a")

    async def run_import(session: AsyncSession) -> None:
        await register_ingested_operations(
            product=product,
            version=_VERSION,
            impl_id=_IMPL_ID,
            spec_source=_SOURCE,
            operations=_operations(list_filter=True),
            session=session,
            embedding_service=_embedding(),
            register_shim=False,
            operator=_operator(),
        )

    async with get_sessionmaker()() as confirmer:
        await _confirm_as(confirmer, group_id, "person-b")
        importing = asyncio.create_task(_in_session(run_import))
        try:
            await _wait_until_a_request_waits_for_a_lock()
            await confirmer.commit()
        finally:
            await importing

    group = await _group(product)
    assert group.attributes_confirmed_by is None
    [audit] = await _import_audit_rows()
    assert audit.payload["cleared_confirmed_by"] == "person-b"
    deletes = [
        change
        for change in audit.payload["changes"]
        if change["op_id"] == _LIST and change["fact"] == "deletes"
    ]
    assert deletes == [
        {"op_id": _LIST, "fact": "deletes", "value_before": True, "value_after": None}
    ]


async def test_unconfirm_returns_the_mark_it_cleared(
    pg_engine: None,  # noqa: F811 — fixture
) -> None:
    """Reading who confirmed the group and clearing that mark is one step."""
    product = f"example-{uuid.uuid4().hex[:8]}"
    group_id = await _seed(product, confirmed_by="person-a")

    async with get_sessionmaker()() as confirmer:
        await _confirm_as(confirmer, group_id, "person-b")
        clearing = asyncio.create_task(
            _in_session(lambda session: unconfirm_group(session, group_id))
        )
        try:
            await _wait_until_a_request_waits_for_a_lock()
            await confirmer.commit()
        finally:
            cleared = await clearing

    assert cleared == "person-b"
    assert (await _group(product)).attributes_confirmed_by is None


async def test_grouping_step_writes_the_audit_row_of_a_confirmation_it_waited_for(
    pg_engine: None,  # noqa: F811 — fixture
) -> None:
    """The pack's mark replaces person-b's mark, and the audit row names person-b."""
    product = f"example-{uuid.uuid4().hex[:8]}"
    group_id = await _seed(product, confirmed_by=None)

    async def refresh(session: AsyncSession) -> None:
        await refresh_group_marks(
            session,
            product=product,
            version=_VERSION,
            impl_id=_IMPL_ID,
            tenant_id=None,
            overlay={
                (method, "/items"): AttributesOverlayEntry(
                    method=method, path="/items", **_answers(deletes=True)[op_id].model_dump()
                )
                for method, op_id in (("GET", _LIST), ("POST", _ADD))
            },
            joined_op_ids=(),
            connector_id=f"{_IMPL_ID}-{_VERSION}",
            operator_sub="importer",
            operator_tenant_id=_TENANT,
            now=datetime(2026, 1, 3, tzinfo=UTC),
        )

    async with get_sessionmaker()() as confirmer:
        await _confirm_as(confirmer, group_id, "person-b")
        refreshing = asyncio.create_task(_in_session(refresh))
        try:
            await _wait_until_a_request_waits_for_a_lock()
            await confirmer.commit()
        finally:
            await refreshing

    assert (await _group(product)).attributes_confirmed_by == f"pack:{product}/{_VERSION}"
    [audit] = await _import_audit_rows()
    assert audit.payload["cleared_confirmed_by"] == "person-b"


def _one_operation_spec(path: str, operation_id: str) -> str:
    return (
        "openapi: 3.0.3\n"
        'info: {title: Items, version: "1.0"}\n'
        "paths:\n"
        f"  {path}:\n"
        "    get:\n"
        f"      operationId: {operation_id}\n"
        "      summary: List them\n"
        '      responses: {"200": {description: The list.}}\n'
    )


_SPEC_FILES = {
    "items.yaml": _one_operation_spec("/items", "listItems"),
    "things.yaml": _one_operation_spec("/things", "listThings"),
}
_SPEC_OPERATIONS = {"items.yaml": "GET:/items", "things.yaml": "GET:/things"}


async def _seed_two_spec_files(product: str) -> None:
    """Import each spec file, put its one operation into its own group, and confirm it."""
    for source, content in _SPEC_FILES.items():
        await register_ingested_operations(
            product=product,
            version=_VERSION,
            impl_id=_IMPL_ID,
            spec_source=source,
            operations=parse_openapi(source, spec_source=source, content=content),
            embedding_service=_embedding(),
            register_shim=False,
        )
    async with get_sessionmaker()() as session:
        for source in _SPEC_FILES:
            group = OperationGroup(
                id=uuid.uuid4(),
                tenant_id=None,
                product=product,
                version=_VERSION,
                impl_id=_IMPL_ID,
                group_key=source.removesuffix(".yaml"),
                name=source,
                when_to_use="Use for this list.",
                review_status="staged",
            )
            session.add(group)
            await session.flush()
            op_id = _SPEC_OPERATIONS[source]
            await session.execute(
                update(EndpointDescriptor)
                .where(EndpointDescriptor.product == product, EndpointDescriptor.op_id == op_id)
                .values(group_id=group.id)
            )
            await confirm_group(
                session,
                group,
                confirmed_by=f"person-{group.group_key}",
                now=datetime(2026, 1, 1, tzinfo=UTC),
                answers={op_id: _answers(deletes=False)[_LIST]},
            )
        await session.commit()


async def test_two_imports_of_two_spec_files_both_finish(
    pg_engine: None,  # noqa: F811 — fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two imports of one connector, one per spec file, run at the same moment.

    Each import is held at the step that clears marks until the other import
    is there too, or until the other import waits for a lock. Both imports
    finish, and the mark of each group stays.
    """
    product = f"example-{uuid.uuid4().hex[:8]}"
    await _seed_two_spec_files(product)
    arrived: list[str] = []
    clear_marks = register_ingested_module.clear_marks_of_changed_answers

    async def held_clear_marks(*args: Any, **kwargs: Any) -> None:
        arrived.append("import")
        async with get_sessionmaker()() as probe:
            for _ in range(200):
                waiting = await probe.scalar(
                    text(
                        "SELECT count(*) FROM pg_stat_activity "
                        "WHERE wait_event_type = 'Lock' AND datname = current_database()"
                    )
                )
                await probe.rollback()
                if len(arrived) == 2 or waiting:
                    break
                await asyncio.sleep(0.05)
        await clear_marks(*args, **kwargs)

    monkeypatch.setattr(
        register_ingested_module, "clear_marks_of_changed_answers", held_clear_marks
    )

    async def run_import(source: str) -> None:
        await register_ingested_operations(
            product=product,
            version=_VERSION,
            impl_id=_IMPL_ID,
            spec_source=source,
            operations=parse_openapi(source, spec_source=source, content=_SPEC_FILES[source]),
            embedding_service=_embedding(),
            register_shim=False,
            operator=_operator(),
        )

    await asyncio.gather(*(run_import(source) for source in _SPEC_FILES))

    async with get_sessionmaker()() as session:
        found = await session.execute(
            select(OperationGroup.group_key, OperationGroup.attributes_confirmed_by).where(
                OperationGroup.product == product
            )
        )
        marks = dict(found.tuples().all())
    assert marks == {"items": "person-items", "things": "person-things"}
    assert await _import_audit_rows() == []


class _StubLlm:
    """Puts every operation it is asked about into the group ``items``."""

    async def generate_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        max_output_tokens: int,
    ) -> str:
        return json.dumps({_ADD: "items"})


async def test_import_and_grouping_step_both_finish(
    pg_engine: None,  # noqa: F811 — fixture
) -> None:
    """The import holds the group locks; the grouping step puts its operation into the group.

    The grouping step waits for the import before it writes, so the import
    can still write that operation, and both finish.
    """
    product = f"example-{uuid.uuid4().hex[:8]}"
    group_id = await _seed(product, confirmed_by="person-a")
    async with get_sessionmaker()() as session:
        await session.execute(
            update(EndpointDescriptor)
            .where(EndpointDescriptor.product == product, EndpointDescriptor.op_id == _ADD)
            .values(group_id=None)
        )
        await session.commit()
    _, unchanged_add = _operations(list_filter=False)
    changed_add = unchanged_add.model_copy(
        update={"parameter_schema": {"type": "object", "properties": {"q": {"type": "string"}}}}
    )

    async with get_sessionmaker()() as importer:
        await lock_connector_groups(
            importer, product=product, version=_VERSION, impl_id=_IMPL_ID, tenant_id=None
        )
        grouping = asyncio.create_task(
            run_llm_grouping(
                llm_client=_StubLlm(),
                operator_sub="importer",
                operator_tenant_id=_TENANT,
                product=product,
                version=_VERSION,
                impl_id=_IMPL_ID,
            )
        )
        try:
            await _wait_until_a_request_waits_for_a_lock()
            await _upsert(importer, product, changed_add)
            await importer.commit()
        finally:
            result = await grouping

    assert result.operations_assigned == 1
    async with get_sessionmaker()() as session:
        added = await session.scalar(
            select(EndpointDescriptor).where(
                EndpointDescriptor.product == product, EndpointDescriptor.op_id == _ADD
            )
        )
    assert added is not None
    assert added.group_id == group_id
    assert added.parameter_schema == changed_add.parameter_schema


class _BlockingStubLlm:
    """Puts the operation into no group, then blocks in the extra round's model call."""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def generate_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        max_output_tokens: int,
    ) -> str:
        if system_prompt == ASSIGN_OPS_SYSTEM_PROMPT:
            return json.dumps({_ADD: "none"})
        assert system_prompt == PROPOSE_GROUPS_SYSTEM_PROMPT
        self.started.set()
        await self.release.wait()
        return "[]"


async def test_confirmation_does_not_wait_for_the_grouping_model(
    pg_engine: None,  # noqa: F811 — fixture
) -> None:
    """While the grouping step waits for the model, a person can confirm a group.

    The grouping step holds no group lock during its model calls, so the
    confirmation finishes before the model answers.
    """
    product = f"example-{uuid.uuid4().hex[:8]}"
    group_id = await _seed(product, confirmed_by="person-a")
    async with get_sessionmaker()() as session:
        await session.execute(
            update(EndpointDescriptor)
            .where(EndpointDescriptor.product == product, EndpointDescriptor.op_id == _ADD)
            .values(group_id=None)
        )
        await session.commit()

    llm = _BlockingStubLlm()
    grouping = asyncio.create_task(
        run_llm_grouping(
            llm_client=llm,
            operator_sub="importer",
            operator_tenant_id=_TENANT,
            product=product,
            version=_VERSION,
            impl_id=_IMPL_ID,
        )
    )
    try:
        await asyncio.wait_for(llm.started.wait(), timeout=10)

        async def confirm() -> None:
            async with get_sessionmaker()() as session:
                group = await session.get_one(OperationGroup, group_id)
                await confirm_group(
                    session,
                    group,
                    confirmed_by="person-b",
                    now=datetime(2026, 1, 2, tzinfo=UTC),
                    answers={_LIST: _answers(deletes=True)[_LIST]},
                )
                await session.commit()

        await asyncio.wait_for(confirm(), timeout=5)
        assert not llm.release.is_set()
    finally:
        llm.release.set()
        result = await grouping

    assert result.operations_assigned == 0
    group = await _group(product)
    assert group.attributes_confirmed_by == "person-b"


@pytest.mark.usefixtures("pg_engine")
async def test_an_edit_during_the_bulk_confirm_waits_and_sees_the_confirmed_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The bulk step checks the group, then an edit switches on one of its operations.

    The step is held after its checks, before its first write, until the
    edit waits for a lock. The edit waits for the step's lock on the
    operation row, and writes after the step commits: the group holds the
    step's mark, and the operation holds the stored answer and the edit.
    """
    product = f"example-{uuid.uuid4().hex[:8]}"
    await _seed(product, confirmed_by=None)
    scope = ConnectorScope(product=product, version=_VERSION, impl_id=_IMPL_ID, tenant_id=None)
    async with get_sessionmaker()() as session:
        [waiting] = await waiting_groups(session, scope)

    async def switch_on_the_list(session: AsyncSession) -> None:
        row = await session.scalar(
            select(EndpointDescriptor).where(
                EndpointDescriptor.product == product, EndpointDescriptor.op_id == _LIST
            )
        )
        assert row is not None
        row.is_enabled = True

    edits: list[asyncio.Task[Any]] = []
    real_confirm_group = bulk_confirm_module.confirm_group

    async def held_confirm_group(*args: Any, **kwargs: Any) -> int:
        if not edits:
            edits.append(asyncio.create_task(_in_session(switch_on_the_list)))
            await _wait_until_a_request_waits_for_a_lock()
        return await real_confirm_group(*args, **kwargs)

    monkeypatch.setattr(bulk_confirm_module, "confirm_group", held_confirm_group)

    try:
        async with get_sessionmaker()() as confirmer:
            confirmed = await confirm_groups_as_suggested(
                confirmer,
                scope,
                checks={waiting.group_key: waiting.check},
                confirmed_by="person-b",
                now=datetime(2026, 1, 2, tzinfo=UTC),
            )
            await confirmer.commit()
    finally:
        for edit in edits:
            await edit

    assert confirmed == {"items": 2}
    assert (await _group(product)).attributes_confirmed_by == "person-b"
    async with get_sessionmaker()() as session:
        listed = await session.scalar(
            select(EndpointDescriptor).where(
                EndpointDescriptor.product == product, EndpointDescriptor.op_id == _LIST
            )
        )
    assert listed is not None
    assert (listed.is_enabled, listed.effect) == (True, "read")


def _action_spec(operation_id: str) -> list[EndpointDescriptorProto]:
    """A small API whose action operation has the name *operation_id*."""
    content = (
        "openapi: 3.0.3\n"
        'info: {title: Items, version: "1.0"}\n'
        "paths:\n"
        "  /items/{id}/action:\n"
        "    post:\n"
        f"      operationId: {operation_id}\n"
        "      summary: Run an action on an item\n"
        "      parameters:\n"
        "        - {name: id, in: path, required: true, schema: {type: string}}\n"
        '      responses: {"204": {description: Done.}}\n'
    )
    return parse_openapi(_SOURCE, spec_source=_SOURCE, content=content)


@pytest.mark.usefixtures("pg_engine")
async def test_import_reads_the_facts_of_a_confirm_in_no_group_it_waited_for() -> None:
    """The console confirms "does not delete" while the import runs on a connector with no group.

    The import waits for the confirmation, reads the facts it stored, turns
    the operation into a delete, empties its facts and writes an audit row
    that names it. The operation is on the review list again.
    """
    product = f"example-{uuid.uuid4().hex[:8]}"
    action = "POST:/items/{id}/action"
    scope = ConnectorScope(product=product, version=_VERSION, impl_id=_IMPL_ID, tenant_id=None)

    async def run_import(spec: list[EndpointDescriptorProto]) -> None:
        async def work(session: AsyncSession) -> None:
            await register_ingested_operations(
                product=product,
                version=_VERSION,
                impl_id=_IMPL_ID,
                spec_source=_SOURCE,
                operations=spec,
                session=session,
                embedding_service=_embedding(),
                register_shim=False,
                operator=_operator(),
            )

        await _in_session(work)

    await run_import(_action_spec("runItem"))
    waiting = await _in_session(lambda session: waiting_ungrouped(session, scope))
    assert waiting is not None

    async with get_sessionmaker()() as confirmer:
        stored = await confirm_ungrouped_as_suggested(confirmer, scope, check=waiting.check)
        assert stored == 1
        importing = asyncio.create_task(run_import(_action_spec("DeleteItem")))
        try:
            await _wait_until_a_request_waits_for_a_lock()
            await confirmer.commit()
        finally:
            await importing

    after = await _in_session(lambda session: waiting_ungrouped(session, scope))
    assert after is not None
    assert after.undeclared_op_count == 1
    listed = await _in_session(lambda session: ungrouped_operations(session, scope))
    assert [(op.op_id, op.undeclared) for op in listed] == [(action, True)]
    [audit] = [row for row in await _import_audit_rows() if row.payload.get("facts_emptied")]
    assert audit.payload["group_id"] is None
    assert [change["op_id"] for change in audit.payload["changes"]] == [action]


@pytest.mark.usefixtures("pg_engine")
@pytest.mark.parametrize("with_operator", [True, False], ids=["operator", "no-operator"])
async def test_import_session_that_holds_the_operation_reads_the_confirm_in_no_group(
    with_operator: bool,
) -> None:
    """The import's session loads the operation, the console confirms it, then the import runs.

    The import reads the facts from the database, not from its session: it
    turns the operation into a delete, empties its facts and writes an
    audit row that names it. Without an operator it is refused, and the
    confirmed facts stay.
    """
    product = f"example-{uuid.uuid4().hex[:8]}"
    action = "POST:/items/{id}/action"
    scope = ConnectorScope(product=product, version=_VERSION, impl_id=_IMPL_ID, tenant_id=None)

    async def first_import(session: AsyncSession) -> None:
        await register_ingested_operations(
            product=product,
            version=_VERSION,
            impl_id=_IMPL_ID,
            spec_source=_SOURCE,
            operations=_action_spec("runItem"),
            session=session,
            embedding_service=_embedding(),
            register_shim=False,
            operator=_operator(),
        )

    await _in_session(first_import)

    async with get_sessionmaker()() as importer:
        held = (
            await importer.execute(
                select(EndpointDescriptor).where(
                    EndpointDescriptor.product == product, EndpointDescriptor.op_id == action
                )
            )
        ).scalar_one()
        assert held.deletes is None

        async with get_sessionmaker()() as confirmer:
            waiting = await waiting_ungrouped(confirmer, scope)
            assert waiting is not None
            assert await confirm_ungrouped_as_suggested(confirmer, scope, check=waiting.check) == 1
            await confirmer.commit()

        run = register_ingested_operations(
            product=product,
            version=_VERSION,
            impl_id=_IMPL_ID,
            spec_source=_SOURCE,
            operations=_action_spec("DeleteItem"),
            session=importer,
            embedding_service=_embedding(),
            register_shim=False,
            operator=_operator() if with_operator else None,
        )
        if with_operator:
            await run
            await importer.commit()
        else:
            with pytest.raises(ImportNeedsOperatorError, match="operations in no group"):
                await run
            await importer.rollback()

    after = await _in_session(lambda session: waiting_ungrouped(session, scope))
    audit = [row for row in await _import_audit_rows() if row.payload.get("facts_emptied")]
    if not with_operator:
        assert after is None
        assert audit == []
        return
    assert after is not None
    assert after.undeclared_op_count == 1
    listed = await _in_session(lambda session: ungrouped_operations(session, scope))
    assert [(op.op_id, op.undeclared) for op in listed] == [(action, True)]
    [row] = audit
    assert row.operator_sub == _operator().sub
    assert row.payload["group_id"] is None
    assert [change["op_id"] for change in row.payload["changes"]] == [action]
