# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Behavioural tests for ``0201_add_sensor_refused_sign_in_state``.

The migration adds ``sensor.refused_sign_in_state`` (NOT NULL, default
``unknown``, CHECK over ``unknown`` / ``degraded`` / ``critical``).
An existing check gets ``unknown``, so it behaves as before.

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
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from meho_backplane.db.engine import reset_engine_for_testing
from meho_backplane.db.migrations import alembic_config
from meho_backplane.settings import get_settings

_REVISION = "0201"
_DOWN_REVISION = "0200"
_INSERT = (
    "INSERT INTO sensor "
    "(id, tenant_id, name, connector_id, op_id, params, "
    "assertion, cadence_kind, interval_seconds, {extra_cols}"
    "created_by_sub, created_at, updated_at) "
    "VALUES (:id, '11111111111111111111111111111111', "
    ":name, 'vmware-rest-9.0', 'vmware.vm.list', "
    "'{{}}', '{{}}', 'interval', 60, {extra_vals}'seed', "
    "'2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')"
)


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


def _columns(sync_url: str) -> set[str]:
    return {str(row[1]) for row in _run(sync_url, "PRAGMA table_info(sensor)")}


def test_existing_check_gets_unknown(
    alembic_cfg: tuple[Config, str], copy_migrated_db: Callable[[Config, str], None]
) -> None:
    cfg, sync_url = alembic_cfg
    copy_migrated_db(cfg, _DOWN_REVISION)
    _run(
        sync_url,
        _INSERT.format(extra_cols="", extra_vals=""),
        id="7" * 32,
        name="disk-space",
    )

    command.upgrade(cfg, _REVISION)

    rows = _run(sync_url, "SELECT refused_sign_in_state FROM sensor WHERE id = :id", id="7" * 32)
    assert rows == [("unknown",)]


@pytest.mark.parametrize("value", ["unknown", "degraded", "critical"])
def test_check_takes_the_three_states(
    alembic_cfg: tuple[Config, str],
    copy_migrated_db: Callable[[Config, str], None],
    value: str,
) -> None:
    cfg, sync_url = alembic_cfg
    copy_migrated_db(cfg, _REVISION)
    _run(
        sync_url,
        _INSERT.format(extra_cols="refused_sign_in_state, ", extra_vals=":state, "),
        id="8" * 32,
        name="ok-value",
        state=value,
    )
    assert _run(sync_url, "SELECT refused_sign_in_state FROM sensor") == [(value,)]


@pytest.mark.parametrize("value", ["ok", "skip", "red"])
def test_check_refuses_other_states(
    alembic_cfg: tuple[Config, str],
    copy_migrated_db: Callable[[Config, str], None],
    value: str,
) -> None:
    cfg, sync_url = alembic_cfg
    copy_migrated_db(cfg, _REVISION)
    with pytest.raises(IntegrityError):
        _run(
            sync_url,
            _INSERT.format(extra_cols="refused_sign_in_state, ", extra_vals=":state, "),
            id="9" * 32,
            name="bad-value",
            state=value,
        )


def test_downgrade_then_upgrade_round_trips(
    alembic_cfg: tuple[Config, str], copy_migrated_db: Callable[[Config, str], None]
) -> None:
    cfg, sync_url = alembic_cfg
    copy_migrated_db(cfg, _REVISION)
    assert "refused_sign_in_state" in _columns(sync_url)

    command.downgrade(cfg, _DOWN_REVISION)
    assert "refused_sign_in_state" not in _columns(sync_url)

    command.upgrade(cfg, _REVISION)
    assert "refused_sign_in_state" in _columns(sync_url)
