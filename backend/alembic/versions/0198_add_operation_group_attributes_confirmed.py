# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Add who confirmed the attributes of an operation group, and when.

Revision ID: 0198
Revises: 0197
Create Date: 2026-11-29

Two nullable columns on ``operation_group``:

* ``attributes_confirmed_by`` -- the ``sub`` of the person who confirmed the
  nine attributes of every imported operation of the group, or
  ``pack:<product>/<version>`` when the catalog entry of a connector pack
  declared them.
* ``attributes_confirmed_at`` -- when that happened.

``NULL`` in both means nobody confirmed the group. Existing rows start as
``NULL``. No decision reads the columns, so a rollback is safe.

``downgrade()`` drops both columns.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0198"
down_revision: str | None = "0197"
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

_TABLE = "operation_group"


def upgrade() -> None:
    """Add the two columns, each nullable."""
    with op.batch_alter_table(_TABLE) as batch_op:
        batch_op.add_column(sa.Column("attributes_confirmed_by", sa.Text(), nullable=True))
        batch_op.add_column(
            sa.Column("attributes_confirmed_at", sa.DateTime(timezone=True), nullable=True)
        )


def downgrade() -> None:
    """Drop the two columns."""
    with op.batch_alter_table(_TABLE) as batch_op:
        batch_op.drop_column("attributes_confirmed_at")
        batch_op.drop_column("attributes_confirmed_by")
