# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Index the topology refresh rows of ``audit_log``.

Revision ID: 0216
Revises: 0215
Create Date: 2026-12-22

Why
---

The topology status shows when MEHO last read each target with success. The
only record of that is the audit row the refresh wrote. A view polls the
status, so it must find the newest row of each target directly. The index on
``target_id`` alone holds every audit row of the target, also each operation
and each sensor run.

* ``audit_log_topology_refresh_idx`` -- non-unique b-tree on
  ``(tenant_id, target_id, occurred_at)``, only for rows with
  ``path = 'topology.refresh'``. It stays small: one row per target and hour.

Upgrade
-------

``CREATE INDEX`` reads the whole ``audit_log`` table once. While it does,
calls that write an audit row wait. Reads do not wait.

Reversibility
-------------

``downgrade()`` drops the index. No data changes.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0216"
down_revision: str | None = "0215"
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

_TABLE = "audit_log"
_INDEX = "audit_log_topology_refresh_idx"
_REFRESH_ROWS = sa.text("path = 'topology.refresh'")


def upgrade() -> None:
    """Create the index over the refresh rows."""
    op.create_index(
        _INDEX,
        _TABLE,
        ["tenant_id", "target_id", "occurred_at"],
        postgresql_where=_REFRESH_ROWS,
        sqlite_where=_REFRESH_ROWS,
    )


def downgrade() -> None:
    """Drop the index over the refresh rows."""
    op.drop_index(_INDEX, table_name=_TABLE)
