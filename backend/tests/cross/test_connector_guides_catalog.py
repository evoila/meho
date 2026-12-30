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
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import EndpointDescriptor
from meho_backplane.operations.typed_register import (
    clear_typed_op_snapshot,
    run_typed_op_registrars,
)
from meho_backplane.settings import get_settings

K8S_GUIDE = "k8s.workload.find-failure"
VAULT_GUIDE = "vault.kv.replace-password"
KEYCLOAK_GUIDE = "keycloak.user.find-sign-in-problem"
ARGOCD_GUIDE = "argocd.app.fix-out-of-sync"
HARBOR_GUIDE = "harbor.artifact.check-and-copy"
PHPIPAM_GUIDE = "phpipam.address.book"

#: One operation of each guide that the guide cannot do without.
KEY_OPERATION = {
    K8S_GUIDE: "k8s.pod.info",
    VAULT_GUIDE: "vault.kv.generate",
    KEYCLOAK_GUIDE: "keycloak.user.lock_status",
    ARGOCD_GUIDE: "argocd.app.diff",
    HARBOR_GUIDE: "harbor.artifact.vulnerabilities",
    PHPIPAM_GUIDE: "phpipam.address.reserve",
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
    async with get_sessionmaker()() as session:
        rows = (await session.execute(select(EndpointDescriptor))).scalars().all()
        session.expunge_all()
    # An operation of one tenant does not count: every tenant gets the guides.
    return {row.op_id: row for row in rows if row.tenant_id is None}


@pytest.mark.usefixtures("_built_in_settings")
async def test_shipped_guides_name_only_registered_operations() -> None:
    guides = _shipped()
    assert KEY_OPERATION.keys() <= guides.keys()
    operations = await _built_in_operations()

    assert validate_guide_operations(guides.values(), operations) == []
    products = {row.product for row in operations.values()}
    for guide in guides.values():
        assert {entry.connector for entry in guide.applies_to} <= products, guide.source

    # The same check fails when an operation that a guide names goes away.
    for guide_id, op_id in KEY_OPERATION.items():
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
    shipped = [guides[guide_id] for guide_id in KEY_OPERATION]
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
