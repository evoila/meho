# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The 10,000-node test estate has the size and the awkward parts it promises.

The browser tests of ``/ui/topology`` (:mod:`tests.browser`) open these
parts by name. If a part went missing there, those tests would check less
than they say.
"""

from __future__ import annotations

import uuid
from collections import Counter
from collections.abc import Iterator

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import GraphEdge, GraphNode, is_valid_kind_slug
from meho_backplane.settings import get_settings
from meho_backplane.topology.health import load_estate_health
from meho_backplane.topology.query import list_nodes
from meho_backplane.topology.visibility import EVERY_NODE
from tests.conftest import DEFAULT_AUDIENCE, DEFAULT_ISSUER
from tests.fixtures import topology_estate_10k as fixture

_TENANT_A = uuid.UUID("11111111-1111-1111-1111-111111111111")
_TENANT_B = uuid.UUID("22222222-2222-2222-2222-222222222222")


@pytest.fixture(autouse=True)
def _settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", DEFAULT_ISSUER)
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", DEFAULT_AUDIENCE)
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture(scope="module")
def estate() -> fixture.Estate:
    return fixture.build_estate(_TENANT_A)


def test_size_and_valid_rows(estate: fixture.Estate) -> None:
    ids = {node["id"] for node in estate.nodes}
    assert len(ids) == len(estate.nodes) == fixture.NODE_COUNT == 10_000
    assert len({edge["id"] for edge in estate.edges}) == fixture.EDGE_COUNT == 30_000
    assert all(e["from_node_id"] in ids and e["to_node_id"] in ids for e in estate.edges)
    assert all(is_valid_kind_slug(row["kind"]) for row in estate.nodes + estate.edges)


def test_the_same_tenant_always_gets_the_same_rows(estate: fixture.Estate) -> None:
    again = fixture.build_estate(_TENANT_A)
    assert (again.targets, again.nodes, again.edges, again.sensors) == (
        estate.targets,
        estate.nodes,
        estate.edges,
        estate.sensors,
    )


def test_a_dense_cluster_links_every_pair(estate: fixture.Estate) -> None:
    cluster = {node["id"] for node in estate.named("dense-01-")}
    inside = [e for e in estate.edges if {e["from_node_id"], e["to_node_id"]} <= cluster]
    assert len(cluster) == fixture.DENSE_SIZE
    assert len(inside) == fixture.DENSE_SIZE * (fixture.DENSE_SIZE - 1) // 2


def test_every_target_has_the_same_names(estate: fixture.Estate) -> None:
    targets = Counter((node["kind"], node["name"]) for node in estate.nodes)
    repeated = {key: count for key, count in targets.items() if count > 1}
    assert repeated == dict.fromkeys(fixture.SAME_NAME_ASSETS, fixture.TARGET_COUNT)


def test_missing_parents_and_unassigned_nodes(estate: fixture.Estate) -> None:
    by_id = {node["id"]: node for node in estate.nodes}
    with_node = {node["target_id"] for node in estate.nodes if node["kind"] == "target"}
    without_node = {target["id"] for target in estate.targets} - with_node
    assert len(without_node) == fixture.TARGETS_WITHOUT_NODE
    assert without_node <= {node["target_id"] for node in estate.nodes}

    orphans = estate.named("orphan-")
    known_scopes = {f"target:{target['id']}" for target in estate.targets}
    assert orphans and all(node["target_id"] is None for node in orphans)
    assert not known_scopes & {node["source_scope"] for node in orphans}

    stranded = {node["id"] for node in estate.named("stranded-")}
    hosts = [by_id[e["to_node_id"]] for e in estate.edges if e["from_node_id"] in stranded]
    assert len(hosts) == len(stranded) and all(host["last_seen"] is None for host in hosts)

    curated = [node for node in estate.nodes if node["source"] == "curated"]
    assert curated == estate.named("curated-")
    assert all(node["target_id"] is None for node in curated)


@pytest.mark.parametrize(("label", "size"), [("self", 1), ("pair", 2), ("ring", 8)])
def test_a_cycle_comes_back_to_its_start(estate: fixture.Estate, label: str, size: int) -> None:
    ids = {node["id"] for node in estate.named(f"cycle-{label}-")}
    after = {e["from_node_id"]: e["to_node_id"] for e in estate.edges if e["from_node_id"] in ids}
    start = at = min(ids)
    for step in range(1, size + 1):
        at = after[at]
        assert (at == start) == (step == size)


async def test_seeded_tenants_stay_apart_and_show_mixed_health(estate: fixture.Estate) -> None:
    """Two tenants with the same names: each reads only its own rows."""
    other = fixture.build_estate(_TENANT_B)
    assert not {n["id"] for n in estate.nodes} & {n["id"] for n in other.nodes}
    async with get_sessionmaker()() as session:
        async with session.begin():
            await fixture.use_scoped_identity(session)
            await fixture.seed_estate(session, estate)
            await fixture.seed_estate(session, other)
        for model, expected in ((GraphNode, 10_000), (GraphEdge, 30_000)):
            count = select(func.count()).where(model.tenant_id == _TENANT_A)
            assert await session.scalar(count) == expected

        listed = await list_nodes(
            session, _TENANT_A, visibility=EVERY_NODE, name_contains="default", limit=100
        )
        assert {n.id for n in listed} == {n["id"] for n in estate.named("default")}
        retired = await list_nodes(
            session, _TENANT_A, visibility=EVERY_NODE, name_contains="retired-host-"
        )
        assert retired == []

        health = (await load_estate_health(session, _TENANT_A)).by_node
        assert set(health) <= {node["id"] for node in estate.nodes}
        states = Counter(h.effective_state for h in health.values())
        assert {"critical", "warning", "ok", "unknown", "none"} <= set(states)
        assert len(health) < fixture.NODE_COUNT  # the rest has no health at all


async def test_same_names_are_refused_before_the_scope_cut_over(estate: fixture.Estate) -> None:
    """Without the cut-over the old unique key holds, so the seed must fail."""
    async with get_sessionmaker()() as session:
        with pytest.raises(IntegrityError):
            async with session.begin():
                await fixture.seed_estate(session, estate)
        assert await session.scalar(select(func.count()).select_from(GraphNode)) == 0
