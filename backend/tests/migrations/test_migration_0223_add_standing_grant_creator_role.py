# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Behavioural tests for ``0223_add_standing_grant_creator_role``.

The migration adds ``service_principal_grant.creator_role``. A grant that
exists before it gets NULL. ``downgrade()`` drops the column and keeps the
row. Every step targets this migration's own revision (``0223``) and its
``down_revision`` (``0222``), never ``head``.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine as sa_create_engine
from sqlalchemy import inspect, text

from meho_backplane.db.engine import reset_engine_for_testing
from meho_backplane.db.migrations import alembic_config
from meho_backplane.settings import get_settings

_REVISION = "0223"
_DOWN_REVISION = "0222"
_TABLE = "service_principal_grant"
_COLUMN = "creator_role"


@pytest.fixture
def alembic_cfg(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[tuple[Config, str]]:
    db_path = tmp_path / "migration_0223.db"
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
        get_settings.cache_clear()
        reset_engine_for_testing()


def _columns(sync_url: str) -> set[str]:
    engine = sa_create_engine(sync_url)
    try:
        return {c["name"] for c in inspect(engine).get_columns(_TABLE)}
    finally:
        engine.dispose()


def _seed_grant(sync_url: str) -> None:
    tenant = uuid.uuid4().hex
    now = datetime(2026, 12, 26, tzinfo=UTC)
    engine = sa_create_engine(sync_url)
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO tenant (id, slug, name, created_at) "
                    "VALUES (:id, 'grant-t', 'Grant T', :now)"
                ),
                {"id": tenant, "now": now},
            )
            conn.execute(
                text(
                    f"INSERT INTO {_TABLE} (id, tenant_id, principal_sub, op_id, connector_id, "
                    "reason, created_by_sub, created_at) VALUES (:id, :tenant, 'svc-sub', "
                    "'POST:/vm', 'vmware-rest-9.0', 'build', 'person', :now)"
                ),
                {"id": uuid.uuid4().hex, "tenant": tenant, "now": now},
            )
    finally:
        engine.dispose()


def _rows(sync_url: str, column: str) -> list[object]:
    engine = sa_create_engine(sync_url)
    try:
        with engine.connect() as conn:
            return list(conn.execute(text(f"SELECT {column} FROM {_TABLE}")).scalars())
    finally:
        engine.dispose()


def test_an_existing_grant_gets_no_role_and_down_drops_the_column(
    alembic_cfg: tuple[Config, str], copy_migrated_db: Callable[[Config, str], None]
) -> None:
    cfg, sync_url = alembic_cfg
    copy_migrated_db(cfg, _DOWN_REVISION)
    assert _COLUMN not in _columns(sync_url)
    _seed_grant(sync_url)

    command.upgrade(cfg, _REVISION)
    assert _rows(sync_url, _COLUMN) == [None]

    command.downgrade(cfg, _DOWN_REVISION)
    assert _COLUMN not in _columns(sync_url)
    assert _rows(sync_url, "created_by_sub") == ["person"]
