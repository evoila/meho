# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Real-Postgres check: the last confirmation of a group names its own person.

Person A reads a group that A confirmed before. Person B confirms the same
group and commits. Then A confirms it. The group row holds A as the
confirmer, A's time and A's attributes, not B's name next to A's answers.
"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import EndpointDescriptor, OperationGroup
from meho_backplane.operations.ingest.declared_attributes import DeclaredAttributes
from meho_backplane.operations.ingest.group_attributes import confirm_group

from .conftest import pg_engine  # noqa: F401 — pytest-discovered fixture

_VERSION = "1.0"
_IMPL_ID = "example-rest"
_METHODS = ("GET", "POST", "DELETE")


def _docker_socket_present() -> bool:
    return Path("/var/run/docker.sock").exists() or os.environ.get("DOCKER_HOST") is not None


_skip_no_docker = pytest.mark.skipif(
    not _docker_socket_present(),
    reason="Docker socket unavailable in this sandbox; runs in CI where Postgres is provisioned.",
)


def _answers(*, deletes: bool) -> dict[str, DeclaredAttributes]:
    return {
        f"{method}:/items": DeclaredAttributes.model_validate(
            {
                "effect": "change",
                "credential": None,
                "changes_rights": False,
                "caller_address": False,
                "cannot_be_undone": False,
                "runs_caller_code": False,
                "turns_off_safeguard": False,
                "interrupts_service": False,
                "deletes": deletes,
            }
        )
        for method in _METHODS
    }


async def _seed(product: str) -> None:
    async with get_sessionmaker()() as session:
        group_id = uuid.uuid4()
        session.add(
            OperationGroup(
                id=group_id,
                tenant_id=None,
                product=product,
                version=_VERSION,
                impl_id=_IMPL_ID,
                group_key="items",
                name="Items",
                when_to_use="Use for items.",
                review_status="staged",
            )
        )
        await session.flush()
        for method in _METHODS:
            session.add(
                EndpointDescriptor(
                    tenant_id=None,
                    product=product,
                    version=_VERSION,
                    impl_id=_IMPL_ID,
                    op_id=f"{method}:/items",
                    source_kind="ingested",
                    method=method,
                    path="/items",
                    summary=f"{method} items",
                    group_id=group_id,
                    tags=["test"],
                    parameter_schema={"type": "object"},
                    safety_level="safe",
                    requires_approval=False,
                    is_enabled=False,
                )
            )
        await session.commit()


async def _load_group(session: AsyncSession, product: str) -> OperationGroup:
    result = await session.execute(select(OperationGroup).where(OperationGroup.product == product))
    group: OperationGroup = result.scalar_one()
    return group


@_skip_no_docker
async def test_last_confirmation_stores_its_own_person_and_time(
    pg_engine: None,  # noqa: F811 — fixture
) -> None:
    product = f"example-{uuid.uuid4().hex[:8]}"
    await _seed(product)
    sessionmaker = get_sessionmaker()
    first_time = datetime(2026, 1, 1, tzinfo=UTC)
    b_time = first_time + timedelta(hours=1)
    a_time = first_time + timedelta(hours=2)

    async with sessionmaker() as setup:
        group = await _load_group(setup, product)
        await confirm_group(
            setup, group, confirmed_by="person-a", now=first_time, answers=_answers(deletes=False)
        )
        await setup.commit()

    async with sessionmaker() as person_a:
        group_seen_by_a = await _load_group(person_a, product)
        assert group_seen_by_a.attributes_confirmed_by == "person-a"

        async with sessionmaker() as person_b:
            group_seen_by_b = await _load_group(person_b, product)
            await confirm_group(
                person_b,
                group_seen_by_b,
                confirmed_by="person-b",
                now=b_time,
                answers=_answers(deletes=False),
            )
            await person_b.commit()

        await confirm_group(
            person_a,
            group_seen_by_a,
            confirmed_by="person-a",
            now=a_time,
            answers=_answers(deletes=True),
        )
        await person_a.commit()

    async with sessionmaker() as check:
        stored = await _load_group(check, product)
        assert stored.attributes_confirmed_by == "person-a"
        confirmed_at = stored.attributes_confirmed_at
        assert confirmed_at is not None
        assert confirmed_at.replace(tzinfo=confirmed_at.tzinfo or UTC) == a_time
        rows = (
            (
                await check.execute(
                    select(EndpointDescriptor).where(EndpointDescriptor.product == product)
                )
            )
            .scalars()
            .all()
        )
        assert len(rows) == len(_METHODS)
        assert all(row.deletes is True for row in rows)
