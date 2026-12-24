# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The ``permission_narrowing`` table (migration ``0220``)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import JSON, CheckConstraint, DateTime, Index, Text, Uuid
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from meho_backplane.db.models._base import Base

__all__ = ["PermissionNarrowing"]

#: ``None`` is SQL ``NULL``: no limit of this kind.
_LIST = JSON(none_as_null=True).with_variant(JSONB(none_as_null=True), "postgresql")


class PermissionNarrowing(Base):
    """One restriction on what one session, hosted agent run or login client may call.

    ``bound_to`` and ``bound_value`` say whom it holds for
    (:mod:`meho_backplane.auth.narrowing_record`). Each list is ``NULL`` for
    no limit of that kind; an empty list allows nothing. ``allowed_targets``
    holds target ids, not names. ``max_safety_level`` is never
    ``destructive``.

    A restriction that was revoked or ran out stays as a row, and its caller
    may then call nothing until it has another one that holds. Only deleting
    the row takes the restriction away.
    """

    __tablename__ = "permission_narrowing"
    __table_args__ = (
        CheckConstraint(
            "bound_to IN ('session', 'agent_run', 'client')",
            name="ck_permission_narrowing_bound_to",
        ),
        CheckConstraint("bound_value <> ''", name="ck_permission_narrowing_bound_value"),
        CheckConstraint(
            "max_safety_level IN ('safe', 'caution', 'dangerous')",
            name="ck_permission_narrowing_max_safety_level",
        ),
        Index("permission_narrowing_bound_idx", "tenant_id", "bound_to", "bound_value"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(Uuid(), nullable=False)
    bound_to: Mapped[str] = mapped_column(Text, nullable=False)
    bound_value: Mapped[str] = mapped_column(Text, nullable=False)
    allowed_connectors: Mapped[list[str] | None] = mapped_column(_LIST, nullable=True)
    allowed_targets: Mapped[list[str] | None] = mapped_column(_LIST, nullable=True)
    allowed_ops: Mapped[list[str] | None] = mapped_column(_LIST, nullable=True)
    max_safety_level: Mapped[str] = mapped_column(Text, nullable=False)
    created_by_sub: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
