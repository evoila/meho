# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Add the credential kind and "address from the caller" to ``endpoint_descriptor``.

Revision ID: 0202
Revises: 0201
Create Date: 2026-12-06

Two nullable columns that an operation's own definition in code fills:

* ``credential`` -- the kind of credential a call handles: ``none``,
  ``read``, ``mint``, ``write`` or ``use``.
* ``caller_address`` -- a parameter is a host or a web address that MEHO or
  the target connects to.

``NULL`` means "not declared". Existing rows start as ``NULL``. The next
start writes the values of the typed and composite operations again.
Imported operations leave both ``NULL``. An older build never reads the
columns, so a rollback is safe.

``downgrade()`` drops the CHECK on ``credential`` and both columns.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0202"
down_revision: str | None = "0201"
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
_CHECK = "ck_endpoint_descriptor_credential"
_CONDITION = "credential IN ('none', 'read', 'mint', 'write', 'use')"


def upgrade() -> None:
    """Add the two columns, each nullable, and the CHECK on ``credential``."""
    with op.batch_alter_table(_TABLE) as batch_op:
        batch_op.add_column(sa.Column("credential", sa.Text(), nullable=True))
        batch_op.add_column(sa.Column("caller_address", sa.Boolean(), nullable=True))
        batch_op.create_check_constraint(_CHECK, _CONDITION)


def downgrade() -> None:
    """Drop the CHECK and the two columns."""
    with op.batch_alter_table(_TABLE) as batch_op:
        batch_op.drop_constraint(_CHECK, type_="check")
        batch_op.drop_column("caller_address")
        batch_op.drop_column("credential")
