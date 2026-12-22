# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Migration ``0216`` on a real PostgreSQL.

The upgrade makes ``operation_setup_proposal``. A proposal belongs to its
operation: the database removes it with the operation. The downgrade drops
the table, and a second upgrade makes it again.

Needs Docker (testcontainers). CI has it; a sandbox without it skips.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Iterator
from pathlib import Path

import pytest
from alembic import command
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from meho_backplane.db.migrations import alembic_config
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
    """One PostgreSQL migrated to ``0216``."""
    from testcontainers.postgres import PostgresContainer

    image = pgvector_test_image()
    container = start_test_container(lambda: PostgresContainer(image), image=image, what="pgvector")
    try:
        url = container.get_connection_url().replace(
            "postgresql+psycopg2://", "postgresql+asyncpg://"
        )
        _alembic(url, "upgrade", "0216")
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


def test_a_proposal_goes_with_its_operation(async_url: str) -> None:
    rule = (
        "SELECT rc.delete_rule FROM information_schema.referential_constraints rc "
        "JOIN information_schema.table_constraints tc "
        "ON tc.constraint_name = rc.constraint_name "
        "WHERE tc.table_name = 'operation_setup_proposal'"
    )
    assert asyncio.run(_scalar(async_url, rule)) == "CASCADE"


def test_downgrade_drops_the_table_and_upgrade_makes_it_again(async_url: str) -> None:
    exists = "SELECT to_regclass('public.operation_setup_proposal') IS NOT NULL"
    assert asyncio.run(_scalar(async_url, exists)) is True
    _alembic(async_url, "downgrade", "0215")
    assert asyncio.run(_scalar(async_url, exists)) is False
    _alembic(async_url, "upgrade", "0216")
    assert asyncio.run(_scalar(async_url, exists)) is True
