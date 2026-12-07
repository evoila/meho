# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Store the address of each imported API file in its clean form.

Revision ID: 0204
Revises: 0203
Create Date: 2026-12-07

MEHO keeps the address of an imported API file in two places:

* the tags of each imported operation (``endpoint_descriptor.tags``): the
  ``spec:<address>`` tag at the end, and a tag with the bare address;
* the stored file record (``spec_provenance.uri``), with the file's SHA-256.

The import now stores the clean form of the address: no user part
(``user:password@``), no query string and no fragment. This migration
writes the clean form into the rows of earlier imports.

* Tags: only the two address tags of an ingested operation change. Every
  other tag stays as it is.
* File records: when two records of one connector scope have the same
  clean address (for example the same file with two tokens), the newest
  record stays, under the clean address, and the others are removed. The
  index on ``(scope, uri)`` is unique, so one record per address is all it
  can hold.

The migration writes no log line, so no address reaches a log.

The clean form comes from
:func:`meho_backplane.operations.ingest.spec_address.clean_spec_address`.
It is imported inside ``upgrade()`` on purpose: it is a pure function, not
an ORM model, and one copy of it keeps this step and the import in
agreement.

``downgrade()`` changes nothing: the removed parts of an address are not
kept anywhere, and the clean form works with an older build.
"""

from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Any

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "0204"
down_revision: str | None = "0203"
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

_SPEC_TAG_PREFIX = "spec:"


def _clean_tags(tags: list[Any], clean_address: Callable[[str], str]) -> list[Any] | None:
    """The tags with a clean address, or ``None`` when they are already clean."""
    if not tags or not isinstance(tags[-1], str) or not tags[-1].startswith(_SPEC_TAG_PREFIX):
        return None
    source = tags[-1][len(_SPEC_TAG_PREFIX) :]
    clean = clean_address(source)
    if clean == source:
        return None
    return [clean if tag == source else tag for tag in tags[:-1]] + [f"{_SPEC_TAG_PREFIX}{clean}"]


def _clean_descriptor_tags(bind: sa.engine.Connection, clean_address: Callable[[str], str]) -> None:
    descriptor = sa.table(
        "endpoint_descriptor",
        sa.column("id", sa.Uuid()),
        sa.column("source_kind", sa.Text()),
        sa.column("tags", sa.JSON().with_variant(postgresql.JSONB(), "postgresql")),
    )
    rows = bind.execute(
        sa.select(descriptor.c.id, descriptor.c.tags).where(descriptor.c.source_kind == "ingested")
    ).all()
    updates = [
        {"row_id": row_id, "new_tags": new_tags}
        for row_id, tags in rows
        if isinstance(tags, list) and (new_tags := _clean_tags(tags, clean_address)) is not None
    ]
    if updates:
        bind.execute(
            sa.update(descriptor)
            .where(descriptor.c.id == sa.bindparam("row_id"))
            .values(tags=sa.bindparam("new_tags")),
            updates,
        )


def _newest_first(row: sa.Row[Any]) -> tuple[datetime, str]:
    ingested_at: datetime = row.ingested_at
    return (ingested_at.replace(tzinfo=None), str(row.id))


def _clean_provenance(bind: sa.engine.Connection, clean_address: Callable[[str], str]) -> None:
    provenance = sa.table(
        "spec_provenance",
        sa.column("id", sa.Uuid()),
        sa.column("tenant_id", sa.Uuid()),
        sa.column("product", sa.Text()),
        sa.column("version", sa.Text()),
        sa.column("impl_id", sa.Text()),
        sa.column("uri", sa.Text()),
        sa.column("ingested_at", sa.DateTime(timezone=True)),
    )
    rows = bind.execute(sa.select(provenance)).all()
    by_address: dict[tuple[Any, ...], list[sa.Row[Any]]] = {}
    for row in rows:
        key = (row.tenant_id, row.product, row.version, row.impl_id, clean_address(row.uri))
        by_address.setdefault(key, []).append(row)

    removed: list[Any] = []
    renamed: list[dict[str, Any]] = []
    for key, group in by_address.items():
        if all(row.uri == key[-1] for row in group):
            continue
        keep, *others = sorted(group, key=_newest_first, reverse=True)
        removed.extend(row.id for row in others)
        if keep.uri != key[-1]:
            renamed.append({"row_id": keep.id, "new_uri": key[-1]})

    # Remove first: the unique index on (scope, uri) holds one record per address.
    if removed:
        bind.execute(sa.delete(provenance).where(provenance.c.id.in_(removed)))
    if renamed:
        bind.execute(
            sa.update(provenance)
            .where(provenance.c.id == sa.bindparam("row_id"))
            .values(uri=sa.bindparam("new_uri")),
            renamed,
        )


def upgrade() -> None:
    """Write the clean form of each stored import address."""
    from meho_backplane.operations.ingest.spec_address import clean_spec_address

    bind = op.get_bind()
    _clean_descriptor_tags(bind, clean_spec_address)
    _clean_provenance(bind, clean_spec_address)


def downgrade() -> None:
    """Change nothing: the removed parts of an address are kept nowhere."""
