# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Create ``approval_chatops_channel``.

Revision ID: 0216
Revises: 0215
Create Date: 2026-12-22

A tenant admin can add a shared chat channel (Slack, Teams Workflows or
Mattermost) that gets the notice "An approval waits". The table holds the
label people see, the product, the encrypted webhook address, whether the
channel is on, and the lowest risk level that causes a notice (empty means
every level). A label is unique in its tenant.

The table is new and empty, so the migration changes no behaviour on its
own. ``downgrade()`` drops the table.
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

_TABLE = "approval_chatops_channel"


def upgrade() -> None:
    """Create the table."""
    op.create_table(
        _TABLE,
        sa.Column("id", sa.Uuid(), primary_key=True, nullable=False),
        sa.Column("tenant_id", sa.Uuid(), sa.ForeignKey("tenant.id"), nullable=False),
        sa.Column("label", sa.Text(), nullable=False),
        sa.Column("provider", sa.Text(), nullable=False),
        sa.Column("webhook_ciphertext", sa.LargeBinary(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("min_risk_level", sa.Text(), nullable=True),
        sa.Column("created_by_sub", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("tenant_id", "label", name="approval_chatops_channel_label_key"),
        sa.CheckConstraint(
            "provider IN ('slack', 'teams_workflows', 'mattermost')",
            name="ck_approval_chatops_channel_provider",
        ),
        sa.CheckConstraint(
            "min_risk_level IN ('safe', 'caution', 'dangerous', 'destructive')",
            name="ck_approval_chatops_channel_min_risk_level",
        ),
    )


def downgrade() -> None:
    """Drop the table."""
    op.drop_table(_TABLE)
