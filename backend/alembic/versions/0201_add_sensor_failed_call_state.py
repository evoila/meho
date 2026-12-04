# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Add ``sensor.failed_call_state``: what a failed call counts as.

Revision ID: 0201
Revises: 0200
Create Date: 2026-12-04

A failed call of a check (a refused sign-in, a connector error, a timeout,
a raised error) was always stored as ``unknown``. The new column lets a
check store ``degraded`` or ``critical`` instead:

* ``failed_call_state`` -- ``text`` NOT NULL, server default ``'unknown'``,
  CHECK over ``unknown`` / ``degraded`` / ``critical``.

The ``'unknown'`` backfill keeps every existing check as it was. The
values are written here as a literal (never imported from
:mod:`meho_backplane.db.models`), because Alembic must run against any
older model graph.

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

_FAILED_CALL_STATES: tuple[str, ...] = ("unknown", "degraded", "critical")


def upgrade() -> None:
    """Add the column and its CHECK in one batch block."""
    quoted = ", ".join(f"'{v}'" for v in _FAILED_CALL_STATES)
    with op.batch_alter_table("sensor") as batch_op:
        batch_op.add_column(
            sa.Column(
                "failed_call_state",
                sa.Text(),
                nullable=False,
                server_default="unknown",
            )
        )
        batch_op.create_check_constraint(
            "ck_sensor_failed_call_state",
            f"failed_call_state IN ({quoted})",
        )


def downgrade() -> None:
    """Drop the CHECK and the column."""
    with op.batch_alter_table("sensor") as batch_op:
        batch_op.drop_constraint("ck_sensor_failed_call_state", type_="check")
        batch_op.drop_column("failed_call_state")
