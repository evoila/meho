# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Whether a tenant has a tested system.

A tested system is a live target of the tenant with a stored product and
version and at least one operation on it that came back with success. So a
system that people or agents already use counts too, and nothing extra is
stored. The dashboard hides its "Get started" card once there is one, and the
"Get started" page shows its steps as done.
"""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import Target as TargetORM
from meho_backplane.targets.never_answered import worked_calls

__all__ = ["has_tested_system", "target_to_guide"]


def _has_product_and_version(fingerprint: object) -> bool:
    if not isinstance(fingerprint, dict):
        return False
    return all(
        isinstance(value, str) and value.strip()
        for value in (fingerprint.get("product"), fingerprint.get("version"))
    )


async def _tested_id(session: AsyncSession, tenant_id: uuid.UUID) -> uuid.UUID | None:
    """The id of one tested system of the tenant; any one of them does."""
    rows = await session.execute(
        select(TargetORM.id, TargetORM.fingerprint).where(
            TargetORM.tenant_id == tenant_id,
            TargetORM.deleted_at.is_(None),
            TargetORM.fingerprint.is_not(None),
        )
    )
    ids = {target_id for target_id, found in rows.all() if _has_product_and_version(found)}
    if not ids:
        return None
    return (await session.execute(worked_calls(tenant_id, ids).limit(1))).scalars().first()


async def has_tested_system(tenant_id: uuid.UUID) -> bool:
    """Whether the tenant has a tested system."""
    async with get_sessionmaker()() as session:
        return await _tested_id(session, tenant_id) is not None


async def target_to_guide(tenant_id: uuid.UUID) -> tuple[TargetORM | None, bool]:
    """The one target the guide is about, and whether it is tested.

    A tested system when there is one, else the newest target. ``None`` when
    the tenant has no target.
    """
    async with get_sessionmaker()() as session:
        tested_id = await _tested_id(session, tenant_id)
        stmt = select(TargetORM).where(
            TargetORM.tenant_id == tenant_id, TargetORM.deleted_at.is_(None)
        )
        if tested_id is not None:
            stmt = stmt.where(TargetORM.id == tested_id)
        stmt = stmt.order_by(TargetORM.created_at.desc(), TargetORM.id).limit(1)
        target = (await session.execute(stmt)).scalars().first()
    return target, target is not None and tested_id is not None
