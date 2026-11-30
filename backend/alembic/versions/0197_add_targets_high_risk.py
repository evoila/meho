# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Add ``high_risk`` and ``high_risk_source`` to ``targets``, and mark MEHO's own.

Revision ID: 0197
Revises: 0196
Create Date: 2026-11-30

Two columns:

* ``high_risk`` -- the "high risk" mark, ``NOT NULL``, default false.
* ``high_risk_source`` -- who set it: ``meho`` or ``admin``. A CHECK allows
  only these two words. ``NULL`` when there is no mark.

The data step marks the live rows that are MEHO's own components, with the
source ``meho``, by the same checks as ``meho_backplane.targets.high_risk``:

* every ``vault`` row (MEHO talks to one secret store only);
* a ``postgres`` row at the host of the database this migration runs on;
* a ``keycloak`` row at the host of ``KEYCLOAK_ISSUER_URL``,
  ``KEYCLOAK_ADMIN_URL`` or ``KEYCLOAK_DISCOVERY_URL``, when they are set in
  the environment of the migration.

The address compare is copied here, so a later change of the module does
not change what this migration did. A row this step does not mark is still
high risk by the live check, and the change path stores the mark before an
address change.

SQLite adds the CHECK by rebuilding the table inside ``batch_alter_table``,
the same pattern as migration ``0190``.

Reversibility
-------------

Additive. An older build never reads the columns, so a rollback is safe.
``downgrade()`` drops the CHECK and both columns.
"""

import os
from collections.abc import Sequence
from urllib.parse import urlsplit

import sqlalchemy as sa
from alembic import op

revision: str = "0197"
down_revision: str | None = "0196"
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
_CHECK = "ck_targets_high_risk_source"
_CONDITION = "high_risk_source IS NULL OR high_risk_source IN ('meho', 'admin')"
_KEYCLOAK_ENV = ("KEYCLOAK_ISSUER_URL", "KEYCLOAK_ADMIN_URL", "KEYCLOAK_DISCOVERY_URL")


def _address(value: str | None) -> str | None:
    """Lower case, no trailing dot, no port; a URL gives its host."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if "://" in text:
        try:
            host = urlsplit(text).hostname
        except ValueError:
            return None
    elif text.startswith("["):
        host = text[1 : text.find("]")] if "]" in text else text[1:]
    elif text.count(":") == 1:
        host = text.split(":", 1)[0]
    else:
        host = text
    host = (host or "").strip().lower().rstrip(".")
    return host or None


def _own_hosts(bind: sa.engine.Connection) -> dict[str, set[str]]:
    keycloak = {_address(os.environ.get(name)) for name in _KEYCLOAK_ENV}
    database = {_address(bind.engine.url.host)}
    return {
        "keycloak": {host for host in keycloak if host},
        "postgres": {host for host in database if host},
    }


def _mark_meho_own(bind: sa.engine.Connection) -> None:
    targets = sa.table(
        _TABLE,
        sa.column("id"),
        sa.column("product"),
        sa.column("host"),
        sa.column("fqdn"),
        sa.column("tls_server_name"),
        sa.column("deleted_at"),
        sa.column("high_risk"),
        sa.column("high_risk_source"),
    )
    mark = {"high_risk": True, "high_risk_source": "meho"}
    bind.execute(
        targets.update()
        .where(targets.c.product == "vault", targets.c.deleted_at.is_(None))
        .values(**mark)
    )
    own = _own_hosts(bind)
    rows = bind.execute(
        sa.select(
            targets.c.id,
            targets.c.product,
            targets.c.host,
            targets.c.fqdn,
            targets.c.tls_server_name,
        ).where(targets.c.product.in_(list(own)), targets.c.deleted_at.is_(None))
    ).all()
    for row in rows:
        addresses = {_address(row.host), _address(row.fqdn), _address(row.tls_server_name)}
        if addresses & own[row.product]:
            bind.execute(targets.update().where(targets.c.id == row.id).values(**mark))


def upgrade() -> None:
    """Add both columns and the CHECK, then mark MEHO's own components."""
    with op.batch_alter_table(_TABLE) as batch_op:
        batch_op.add_column(
            sa.Column("high_risk", sa.Boolean(), nullable=False, server_default=sa.false())
        )
        batch_op.add_column(sa.Column("high_risk_source", sa.Text(), nullable=True))
        batch_op.create_check_constraint(_CHECK, _CONDITION)
    _mark_meho_own(op.get_bind())


def downgrade() -> None:
    """Drop the CHECK and both columns."""
    with op.batch_alter_table(_TABLE) as batch_op:
        batch_op.drop_constraint(_CHECK, type_="check")
        batch_op.drop_column("high_risk_source")
        batch_op.drop_column("high_risk")
