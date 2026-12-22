# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Behavioural tests for ``0215_drop_empty_first_site_tenant`` (#8057).

Every test targets this migration's own revision (``0215``) and its
``down_revision`` (``0214``), never ``head``.
"""

from __future__ import annotations

import asyncio
import importlib.util
import logging
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine as sa_create_engine
from sqlalchemy import text
from sqlalchemy.dialects import postgresql

from meho_backplane.db.engine import reset_engine_for_testing
from meho_backplane.db.migrations import alembic_config
from meho_backplane.settings import get_settings

_REVISION = "0215"
_DOWN_REVISION = "0214"
_FIRST_SITE_SLUG = "rdc-internal"
_DEFAULT_SLUG = "default"
_TS = "2026-12-20 12:00:00.000000"
_MIGRATION_PATH = (
    Path(__file__).resolve().parents[2]
    / "alembic"
    / "versions"
    / "0215_drop_empty_first_site_tenant.py"
)


def _load_migration_module(name: str = "migration_0215") -> Any:
    spec = importlib.util.spec_from_file_location(name, _MIGRATION_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def alembic_cfg(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[tuple[Config, str]]:
    db_path = tmp_path / "migration_0215.db"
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


def _run(sync_url: str, sql: str, **params: object) -> list[tuple[object, ...]]:
    engine = sa_create_engine(sync_url)
    try:
        with engine.begin() as conn:
            result = conn.execute(text(sql), params)
            return [tuple(row) for row in result] if result.returns_rows else []
    finally:
        engine.dispose()


def _tenant_id(sync_url: str, slug: str) -> str | None:
    rows = _run(sync_url, "SELECT id FROM tenant WHERE slug = :slug", slug=slug)
    return str(rows[0][0]) if rows else None


def _tenant_slugs(sync_url: str) -> set[str]:
    return {str(row[0]) for row in _run(sync_url, "SELECT slug FROM tenant")}


def _insert_target(sync_url: str, *, target_id: str, tenant_id: str, name: str) -> None:
    _run(
        sync_url,
        "INSERT INTO targets "
        "(id, tenant_id, name, aliases, product, host, auth_model, vpn_required, "
        "extras, created_at, updated_at, verify_tls, high_risk) "
        "VALUES (:id, :tid, :name, '[]', 'vmware', 'vc.example.test', "
        "'shared_service_account', 0, '{}', :ts, :ts, 1, 0)",
        id=target_id,
        tid=tenant_id,
        name=name,
        ts=_TS,
    )


def test_empty_first_site_tenant_is_removed_and_logged(
    alembic_cfg: tuple[Config, str],
    copy_migrated_db: Callable[[Config, str], None],
    capfd: pytest.CaptureFixture[str],
) -> None:
    """An empty 0018 tenant is deleted; unrelated tenants stay untouched; replay is safe."""
    cfg, sync_url = alembic_cfg
    copy_migrated_db(cfg, _DOWN_REVISION)

    # Add a second empty operator tenant to prove 0215 never touches other tenants.
    other_id = uuid.uuid4().hex
    _run(
        sync_url,
        "INSERT INTO tenant (id, slug, name, created_at) VALUES (:id, 'acme', 'Acme', :ts)",
        id=other_id,
        ts=_TS,
    )
    assert _tenant_id(sync_url, _FIRST_SITE_SLUG) is not None

    capfd.readouterr()
    command.upgrade(cfg, _REVISION)
    out = capfd.readouterr()
    combined = out.out + out.err

    assert _tenant_id(sync_url, _FIRST_SITE_SLUG) is None
    assert _tenant_slugs(sync_url) == {_DEFAULT_SLUG, "acme"}
    assert "0215 first-site tenant" in combined and "removed" in combined

    # Re-running (downgrade no-op + upgrade again) is safe and logs already absent.
    command.downgrade(cfg, _DOWN_REVISION)
    command.upgrade(cfg, _REVISION)
    replay = capfd.readouterr()
    replay_combined = replay.out + replay.err

    assert _tenant_id(sync_url, _FIRST_SITE_SLUG) is None
    assert _tenant_slugs(sync_url) == {_DEFAULT_SLUG, "acme"}
    assert "0215 first-site tenant" in replay_combined and "already absent" in replay_combined


def test_first_site_tenant_with_one_target_is_kept_unchanged(
    alembic_cfg: tuple[Config, str],
    copy_migrated_db: Callable[[Config, str], None],
    capfd: pytest.CaptureFixture[str],
) -> None:
    """When the 0018 tenant holds a target, both the tenant row and target survive."""
    cfg, sync_url = alembic_cfg
    copy_migrated_db(cfg, _DOWN_REVISION)

    tid = _tenant_id(sync_url, _FIRST_SITE_SLUG)
    assert tid is not None
    target_id = uuid.uuid4().hex
    _insert_target(sync_url, target_id=target_id, tenant_id=tid, name="lab-vc")

    capfd.readouterr()
    command.upgrade(cfg, _REVISION)
    out = capfd.readouterr()
    combined = out.out + out.err

    assert _tenant_id(sync_url, _FIRST_SITE_SLUG) == tid
    assert _run(sync_url, "SELECT name FROM targets WHERE id = :id", id=target_id) == [("lab-vc",)]
    assert "0215 first-site tenant" in combined
    assert "kept unchanged" in combined
    assert "targets.tenant_id" in combined


def test_first_site_tenant_with_non_fk_secondary_column_is_kept(
    alembic_cfg: tuple[Config, str],
    copy_migrated_db: Callable[[Config, str], None],
    capfd: pytest.CaptureFixture[str],
) -> None:
    """A row referencing the tenant via a non-FK column (entry_tenant_id) keeps the tenant."""
    cfg, sync_url = alembic_cfg
    copy_migrated_db(cfg, _DOWN_REVISION)

    tid = _tenant_id(sync_url, _FIRST_SITE_SLUG)
    default_tid = _tenant_id(sync_url, _DEFAULT_SLUG)
    assert tid is not None and default_tid is not None

    # Put the row's tenant_id on 'default' and only entry_tenant_id on 'rdc-internal'
    # to prove *_tenant_id columns beyond plain tenant_id are checked too.
    _run(
        sync_url,
        "INSERT INTO lesson_retrieval "
        "(id, tenant_id, store, entry_id, entry_tenant_id, agent_session_id, "
        "retrieved_at, expired, channel) "
        "VALUES (:id, :other_tid, 'kb', :entry_id, :tid, 'sess-1', :ts, 0, 'mcp')",
        id=uuid.uuid4().hex,
        other_tid=default_tid,
        entry_id=uuid.uuid4().hex,
        tid=tid,
        ts=_TS,
    )

    capfd.readouterr()
    command.upgrade(cfg, _REVISION)
    out = capfd.readouterr()
    combined = out.out + out.err

    assert _tenant_id(sync_url, _FIRST_SITE_SLUG) == tid
    assert "lesson_retrieval.entry_tenant_id" in combined
    assert "kept unchanged" in combined


def test_first_site_tenant_with_uppercase_hyphenated_uuid_is_kept(
    alembic_cfg: tuple[Config, str],
    copy_migrated_db: Callable[[Config, str], None],
) -> None:
    """SQLite rows storing uppercase hyphenated UUID text still count as in-use."""
    cfg, sync_url = alembic_cfg
    copy_migrated_db(cfg, _DOWN_REVISION)

    tid = _tenant_id(sync_url, _FIRST_SITE_SLUG)
    assert tid is not None
    upper_hyphenated = str(uuid.UUID(tid)).upper()
    _run(
        sync_url,
        "INSERT INTO tenant_policy (id, tenant_id, document, set_by_sub, set_at) "
        "VALUES (:id, :tid, 'version: 1', 'admin', :ts)",
        id=uuid.uuid4().hex,
        tid=upper_hyphenated,
        ts=_TS,
    )

    command.upgrade(cfg, _REVISION)

    assert _tenant_id(sync_url, _FIRST_SITE_SLUG) == tid


def test_empty_first_site_tenant_with_uppercase_id_is_removed(
    alembic_cfg: tuple[Config, str],
    copy_migrated_db: Callable[[Config, str], None],
    capfd: pytest.CaptureFixture[str],
) -> None:
    """An empty SQLite tenant row whose id is uppercase hex is still removed cleanly."""
    cfg, sync_url = alembic_cfg
    copy_migrated_db(cfg, _DOWN_REVISION)

    tid = _tenant_id(sync_url, _FIRST_SITE_SLUG)
    assert tid is not None
    _run(
        sync_url,
        "UPDATE tenant SET id = :upper_id WHERE slug = :slug",
        upper_id=tid.upper(),
        slug=_FIRST_SITE_SLUG,
    )

    capfd.readouterr()
    command.upgrade(cfg, _REVISION)
    out = capfd.readouterr()
    assert _tenant_id(sync_url, _FIRST_SITE_SLUG) is None
    assert "0215 first-site tenant" in (out.out + out.err)
    assert "removed" in (out.out + out.err)


def test_data_in_another_tenant_does_not_prevent_removing_empty_first_site_tenant(
    alembic_cfg: tuple[Config, str],
    copy_migrated_db: Callable[[Config, str], None],
) -> None:
    """Data in 'default' does not count as data in 'rdc-internal' (tenant isolation)."""
    cfg, sync_url = alembic_cfg
    copy_migrated_db(cfg, _DOWN_REVISION)

    default_tid = _tenant_id(sync_url, _DEFAULT_SLUG)
    assert default_tid is not None
    target_id = uuid.uuid4().hex
    _insert_target(sync_url, target_id=target_id, tenant_id=default_tid, name="default-vc")

    command.upgrade(cfg, _REVISION)

    assert _tenant_id(sync_url, _FIRST_SITE_SLUG) is None
    assert _tenant_id(sync_url, _DEFAULT_SLUG) == default_tid
    assert _run(sync_url, "SELECT name FROM targets WHERE id = :id", id=target_id) == [
        ("default-vc",)
    ]


def test_schema_discovery_covers_all_77_tables_and_78_columns(
    alembic_cfg: tuple[Config, str],
    copy_migrated_db: Callable[[Config, str], None],
) -> None:
    """Fail-closed sanity check: migration 0215 inspects all 77 tables / 78 columns."""
    cfg, sync_url = alembic_cfg
    copy_migrated_db(cfg, _DOWN_REVISION)

    mod = _load_migration_module("migration_0215_discover")
    engine = sa_create_engine(sync_url)
    try:
        with engine.connect() as conn:
            refs = mod._discover_tenant_columns(conn)
    finally:
        engine.dispose()

    discovered_pairs = {(r.table, r.column) for r in refs}
    discovered_tables = {r.table for r in refs}
    # Independently verify every table in the live rev-0214 schema that holds
    # a tenant FK or tenant-id column is included in _discover_tenant_columns.
    engine2 = sa_create_engine(sync_url)
    try:
        insp = sa.inspect(engine2)
        expected_pairs: set[tuple[str, str]] = set()
        for t in insp.get_table_names():
            if t in ("tenant", "alembic_version"):
                continue
            for fk in insp.get_foreign_keys(t):
                if fk.get("referred_table") == "tenant":
                    for c in fk.get("constrained_columns") or ():
                        expected_pairs.add((t, str(c)))
            for col in insp.get_columns(t):
                cname = str(col["name"])
                if cname.lower() == "tenant_id" or cname.lower().endswith("_tenant_id"):
                    expected_pairs.add((t, cname))
    finally:
        engine2.dispose()

    assert discovered_pairs == expected_pairs
    assert len(discovered_tables) == 77
    assert len(refs) == 78
    assert ("lesson_retrieval", "entry_tenant_id") in discovered_pairs


def test_schema_discovery_fails_closed_when_core_tables_missing(tmp_path: Path) -> None:
    """If schema inspection misses core tables (targets, audit_log), fail closed."""
    mod = _load_migration_module("migration_0215_empty")
    empty_db = tmp_path / "empty.db"
    engine = sa_create_engine(f"sqlite:///{empty_db}")
    try:
        with engine.connect() as conn, pytest.raises(RuntimeError, match="failed closed"):
            mod._discover_tenant_columns(conn)
    finally:
        engine.dispose()


def test_unsupported_column_type_fails_closed() -> None:
    """An integer or uuid[] tenant column fails closed instead of running an unsafe query."""
    mod = _load_migration_module("migration_0215_types")
    with pytest.raises(RuntimeError, match="unsupported tenant-reference column type"):
        mod._classify_column_type("INTEGER", is_postgres=True, display_name="x.tenant_id")
    with pytest.raises(RuntimeError, match="unsupported tenant-reference column type"):
        mod._classify_column_type("uuid[]", is_postgres=True, display_name="x.tenant_id")
    assert (
        mod._classify_column_type("UUID", is_postgres=True, display_name="targets.tenant_id")
        == "uuid"
    )
    assert (
        mod._classify_column_type("CHAR(32)", is_postgres=False, display_name="targets.tenant_id")
        == "text"
    )


def test_postgres_path_locks_row_checks_cross_schema_fks_and_rowcount(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """PG path locks FOR UPDATE, checks cross-schema FKs, binds UUIDs, checks rowcount."""
    mod = _load_migration_module("migration_0215_pg")
    tid = uuid.uuid4()
    executed: list[tuple[str, dict[str, Any]]] = []

    class _FakeResult:
        def __init__(
            self,
            *,
            scalar_val: Any = None,
            rows: list[tuple[Any, ...]] | None = None,
            rowcount: int = 0,
        ) -> None:
            self._scalar = scalar_val
            self._rows = rows or []
            self.rowcount = rowcount

        def scalar(self) -> Any:
            return self._scalar

        def first(self) -> tuple[Any, ...] | None:
            return self._rows[0] if self._rows else None

        def all(self) -> list[tuple[Any, ...]]:
            return list(self._rows)

    class _FakePgConn:
        dialect = postgresql.dialect()

        def __init__(self, *, cross_schema_hit: bool, delete_rowcount: int) -> None:
            self._cross_schema_hit = cross_schema_hit
            self._delete_rowcount = delete_rowcount

        def execute(self, stmt: Any, params: dict[str, Any] | None = None) -> _FakeResult:
            if isinstance(stmt, sa.sql.Executable) and not isinstance(stmt, sa.TextClause):
                compiled = stmt.compile(dialect=self.dialect)
                sql_text = str(compiled)
                bound = dict(compiled.params)
            else:
                sql_text = str(stmt)
                bound = dict(params or {})
            executed.append((sql_text, bound))
            if "FROM tenant WHERE slug = :slug FOR UPDATE" in sql_text:
                return _FakeResult(scalar_val=tid)
            if "SELECT current_schema()" in sql_text:
                return _FakeResult(scalar_val="public")
            if "FROM pg_constraint" in sql_text:
                return _FakeResult(rows=[("audit_ext", "extra_refs", "tenant_id", "uuid", "id")])
            if '"audit_ext"."extra_refs"' in sql_text:
                return _FakeResult(rows=[(1,)] if self._cross_schema_hit else [])
            if sql_text.startswith("SELECT ") and "FROM " in sql_text:
                return _FakeResult(rows=[])
            if sql_text.startswith("DELETE FROM tenant"):
                return _FakeResult(rowcount=self._delete_rowcount)
            raise AssertionError(f"unexpected SQL: {sql_text}")

    class _FakeInspector:
        def get_table_names(self) -> list[str]:
            return ["targets", "audit_log"]

        def get_foreign_keys(self, table: str) -> list[dict[str, Any]]:
            return []

        def get_columns(self, table: str) -> list[dict[str, Any]]:
            return [{"name": "tenant_id", "type": sa.Uuid()}]

    monkeypatch.setattr(mod.sa, "inspect", lambda _bind: _FakeInspector())

    # Case 1: cross-schema FK table holds a row -> kept unchanged, NO DELETE executed.
    conn_keep = _FakePgConn(cross_schema_hit=True, delete_rowcount=1)
    monkeypatch.setattr(mod.op, "get_bind", lambda: conn_keep)
    executed.clear()
    with caplog.at_level(logging.INFO, logger="alembic.runtime.migration"):
        mod.upgrade()
    assert any("FOR UPDATE" in sql for sql, _ in executed)
    assert any(
        '"audit_ext"."extra_refs"' in sql and tid in bound.values() for sql, bound in executed
    )
    assert not any(sql.startswith("DELETE FROM tenant") for sql, _ in executed)
    assert any("audit_ext.extra_refs.tenant_id" in r.getMessage() for r in caplog.records)

    # Case 2: empty everywhere but DELETE rowcount=0 -> fails closed (unexpected rowcount).
    caplog.clear()
    conn_zero = _FakePgConn(cross_schema_hit=False, delete_rowcount=0)
    monkeypatch.setattr(mod.op, "get_bind", lambda: conn_zero)
    executed.clear()
    with pytest.raises(RuntimeError, match="expected to delete 1 tenant row"):
        mod.upgrade()
    assert any(
        sql.startswith("DELETE FROM tenant") and bound.get("tid") == tid for sql, bound in executed
    )

    # Case 3: foreign key pointing at a 'tenant' table in another schema is ignored in
    # current-schema inspection (only the current schema's tenant table counts).
    class _OtherSchemaFkInspector:
        def get_table_names(self) -> list[str]:
            return ["targets", "audit_log", "other_ref"]

        def get_foreign_keys(self, table: str) -> list[dict[str, Any]]:
            if table == "other_ref":
                return [
                    {
                        "referred_schema": "unrelated_schema",
                        "referred_table": "tenant",
                        "constrained_columns": ["external_id"],
                        "referred_columns": ["id"],
                    }
                ]
            return []

        def get_columns(self, table: str) -> list[dict[str, Any]]:
            if table == "other_ref":
                return [{"name": "external_id", "type": sa.Integer()}]
            return [{"name": "tenant_id", "type": sa.Uuid()}]

    monkeypatch.setattr(mod.sa, "inspect", lambda _bind: _OtherSchemaFkInspector())
    conn_ok = _FakePgConn(cross_schema_hit=False, delete_rowcount=1)
    monkeypatch.setattr(mod.op, "get_bind", lambda: conn_ok)
    executed.clear()
    mod.upgrade()
    assert not any("other_ref" in sql for sql, _ in executed)


def _docker_socket_present() -> bool:
    for candidate in (Path("/var/run/docker.sock"), Path.home() / ".docker/run/docker.sock"):
        if candidate.exists():
            return True
    return False


@pytest.mark.skipif(not _docker_socket_present(), reason="Docker unavailable in this environment")
def test_postgres_real_empty_drop_and_cross_schema_cascade_keep(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real PG16 test: cross-schema ON DELETE CASCADE FK keeps tenant; empty drops cleanly."""
    from sqlalchemy.ext.asyncio import create_async_engine
    from testcontainers.postgres import PostgresContainer

    from tests._container_ready import start_test_container
    from tests._pgvector_image import pgvector_test_image

    async def _pg_run(url: str, sql: str, **params: object) -> list[tuple[object, ...]]:
        engine = create_async_engine(url)
        try:
            async with engine.begin() as conn:
                result = await conn.execute(text(sql), params)
                return [tuple(row) for row in result] if result.returns_rows else []
        finally:
            await engine.dispose()

    image = pgvector_test_image()
    pg = start_test_container(lambda: PostgresContainer(image), image=image, what="pgvector")
    try:
        sync_url = pg.get_connection_url()
        async_url = sync_url.replace("postgresql+psycopg2://", "postgresql+asyncpg://", 1)
        if async_url == sync_url:
            async_url = sync_url.replace("postgresql://", "postgresql+asyncpg://", 1)

        monkeypatch.setenv("DATABASE_URL", async_url)
        monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
        monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
        monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
        get_settings.cache_clear()
        reset_engine_for_testing()

        cfg = alembic_config()
        cfg.set_main_option("sqlalchemy.url", async_url)
        command.upgrade(cfg, _DOWN_REVISION)

        rows = asyncio.run(
            _pg_run(async_url, "SELECT id FROM tenant WHERE slug = :slug", slug=_FIRST_SITE_SLUG)
        )
        assert len(rows) == 1
        tid = str(rows[0][0])

        # Create a cross-schema ON DELETE CASCADE FK holding one row for rdc-internal.
        asyncio.run(_pg_run(async_url, "CREATE SCHEMA audit_ext"))
        asyncio.run(
            _pg_run(
                async_url,
                "CREATE TABLE audit_ext.extra_refs ("
                "id integer PRIMARY KEY, "
                "tenant_id uuid NOT NULL REFERENCES public.tenant(id) ON DELETE CASCADE)",
            )
        )
        asyncio.run(
            _pg_run(
                async_url,
                "INSERT INTO audit_ext.extra_refs (id, tenant_id) VALUES (1, CAST(:tid AS uuid))",
                tid=tid,
            )
        )

        # Pass 1: cross-schema row keeps rdc-internal and its child row intact.
        command.upgrade(cfg, _REVISION)
        kept = asyncio.run(
            _pg_run(async_url, "SELECT id FROM tenant WHERE slug = :slug", slug=_FIRST_SITE_SLUG)
        )
        assert len(kept) == 1 and str(kept[0][0]) == tid
        assert asyncio.run(_pg_run(async_url, "SELECT COUNT(*) FROM audit_ext.extra_refs")) == [
            (1,)
        ]

        # Pass 2: remove the cross-schema row, rewind to 0214, re-run 0215 -> drops cleanly.
        asyncio.run(_pg_run(async_url, "DELETE FROM audit_ext.extra_refs"))
        command.downgrade(cfg, _DOWN_REVISION)
        command.upgrade(cfg, _REVISION)
        after = asyncio.run(
            _pg_run(async_url, "SELECT id FROM tenant WHERE slug = :slug", slug=_FIRST_SITE_SLUG)
        )
        default_after = asyncio.run(
            _pg_run(async_url, "SELECT id FROM tenant WHERE slug = :slug", slug=_DEFAULT_SLUG)
        )
        assert after == []
        assert len(default_after) == 1
    finally:
        get_settings.cache_clear()
        reset_engine_for_testing()
        pg.stop()
