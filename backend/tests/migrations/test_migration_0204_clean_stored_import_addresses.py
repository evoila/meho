# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests for Alembic migration ``0204_clean_stored_import_addresses``.

The migration writes the clean form of each stored import address: no user
part, no query string, no fragment. The tests seed rows of both forms and
check that:

* the two address tags of an ingested operation are clean, and every other
  tag and every typed operation stay as they are;
* each file record has a clean address; two records of one scope with the
  same clean address become one, the newest;
* no seeded secret value is left in any row;
* a second import of the same file from a new address still counts as the
  same source after the migration;
* ``downgrade`` changes nothing.

SQLite is the test driver. The secret values are built at run time.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine as sa_create_engine
from sqlalchemy import select, text

from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.connectors.registry import clear_registry
from meho_backplane.db.engine import get_sessionmaker, reset_engine_for_testing
from meho_backplane.db.migrations import alembic_config
from meho_backplane.db.models import EndpointDescriptor, SpecProvenance
from meho_backplane.operations.ingest.api_schemas import SpecSource
from meho_backplane.operations.ingest.llm_groups import GroupingResult
from meho_backplane.operations.ingest.pipeline import IngestionPipelineService
from meho_backplane.settings import get_settings

_REVISION = "0204"
_DOWN_REVISION = "0203"

_SPEC = """
openapi: 3.0.3
info:
  title: Widgets
  version: "1.0"
paths:
  /widgets:
    get:
      operationId: listWidgets
      summary: List widgets
      responses:
        "200":
          description: The widgets.
"""

_DESCRIPTOR_INSERT = (
    "INSERT INTO endpoint_descriptor (id, product, version, impl_id, op_id, source_kind, "
    "method, path, summary, tags, parameter_schema, safety_level, requires_approval, "
    "is_enabled, needs_reingest, created_at, updated_at) VALUES (:id, 'widgets', '1.0', "
    "'widgets-rest', :op_id, :kind, 'GET', '/widgets', 'List widgets', :tags, '{}', 'safe', "
    "0, 0, 0, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
)

_RECORD_INSERT = (
    "INSERT INTO spec_provenance (id, tenant_id, product, version, impl_id, uri, sha256, "
    "origin, ingested_at) VALUES (:id, :tenant_id, 'widgets', '1.0', 'widgets-rest', :uri, "
    ":sha256, 'fetched', :at)"
)


@pytest.fixture
def alembic_cfg(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[tuple[Config, str]]:
    """Pin env, reset caches, return an Alembic config + sync URL."""
    db_path = tmp_path / "migration_0204.db"
    async_url = f"sqlite+aiosqlite:///{db_path}"
    monkeypatch.setenv("DATABASE_URL", async_url)
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    reset_engine_for_testing()

    cfg = alembic_config()
    cfg.set_main_option("sqlalchemy.url", async_url)
    try:
        yield cfg, f"sqlite:///{db_path}"
    finally:
        clear_registry()
        get_settings.cache_clear()
        reset_engine_for_testing()


def _run(sync_url: str, statement: str, params: dict[str, Any] | None = None) -> list[Any]:
    engine = sa_create_engine(sync_url)
    try:
        with engine.begin() as conn:
            result = conn.execute(text(statement), params or {})
            return [tuple(row) for row in result] if result.returns_rows else []
    finally:
        engine.dispose()


def _secret_address(path: str, *, host: str = "files.example.test") -> tuple[str, list[str]]:
    """An address with a made-up user part and token, and the made-up values."""
    values = [
        "user" + secrets.token_hex(4),
        "pw" + secrets.token_hex(8),
        "tk" + secrets.token_hex(8),
    ]
    return f"https://{values[0]}:{values[1]}@{host}/{path}?sig={values[2]}#{values[2]}", values


def _seed_descriptor(sync_url: str, *, op_id: str, kind: str, tags: list[str]) -> None:
    _run(
        sync_url,
        _DESCRIPTOR_INSERT,
        {"id": uuid.uuid4().hex, "op_id": op_id, "kind": kind, "tags": json.dumps(tags)},
    )


def _seed_record(
    sync_url: str, *, uri: str, sha256: str, at: str, tenant_id: str | None = None
) -> None:
    _run(
        sync_url,
        _RECORD_INSERT,
        {"id": uuid.uuid4().hex, "tenant_id": tenant_id, "uri": uri, "sha256": sha256, "at": at},
    )


def _tags(sync_url: str) -> dict[str, list[str]]:
    rows = _run(sync_url, "SELECT op_id, tags FROM endpoint_descriptor")
    return {op_id: json.loads(tags) for op_id, tags in rows}


def _records(sync_url: str) -> list[tuple[Any, ...]]:
    return sorted(
        _run(sync_url, "SELECT tenant_id, uri, sha256 FROM spec_provenance"),
        key=lambda row: (str(row[0]), row[1]),
    )


def test_upgrade_cleans_both_forms_and_keeps_other_tags(
    alembic_cfg: tuple[Config, str], copy_migrated_db: Callable[[Config, str], None]
) -> None:
    cfg, sync_url = alembic_cfg
    copy_migrated_db(cfg, _DOWN_REVISION)
    full, values = _secret_address("widgets.yaml")
    clean = "https://files.example.test/widgets.yaml"
    _seed_descriptor(
        sync_url, op_id="GET:/widgets", kind="ingested", tags=["What?", "C#", full, f"spec:{full}"]
    )
    _seed_descriptor(
        sync_url, op_id="GET:/clean", kind="ingested", tags=["inventory", "a.yaml", "spec:a.yaml"]
    )
    _seed_descriptor(sync_url, op_id="widgets.typed", kind="typed", tags=["x?y", "spec:k?q"])
    older, older_values = _secret_address("widgets.yaml")
    tenant = uuid.uuid4().hex
    _seed_record(sync_url, uri=older, sha256="old", at="2026-01-01 00:00:00")
    _seed_record(sync_url, uri=full, sha256="new", at="2026-02-01 00:00:00")
    _seed_record(sync_url, uri="a.yaml", sha256="a", at="2026-01-01 00:00:00")
    _seed_record(sync_url, uri=full, sha256="t", at="2026-01-01 00:00:00", tenant_id=tenant)

    command.upgrade(cfg, _REVISION)

    assert _tags(sync_url) == {
        "GET:/widgets": ["What?", "C#", clean, f"spec:{clean}"],
        "GET:/clean": ["inventory", "a.yaml", "spec:a.yaml"],
        "widgets.typed": ["x?y", "spec:k?q"],
    }
    assert set(_records(sync_url)) == {
        (None, "a.yaml", "a"),
        (None, clean, "new"),
        (tenant, clean, "t"),
    }
    dump = json.dumps(
        [_run(sync_url, "SELECT * FROM endpoint_descriptor"), _records(sync_url)], default=str
    )
    for value in (*values, *older_values):
        assert value not in dump


def test_a_second_import_of_the_same_file_is_the_same_source_after_the_upgrade(
    alembic_cfg: tuple[Config, str], copy_migrated_db: Callable[[Config, str], None]
) -> None:
    cfg, sync_url = alembic_cfg
    copy_migrated_db(cfg, _DOWN_REVISION)
    full, _values = _secret_address("widgets.yaml")
    _seed_descriptor(sync_url, op_id="GET:/widgets", kind="ingested", tags=[full, f"spec:{full}"])
    sha256 = hashlib.sha256(_SPEC.encode()).hexdigest()
    _seed_record(sync_url, uri=full, sha256=sha256, at="2026-01-01 00:00:00")
    command.upgrade(cfg, _REVISION)
    reset_engine_for_testing()

    tags, uris = asyncio.run(_import_from("https://mirror.example.test/widgets.yaml"))

    assert tags == [
        "https://mirror.example.test/widgets.yaml",
        "spec:https://mirror.example.test/widgets.yaml",
    ]
    assert uris == ["https://mirror.example.test/widgets.yaml"]


async def _import_from(uri: str) -> tuple[list[str], list[str]]:
    """Import ``_SPEC`` inline from *uri*; return the operation's tags and the record addresses."""
    embedding = AsyncMock()
    embedding.encode_one.return_value = [0.25] * 384
    embedding.encode.return_value = [[0.25] * 384]
    embedding.dimension = 384
    operator = Operator(
        sub="person",
        raw_jwt="header.payload.signature",
        tenant_id=uuid.uuid4(),
        tenant_role=TenantRole.TENANT_ADMIN,
        platform_admin=True,
        principal_kind=PrincipalKind.USER,
    )
    service = IngestionPipelineService(operator, embedding_service=embedding)

    async def _no_grouping(**_kwargs: Any) -> GroupingResult:
        return GroupingResult(
            connector_id="widgets-rest-1.0",
            groups_created=0,
            operations_assigned=0,
            operations_unassigned=0,
            llm_call_count=0,
            llm_duration_ms=0.0,
        )

    service._run_grouping_phase = _no_grouping  # type: ignore[method-assign]
    try:
        await service.ingest(
            product="widgets",
            version="1.0",
            impl_id="widgets-rest",
            specs=[SpecSource(uri=uri, content=_SPEC)],
        )
        async with get_sessionmaker()() as session:
            row = (await session.execute(select(EndpointDescriptor))).scalar_one()
            records = (await session.execute(select(SpecProvenance))).scalars().all()
            return list(row.tags), [record.uri for record in records]
    finally:
        reset_engine_for_testing()


def test_downgrade_changes_nothing(
    alembic_cfg: tuple[Config, str], copy_migrated_db: Callable[[Config, str], None]
) -> None:
    cfg, sync_url = alembic_cfg
    copy_migrated_db(cfg, _REVISION)
    _seed_record(sync_url, uri="https://h.test/a.yaml", sha256="s", at="2026-01-01 00:00:00")

    command.downgrade(cfg, _DOWN_REVISION)

    assert _records(sync_url) == [(None, "https://h.test/a.yaml", "s")]
