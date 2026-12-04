# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Add ``login_keys_checked_at`` to ``targets``.

Revision ID: 0201
Revises: 0200
Create Date: 2026-12-04

One column, ``login_keys_checked_at`` (a timestamp, ``NULL`` allowed): when
MEHO last checked whether a Keycloak target serves the login keys of MEHO's
own login realm (``meho_backplane.targets.keycloak_same_login``). ``NULL``
means not checked yet: a Keycloak target then counts as high risk. Every
existing row starts at ``NULL``; the next probe of a Keycloak target runs
the check.

Reversibility
-------------

Additive. An older build never reads the column, so a rollback is safe.
``downgrade()`` drops it.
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
_COLUMN = "login_keys_checked_at"


def upgrade() -> None:
    """Add the column."""
    with op.batch_alter_table(_TABLE) as batch_op:
        batch_op.add_column(sa.Column(_COLUMN, sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    """Drop the column."""
    with op.batch_alter_table(_TABLE) as batch_op:
        batch_op.drop_column(_COLUMN)
