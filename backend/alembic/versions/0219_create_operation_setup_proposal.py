# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Create ``operation_setup_proposal``.

Revision ID: 0219
Revises: 0218
Create Date: 2026-12-22

An import with a setup file stores the answers of the other install here, one
row per imported operation. Nobody has confirmed them, and no decision reads
the table. A row belongs to its operation and goes with it
(``ON DELETE CASCADE``).

The table is new and empty, so the migration changes no behaviour on its
own. ``downgrade()`` drops it.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "0219"
down_revision: str | None = "0218"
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

_TABLE = "operation_setup_proposal"


def upgrade() -> None:
    """Create the table."""
    op.create_table(
        _TABLE,
        sa.Column(
            "descriptor_id",
            sa.Uuid(),
            sa.ForeignKey("endpoint_descriptor.id", ondelete="CASCADE"),
            primary_key=True,
            nullable=False,
        ),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("enabled_at_source", sa.Boolean(), nullable=False),
        sa.Column(
            "answers",
            sa.JSON().with_variant(postgresql.JSONB(), "postgresql"),
            nullable=False,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    """Drop the table."""
    op.drop_table(_TABLE)
