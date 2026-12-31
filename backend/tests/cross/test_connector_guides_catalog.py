# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The guides that ship with the built-in connectors name only real operations.

A guide goes out of date when an operation gets a new name or goes away.
This test loads every guide under ``connectors/``, registers every built-in
operation as MEHO does at start-up, and fails when a guide names an
operation that is not there.
"""

from __future__ import annotations

import json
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
from tests._robot_vswitch_fixtures import ingest_shipped_spec, make_embedding_service

K8S_GUIDE = "k8s.workload.find-failure"
VAULT_GUIDE = "vault.kv.replace-password"
KEYCLOAK_GUIDE = "keycloak.user.find-sign-in-problem"
ARGOCD_GUIDE = "argocd.app.fix-out-of-sync"
HARBOR_GUIDE = "harbor.artifact.check-and-copy"
PHPIPAM_GUIDE = "phpipam.address.book"
LINUX_GUIDE = "linux.service.repair"
LOKI_GUIDE = "loki.logs.find-lines"
PROMETHEUS_GUIDE = "prometheus.alert.find-cause"
RKE2_GUIDE = "rke2.node.safe-change"
TEMPO_GUIDE = "tempo.trace.find-slow-request"
POSTGRES_GUIDE = "postgres.server.find-slowdown"
MONGODB_GUIDE = "mongodb.server.find-slowdown"
RABBITMQ_GUIDE = "rabbitmq.queue.find-backlog"
PROXMOX_GUIDE = "proxmox.vm.safe-change"
BIND9_GUIDE = "bind9.record.safe-change"
FREEIPA_GUIDE = "freeipa.access.find-login-refusal"

#: An operation of each guide that the text also names. The check must notice
#: when it goes away.
NAMED_OPERATION = {
    K8S_GUIDE: "k8s.pod.info",
    VAULT_GUIDE: "vault.kv.generate",
    LINUX_GUIDE: "linux.logs.read",
    LOKI_GUIDE: "loki.query_range",
    PROMETHEUS_GUIDE: "prometheus.targets",
    RKE2_GUIDE: "rke2.node.service.status",
    TEMPO_GUIDE: "tempo.trace",
    KEYCLOAK_GUIDE: "keycloak.user.lock_status",
    ARGOCD_GUIDE: "argocd.app.diff",
    HARBOR_GUIDE: "harbor.artifact.vulnerabilities",
    PHPIPAM_GUIDE: "phpipam.address.reserve",
    POSTGRES_GUIDE: "postgres.activity",
    MONGODB_GUIDE: "mongodb.current_ops",
    RABBITMQ_GUIDE: "rabbitmq.queues",
    PROXMOX_GUIDE: "proxmox.api.write",
    BIND9_GUIDE: "bind9.record.add",
    FREEIPA_GUIDE: "freeipa.hbac.test",
}

#: The parameters a guide tells an agent to send, by guide and operation.
NAMED_PARAMETERS: dict[str, dict[str, set[str]]] = {
    LINUX_GUIDE: {
        "linux.service.status": {"unit"},
        "linux.logs.read": {"source", "since"},
        "linux.file.write": {"validate_command"},
        "linux.service.control": {"unit", "action"},
    },
    LOKI_GUIDE: {
        "loki.label_values": {"name", "start", "end", "tenant"},
        "loki.series": {"match", "start", "end", "tenant"},
        "loki.query": {"time", "tenant"},
        "loki.query_range": {"start", "end", "limit", "direction", "tenant"},
    },
    PROMETHEUS_GUIDE: {
        "prometheus.rules": {"type"},
        "prometheus.targets": {"state"},
        "prometheus.series": {"match"},
        "prometheus.query_range": {"query", "start", "end", "step"},
    },
    RKE2_GUIDE: {
        "rke2.node.config.update": {"patch", "semantics"},
        "rke2.node.service.restart": {"unit"},
    },
    TEMPO_GUIDE: {
        "tempo.search_tag_values": {"tag", "start", "end", "tenant"},
        "tempo.search": {"q", "start", "end", "limit", "tenant"},
        "tempo.trace": {"trace_id", "start", "end", "tenant"},
        "tempo.metrics_query_range": {"q", "start", "end", "step", "tenant"},
    },
}

#: The operations that wait for approval, as the guide text says. Every other
#: operation of these guides must be a plain read.
WAITS_FOR_APPROVAL = {
    LINUX_GUIDE: {"linux.file.write", "linux.service.control", "linux.script.run"},
    LOKI_GUIDE: set(),
    PROMETHEUS_GUIDE: set(),
    RKE2_GUIDE: {
        "rke2.node.config.get",
        "rke2.node.config.update",
        "rke2.node.service.restart",
        "rke2.etcd-snapshot.save",
        "rke2.token.rotate",
    },
    TEMPO_GUIDE: set(),
}

#: Names in the guide text that no operation contract holds. They come from the
#: product itself (its API or source code) or from MEHO's own tools.
NAMES_FROM_ELSEWHERE = {
    # Keycloak 26, org.keycloak.events.Errors
    KEYCLOAK_GUIDE: {
        "invalid_user_credentials",
        "user_disabled",
        "user_not_found",
        "user_temporarily_disabled",
    },
    # Argo CD 3, the Application type
    ARGOCD_GUIDE: {"finishedAt", "syncPolicy"},
    # Harbor 2, NativeReportSummary, and one word of a made-up image name
    HARBOR_GUIDE: {"scan_status", "Success", "web"},
    # The MEHO tool, and a field of the approval card of phpipam.address.release.
    # The tool itself never fills that field: see
    # test_only_the_approval_card_of_a_release_names_the_holder in
    # tests/test_connectors_phpipam_governed.py.
    PHPIPAM_GUIDE: {"preview_operation", "held_by"},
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
    assert NAMED_OPERATION.keys() <= guides.keys()
    operations = await _built_in_operations()

    assert validate_guide_operations(guides.values(), operations) == []
    products = {row.product for row in operations.values()}
    for guide in guides.values():
        assert {entry.connector for entry in guide.applies_to} <= products, guide.source

    # The same check fails when an operation that a guide names goes away.
    for guide_id, op_id in NAMED_OPERATION.items():
        errors = validate_guide_operations([guides[guide_id]], operations.keys() - {op_id})
        assert {(e.guide_id, e.op_id, e.where) for e in errors} == {
            (guide_id, op_id, "operations"),
            (guide_id, op_id, "body"),
        }


@pytest.mark.usefixtures("_built_in_settings")
async def test_guides_name_only_real_parameters_and_fields() -> None:
    """A made-up field name sends an agent to a value that is never there."""
    guides = _shipped()
    operations = await _built_in_operations()
    for guide_id, from_elsewhere in NAMES_FROM_ELSEWHERE.items():
        guide = guides[guide_id]
        named = {
            name
            for span in re.findall(r"`([^`\n]+)`", guide.body)
            if span not in guide.operations
            for name in re.findall(r"[A-Za-z_]\w+", span)
        }
        contracts = json.dumps(
            [
                (row.description, row.parameter_schema, row.response_schema, row.llm_instructions)
                for row in (operations[op_id] for op_id in guide.operations)
            ]
        )
        unknown = named - set(re.findall(r"\w+", contracts))
        assert unknown == from_elsewhere, guide.source


@pytest.mark.usefixtures("_built_in_settings")
async def test_guides_name_real_parameters_and_the_right_approval() -> None:
    guides = _shipped()
    operations = await _built_in_operations()
    for guide_id, by_operation in NAMED_PARAMETERS.items():
        guide = guides[guide_id]
        for op_id, names in by_operation.items():
            assert op_id in guide.operations
            assert names <= operations[op_id].parameter_schema["properties"].keys(), op_id
            for name in names:
                assert re.search(rf"`{name}[`:]", guide.body), (guide_id, name)
    for guide_id, waits in WAITS_FOR_APPROVAL.items():
        rows = [operations[op_id] for op_id in guides[guide_id].operations]
        assert {row.op_id for row in rows if row.requires_approval} == waits
        assert {row.op_id for row in rows if row.safety_level != "safe"} == waits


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
        (KEYCLOAK_GUIDE, "keycloak", "26.4.7", True),
        (KEYCLOAK_GUIDE, "keycloak", None, True),
        (ARGOCD_GUIDE, "argocd", "v3.3.9+abc1234", True),
        (ARGOCD_GUIDE, "argocd", None, True),
        (HARBOR_GUIDE, "harbor", "v2.11.0", True),
        (HARBOR_GUIDE, "harbor", None, True),
        # phpIPAM never reports a version.
        (PHPIPAM_GUIDE, "phpipam", None, True),
        (PHPIPAM_GUIDE, "phpipam", "", True),
        (LINUX_GUIDE, "linux", "24.04", True),
        (LINUX_GUIDE, "linux", None, True),
        (LOKI_GUIDE, "loki", "2.9.4", True),
        (LOKI_GUIDE, "loki", None, True),
        (PROMETHEUS_GUIDE, "prometheus", "3.1.0", True),
        (PROMETHEUS_GUIDE, "prometheus", "0.36.1", True),
        (PROMETHEUS_GUIDE, "prometheus", None, True),
        (RKE2_GUIDE, "rke2", "v1.34.2+rke2r1", True),
        (RKE2_GUIDE, "rke2", None, True),
        (RKE2_GUIDE, "rke2", "", True),
        (TEMPO_GUIDE, "tempo", "2.6.1", True),
        (TEMPO_GUIDE, "tempo", "not-a-version", True),
        (LINUX_GUIDE, "rke2", "24.04", False),
        (RKE2_GUIDE, "k8s", "v1.34.2+rke2r1", False),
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
    shipped = [guides[guide_id] for guide_id in NAMED_OPERATION]
    first = filter_guides_for_estate(
        shipped, {"k8s", "harbor"}, {"k8s": ["v1.34.2"], "harbor": ["v2.11.0"]}
    )
    second = filter_guides_for_estate(
        shipped, {"vault", "phpipam"}, {"vault": ["1.20.4"], "phpipam": [None]}
    )
    assert [guide.id for guide in first] == [K8S_GUIDE, HARBOR_GUIDE]
    assert [guide.id for guide in second] == [VAULT_GUIDE, PHPIPAM_GUIDE]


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
