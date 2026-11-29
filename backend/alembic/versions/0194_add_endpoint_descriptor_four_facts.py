# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Add four yes/no facts to ``endpoint_descriptor``.

Revision ID: 0194
Revises: 0193
Create Date: 2026-11-29

Four nullable boolean columns that an operation's own definition in code
fills:

* ``cannot_be_undone`` -- after a call, no later call brings the old state
  back.
* ``runs_caller_code`` -- the target runs code, a command or a query that
  the caller gives.
* ``turns_off_safeguard`` -- a call can turn off a protection, such as
  logging, audit, a backup, a lock or a password rule.
* ``interrupts_service`` -- a call stops, restarts or moves running work
  that a later call brings back.

``NULL`` means "not declared". Existing rows start as ``NULL``. The next
start writes the values of the typed and composite operations again. No
rule reads the columns yet, and an older build never reads them, so a
rollback is safe.

``downgrade()`` drops all four columns.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0194"
down_revision: str | None = "0193"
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
_COLUMNS = ("cannot_be_undone", "runs_caller_code", "turns_off_safeguard", "interrupts_service")


def upgrade() -> None:
    """Add the four columns, each nullable."""
    with op.batch_alter_table(_TABLE) as batch_op:
        for name in _COLUMNS:
            batch_op.add_column(sa.Column(name, sa.Boolean(), nullable=True))


def downgrade() -> None:
    """Drop the four columns."""
    with op.batch_alter_table(_TABLE) as batch_op:
        for name in reversed(_COLUMNS):
            batch_op.drop_column(name)
