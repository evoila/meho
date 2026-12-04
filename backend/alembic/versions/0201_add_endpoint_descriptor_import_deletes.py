# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Add ``import_deletes`` to ``endpoint_descriptor``.

Revision ID: 0201
Revises: 0200
Create Date: 2026-12-04

One nullable boolean column that the import of an API file fills. It is
true when the import found that the operation deletes: the verb is
``DELETE``, or the ``operationId`` or the last part of the path names a
delete. The suggestion of an operation's attributes reads it, so a person
who confirms "as suggested" confirms the import's own delete decision.

``NULL`` means the row was imported before this column existed, or is not
an imported operation. The next import of the API file writes the value.
An older build never reads the column, so a rollback is safe.

``downgrade()`` drops the column.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0201"
down_revision: str | None = "0200"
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
    """Add the column."""
    with op.batch_alter_table(_TABLE) as batch_op:
        batch_op.add_column(sa.Column("import_deletes", sa.Boolean(), nullable=True))


def downgrade() -> None:
    """Drop the column."""
    with op.batch_alter_table(_TABLE) as batch_op:
        batch_op.drop_column("import_deletes")
