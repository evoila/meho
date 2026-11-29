# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Add ``effect`` and ``deletes`` to ``endpoint_descriptor``.

Revision ID: 0193
Revises: 0192
Create Date: 2026-11-28

Two nullable columns that an operation's own definition in code fills:

* ``effect`` -- ``read`` when a call changes nothing in the target system
  and nothing in MEHO's stores, ``change`` otherwise. A CHECK allows only
  these two words.
* ``deletes`` -- true when a call removes an object, an entry or a
  membership, false when it does not.

``NULL`` means "not declared" in both. Existing rows start as ``NULL``. The
next start writes the values of the typed and composite operations again.
No rule reads the columns yet, and an older build never reads them, so a
rollback is safe.

SQLite adds the CHECK by rebuilding the table inside ``batch_alter_table``,
the same pattern as migration ``0190``. Every row is ``NULL``, so the CHECK
holds for every old row.

``downgrade()`` drops the CHECK and both columns.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0193"
down_revision: str | None = "0192"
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
_CHECK = "ck_endpoint_descriptor_effect"
_CONDITION = "effect IN ('read', 'change')"


def upgrade() -> None:
    """Add both columns and the CHECK on ``effect``."""
    with op.batch_alter_table(_TABLE) as batch_op:
        batch_op.add_column(sa.Column("effect", sa.Text(), nullable=True))
        batch_op.add_column(sa.Column("deletes", sa.Boolean(), nullable=True))
        batch_op.create_check_constraint(_CHECK, _CONDITION)


def downgrade() -> None:
    """Drop the CHECK and both columns."""
    with op.batch_alter_table(_TABLE) as batch_op:
        batch_op.drop_constraint(_CHECK, type_="check")
        batch_op.drop_column("deletes")
        batch_op.drop_column("effect")
