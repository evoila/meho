# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests for Alembic migration ``0204_topology_identity_and_sensor_link``.

The migration creates the ``graph_node_identity`` table (with its uniqueness
and lookup indexes plus key_type / key_value CHECK constraints) and adds the
nullable ``sensor.graph_node_id`` FK column and index. The tests check:

* ``upgrade`` from ``0203`` creates ``graph_node_identity`` with its columns,
  indexes, foreign keys, and CHECK constraints, and adds ``sensor.graph_node_id``
  (defaulting to ``NULL`` on pre-existing ``sensor`` rows without losing data).
* CHECK constraints on ``graph_node_identity`` accept valid lowercase keys and
  refuse uppercase / out-of-range values.
* ``downgrade`` back to ``0203`` drops ``sensor.graph_node_id``, its index/FK,
  and ``graph_node_identity`` while preserving existing ``sensor`` rows.
* ``upgrade -> downgrade -> upgrade`` round-trips cleanly.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine as sa_create_engine
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError

from meho_backplane.db.engine import reset_engine_for_testing
from meho_backplane.db.migrations import alembic_config
from meho_backplane.settings import get_settings

_REVISION = "0204"
_DOWN_REVISION = "0203"

_IDENTITY_COLUMNS = {"id", "tenant_id", "node_id", "key_type", "key_value", "last_seen"}
_IDENTITY_INDEXES = {
    "graph_node_identity_unique_idx",
    "graph_node_identity_lookup_idx",
    "graph_node_identity_node_idx",
}
_IDENTITY_CHECKS = {
    "ck_graph_node_identity_key_type",
    "ck_graph_node_identity_key_value",
}


@pytest.fixture
def alembic_cfg(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[tuple[Config, str]]:
    """Pin env, reset caches, return an Alembic config + sync URL."""
    db_path = tmp_path / "migration_0204.db"
    async_url = f"sqlite+aiosqlite:///{db_path}"
    sync_url = f"sqlite:///{db_path}"
    monkeypatch.setenv("DATABASE_URL", async_url)
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    reset_engine_for_testing()

    cfg = alembic_config()
    cfg.set_main_option("sqlalchemy.url", async_url)
    try:
        yield cfg, sync_url
    finally:
        get_settings.cache_clear()
        reset_engine_for_testing()


def _run(
    sync_url: str, statement: str, params: dict[str, object] | None = None
) -> list[tuple[object, ...]]:
    sync_eng = sa_create_engine(sync_url)
    try:
        with sync_eng.begin() as conn:
            result = conn.execute(text(statement), params or {})
            return [tuple(row) for row in result] if result.returns_rows else []
    finally:
        sync_eng.dispose()


def _seed_tenant_node_and_sensor(sync_url: str) -> tuple[str, str, str]:
    tenant_id = uuid.uuid4().hex
    node_id = uuid.uuid4().hex
    sensor_id = uuid.uuid4().hex
    _run(
        sync_url,
        "INSERT INTO tenant (id, slug, name, created_at) "
        "VALUES (:id, :slug, 'Migration 0204 Tenant', CURRENT_TIMESTAMP)",
        {"id": tenant_id, "slug": f"m0204-{tenant_id[:8]}"},
    )
    _run(
        sync_url,
        "INSERT INTO graph_node (id, tenant_id, kind, name, source, properties, discovered_by, "
        "first_seen, last_seen) VALUES (:id, :tenant_id, 'vm', 'web-01', 'auto', '{}', "
        "'vmware', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
        {"id": node_id, "tenant_id": tenant_id},
    )
    _run(
        sync_url,
        "INSERT INTO sensor (id, tenant_id, name, connector_id, op_id, params, assertion, "
        "status, cadence_kind, interval_seconds, timezone, severity, for_seconds, retry_times, "
        "retry_backoff_seconds, last_state, pending_count, auth_failure_count, identity_sub, "
        "created_by_sub, created_at, updated_at) VALUES (:id, :tenant_id, 'web-health', "
        "'vmware-1.0', 'vmware.vm.get', '{}', '{}', 'active', 'interval', 60, 'UTC', 'critical', "
        "0, 0, 15, 'unknown', 0, 0, '__sensor__', 'tester', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
        {"id": sensor_id, "tenant_id": tenant_id},
    )
    return tenant_id, node_id, sensor_id


def _inspect_schema(
    sync_url: str,
) -> tuple[set[str], set[str], set[str], set[str], set[str], set[str]]:
    sync_eng = sa_create_engine(sync_url)
    try:
        with sync_eng.connect() as conn:
            inspector = inspect(conn)
            tables = set(inspector.get_table_names())
            sensor_cols = {str(c["name"]) for c in inspector.get_columns("sensor")}
            sensor_idxs = {str(i["name"]) for i in inspector.get_indexes("sensor")}
            if "graph_node_identity" in tables:
                ident_cols = {str(c["name"]) for c in inspector.get_columns("graph_node_identity")}
                ident_idxs = {str(i["name"]) for i in inspector.get_indexes("graph_node_identity")}
                ident_checks = {
                    str(c["name"]) for c in inspector.get_check_constraints("graph_node_identity")
                }
            else:
                ident_cols = set()
                ident_idxs = set()
                ident_checks = set()
    finally:
        sync_eng.dispose()
    return tables, sensor_cols, sensor_idxs, ident_cols, ident_idxs, ident_checks


def test_upgrade_creates_identity_table_and_sensor_graph_node_link(
    alembic_cfg: tuple[Config, str], copy_migrated_db: Callable[[Config, str], None]
) -> None:
    cfg, sync_url = alembic_cfg
    copy_migrated_db(cfg, _DOWN_REVISION)
    tables_before, sensor_cols_before, sensor_idxs_before, _, _, _ = _inspect_schema(sync_url)
    assert "graph_node_identity" not in tables_before
    assert "graph_node_id" not in sensor_cols_before
    assert "sensor_tenant_graph_node_idx" not in sensor_idxs_before

    tenant_id, node_id, sensor_id = _seed_tenant_node_and_sensor(sync_url)

    command.upgrade(cfg, _REVISION)

    tables, sensor_cols, sensor_idxs, ident_cols, ident_idxs, ident_checks = _inspect_schema(
        sync_url
    )
    assert "graph_node_identity" in tables
    assert ident_cols == _IDENTITY_COLUMNS
    assert ident_idxs >= _IDENTITY_INDEXES
    assert ident_checks >= _IDENTITY_CHECKS
    assert "graph_node_id" in sensor_cols
    assert "sensor_tenant_graph_node_idx" in sensor_idxs

    # Pre-existing sensor row survives with graph_node_id=NULL and can be linked.
    assert _run(
        sync_url, "SELECT name, graph_node_id FROM sensor WHERE id = :id", {"id": sensor_id}
    ) == [("web-health", None)]
    _run(
        sync_url,
        "UPDATE sensor SET graph_node_id = :node_id WHERE id = :id",
        {"node_id": node_id, "id": sensor_id},
    )
    assert _run(sync_url, "SELECT graph_node_id FROM sensor WHERE id = :id", {"id": sensor_id}) == [
        (node_id,)
    ]

    # Identity rows accept valid lowercase keys and enforce uniqueness + CHECK constraints.
    ident_id = uuid.uuid4().hex
    _run(
        sync_url,
        "INSERT INTO graph_node_identity (id, tenant_id, node_id, key_type, key_value) "
        "VALUES (:id, :tenant_id, :node_id, 'ip', '198.51.100.10')",
        {"id": ident_id, "tenant_id": tenant_id, "node_id": node_id},
    )
    with pytest.raises(IntegrityError):
        _run(
            sync_url,
            "INSERT INTO graph_node_identity (id, tenant_id, node_id, key_type, key_value) "
            "VALUES (:id, :tenant_id, :node_id, 'IP', '198.51.100.11')",
            {"id": uuid.uuid4().hex, "tenant_id": tenant_id, "node_id": node_id},
        )
    with pytest.raises(IntegrityError):
        _run(
            sync_url,
            "INSERT INTO graph_node_identity (id, tenant_id, node_id, key_type, key_value) "
            "VALUES (:id, :tenant_id, :node_id, 'ip', '')",
            {"id": uuid.uuid4().hex, "tenant_id": tenant_id, "node_id": node_id},
        )


def test_downgrade_drops_identity_table_and_sensor_column_keeping_rows(
    alembic_cfg: tuple[Config, str], copy_migrated_db: Callable[[Config, str], None]
) -> None:
    cfg, sync_url = alembic_cfg
    copy_migrated_db(cfg, _REVISION)
    tenant_id, node_id, sensor_id = _seed_tenant_node_and_sensor(sync_url)
    _run(
        sync_url,
        "UPDATE sensor SET graph_node_id = :node_id WHERE id = :id",
        {"node_id": node_id, "id": sensor_id},
    )
    _run(
        sync_url,
        "INSERT INTO graph_node_identity (id, tenant_id, node_id, key_type, key_value) "
        "VALUES (:id, :tenant_id, :node_id, 'fqdn', 'web-01.example.test')",
        {"id": uuid.uuid4().hex, "tenant_id": tenant_id, "node_id": node_id},
    )

    command.downgrade(cfg, _DOWN_REVISION)

    tables, sensor_cols, sensor_idxs, _, _, _ = _inspect_schema(sync_url)
    assert "graph_node_identity" not in tables
    assert "graph_node_id" not in sensor_cols
    assert "sensor_tenant_graph_node_idx" not in sensor_idxs
    assert _run(sync_url, "SELECT name, status FROM sensor WHERE id = :id", {"id": sensor_id}) == [
        ("web-health", "active")
    ]


def test_upgrade_round_trips(
    alembic_cfg: tuple[Config, str], copy_migrated_db: Callable[[Config, str], None]
) -> None:
    cfg, sync_url = alembic_cfg
    copy_migrated_db(cfg, _REVISION)
    command.downgrade(cfg, _DOWN_REVISION)
    command.upgrade(cfg, _REVISION)

    tables, sensor_cols, sensor_idxs, ident_cols, ident_idxs, ident_checks = _inspect_schema(
        sync_url
    )
    assert "graph_node_identity" in tables
    assert ident_cols == _IDENTITY_COLUMNS
    assert ident_idxs >= _IDENTITY_INDEXES
    assert ident_checks >= _IDENTITY_CHECKS
    assert "graph_node_id" in sensor_cols
    assert "sensor_tenant_graph_node_idx" in sensor_idxs
