# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Add ``approval_request.resume_parent_params_hash``.

Revision ID: 0197
Revises: 0196
Create Date: 2026-11-30

One nullable text column: the keyed hash of the params of the parent of a
step of a multi-step operation, made when the step's request is stored.
Before the step runs after approval, MEHO checks the parent's params against
it. Rows that exist already stay ``NULL``. A step request with no hash never
runs: MEHO refuses it with ``approval_resume_params_unavailable``, and the
requester asks again. Requests that are not steps are not affected.

Only adds a column. An older image never reads it, so a rollback is
safe. ``downgrade()`` drops it.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0197"
down_revision: str | None = "0196"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Alembic reads these names itself. List them in __all__, so the code-quality
# check does not report them as unused globals.
__all__ = [
    "branch_labels",
    "depends_on",
    "down_revision",
    "downgrade",
    "revision",
    "upgrade",
]


def upgrade() -> None:
    """Add the column."""
    op.add_column(
        "approval_request",
        sa.Column("resume_parent_params_hash", sa.Text(), nullable=True),
    )


def downgrade() -> None:
    """Drop the column."""
    op.drop_column("approval_request", "resume_parent_params_hash")
