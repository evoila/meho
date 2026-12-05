# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Add ``graph_node_identity`` table and ``sensor.graph_node_id`` FK.

Revision ID: 0202
Revises: 0201
Create Date: 2026-12-05

Adds two additive topology estate-graph capabilities:

* ``graph_node_identity`` -- indexed canonical identity keys (``ip``,
  ``mac``, ``fqdn``, ``bios-uuid``, ``moid``, ``nsx-id``, etc.) per
  ``graph_node`` for cross-connector auto-stitching (including nested
  VCF ESXi VM <-> inner vCenter HostSystem <-> NSX HostNode) and fast
  agent lookups.
* ``sensor.graph_node_id`` -- optional ``REFERENCES graph_node(id)
  ON DELETE SET NULL`` link so sensors attach directly to topology
  resources and power live health overlays + blast-radius triage.

Reversibility
-------------

Fully additive. ``downgrade()`` drops the ``sensor.graph_node_id``
index/column and the ``graph_node_identity`` table.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0202"
down_revision: str | None = "0201"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

__all__ = [
    "branch_labels",
    "depends_on",
    "down_revision",
    "downgrade",
    "revision",
    "upgrade",
]


def upgrade() -> None:
    """Create ``graph_node_identity`` and add ``sensor.graph_node_id``."""
    op.create_table(
        "graph_node_identity",
        sa.Column("id", sa.Uuid(), primary_key=True, nullable=False),
        sa.Column("tenant_id", sa.Uuid(), sa.ForeignKey("tenant.id"), nullable=False),
        sa.Column(
            "node_id",
            sa.Uuid(),
            sa.ForeignKey("graph_node.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("key_type", sa.Text(), nullable=False),
        sa.Column("key_value", sa.Text(), nullable=False),
        sa.Column(
            "last_seen",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint(
            "length(key_type) BETWEEN 2 AND 63 AND key_type = lower(key_type)",
            name="ck_graph_node_identity_key_type",
        ),
        sa.CheckConstraint(
            "length(key_value) BETWEEN 1 AND 255",
            name="ck_graph_node_identity_key_value",
        ),
    )
    op.create_index(
        "graph_node_identity_unique_idx",
        "graph_node_identity",
        ["tenant_id", "node_id", "key_type", "key_value"],
        unique=True,
    )
    op.create_index(
        "graph_node_identity_lookup_idx",
        "graph_node_identity",
        ["tenant_id", "key_type", "key_value"],
        unique=False,
    )
    op.create_index(
        "graph_node_identity_node_idx",
        "graph_node_identity",
        ["tenant_id", "node_id"],
        unique=False,
    )

    with op.batch_alter_table("sensor") as batch_op:
        batch_op.add_column(sa.Column("graph_node_id", sa.Uuid(), nullable=True))
        batch_op.create_foreign_key(
            "fk_sensor_graph_node_id",
            "graph_node",
            ["graph_node_id"],
            ["id"],
            ondelete="SET NULL",
        )
        batch_op.create_index(
            "sensor_tenant_graph_node_idx",
            ["tenant_id", "graph_node_id"],
            unique=False,
        )


def downgrade() -> None:
    """Drop ``sensor.graph_node_id`` and ``graph_node_identity``."""
    with op.batch_alter_table("sensor") as batch_op:
        batch_op.drop_index("sensor_tenant_graph_node_idx")
        batch_op.drop_constraint("fk_sensor_graph_node_id", type_="foreignkey")
        batch_op.drop_column("graph_node_id")

    op.drop_index("graph_node_identity_node_idx", table_name="graph_node_identity")
    op.drop_index("graph_node_identity_lookup_idx", table_name="graph_node_identity")
    op.drop_index("graph_node_identity_unique_idx", table_name="graph_node_identity")
    op.drop_table("graph_node_identity")
