# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Store the address of each imported API file in its stored form.

Revision ID: 0204
Revises: 0203
Create Date: 2026-12-07

MEHO keeps the address of an imported API file in the tags of each imported
operation (the ``spec:<address>`` tag at the end, and a tag with the bare
address) and in the stored file record (``spec_provenance.uri``). The import
keeps the stored form of the address
(:func:`meho_backplane.operations.ingest.spec_address.stored_spec_address`):
no user part (a name and a password in front of the host), no query string
and no fragment, and a keyed mark in their place when something was left
out. This step writes that form into the rows of earlier imports.

* Tags: only the two address tags of an ingested operation change.
* File records: each record gets the stored form of its own address.
  Two records whose addresses differ only in a left-out part get two
  different marks, so both stay, each with its own checksum.

An address the import would refuse (one the web library cannot read)
becomes ``unreadable address`` and the mark of the whole address.

The step deletes no row and writes no log line. It makes each mark with the
key the running pods use: the Helm chart gives ``PARAMS_HASH_KEY`` from one
Secret to the backplane and to the containers that run migrations. The
function is imported inside ``upgrade()`` on purpose: one copy keeps this
step and the import in agreement.

``downgrade()`` changes nothing: the left-out parts are kept nowhere, so the
old addresses cannot be written back. The stored form works with an older
build.
"""

from collections.abc import Callable, Sequence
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


def _stored_tags(tags: list[Any], stored: Callable[[str], str]) -> list[Any] | None:
    """The tags with the stored address, or ``None`` when nothing changes."""
    if not tags or not isinstance(tags[-1], str) or not tags[-1].startswith(_SPEC_TAG_PREFIX):
        return None
    source = tags[-1][len(_SPEC_TAG_PREFIX) :]
    new = stored(source)
    if new == source:
        return None
    return [new if tag == source else tag for tag in tags[:-1]] + [f"{_SPEC_TAG_PREFIX}{new}"]


def _stored_form() -> Callable[[str], str]:
    """The stored form for this step, worked out once per address.

    An address the import would refuse gets a fixed text and the mark of the
    whole address, so the step stores no part of it and deletes nothing.
    """
    from meho_backplane.operations._validate import compute_address_mark
    from meho_backplane.operations.ingest.spec_address import (
        UnreadableSpecAddressError,
        stored_spec_address,
    )

    done: dict[str, str] = {}

    def stored(address: str) -> str:
        if address not in done:
            try:
                done[address] = stored_spec_address(address)
            except UnreadableSpecAddressError:
                done[address] = f"unreadable address;mark={compute_address_mark(address)}"
        return done[address]

    return stored


def upgrade() -> None:
    """Write the stored form of each import address; delete nothing."""
    stored_spec_address = _stored_form()
    bind = op.get_bind()
    descriptor = sa.table(
        "endpoint_descriptor",
        sa.column("id", sa.Uuid()),
        sa.column("source_kind", sa.Text()),
        sa.column("tags", sa.JSON().with_variant(postgresql.JSONB(), "postgresql")),
    )
    rows = bind.execute(
        sa.select(descriptor.c.id, descriptor.c.tags).where(descriptor.c.source_kind == "ingested")
    ).all()
    tag_updates = [
        {"row_id": row_id, "new_tags": new_tags}
        for row_id, tags in rows
        if isinstance(tags, list)
        and (new_tags := _stored_tags(tags, stored_spec_address)) is not None
    ]
    if tag_updates:
        bind.execute(
            sa.update(descriptor)
            .where(descriptor.c.id == sa.bindparam("row_id"))
            .values(tags=sa.bindparam("new_tags")),
            tag_updates,
        )

    provenance = sa.table(
        "spec_provenance", sa.column("id", sa.Uuid()), sa.column("uri", sa.Text())
    )
    uri_updates = [
        {"row_id": row_id, "new_uri": new_uri}
        for row_id, uri in bind.execute(sa.select(provenance.c.id, provenance.c.uri)).all()
        if (new_uri := stored_spec_address(uri)) != uri
    ]
    if uri_updates:
        bind.execute(
            sa.update(provenance)
            .where(provenance.c.id == sa.bindparam("row_id"))
            .values(uri=sa.bindparam("new_uri")),
            uri_updates,
        )


def downgrade() -> None:
    """Change nothing: the left-out parts are kept nowhere."""
