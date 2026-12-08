# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The local dev loop works in a tenant that exists in the dev database.

The dev login (``dev/devserver.py``) and the demo seeder
(``dev/seed_demo.py``) used a tenant id written into the code. No migration
creates a tenant with that id, so on a new dev database every dev session
pointed at a missing tenant: the console logged
``ui_session_tenant_row_missing`` on every page and showed the raw id in
the header. Both now look up the ``default`` tenant by slug.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

import pytest
from dev.tenant import DEV_TENANT_SLUG, dev_tenant_id
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from meho_backplane.db.models import Tenant

_DEV_DIR = Path(__file__).resolve().parents[1] / "dev"


async def test_dev_tenant_is_a_tenant_of_a_migrated_database() -> None:
    # conftest points DATABASE_URL at a SQLite file with every migration applied.
    engine = create_async_engine(os.environ["DATABASE_URL"])
    try:
        async with async_sessionmaker(engine)() as session:
            tenant_id = await dev_tenant_id(session)
            slug = await session.scalar(select(Tenant.slug).where(Tenant.id == tenant_id))
    finally:
        await engine.dispose()
    assert slug == DEV_TENANT_SLUG == "default"


async def test_dev_tenant_on_a_database_without_it_says_to_migrate() -> None:
    engine = create_async_engine("sqlite+aiosqlite://")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Tenant.__table__.create)
        async with async_sessionmaker(engine)() as session:
            with pytest.raises(RuntimeError, match="Migrate it first"):
                await dev_tenant_id(session)
    finally:
        await engine.dispose()


@pytest.mark.parametrize("script", ["devserver.py", "seed_demo.py"])
def test_dev_scripts_take_the_tenant_from_the_database(script: str) -> None:
    text = (_DEV_DIR / script).read_text(encoding="utf-8")
    assert "from dev.tenant import dev_tenant_id" in text
    assert not re.search(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", text), (
        f"{script} writes a tenant id into the code; look it up with dev_tenant_id()"
    )
