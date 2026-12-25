# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Add ``web_session.session_kind`` and ``approval_presence_challenge.list_progress``.

Revision ID: 0221
Revises: 0220
Create Date: 2026-12-24

``session_kind`` says how a console sign-in started: from the installed
MEHO app or in a browser. ``list_progress`` is set only on the passkey
touch of a shown list of approvals: where the run of the list is.

Both columns are nullable with no default, so existing rows stay as they
are and an older MEHO keeps working. ``NULL`` means "browser" and "not a
list". ``downgrade()`` drops both.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "0221"
down_revision: str | None = "0220"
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
    """Add both columns."""
    op.add_column("web_session", sa.Column("session_kind", sa.Text(), nullable=True))
    op.add_column(
        "approval_presence_challenge",
        sa.Column(
            "list_progress",
            sa.JSON().with_variant(postgresql.JSONB(), "postgresql"),
            nullable=True,
        ),
    )


def downgrade() -> None:
    """Drop both columns."""
    op.drop_column("approval_presence_challenge", "list_progress")
    op.drop_column("web_session", "session_kind")
