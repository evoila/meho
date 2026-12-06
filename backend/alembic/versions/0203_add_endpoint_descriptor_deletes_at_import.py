# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Add the import's own delete decision to ``endpoint_descriptor``.

Revision ID: 0203
Revises: 0202
Create Date: 2026-12-06

One nullable column, ``deletes_at_import``. Each import of an API file writes
it for every operation: true when the verb is ``DELETE`` or a delete name is
in the ``operationId`` or the path, else false. The suggestion of the
attributes of an imported group reads it.

Existing rows start as ``NULL``. For them the suggestion reads the verb and
the path, until the connector's API file is imported again. An older build
never reads the column, so a rollback is safe.

``downgrade()`` drops the column.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0203"
down_revision: str | None = "0202"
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

_TABLE = "endpoint_descriptor"


def upgrade() -> None:
    """Add the nullable column."""
    with op.batch_alter_table(_TABLE) as batch_op:
        batch_op.add_column(sa.Column("deletes_at_import", sa.Boolean(), nullable=True))


def downgrade() -> None:
    """Drop the column."""
    with op.batch_alter_table(_TABLE) as batch_op:
        batch_op.drop_column("deletes_at_import")
