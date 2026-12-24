# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Create ``permission_narrowing``.

Revision ID: 0220
Revises: 0219
Create Date: 2026-12-24

One row restricts what one sign-in session, hosted agent run or login client
of a tenant may call: connectors, targets, operations and the highest risk
level. The database refuses ``destructive`` as that level.

The table is new and empty, so the migration changes no behaviour on its
own. ``downgrade()`` drops the index and the table.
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

_TABLE = "permission_narrowing"
_LIST = sa.JSON(none_as_null=True).with_variant(postgresql.JSONB(none_as_null=True), "postgresql")


def upgrade() -> None:
    """Create the table and its index."""
    op.create_table(
        _TABLE,
        sa.Column("id", sa.Uuid(), primary_key=True, nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("bound_to", sa.Text(), nullable=False),
        sa.Column("bound_value", sa.Text(), nullable=False),
        sa.Column("allowed_connectors", _LIST, nullable=True),
        sa.Column("allowed_targets", _LIST, nullable=True),
        sa.Column("allowed_ops", _LIST, nullable=True),
        sa.Column("max_safety_level", sa.Text(), nullable=False),
        sa.Column("created_by_sub", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "bound_to IN ('session', 'agent_run', 'client')",
            name="ck_permission_narrowing_bound_to",
        ),
        sa.CheckConstraint("bound_value <> ''", name="ck_permission_narrowing_bound_value"),
        sa.CheckConstraint(
            "max_safety_level IN ('safe', 'caution', 'dangerous')",
            name="ck_permission_narrowing_max_safety_level",
        ),
    )
    op.create_index(
        "permission_narrowing_bound_idx", _TABLE, ["tenant_id", "bound_to", "bound_value"]
    )


def downgrade() -> None:
    """Drop the index, then the table."""
    op.drop_index("permission_narrowing_bound_idx", table_name=_TABLE)
    op.drop_table(_TABLE)
