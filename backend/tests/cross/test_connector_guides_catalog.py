# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The guides that ship with the built-in connectors name only real operations.

A guide goes out of date when an operation gets a new name or goes away.
This test loads every guide under ``connectors/``, registers every built-in
operation as MEHO does at start-up, and fails when a guide names an
operation that is not there.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from meho_backplane.connectors.guides import (
    Guide,
    discover_connector_guides,
    filter_guides_for_estate,
    validate_guide_operations,
)
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import EndpointDescriptor
from meho_backplane.operations.typed_register import (
    clear_typed_op_snapshot,
    run_typed_op_registrars,
)
from meho_backplane.settings import get_settings
from tests._robot_vswitch_fixtures import ingest_shipped_spec, make_embedding_service

K8S_GUIDE = "k8s.workload.find-failure"
VAULT_GUIDE = "vault.kv.replace-password"


@pytest.fixture
def _built_in_settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    clear_typed_op_snapshot()
    yield
    clear_typed_op_snapshot()
    get_settings.cache_clear()


def _shipped() -> dict[str, Guide]:
    return {guide.id: guide for guide in discover_connector_guides()}


async def _built_in_operations() -> dict[str, EndpointDescriptor]:
    embedding = AsyncMock()
    embedding.encode_one.return_value = [0.1] * 384
    embedding.encode.return_value = [[0.1] * 384]
    embedding.dimension = 384
    await run_typed_op_registrars(embedding_service=embedding)
    # Hetzner Robot has no operation in code: all come from the API spec that MEHO ships.
    await ingest_shipped_spec(make_embedding_service())
    async with get_sessionmaker()() as session:
        rows = (await session.execute(select(EndpointDescriptor))).scalars().all()
        session.expunge_all()
    # An operation of one tenant does not count: every tenant gets the guides.
    return {row.op_id: row for row in rows if row.tenant_id is None}


@pytest.mark.usefixtures("_built_in_settings")
async def test_shipped_guides_name_only_registered_operations() -> None:
    guides = _shipped()
    assert {K8S_GUIDE, VAULT_GUIDE} <= guides.keys()
    operations = await _built_in_operations()

    assert validate_guide_operations(guides.values(), operations) == []
    products = {row.product for row in operations.values()}
    for guide in guides.values():
        assert {entry.connector for entry in guide.applies_to} <= products, guide.source

    # The same check fails when an operation that a guide names goes away.
    for guide_id, op_id in ((K8S_GUIDE, "k8s.pod.info"), (VAULT_GUIDE, "vault.kv.generate")):
        errors = validate_guide_operations([guides[guide_id]], operations.keys() - {op_id})
        assert {(e.guide_id, e.op_id, e.where) for e in errors} == {
            (guide_id, op_id, "operations"),
            (guide_id, op_id, "body"),
        }


def test_every_listed_operation_is_used_in_the_guide_text() -> None:
    for guide in _shipped().values():
        unused = [op_id for op_id in guide.operations if f"`{op_id}`" not in guide.body]
        assert not unused, f"{guide.source} lists operations it never uses: {unused}"


@pytest.mark.parametrize(
    ("guide_id", "connector", "version", "kept"),
    [
        (K8S_GUIDE, "k8s", "v1.34.2+rke2r1", True),
        (K8S_GUIDE, "k8s", "v1.33.5-gke.1080000", True),
        (K8S_GUIDE, "k8s", "v1.32.9-eks-3025e55", True),
        (K8S_GUIDE, "k8s", "v1.31.9", False),
        (K8S_GUIDE, "k8s", None, False),
        (VAULT_GUIDE, "vault", "1.20.4+ent", True),
        (VAULT_GUIDE, "vault", "2.2.0", True),
        (VAULT_GUIDE, "vault", "1.17.6", True),
        (VAULT_GUIDE, "vault", None, True),
        (VAULT_GUIDE, "vault", "", True),
        (VAULT_GUIDE, "vault", "not-a-version", True),
    ],
)
def test_shipped_guide_fits_the_versions_it_is_written_for(
    guide_id: str, connector: str, version: str | None, kept: bool
) -> None:
    guide = _shipped()[guide_id]
    assert filter_guides_for_estate([guide], {connector}, {connector: [version]}) == (
        [guide] if kept else []
    )


def test_two_estates_get_only_their_own_guides() -> None:
    guides = _shipped()
    pair = [guides[K8S_GUIDE], guides[VAULT_GUIDE]]
    first = filter_guides_for_estate(pair, {"k8s"}, {"k8s": ["v1.34.2"]})
    second = filter_guides_for_estate(pair, {"vault"}, {"vault": ["1.20.4"]})
    assert [guide.id for guide in first] == [K8S_GUIDE]
    assert [guide.id for guide in second] == [VAULT_GUIDE]


def test_a_guide_that_only_mentions_a_stale_operation_is_caught() -> None:
    guide = _shipped()[VAULT_GUIDE]
    stale = replace(guide, body=f"{guide.body}\nThen call `vault.kv.no_such_op`.")
    errors = validate_guide_operations([stale], guide.operations)
    assert [(e.op_id, e.where) for e in errors] == [("vault.kv.no_such_op", "body")]
