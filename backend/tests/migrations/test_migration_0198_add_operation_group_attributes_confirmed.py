# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests for Alembic migration ``0198_add_operation_group_attributes_confirmed``.

The migration adds two nullable columns to ``operation_group``:
``attributes_confirmed_by`` and ``attributes_confirmed_at``. The tests check
that ``upgrade`` adds them and keeps an old row, that the columns read back a
value, that ``downgrade`` drops both and keeps the row, and that the change
round-trips. SQLite is the test driver.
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

from meho_backplane.db.engine import reset_engine_for_testing
from meho_backplane.db.migrations import alembic_config
from meho_backplane.settings import get_settings

_REVISION = "0198"
_DOWN_REVISION = "0197"
_COLUMNS = ("attributes_confirmed_by", "attributes_confirmed_at")

_ROW_INSERT = (
    "INSERT INTO operation_group (id, product, version, impl_id, group_key, name, "
    "when_to_use, review_status, created_at, updated_at) VALUES ('{id}', 'example', '1.0', "
    "'example', '{key}', 'Example', 'When to use.', 'staged', CURRENT_TIMESTAMP, "
    "CURRENT_TIMESTAMP)"
)


def _insert(key: str) -> str:
    return _ROW_INSERT.format(id=uuid.uuid4().hex, key=key)


@pytest.fixture
def alembic_cfg(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[tuple[Config, str]]:
    """Pin env, reset caches, return an Alembic config + sync URL."""
    db_path = tmp_path / "migration_0198.db"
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


def _columns(sync_url: str) -> set[str]:
    sync_eng = sa_create_engine(sync_url)
    try:
        with sync_eng.connect() as conn:
            return {str(col["name"]) for col in inspect(conn).get_columns("operation_group")}
    finally:
        sync_eng.dispose()


def _run(sync_url: str, statement: str) -> list[tuple[object, ...]]:
    sync_eng = sa_create_engine(sync_url)
    try:
        with sync_eng.begin() as conn:
            result = conn.execute(text(statement))
            return [tuple(row) for row in result] if result.returns_rows else []
    finally:
        sync_eng.dispose()


def test_upgrade_adds_two_null_columns_and_keeps_old_rows(
    alembic_cfg: tuple[Config, str], copy_migrated_db: Callable[[Config, str], None]
) -> None:
    cfg, sync_url = alembic_cfg
    copy_migrated_db(cfg, _DOWN_REVISION)
    _run(sync_url, _insert("old"))

    command.upgrade(cfg, _REVISION)

    assert _columns(sync_url) >= set(_COLUMNS)
    rows = _run(sync_url, f"SELECT group_key, {', '.join(_COLUMNS)} FROM operation_group")
    assert rows == [("old", None, None)]


def test_columns_read_back_a_value(
    alembic_cfg: tuple[Config, str], copy_migrated_db: Callable[[Config, str], None]
) -> None:
    cfg, sync_url = alembic_cfg
    copy_migrated_db(cfg, _DOWN_REVISION)
    command.upgrade(cfg, _REVISION)
    _run(sync_url, _insert("confirmed"))
    _run(
        sync_url,
        "UPDATE operation_group SET attributes_confirmed_by = 'pack:example/1.0', "
        "attributes_confirmed_at = '2026-11-29 10:00:00'",
    )
    rows = _run(
        sync_url, "SELECT attributes_confirmed_by, attributes_confirmed_at FROM operation_group"
    )
    assert rows[0][0] == "pack:example/1.0"
    assert str(rows[0][1]).startswith("2026-11-29 10:00:00")


def test_downgrade_drops_both_columns_and_keeps_the_row(
    alembic_cfg: tuple[Config, str], copy_migrated_db: Callable[[Config, str], None]
) -> None:
    cfg, sync_url = alembic_cfg
    copy_migrated_db(cfg, _REVISION)
    _run(sync_url, _insert("kept"))
    _run(sync_url, "UPDATE operation_group SET attributes_confirmed_by = 'someone'")

    command.downgrade(cfg, _DOWN_REVISION)

    assert not (set(_COLUMNS) & _columns(sync_url))
    assert _run(sync_url, "SELECT group_key FROM operation_group") == [("kept",)]


def test_upgrade_round_trips(
    alembic_cfg: tuple[Config, str], copy_migrated_db: Callable[[Config, str], None]
) -> None:
    cfg, sync_url = alembic_cfg
    copy_migrated_db(cfg, _REVISION)
    command.downgrade(cfg, _DOWN_REVISION)
    command.upgrade(cfg, _REVISION)
    assert _columns(sync_url) >= set(_COLUMNS)
