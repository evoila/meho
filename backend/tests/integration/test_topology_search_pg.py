# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Finding one machine among 10,000 in one target, on PostgreSQL.

SQLite compares text in another way and has another planner. So this module
checks on PostgreSQL that machine 8,000 is found by name, address and id and
its branch opens without a page of the tree, that pages of matches are right, and
that the slowest calls stay under the time limit without an index for
substrings. The second tenant has the same names and addresses.

Measured on PostgreSQL 16 with this data: 95 of 100 searches take less than 170
ms, whatever the text, and a branch takes 3 ms.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import insert, text

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import GraphNodeIdentity
from meho_backplane.settings import get_settings
from meho_backplane.targets.caller_view import WHOLE_TENANT, bound_target_view
from meho_backplane.topology.expand import read_expansion
from meho_backplane.topology.search import MAX_MATCHES, read_branch, search_topology
from tests._time_limits import wallclock_limit
from tests.fixtures import topology_estate_10k as fixture
from tests.integration.conftest import DOCKER_AVAILABLE, SKIP_REASON

pytestmark = pytest.mark.skipif(not DOCKER_AVAILABLE, reason=SKIP_REASON)

_TENANT_A = uuid.UUID("a1111111-1111-1111-1111-111111111111")
_TENANT_B = uuid.UUID("b2222222-2222-2222-2222-222222222222")
_MACHINES = 10_000
_P95_LIMIT_MS = 500.0
_CALLS = 20


def _estate(tenant_id: uuid.UUID) -> tuple[fixture.Estate, list[fixture.Row]]:
    """The 10,000-node estate and one more target with 10,000 machines in one folder."""
    estate = fixture.build_estate(tenant_id)
    target = estate.make_id("target", "big-site")
    estate.targets.append({**estate.targets[0], "id": target, "name": "big-site"})
    cluster = estate.add_node("cluster", "big-cluster", target=target)
    folder = estate.add_node("folder", "big-folder", target=target)
    estate.add_edge(folder, cluster, "belongs-to")
    identities: list[fixture.Row] = []
    for n in range(_MACHINES):
        vm = estate.add_node("vm", f"big-vm-{n:05}", target=target)
        estate.add_edge(vm, folder, "belongs-to")
        for key_type, value in (
            ("ip", f"10.20.{n // 250}.{n % 250}"),
            ("fqdn", f"machine-{n:05}.example.test"),
            ("bios-uuid", str(estate.make_id("bios", n))),
        ):
            identities.append(
                {
                    "id": estate.make_id("identity", n, key_type),
                    "tenant_id": tenant_id,
                    "node_id": vm,
                    "key_type": key_type,
                    "key_value": value,
                    "last_seen": datetime(2026, 1, 15, tzinfo=UTC),
                }
            )
    return estate, identities


@pytest.fixture
async def estate(pg_engine: None, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[fixture.Estate]:
    """Only one test may use it: the change of the unique index is one-way."""
    monkeypatch.setenv("UI_SESSION_ENCRYPTION_KEY", Fernet.generate_key().decode())
    get_settings.cache_clear()
    async with get_sessionmaker()() as session, session.begin():
        await fixture.use_scoped_identity(session)
        for tenant_id in (_TENANT_A, _TENANT_B):
            rows, identities = _estate(tenant_id)
            await fixture.seed_estate(session, rows)
            await session.execute(insert(GraphNodeIdentity), identities)
        await session.execute(text("ANALYZE"))
    with bound_target_view(WHOLE_TENANT):
        yield _estate(_TENANT_A)[0]
    get_settings.cache_clear()


async def _p95_ms(call: Callable[[], Awaitable[object]]) -> float:
    times = []
    for _ in range(_CALLS):
        start = time.perf_counter()
        await call()
        times.append((time.perf_counter() - start) * 1000)
    return sorted(times)[int(_CALLS * 0.95) - 1]


async def test_machine_8000_of_10000_is_found_and_its_branch_opens(estate: fixture.Estate) -> None:
    operator = Operator(
        sub="test-person",
        raw_jwt="header.payload.signature",
        tenant_id=_TENANT_A,
        tenant_role=TenantRole.OPERATOR,
    )
    ids = {node["name"]: node["id"] for node in estate.nodes}
    wanted, folder = ids["big-vm-08000"], ids["big-folder"]
    first = await read_expansion(_TENANT_A, parent_id=folder)
    assert (first.total_count, first.complete) == (_MACHINES, False)

    for query in (
        "BIG-vm-08000",
        "10.20.32.0",
        "Machine-08000.example.test",
        str(estate.make_id("bios", 8000)).upper(),
        str(wanted),
    ):
        match = (await search_topology(operator, query)).matches[0]
        assert (match.id, match.matched_on, match.group_label) == (wanted, "exact", "big-site")
        assert [up.name for up in match.ancestors] == ["big-cluster", "big-folder"]
    branch = (await read_branch(operator, wanted)).branch
    assert [step.name for step in branch] == ["big-cluster", "big-folder", "big-vm-08000"]

    # One name on every target: each match is another node of this tenant.
    twins = (await search_topology(operator, "web-01")).matches
    assert {m.id for m in twins} == {n["id"] for n in estate.nodes if n["name"] == "web-01"}
    assert len({m.group for m in twins}) == fixture.TARGET_COUNT

    # Every match once, in the order of the database, over many pages.
    listed: list[str] = []
    cursor = None
    while True:
        page = await search_topology(operator, "BIG-VM-01", limit=MAX_MATCHES, cursor=cursor)
        listed += [m.name for m in page.matches]
        assert page.total_count == 1000
        if page.complete:
            break
        cursor = page.next_cursor
    assert listed == [f"big-vm-{n:05}" for n in range(1000, 2000)]

    p95 = {
        "one name": await _p95_ms(lambda: search_topology(operator, "big-vm-08000")),
        "one address": await _p95_ms(lambda: search_topology(operator, "10.20.32.0")),
        "part of an address": await _p95_ms(lambda: search_topology(operator, "20.32")),
        "nearly every node": await _p95_ms(
            lambda: search_topology(operator, "m", limit=MAX_MATCHES)
        ),
        "nothing": await _p95_ms(lambda: search_topology(operator, "no-such-node")),
        "branch": await _p95_ms(lambda: read_branch(operator, wanted)),
    }
    print({name: round(ms) for name, ms in p95.items()})
    assert max(p95.values()) < wallclock_limit(_P95_LIMIT_MS), p95
