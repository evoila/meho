# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Add the login key check columns to ``targets``.

Revision ID: 0201
Revises: 0200
Create Date: 2026-12-04

Three columns for the login key check of a Keycloak target
(``meho_backplane.targets.keycloak_same_login``): the address where the
latest check proved other login keys, its time, and the number of the
latest check. A Keycloak target counts as high risk unless the time is set
and the address is its address now. Every existing row starts at ``NULL``
and 0; the next probe of a Keycloak target runs the check.

Reversibility
-------------

Additive. An older build never reads the columns, so a rollback is safe.
``downgrade()`` drops them.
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

_TABLE = "targets"
_COLUMNS = (
    sa.Column("login_keys_other_address", sa.Text(), nullable=True),
    sa.Column("login_keys_checked_at", sa.DateTime(timezone=True), nullable=True),
    sa.Column("login_keys_check_number", sa.Integer(), nullable=False, server_default="0"),
)


def upgrade() -> None:
    """Add the columns."""
    with op.batch_alter_table(_TABLE) as batch_op:
        for column in _COLUMNS:
            batch_op.add_column(column)


def downgrade() -> None:
    """Drop the columns."""
    with op.batch_alter_table(_TABLE) as batch_op:
        for column in reversed(_COLUMNS):
            batch_op.drop_column(column.name)
