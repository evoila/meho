# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The guides that ship with the built-in connectors name only real operations.

A guide goes out of date when an operation gets a new name or goes away.
This test loads every guide under ``connectors/``, registers every built-in
operation as MEHO does at start-up, and fails when a guide names an
operation that is not there.
"""

from __future__ import annotations

import re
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
from meho_backplane.connectors.mongodb.connector import MongoDbConnector
from meho_backplane.connectors.postgres.connector import PostgresConnector
from meho_backplane.connectors.postgres.query_guard import (
    assert_no_admin_functions,
    assert_no_secret_catalogs,
)
from meho_backplane.connectors.postgres.session import assert_read_only_sql
from meho_backplane.connectors.proxmox.ops import (
    PATH_PART_PATTERN,
    check_api_get_path,
    validate_api_path,
)
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import EndpointDescriptor
from meho_backplane.operations.typed_register import (
    clear_typed_op_snapshot,
    run_typed_op_registrars,
)
from meho_backplane.settings import get_settings

K8S_GUIDE = "k8s.workload.find-failure"
VAULT_GUIDE = "vault.kv.replace-password"
POSTGRES_GUIDE = "postgres.server.find-slowdown"
MONGODB_GUIDE = "mongodb.server.find-slowdown"
RABBITMQ_GUIDE = "rabbitmq.queue.find-backlog"
PROXMOX_GUIDE = "proxmox.vm.safe-change"
BIND9_GUIDE = "bind9.record.safe-change"
FREEIPA_GUIDE = "freeipa.access.find-login-refusal"

#: One operation that each guide lists and also uses in its text.
ONE_OPERATION = {
    K8S_GUIDE: "k8s.pod.info",
    VAULT_GUIDE: "vault.kv.generate",
    POSTGRES_GUIDE: "postgres.activity",
    MONGODB_GUIDE: "mongodb.current_ops",
    RABBITMQ_GUIDE: "rabbitmq.queues",
    PROXMOX_GUIDE: "proxmox.api.write",
    BIND9_GUIDE: "bind9.record.add",
    FREEIPA_GUIDE: "freeipa.hbac.test",
}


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
    async with get_sessionmaker()() as session:
        rows = (await session.execute(select(EndpointDescriptor))).scalars().all()
        session.expunge_all()
    # An operation of one tenant does not count: every tenant gets the guides.
    return {row.op_id: row for row in rows if row.tenant_id is None}


@pytest.mark.usefixtures("_built_in_settings")
async def test_shipped_guides_name_only_registered_operations() -> None:
    guides = _shipped()
    assert ONE_OPERATION.keys() <= guides.keys()
    operations = await _built_in_operations()

    assert validate_guide_operations(guides.values(), operations) == []
    products = {row.product for row in operations.values()}
    for guide in guides.values():
        assert {entry.connector for entry in guide.applies_to} <= products, guide.source

    # The same check fails when an operation that a guide names goes away.
    for guide_id, op_id in ONE_OPERATION.items():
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
        (POSTGRES_GUIDE, "postgres", "16.4 (Debian 16.4-1.pgdg120+1)", True),
        (POSTGRES_GUIDE, "postgres", "15", True),
        (POSTGRES_GUIDE, "postgres", "18.1", True),
        (POSTGRES_GUIDE, "postgres", "14.13", False),
        (POSTGRES_GUIDE, "postgres", "19", False),
        (POSTGRES_GUIDE, "postgres", None, False),
        (MONGODB_GUIDE, "mongodb", "7.0.14", True),
        (MONGODB_GUIDE, "mongodb", "8.2.1", True),
        (MONGODB_GUIDE, "mongodb", "6.0.18", False),
        (MONGODB_GUIDE, "mongodb", "9.0", False),
        (MONGODB_GUIDE, "mongodb", "", False),
        (RABBITMQ_GUIDE, "rabbitmq", "3.13.7", True),
        (RABBITMQ_GUIDE, "rabbitmq", "4.1.0", True),
        (RABBITMQ_GUIDE, "rabbitmq", None, True),
        (PROXMOX_GUIDE, "proxmox", "8.4.1", True),
        (PROXMOX_GUIDE, "proxmox", None, True),
        (BIND9_GUIDE, "bind9", "9.18.24", True),
        (BIND9_GUIDE, "bind9", "", True),
        (FREEIPA_GUIDE, "freeipa", "4.12.2", True),
        (FREEIPA_GUIDE, "freeipa", "not-a-version", True),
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


@pytest.mark.parametrize(
    ("guide_id", "connector"),
    [(POSTGRES_GUIDE, PostgresConnector), (MONGODB_GUIDE, MongoDbConnector)],
)
def test_a_guide_range_is_the_range_its_connector_supports(
    guide_id: str, connector: type[PostgresConnector] | type[MongoDbConnector]
) -> None:
    (entry,) = _shipped()[guide_id].applies_to
    assert entry.connector == connector.product
    assert entry.versions == connector.supported_version_range


def test_the_sql_of_the_postgres_guide_is_accepted_by_postgres_query() -> None:
    statements = re.findall(r"```sql\n(.*?)```", _shipped()[POSTGRES_GUIDE].body, re.DOTALL)
    assert statements
    for sql in statements:
        assert_read_only_sql(sql)
        assert_no_admin_functions(sql)
        assert_no_secret_catalogs(sql)


def _proxmox_paths(pattern: str) -> list[str]:
    """The API paths that *pattern* finds in the Proxmox guide, for one made-up VM."""
    found = re.findall(pattern, _shipped()[PROXMOX_GUIDE].body)
    return [path.format(node="pve1", type="qemu", vmid=100) for path in found]


def test_the_proxmox_guide_names_only_paths_that_the_operations_accept() -> None:
    reads = _proxmox_paths(r"`path: ([^`]+)`")
    writes = _proxmox_paths(r"POST `([^`]+)`")
    assert len(reads) == 4
    assert len(writes) == 4
    for path in reads:
        assert validate_api_path(path) == path
        assert check_api_get_path({"path": path}) is None
    for path in writes:
        assert validate_api_path(path) == path


def test_the_proxmox_guide_is_right_about_the_task_of_a_token_login() -> None:
    """When this fails, `proxmox.task.status` takes such a task: drop the way around it."""
    upid = "UPID:pve1:0001A2B3:0C4D5E6F:6750A1B2:qmstart:100:root@pam{}:"
    assert re.search(PATH_PART_PATTERN, upid.format(""))
    assert not re.search(PATH_PART_PATTERN, upid.format("!made-up"))
    assert "holds a `!`" in _shipped()[PROXMOX_GUIDE].body
