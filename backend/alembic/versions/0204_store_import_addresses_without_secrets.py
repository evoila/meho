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

A text the import would refuse keeps what it shows, and gets a mark of the
whole text
(:func:`~meho_backplane.operations.ingest.spec_address.existing_stored_form`):

* with ``scheme://`` or ``//`` and a host MEHO reads: the head, the host and
  the path as stored, without a name and password, a query or a fragment;
* a label: the part in front of the first ``?`` or ``#``, after the last
  ``@`` in that part (nothing when an ``@`` follows the ``?`` or ``#``);
* anything else: ``unreadable-address``.

Two records of one scope that would get one stored form keep two by a second
mark, and the tags of their operations get the same form.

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

    It is the stored form of the import. A text the import would refuse (an
    address MEHO does not read fully, a label with ``@``, ``?`` or ``#``)
    gets the part in front of those signs and a mark of the whole text
    (:func:`~meho_backplane.operations.ingest.spec_address.existing_stored_form`),
    so the step stores no left-out part and deletes no row.
    """
    from meho_backplane.operations.ingest.spec_address import existing_stored_form

    done: dict[str, str] = {}

    def stored(address: str) -> str:
        if address not in done:
            done[address] = existing_stored_form(address)
        return done[address]

    return stored


def upgrade() -> None:
    """Write the stored form of each import address; delete nothing."""
    stored_spec_address = _stored_form()
    bind = op.get_bind()
    provenance = sa.table("spec_provenance", sa.column("id"), sa.column("uri"))
    uri_updates, again = _record_updates(bind, stored_spec_address)
    if uri_updates:
        bind.execute(
            sa.update(provenance)
            .where(provenance.c.id == sa.bindparam("row_id"))
            .values(uri=sa.bindparam("new_uri")),
            uri_updates,
        )

    descriptor = sa.table(
        "endpoint_descriptor",
        *(sa.column(name) for name in ("id", "tenant_id", "product", "version", "impl_id")),
        sa.column("source_kind", sa.Text()),
        sa.column("tags", sa.JSON().with_variant(postgresql.JSONB(), "postgresql")),
    )
    rows = bind.execute(sa.select(descriptor).where(descriptor.c.source_kind == "ingested")).all()
    tag_updates = []
    for row in rows:
        scope = (row.tenant_id, row.product, row.version, row.impl_id)

        def stored(text: str, scope: tuple[Any, ...] = scope) -> str:
            # A record that got a second mark: its operations carry the same form.
            return again.get((*scope, text)) or stored_spec_address(text)

        if isinstance(row.tags, list) and (new_tags := _stored_tags(row.tags, stored)) is not None:
            tag_updates.append({"row_id": row.id, "new_tags": new_tags})
    if tag_updates:
        bind.execute(
            sa.update(descriptor)
            .where(descriptor.c.id == sa.bindparam("row_id"))
            .values(tags=sa.bindparam("new_tags")),
            tag_updates,
        )


def _record_updates(
    bind: sa.engine.Connection, stored: Callable[[str], str]
) -> tuple[list[Any], dict[tuple[Any, ...], str]]:
    """The new address of each file record whose stored form differs.

    Two records of one scope could get one stored form. The second one then
    gets a mark of its whole old text as well, so the unique index holds and
    no row is deleted; the second value maps ``(scope, old text)`` to that
    form, so the tags of its operations get it too.
    """
    from meho_backplane.operations._validate import compute_address_mark

    provenance = sa.table(
        "spec_provenance",
        *(sa.column(name) for name in ("id", "tenant_id", "product", "version", "impl_id", "uri")),
    )
    rows = bind.execute(sa.select(provenance)).all()
    taken = {(row.tenant_id, row.product, row.version, row.impl_id, row.uri) for row in rows}
    updates = []
    again: dict[tuple[Any, ...], str] = {}
    for row in rows:
        new_uri = stored(row.uri)
        if new_uri == row.uri:
            continue
        scope = (row.tenant_id, row.product, row.version, row.impl_id)
        if (*scope, new_uri) in taken:
            new_uri += f";mark={compute_address_mark('again' + chr(10) + row.uri)}"
            again[(*scope, row.uri)] = new_uri
        taken.add((*scope, new_uri))
        updates.append({"row_id": row.id, "new_uri": new_uri})
    return updates, again


def downgrade() -> None:
    """Change nothing: the left-out parts are kept nowhere."""
