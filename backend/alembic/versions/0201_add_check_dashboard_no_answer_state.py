# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Add ``no_answer_state`` to ``check_dashboards``.

Revision ID: 0201
Revises: 0200
Create Date: 2026-12-04

The new column says what a member check without an answer counts as on
this Dashboard: ``degraded`` (the default, the behaviour before this
migration) or ``critical``. Every existing row gets ``degraded``, so no
Dashboard changes its state.

Reversibility
-------------

Purely additive. An older image never reads the column, so a rollback is
safe. ``downgrade()`` drops the CHECK and the column.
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

_TABLE = "check_dashboards"
_COLUMN = "no_answer_state"
_CHECK = "ck_check_dashboards_no_answer_state"


def upgrade() -> None:
    """Add the column with the default ``degraded`` and its CHECK."""
    with op.batch_alter_table(_TABLE) as batch_op:
        batch_op.add_column(
            sa.Column(_COLUMN, sa.Text(), nullable=False, server_default="degraded")
        )
        batch_op.create_check_constraint(_CHECK, f"{_COLUMN} IN ('degraded', 'critical')")


def downgrade() -> None:
    """Drop the CHECK and the column."""
    with op.batch_alter_table(_TABLE) as batch_op:
        batch_op.drop_constraint(_CHECK, type_="check")
        batch_op.drop_column(_COLUMN)
