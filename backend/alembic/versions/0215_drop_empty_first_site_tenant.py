# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Remove the first-site tenant from step 0018 when it holds no data.

Revision ID: 0215
Revises: 0214
Create Date: 2026-12-21

This migration only changes data. It changes no table.

Database step ``0018`` created a tenant named after the first site that ran
MEHO (slug ``rdc-internal``). Step ``0028`` removed the seeded rules of
``0018`` and kept the tenant row on purpose so installs that already stored
data under that tenant would not orphan rows.

Every install runs the same check inside the migration transaction:

1. Lock the ``rdc-internal`` row on PostgreSQL (``SELECT id ... FOR UPDATE``)
   so concurrent foreign-key inserts or deletes cannot race the scan.
2. Inspect every table in the current schema for foreign keys pointing at
   ``tenant`` and for ``tenant_id`` / ``*_tenant_id`` columns (77 tables /
   78 columns as of revision ``0214``). On PostgreSQL, also query
   ``pg_constraint`` across **all schemas** so any cross-schema foreign key
   pointing at ``tenant`` (including ``ON DELETE CASCADE``) is checked too.
3. Fail closed if inspection misses expected core tables (``targets``,
   ``audit_log``) or finds an unsupported non-UUID/non-text column type.
4. If any checked column holds a row for the ``0018`` tenant, leave the
   tenant and all of its data untouched and log which table held data.
5. Otherwise delete that exact tenant row (verifying ``rowcount == 1``) and
   log that it was removed. Other tenants (including ``default`` and any
   operator-created tenants) are never touched.

Safe to run twice: the second run finds the row absent (or still in use)
and makes no change. ``downgrade()`` is an intentional no-op and never
re-creates the first-site tenant.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from typing import Final, Literal, NamedTuple

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0215"
down_revision: str | None = "0214"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Alembic reads these names itself. List them in __all__, so the code-quality
# check does not report them as unused globals. Keep a plain list of strings
# with no type annotation: the check reads only that form.
__all__ = [
    "branch_labels",
    "depends_on",
    "down_revision",
    "downgrade",
    "revision",
    "upgrade",
]

# Alembic's own logger: alembic.ini shows its INFO lines.
_LOG: Final = logging.getLogger("alembic.runtime.migration")

_FIRST_SITE_TENANT_SLUG: Final[str] = "rdc-internal"
_SKIP_TABLES: Final[frozenset[str]] = frozenset({"tenant", "alembic_version"})

_PG_CROSS_SCHEMA_FKS: Final[sa.TextClause] = sa.text(
    """
    SELECT
        ns.nspname AS schema_name,
        cls.relname AS table_name,
        att.attname AS column_name,
        format_type(att.atttypid, att.atttypmod) AS column_type,
        ref_att.attname AS referred_column
    FROM pg_constraint con
    JOIN pg_class cls ON cls.oid = con.conrelid
    JOIN pg_namespace ns ON ns.oid = cls.relnamespace
    JOIN LATERAL unnest(con.conkey, con.confkey) WITH ORDINALITY
        AS cols(local_attnum, ref_attnum, ord) ON TRUE
    JOIN pg_attribute att
        ON att.attrelid = con.conrelid AND att.attnum = cols.local_attnum
    JOIN pg_attribute ref_att
        ON ref_att.attrelid = con.confrelid AND ref_att.attnum = cols.ref_attnum
    WHERE con.contype = 'f'
      AND con.confrelid = to_regclass(format('%I.tenant', current_schema()))
    ORDER BY ns.nspname, cls.relname, att.attname
    """
)


class _TenantColumnRef(NamedTuple):
    schema: str | None
    table: str
    column: str
    value_kind: Literal["uuid", "text"]
    referred_column: Literal["id", "slug"] = "id"

    @property
    def display_name(self) -> str:
        prefix = f"{self.schema}." if self.schema else ""
        return f"{prefix}{self.table}.{self.column}"


def _coerce_uuid(raw: object) -> uuid.UUID:
    if isinstance(raw, uuid.UUID):
        return raw
    return uuid.UUID(str(raw))


def _classify_column_type(
    type_str: str,
    *,
    is_postgres: bool,
    display_name: str,
) -> Literal["uuid", "text"]:
    upper = type_str.upper()
    if is_postgres and "UUID" in upper and "[]" not in upper:
        return "uuid"
    if any(tok in upper for tok in ("CHAR", "TEXT", "VARCHAR", "STRING", "CLOB")) and (
        "[]" not in upper
    ):
        return "text"
    raise RuntimeError(
        f"0215 failed closed: unsupported tenant-reference column type "
        f"{type_str!r} on {display_name}"
    )


def _discover_tenant_columns(bind: sa.Connection) -> list[_TenantColumnRef]:
    """Return sorted tenant-referencing columns across the live schema(s).

    Inspects every table in the current schema (excluding ``tenant`` and
    ``alembic_version``) for foreign keys to ``tenant`` and ``tenant_id`` /
    ``*_tenant_id`` columns. On PostgreSQL, also scans ``pg_constraint`` across
    every schema so cross-schema foreign keys pointing at ``tenant`` are never
    missed. Fails closed if core tables (``targets``, ``audit_log``) are absent
    or if a discovered column has an unsupported type.
    """
    insp = sa.inspect(bind)
    is_postgres = bind.dialect.name == "postgresql"
    current_schema: str | None = (
        str(bind.execute(sa.text("SELECT current_schema()")).scalar() or "public")
        if is_postgres
        else None
    )
    refs_by_key: dict[tuple[str | None, str, str], _TenantColumnRef] = {}
    seen_tables: set[str] = set()

    for table in sorted(insp.get_table_names()):
        if table in _SKIP_TABLES:
            continue
        fk_referred_col: dict[str, Literal["id", "slug"]] = {}
        for fk in insp.get_foreign_keys(table):
            if fk.get("referred_table") != "tenant":
                continue
            ref_schema = fk.get("referred_schema")
            if ref_schema not in (None, current_schema):
                continue
            local_cols = list(fk.get("constrained_columns") or ())
            ref_cols = list(fk.get("referred_columns") or ())
            for idx, col_name in enumerate(local_cols):
                ref_name = str(ref_cols[idx]).lower() if idx < len(ref_cols) else "id"
                if ref_name not in ("id", "slug"):
                    raise RuntimeError(
                        f"0215 failed closed: FK {table}.{col_name} references "
                        f"unexpected tenant column {ref_name!r}"
                    )
                fk_referred_col[str(col_name)] = "slug" if ref_name == "slug" else "id"

        for col in insp.get_columns(table):
            name = str(col["name"])
            lower = name.lower()
            is_fk = name in fk_referred_col
            if is_fk or lower == "tenant_id" or lower.endswith("_tenant_id"):
                display_name = f"{table}.{name}"
                value_kind = _classify_column_type(
                    str(col.get("type", "")),
                    is_postgres=is_postgres,
                    display_name=display_name,
                )
                ref = _TenantColumnRef(
                    schema=None,
                    table=table,
                    column=name,
                    value_kind=value_kind,
                    referred_column=fk_referred_col.get(name, "id"),
                )
                refs_by_key[(None, table, name)] = ref
                seen_tables.add(table)

    if is_postgres:
        assert current_schema is not None
        for row in bind.execute(_PG_CROSS_SCHEMA_FKS).all():
            schema_name = str(row[0])
            table_name = str(row[1])
            col_name = str(row[2])
            col_type = str(row[3])
            ref_col_raw = str(row[4]).lower()
            if schema_name == current_schema and table_name in _SKIP_TABLES:
                continue
            if ref_col_raw not in ("id", "slug"):
                raise RuntimeError(
                    f"0215 failed closed: FK {schema_name}.{table_name}.{col_name} "
                    f"references unexpected tenant column {ref_col_raw!r}"
                )
            key_schema: str | None = None if schema_name == current_schema else schema_name
            if (key_schema, table_name, col_name) in refs_by_key:
                continue
            display_name = f"{schema_name}.{table_name}.{col_name}"
            value_kind = _classify_column_type(
                col_type,
                is_postgres=True,
                display_name=display_name,
            )
            refs_by_key[(key_schema, table_name, col_name)] = _TenantColumnRef(
                schema=key_schema,
                table=table_name,
                column=col_name,
                value_kind=value_kind,
                referred_column="slug" if ref_col_raw == "slug" else "id",
            )
            if key_schema is None:
                seen_tables.add(table_name)

    if not refs_by_key or "targets" not in seen_tables or "audit_log" not in seen_tables:
        raise RuntimeError(
            "0215 failed closed: schema inspection did not discover expected "
            "tenant-referencing tables (targets, audit_log)"
        )
    return sorted(
        refs_by_key.values(),
        key=lambda r: (r.schema or "", r.table, r.column),
    )


def _column_has_tenant_row(
    bind: sa.Connection,
    *,
    ref: _TenantColumnRef,
    tenant_id: uuid.UUID,
    tenant_slug: str,
) -> bool:
    preparer = bind.dialect.identifier_preparer
    quoted_table = (
        f"{preparer.quote_identifier(ref.schema)}.{preparer.quote_identifier(ref.table)}"
        if ref.schema
        else preparer.quote_identifier(ref.table)
    )
    quoted_col = preparer.quote_identifier(ref.column)

    if ref.referred_column == "slug":
        row = bind.execute(
            sa.text(f"SELECT 1 FROM {quoted_table} WHERE {quoted_col} = :slug LIMIT 1"),
            {"slug": tenant_slug},
        ).first()
    elif ref.value_kind == "uuid":
        row = bind.execute(
            sa.text(f"SELECT 1 FROM {quoted_table} WHERE {quoted_col} = :tid LIMIT 1"),
            {"tid": tenant_id},
        ).first()
    else:
        row = bind.execute(
            sa.text(
                f"SELECT 1 FROM {quoted_table} "
                f"WHERE LOWER({quoted_col}) IN (:tid_hex, :tid_str) LIMIT 1"
            ),
            {"tid_hex": tenant_id.hex.lower(), "tid_str": str(tenant_id).lower()},
        ).first()
    return row is not None


def upgrade() -> None:
    """Drop the 0018 first-site tenant row if and only if no table references it."""
    bind = op.get_bind()
    is_postgres = bind.dialect.name == "postgresql"

    lookup_sql = (
        "SELECT id FROM tenant WHERE slug = :slug FOR UPDATE"
        if is_postgres
        else "SELECT id FROM tenant WHERE slug = :slug"
    )
    raw_id = bind.execute(
        sa.text(lookup_sql),
        {"slug": _FIRST_SITE_TENANT_SLUG},
    ).scalar()
    if raw_id is None:
        _LOG.info(
            "0215 first-site tenant %r already absent; nothing to do",
            _FIRST_SITE_TENANT_SLUG,
        )
        return

    tenant_id = _coerce_uuid(raw_id)
    refs = _discover_tenant_columns(bind)
    for ref in refs:
        if _column_has_tenant_row(
            bind,
            ref=ref,
            tenant_id=tenant_id,
            tenant_slug=_FIRST_SITE_TENANT_SLUG,
        ):
            _LOG.info(
                "0215 first-site tenant %r is in use (data found in %s); kept unchanged",
                _FIRST_SITE_TENANT_SLUG,
                ref.display_name,
            )
            return

    if is_postgres:
        result = bind.execute(
            sa.text("DELETE FROM tenant WHERE id = :tid AND slug = :slug"),
            {"tid": tenant_id, "slug": _FIRST_SITE_TENANT_SLUG},
        )
    else:
        result = bind.execute(
            sa.text("DELETE FROM tenant WHERE LOWER(id) IN (:tid_hex, :tid_str) AND slug = :slug"),
            {
                "tid_hex": tenant_id.hex.lower(),
                "tid_str": str(tenant_id).lower(),
                "slug": _FIRST_SITE_TENANT_SLUG,
            },
        )
    deleted = result.rowcount
    if deleted != 1:
        raise RuntimeError(
            f"0215 failed closed: expected to delete 1 tenant row for "
            f"{_FIRST_SITE_TENANT_SLUG!r}, got rowcount={deleted}"
        )

    tables_checked = len({(r.schema, r.table) for r in refs})
    _LOG.info(
        "0215 first-site tenant %r held no data across %d columns in %d tables; removed",
        _FIRST_SITE_TENANT_SLUG,
        len(refs),
        tables_checked,
    )


def downgrade() -> None:
    """Nothing to undo: never re-create the first-site tenant."""
