# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Add the one-time store for the answer of a background run of a credential operation.

Revision ID: 0201
Revises: 0200
Create Date: 2026-12-01

The table ``operation_run_secret_result`` keeps the full answer of one
background run of a credential operation, encrypted with
``APPROVAL_HANDOFF_ENCRYPTION_KEY``. The person who started the run reads it
once; the read deletes the row, and the reaper deletes it after its time
limit (``meho_backplane.operations.run_secret_result``). The answer stored
on ``operation_run.result`` then holds no value.

The table starts empty. Older rows of ``operation_run`` are not changed
here: the reaper clears the values of finished runs of a
credential class once per process start, and keeps the rows.

Reversibility
-------------

Purely additive. An older image never reads the table, so a rollback is
safe. ``downgrade()`` drops it, with every value that was not read yet.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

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

_TABLE = "operation_run_secret_result"


def upgrade() -> None:
    """Create the table."""
    op.create_table(
        _TABLE,
        sa.Column(
            "run_id",
            sa.Uuid(),
            sa.ForeignKey("operation_run.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("ciphertext", sa.LargeBinary(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    """Drop the table."""
    op.drop_table(_TABLE)
