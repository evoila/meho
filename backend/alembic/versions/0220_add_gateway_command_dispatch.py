# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Add ``gateway_command.dispatch``.

Revision ID: 0220
Revises: 0219
Create Date: 2026-12-24

One nullable JSON column. It holds what a satellite runner needs to run a
command, besides the call itself: the connector, the handler, the login the
command runs for and the connector package set. It holds no credential
value. ``NULL`` on every existing row, so no backfill is needed; a runner
refuses a command without it. An older build never reads the column.

``downgrade()`` drops the column.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "0220"
down_revision: str | None = "0219"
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
    """Add the nullable ``dispatch`` column to ``gateway_command``."""
    json_type = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")
    op.add_column("gateway_command", sa.Column("dispatch", json_type, nullable=True))


def downgrade() -> None:
    """Drop the ``dispatch`` column."""
    op.drop_column("gateway_command", "dispatch")
