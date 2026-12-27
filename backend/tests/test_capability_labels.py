# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Capability labels: which are accepted, and where they are found and shown.

That they authorize nothing is in ``tests/cross/test_capability_labels_authorize_nothing.py``.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from sqlalchemy import select, update

from meho_backplane.connectors.azure.compute import OPS as AZURE_OPS
from meho_backplane.connectors.hyperv.ops_vms import VMS_OPS
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import EndpointDescriptor
from meho_backplane.operations.capability_labels import (
    CAPABILITY_LABEL_MAX_CHARS,
    CAPABILITY_LABELS_MAX,
    stored_capability_labels,
    validate_capability_labels,
)
from meho_backplane.operations.ingest.service import _review_op
from meho_backplane.operations.meta_tools import describe_descriptor, search_operations
from meho_backplane.policy.explain import CallQuestion, explain_call, without_policy
from meho_backplane.ui.templating import get_templates
from tests._capability_label_helpers import LABEL, embedding_service, operator, register

from ._targets_helpers import _settings_env  # noqa: F401

_TENANT_A = uuid.UUID("00000000-0000-0000-0000-00000000ca1a")
_TENANT_B = uuid.UUID("00000000-0000-0000-0000-00000000ca1b")
_CANARY = "MADE-UP-canary-value-0123456789"  # gitleaks:allow


@pytest.fixture(autouse=True)
def _same_vector(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    service = embedding_service()
    monkeypatch.setattr("meho_backplane.operations._search.get_embedding_service", lambda: service)
    yield


async def _search(product: str, query: str = LABEL, tenant: uuid.UUID = _TENANT_A) -> Any:
    return await search_operations(
        operator(tenant), {"connector_id": f"{product}-1.x", "query": query}
    )


async def _row(op_id: str) -> EndpointDescriptor:
    async with get_sessionmaker()() as session:
        return (
            await session.execute(
                select(EndpointDescriptor).where(EndpointDescriptor.op_id == op_id)
            )
        ).scalar_one()


# --- Which labels are accepted ---------------------------------------------


def test_valid_labels_are_sorted_and_the_default_is_none() -> None:
    labels = ("network.firewall.rule.read", "infra.vm.power_cycle")
    assert validate_capability_labels("x.op", labels) == sorted(labels)
    assert validate_capability_labels("x.op", ()) == []
    longest = "a." + "b" * (CAPABILITY_LABEL_MAX_CHARS - 2)
    assert validate_capability_labels("x.op", [longest]) == [longest]


@pytest.mark.parametrize(
    "labels",
    [
        None,
        LABEL,
        {LABEL: "x"},
        7,
        [None],
        [7],
        [[LABEL]],
        [""],
        [" "],
        ["infra"],
        ["Infra.vm.list"],
        ["infra..list"],
        [".infra.vm"],
        ["infra.vm."],
        ["infra.vm-list"],
        ["infra.*"],
        ["1nfra.vm"],
        ["infra.vm.list\n"],
        ["infra.vm\x00.list"],
        ["infra.vm\u202e.list"],
        ["\u0456nfra.vm.list"],
        ["infra.<script>alert(1)</script>"],
        ["a.b.c.d.e.f.g"],
        ["a." + "b" * CAPABILITY_LABEL_MAX_CHARS],
        [LABEL, LABEL],
        [f"infra.vm{n}" for n in range(CAPABILITY_LABELS_MAX + 1)],
    ],
)
def test_a_wrong_label_is_refused_and_never_shown_from_a_stored_row(labels: Any) -> None:
    with pytest.raises(ValueError, match="capability_labels"):
        validate_capability_labels("x.op", labels)
    assert stored_capability_labels(labels) == []


@pytest.mark.asyncio
async def test_registration_refuses_a_wrong_label_and_does_not_repeat_its_text(
    capfd: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(ValueError, match=r"capability_labels\[1\]") as refused:
        await register("labone", "labone.vm.list", capability_labels=[LABEL, _CANARY])
    assert _CANARY not in str(refused.value)
    assert _CANARY not in "".join(capfd.readouterr())
    async with get_sessionmaker()() as session:
        rows = await session.execute(
            select(EndpointDescriptor).where(EndpointDescriptor.product == "labone")
        )
        assert rows.first() is None


# --- Search ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_one_label_finds_the_same_job_on_two_vendors() -> None:
    for product, op_id in (("labone", "labone.vm.list"), ("labtwo", "labtwo.guest.enumerate")):
        await register(product, f"{product}.a.first")
        await register(product, op_id, capability_labels=[LABEL])
        answer = await _search(product, "Infra.VM.List")
        assert answer["outcome"] == "matched"
        assert answer["hits"][0]["op_id"] == op_id
        assert answer["hits"][0]["capability_labels"] == [LABEL]
        # An operation with no label carries no extra field.
        assert all("capability_labels" not in hit for hit in answer["hits"][1:])


@pytest.mark.asyncio
async def test_a_label_on_two_operations_is_ambiguous_and_an_unknown_one_changes_nothing() -> None:
    await register("labone", "labone.a.first")
    before = await _search("labone", "infra.host.list")
    await register("labone", "labone.vm.list", capability_labels=[LABEL])
    await register("labone", "labone.vm.all", capability_labels=[LABEL])
    answer = await _search("labone")
    assert answer["outcome"] == "ambiguous"
    assert {hit["op_id"] for hit in answer["hits"][:2]} == {"labone.vm.list", "labone.vm.all"}
    after = await _search("labone", "infra.host.list")
    assert after["outcome"] == before["outcome"]
    assert after["hits"][0]["op_id"] == before["hits"][0]["op_id"]


@pytest.mark.asyncio
async def test_a_start_with_other_labels_replaces_the_stored_ones() -> None:
    await register("labone", "labone.vm.list", capability_labels=[LABEL])
    embedded = (await _row("labone.vm.list")).embedding
    await register("labone", "labone.vm.list")
    row = await _row("labone.vm.list")
    assert row.capability_labels == []
    assert row.embedding == embedded


@pytest.mark.asyncio
async def test_a_label_does_not_show_an_operation_that_is_off_or_of_another_tenant() -> None:
    await register("labone", "labone.a.first")
    await register("labone", "labone.vm.list", capability_labels=[LABEL])
    async with get_sessionmaker()() as session, session.begin():
        await session.execute(
            update(EndpointDescriptor)
            .where(EndpointDescriptor.op_id == "labone.vm.list")
            .values(is_enabled=False)
        )
        for tenant, op_id in ((_TENANT_A, "own.vm.list"), (_TENANT_B, "secret.vm.list")):
            session.add(
                EndpointDescriptor(
                    tenant_id=tenant,
                    product="labten",
                    version="1.x",
                    impl_id="labten",
                    op_id=op_id,
                    source_kind="typed",
                    handler_ref="tests._capability_label_helpers.handler",
                    summary=_CANARY if tenant == _TENANT_B else "Own.",
                    capability_labels=[LABEL],
                )
            )
    off = await _search("labone")
    assert "labone.vm.list" not in [hit["op_id"] for hit in off["hits"]]
    for tenant, op_id in ((_TENANT_A, "own.vm.list"), (_TENANT_B, "secret.vm.list")):
        answer = await _search("labten", tenant=tenant)
        assert [hit["op_id"] for hit in answer["hits"]] == [op_id]
        assert (_CANARY in str(answer)) is (tenant == _TENANT_B)


# --- Where the labels are shown ----------------------------------------------


@pytest.mark.asyncio
async def test_the_contract_the_read_the_review_and_explain_show_the_labels() -> None:
    await register("labone", "labone.vm.list", capability_labels=[LABEL])
    row = await _row("labone.vm.list")
    asker = operator(_TENANT_A)

    contract = await search_operations(
        asker, {"connector_id": "labone-1.x", "op_id": "labone.vm.list"}
    )
    assert contract["operation"]["capability_labels"] == [LABEL]
    read = await describe_descriptor(asker, row.id)
    assert read is not None
    assert read.capability_labels == [LABEL]

    review = _review_op(row)
    assert review.capability_labels == [LABEL]
    html = get_templates().get_template("connectors/_review_op_row.html")
    shown = html.render(connector_id="labone-1.x", op=review.model_dump(), is_tenant_admin=False)
    assert f"Capability labels: {LABEL}. They only help to find the operation" in shown

    question = CallQuestion(asker=asker, me=True, connector_id="labone-1.x", op_id="labone.vm.list")
    # The caller who may not see the policy still sees the labels.
    answer = without_policy(await explain_call(question))
    assert answer.capability_labels == [LABEL]
    assert "grant no access" in str(type(answer).model_fields["capability_labels"].description)
    page = (
        get_templates()
        .get_template("policy/_explain_result.html")
        .render(answer=answer, error=None, with_file=None, login="")
    )
    assert f"Capability labels: {LABEL}. They only help to find the operation" in page


def test_the_vm_lists_of_two_shipped_connectors_share_a_label() -> None:
    labelled = [op.op_id for op in (*VMS_OPS, *AZURE_OPS) if LABEL in op.capability_labels]
    assert labelled == ["hyperv.vms.list", "azure.vm.list"]
