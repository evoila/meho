# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Add ``targets.background_secret_ref`` (#7447).

Revision ID: 0216
Revises: 0215
Create Date: 2026-12-22

One nullable text column. It is the path of a second, read-only login in the
secret store that only the hourly topology refresh uses. It holds a path,
never a credential value. ``NULL`` means no background login, so existing
rows keep working as before and no backfill is needed. An older build never
reads the column.

``downgrade()`` drops the column.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0216"
down_revision: str | None = "0215"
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


def upgrade() -> None:
    """Add the nullable ``background_secret_ref`` column to ``targets``."""
    op.add_column("targets", sa.Column("background_secret_ref", sa.Text(), nullable=True))


def downgrade() -> None:
    """Drop the ``background_secret_ref`` column."""
    op.drop_column("targets", "background_secret_ref")
