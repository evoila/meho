# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Migration ``0220`` on a real PostgreSQL.

The upgrade makes ``permission_narrowing``. The database refuses a highest
level of ``destructive``, an unknown kind of caller and an empty one, and a
list that is not given is SQL ``NULL``. The downgrade drops the table, and a
second upgrade makes it again.

Needs Docker (testcontainers). CI has it; a sandbox without it skips.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from meho_backplane.db.migrations import alembic_config
from meho_backplane.db.models import PermissionNarrowing
from tests._container_ready import start_test_container
from tests._pgvector_image import pgvector_test_image


def _docker_socket_present() -> bool:
    """Same Docker heuristic as the other testcontainers-PG suites."""
    return Path("/var/run/docker.sock").exists() or os.environ.get("DOCKER_HOST") is not None


pytestmark = pytest.mark.skipif(
    not _docker_socket_present(),
    reason=(
        "Docker socket unavailable in this sandbox; runs in CI where containers are provisioned."
    ),
)


def _alembic(async_url: str, action: str, revision: str) -> None:
    """Run ``alembic upgrade|downgrade <revision>`` against *async_url*."""
    cfg = alembic_config()
    cfg.set_main_option("sqlalchemy.url", async_url)
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("DATABASE_URL", async_url)
        getattr(command, action)(cfg, revision)


@pytest.fixture(scope="module")
def async_url() -> Iterator[str]:
    """One PostgreSQL migrated to ``0220``."""
    from testcontainers.postgres import PostgresContainer

    image = pgvector_test_image()
    container = start_test_container(lambda: PostgresContainer(image), image=image, what="pgvector")
    try:
        url = container.get_connection_url().replace(
            "postgresql+psycopg2://", "postgresql+asyncpg://"
        )
        _alembic(url, "upgrade", "0220")
        yield url
    finally:
        container.stop()


async def _scalar(url: str, sql: str) -> object:
    engine = create_async_engine(url)
    try:
        async with engine.begin() as conn:
            return (await conn.execute(text(sql))).scalar()
    finally:
        await engine.dispose()


async def _add(url: str, **changed: Any) -> None:
    values: dict[str, Any] = {
        "tenant_id": uuid.uuid4(),
        "bound_to": "client",
        "bound_value": "made-up-gateway",
        "allowed_ops": ["vault.kv.*"],
        "max_safety_level": "dangerous",
        "created_by_sub": "admin-1",
        **changed,
    }
    engine = create_async_engine(url)
    try:
        async with async_sessionmaker(engine)() as session, session.begin():
            session.add(PermissionNarrowing(**values))
    finally:
        await engine.dispose()


def test_a_list_that_is_not_given_is_null(async_url: str) -> None:
    asyncio.run(_add(async_url))
    stored = (
        "SELECT allowed_ops = '[\"vault.kv.*\"]'::jsonb AND allowed_targets IS NULL "
        "AND allowed_connectors IS NULL FROM permission_narrowing"
    )
    assert asyncio.run(_scalar(async_url, stored)) is True


@pytest.mark.parametrize(
    "changed",
    [{"max_safety_level": "destructive"}, {"bound_to": "header"}, {"bound_value": ""}],
    ids=str,
)
def test_the_database_refuses_a_bad_row(async_url: str, changed: dict[str, Any]) -> None:
    with pytest.raises(IntegrityError):
        asyncio.run(_add(async_url, **changed))


def test_downgrade_drops_the_table_and_upgrade_makes_it_again(async_url: str) -> None:
    exists = "SELECT to_regclass('public.permission_narrowing') IS NOT NULL"
    assert asyncio.run(_scalar(async_url, exists)) is True
    _alembic(async_url, "downgrade", "0219")
    assert asyncio.run(_scalar(async_url, exists)) is False
    _alembic(async_url, "upgrade", "0220")
    assert asyncio.run(_scalar(async_url, exists)) is True
