# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Add the maker's role to ``service_principal_grant``.

Revision ID: 0223
Revises: 0222
Create Date: 2026-12-26

One nullable text column, ``creator_role``: the role that the one approve
rule read for the person who made the standing grant. When a call asks for
the cover of the grant, the role that counts is never higher than this one,
and it is the role that counts when MEHO cannot read the sign-in realm.

A grant made before this migration gets NULL. It covers a call only when
MEHO can read the role of its maker from the sign-in realm.
``downgrade()`` drops the column.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0223"
down_revision: str | None = "0222"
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

_TABLE = "service_principal_grant"


def upgrade() -> None:
    """Add the column; every existing row gets NULL."""
    op.add_column(_TABLE, sa.Column("creator_role", sa.Text(), nullable=True))


def downgrade() -> None:
    """Drop the column."""
    op.drop_column(_TABLE, "creator_role")
