# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Behavioural tests for ``0197_add_targets_high_risk``.

The migration adds ``high_risk`` and ``high_risk_source`` to ``targets`` and
marks the live rows that are MEHO's own components with the source ``meho``.
``downgrade()`` removes both columns and keeps the rows.

Every step targets this migration's own revision (``0197``) and its
``down_revision`` (``0196``), never ``head``.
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

_REVISION = "0197"
_DOWN_REVISION = "0196"
_TENANT_ID = "b" * 32
_TS = "2026-11-30 12:00:00.000000"


@pytest.fixture
def alembic_cfg(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[tuple[Config, str]]:
    db_path = tmp_path / "migration_0197.db"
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


def _insert(sync_url: str, name: str, product: str, host: str, deleted: bool = False) -> None:
    _run(
        sync_url,
        "INSERT INTO targets (id, tenant_id, name, aliases, product, host, auth_model, "
        "vpn_required, verify_tls, extras, created_at, updated_at, deleted_at) VALUES "
        "(:id, :tenant, :name, '[]', :product, :host, 'shared_service_account', 0, 1, '{}', "
        ":ts, :ts, :deleted)",
        id=uuid.uuid4().hex,
        tenant=_TENANT_ID,
        name=name,
        product=product,
        host=host,
        ts=_TS,
        deleted=_TS if deleted else None,
    )


def test_the_migration_marks_meho_own_rows(
    alembic_cfg: tuple[Config, str], copy_migrated_db: Callable[[Config, str], None]
) -> None:
    cfg, sync_url = alembic_cfg
    copy_migrated_db(cfg, _DOWN_REVISION)
    _insert(sync_url, "store", "vault", "10.9.9.9")
    _insert(sync_url, "login", "keycloak", "KeyCloak.Test.")
    _insert(sync_url, "other-login", "keycloak", "other.test")
    _insert(sync_url, "web", "linux", "keycloak.test")
    _insert(sync_url, "gone", "vault", "10.9.9.8", deleted=True)

    command.upgrade(cfg, _REVISION)

    rows = _run(sync_url, "SELECT name, high_risk, high_risk_source FROM targets ORDER BY name")
    assert rows == [
        ("gone", 0, None),
        ("login", 1, "meho"),
        ("other-login", 0, None),
        ("store", 1, "meho"),
        ("web", 0, None),
    ]


def test_up_and_down_keep_the_rows(
    alembic_cfg: tuple[Config, str], copy_migrated_db: Callable[[Config, str], None]
) -> None:
    cfg, sync_url = alembic_cfg
    copy_migrated_db(cfg, _DOWN_REVISION)
    _insert(sync_url, "store", "vault", "10.9.9.9")

    command.upgrade(cfg, _REVISION)
    with pytest.raises(Exception, match="ck_targets_high_risk_source"):
        _run(sync_url, "UPDATE targets SET high_risk_source = 'someone'")

    command.downgrade(cfg, _DOWN_REVISION)
    engine = sa_create_engine(sync_url)
    try:
        columns = {c["name"] for c in inspect(engine).get_columns("targets")}
    finally:
        engine.dispose()
    assert {"high_risk", "high_risk_source"}.isdisjoint(columns)
    assert _run(sync_url, "SELECT name FROM targets") == [("store",)]
