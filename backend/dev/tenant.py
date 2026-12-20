# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The tenant the local dev loop works in: the one with the slug ``default``.

Migration ``0028`` seeds that tenant into every database, but it picks the
id at random, so the id differs from one dev database to the next. The dev
login (``devserver.py``) and the demo seeder (``seed_demo.py``) look it up
by slug instead of writing an id into the code. A session that points at
an id with no tenant row still opens the console, but the page header
shows the raw id and every page logs ``ui_session_tenant_row_missing``.

Never deployed; lives outside ``src/`` like ``devserver.py``.
"""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.db.models import Tenant

DEV_TENANT_SLUG = "default"


async def dev_tenant_id(session: AsyncSession) -> uuid.UUID:
    """Return the id of the ``default`` tenant.

    Raises :class:`RuntimeError` when the tenant is missing, which means
    the database has not been migrated: ``bash dev/run.sh`` migrates it.
    """
    tenant_id = await session.scalar(select(Tenant.id).where(Tenant.slug == DEV_TENANT_SLUG))
    if tenant_id is None:
        raise RuntimeError(
            f"No tenant with the slug {DEV_TENANT_SLUG!r} in the dev database. "
            "Migrate it first: bash dev/run.sh does, or run `uv run alembic upgrade head`."
        )
    return tenant_id
