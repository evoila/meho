# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Add the tables that keep the result of a shadow run of the policy evaluator.

Revision ID: 0200
Revises: 0199
Create Date: 2026-12-01

With ``POLICY_ENGINE_SHADOW`` on, MEHO compares the policy evaluator's
answer with the answer in force. Two new tables keep what it found:

* ``policy_shadow_counts``: per tenant, hour, kind and caller, the number
  of compared answers, of differences and of failed compares.
* ``policy_shadow_differences``: one row per difference, with no parameter
  value and no secret.

Both start empty. With the switch off, MEHO writes nothing to them.

Reversibility
-------------

Purely additive. An older image never reads the tables, so a rollback is
safe. ``downgrade()`` drops them.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0200"
down_revision: str | None = "0199"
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

_COUNTS = "policy_shadow_counts"
_DIFFERENCES = "policy_shadow_differences"
_DIFFERENCES_INDEX = "policy_shadow_differences_tenant_time_idx"


def upgrade() -> None:
    """Create the two tables and the index the read path uses."""
    op.create_table(
        _COUNTS,
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("hour", sa.DateTime(timezone=True), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("caller_sub", sa.Text(), nullable=False),
        sa.Column("compared", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("differed", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("failed", sa.Integer(), nullable=False, server_default="0"),
        sa.PrimaryKeyConstraint("tenant_id", "hour", "kind", "caller_sub"),
    )
    op.create_table(
        _DIFFERENCES,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("caller_sub", sa.Text(), nullable=False),
        sa.Column("caller_kind", sa.Text(), nullable=False),
        sa.Column("connector_id", sa.Text(), nullable=True),
        sa.Column("op_id", sa.Text(), nullable=False),
        sa.Column("today_answer", sa.Text(), nullable=False),
        sa.Column("shadow_answer", sa.Text(), nullable=False),
        sa.Column("shadow_rule", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        _DIFFERENCES_INDEX,
        _DIFFERENCES,
        ["tenant_id", "occurred_at"],
        postgresql_using="btree",
    )


def downgrade() -> None:
    """Drop the two tables."""
    op.drop_index(_DIFFERENCES_INDEX, table_name=_DIFFERENCES)
    op.drop_table(_DIFFERENCES)
    op.drop_table(_COUNTS)
