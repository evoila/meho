# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests for Alembic migration ``0202_add_endpoint_descriptor_credential_and_caller_address``.

The migration adds two nullable columns to ``endpoint_descriptor``:
``credential`` (with a CHECK on its five words) and ``caller_address``. The
tests check that ``upgrade`` adds them and keeps an old row, its values and
the table's indexes, that the CHECK refuses an unknown word, that
``downgrade`` drops both and the CHECK and keeps the row, and that the change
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
from sqlalchemy.exc import IntegrityError

from meho_backplane.db.engine import reset_engine_for_testing
from meho_backplane.db.migrations import alembic_config
from meho_backplane.settings import get_settings

_REVISION = "0202"
_DOWN_REVISION = "0201"
_COLUMNS = ("credential", "caller_address")
_CHECK = "ck_endpoint_descriptor_credential"

_ROW_INSERT = (
    "INSERT INTO endpoint_descriptor (id, product, version, impl_id, op_id, source_kind, "
    "handler_ref, tags, parameter_schema, safety_level, requires_approval, is_enabled, "
    "needs_reingest, created_at, updated_at, effect, deletes) VALUES ('{id}', 'example', "
    "'1.0', 'example', '{op_id}', 'typed', 'example.handler', '[]', '{{}}', 'caution', 0, 1, "
    "0, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, 'change', 1)"
)


def _insert(op_id: str) -> str:
    return _ROW_INSERT.format(id=uuid.uuid4().hex, op_id=op_id)


@pytest.fixture
def alembic_cfg(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[tuple[Config, str]]:
    """Pin env, reset caches, return an Alembic config + sync URL."""
    db_path = tmp_path / "migration_0202.db"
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


def _shape(sync_url: str) -> tuple[set[str], set[str], set[str]]:
    """Return the columns, the CHECK names and the index names of the table."""
    sync_eng = sa_create_engine(sync_url)
    try:
        with sync_eng.connect() as conn:
            inspector = inspect(conn)
            columns = {str(col["name"]) for col in inspector.get_columns("endpoint_descriptor")}
            checks = {
                str(c["name"]) for c in inspector.get_check_constraints("endpoint_descriptor")
            }
            indexes = {str(i["name"]) for i in inspector.get_indexes("endpoint_descriptor")}
    finally:
        sync_eng.dispose()
    return columns, checks, indexes


def _run(sync_url: str, statement: str) -> list[tuple[object, ...]]:
    sync_eng = sa_create_engine(sync_url)
    try:
        with sync_eng.begin() as conn:
            result = conn.execute(text(statement))
            return [tuple(row) for row in result] if result.returns_rows else []
    finally:
        sync_eng.dispose()


def test_upgrade_adds_two_null_columns_and_keeps_old_rows_and_indexes(
    alembic_cfg: tuple[Config, str], copy_migrated_db: Callable[[Config, str], None]
) -> None:
    cfg, sync_url = alembic_cfg
    copy_migrated_db(cfg, _DOWN_REVISION)
    _, checks_before, indexes_before = _shape(sync_url)
    _run(sync_url, _insert("example.widget.old"))

    command.upgrade(cfg, _REVISION)

    columns, checks, indexes = _shape(sync_url)
    assert columns >= set(_COLUMNS)
    assert checks == checks_before | {_CHECK}
    assert indexes == indexes_before
    rows = _run(
        sync_url, "SELECT op_id, effect, credential, caller_address FROM endpoint_descriptor"
    )
    assert rows == [("example.widget.old", "change", None, None)]


@pytest.mark.parametrize("word", ["none", "read", "mint", "write", "use"])
def test_each_credential_word_is_stored(
    alembic_cfg: tuple[Config, str],
    copy_migrated_db: Callable[[Config, str], None],
    word: str,
) -> None:
    cfg, sync_url = alembic_cfg
    copy_migrated_db(cfg, _DOWN_REVISION)
    command.upgrade(cfg, _REVISION)
    _run(sync_url, _insert("example.widget.kind"))
    _run(sync_url, f"UPDATE endpoint_descriptor SET credential = '{word}', caller_address = 1")
    rows = _run(sync_url, "SELECT credential, caller_address FROM endpoint_descriptor")
    assert [(kind, bool(address)) for kind, address in rows] == [(word, True)]


def test_an_unknown_credential_word_is_refused(
    alembic_cfg: tuple[Config, str], copy_migrated_db: Callable[[Config, str], None]
) -> None:
    cfg, sync_url = alembic_cfg
    copy_migrated_db(cfg, _DOWN_REVISION)
    command.upgrade(cfg, _REVISION)
    _run(sync_url, _insert("example.widget.bad"))
    with pytest.raises(IntegrityError):
        _run(sync_url, "UPDATE endpoint_descriptor SET credential = 'secret'")


def test_downgrade_drops_both_columns_and_the_check_and_keeps_the_rest(
    alembic_cfg: tuple[Config, str], copy_migrated_db: Callable[[Config, str], None]
) -> None:
    cfg, sync_url = alembic_cfg
    copy_migrated_db(cfg, _REVISION)
    _run(sync_url, _insert("example.widget.kept"))
    _run(sync_url, "UPDATE endpoint_descriptor SET credential = 'read'")

    command.downgrade(cfg, _DOWN_REVISION)

    columns, checks, _ = _shape(sync_url)
    assert not (set(_COLUMNS) & columns)
    assert _CHECK not in checks
    rows = _run(sync_url, "SELECT op_id, effect, deletes FROM endpoint_descriptor")
    assert rows == [("example.widget.kept", "change", 1)]


def test_upgrade_round_trips(
    alembic_cfg: tuple[Config, str], copy_migrated_db: Callable[[Config, str], None]
) -> None:
    cfg, sync_url = alembic_cfg
    copy_migrated_db(cfg, _REVISION)
    command.downgrade(cfg, _DOWN_REVISION)
    command.upgrade(cfg, _REVISION)
    columns, checks, _ = _shape(sync_url)
    assert columns >= set(_COLUMNS)
    assert _CHECK in checks
