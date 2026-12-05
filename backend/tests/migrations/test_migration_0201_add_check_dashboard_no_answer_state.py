# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Behavioural tests for ``0201_add_check_dashboard_no_answer_state``.

The migration adds ``no_answer_state`` to ``check_dashboards`` with the
default ``degraded``, so every existing Dashboard keeps its behaviour.
``downgrade()`` removes the column and keeps the rows.

Every step targets this migration's own revision (``0201``) and its
``down_revision`` (``0200``), never ``head``.
"""

from __future__ import annotations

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

_REVISION = "0201"
_DOWN_REVISION = "0200"
_DASHBOARD_ID = "7" * 32
_TS = "2026-12-01 12:00:00.000000"


@pytest.fixture
def alembic_cfg(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[tuple[Config, str]]:
    db_path = tmp_path / "migration_0201.db"
    async_url = f"sqlite+aiosqlite:///{db_path}"
    monkeypatch.setenv("DATABASE_URL", async_url)
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    monkeypatch.delenv("KEYCLOAK_ADMIN_URL", raising=False)
    monkeypatch.delenv("KEYCLOAK_DISCOVERY_URL", raising=False)
    get_settings.cache_clear()
    reset_engine_for_testing()
    cfg = alembic_config()
    cfg.set_main_option("sqlalchemy.url", async_url)
    try:
        yield cfg, f"sqlite:///{db_path}"
    finally:
        get_settings.cache_clear()
        reset_engine_for_testing()


def _run(sync_url: str, sql: str, **params: object) -> list[tuple[object, ...]]:
    engine = sa_create_engine(sync_url)
    try:
        with engine.begin() as conn:
            result = conn.execute(text(sql), params)
            return [tuple(row) for row in result] if result.returns_rows else []
    finally:
        engine.dispose()


def _insert_dashboard(sync_url: str) -> None:
    _run(
        sync_url,
        "INSERT INTO check_dashboards (id, tenant_id, name, notify_min_state, "
        "created_by_sub, created_at, updated_at) VALUES "
        "(:id, :tenant, 'prod', 'critical', 'seed', :ts, :ts)",
        id=_DASHBOARD_ID,
        tenant="1" * 32,
        ts=_TS,
    )


def test_an_existing_dashboard_gets_degraded(
    alembic_cfg: tuple[Config, str], copy_migrated_db: Callable[[Config, str], None]
) -> None:
    cfg, sync_url = alembic_cfg
    copy_migrated_db(cfg, _DOWN_REVISION)
    _insert_dashboard(sync_url)

    command.upgrade(cfg, _REVISION)

    assert _run(sync_url, "SELECT name, no_answer_state FROM check_dashboards") == [
        ("prod", "degraded")
    ]
    _run(sync_url, "UPDATE check_dashboards SET no_answer_state = 'critical'")
    with pytest.raises(Exception, match="ck_check_dashboards_no_answer_state"):
        _run(sync_url, "UPDATE check_dashboards SET no_answer_state = 'unknown'")


def test_down_removes_the_column_and_keeps_the_rows(
    alembic_cfg: tuple[Config, str], copy_migrated_db: Callable[[Config, str], None]
) -> None:
    cfg, sync_url = alembic_cfg
    copy_migrated_db(cfg, _DOWN_REVISION)
    _insert_dashboard(sync_url)
    command.upgrade(cfg, _REVISION)

    command.downgrade(cfg, _DOWN_REVISION)

    engine = sa_create_engine(sync_url)
    try:
        columns = {c["name"] for c in inspect(engine).get_columns("check_dashboards")}
    finally:
        engine.dispose()
    assert "no_answer_state" not in columns
    assert _run(sync_url, "SELECT name FROM check_dashboards") == [("prod",)]
