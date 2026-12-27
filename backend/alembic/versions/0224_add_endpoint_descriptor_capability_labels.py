# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Add ``capability_labels`` to ``endpoint_descriptor``.

Revision ID: 0224
Revises: 0223
Create Date: 2026-12-27

One nullable JSON column: a short list of words that help to find the
operation in a search, for example ``["infra.vm.list"]``. No decision about a
call reads it. Existing rows get NULL (no labels); a start writes the labels
that the code declares. An older build never reads the column, so a rollback
is safe.

``downgrade()`` drops the column.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

# revision identifiers, used by Alembic.
revision: str = "0224"
down_revision: str | None = "0223"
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
    labels = sa.JSON().with_variant(JSONB(), "postgresql")
    op.add_column(_TABLE, sa.Column("capability_labels", labels, nullable=True))


def downgrade() -> None:
    """Drop the column."""
    op.drop_column(_TABLE, "capability_labels")
