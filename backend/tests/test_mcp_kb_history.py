# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``search_knowledge``: exact mode, the history of an entry, one old revision."""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from typing import Any
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.kb.schemas import KbEntry
from meho_backplane.kb.service import KbService
from meho_backplane.mcp.tools.knowledge import _bounded_search_response
from meho_backplane.operations.delivery_budget import measure_delivered_wire_bytes
from meho_backplane.untrusted_text import wrap_untrusted_text
from tests._kb_embedding_stub import fake_embedding_service
from tests.mcp_test_fixtures import (
    client_with_operator,  # noqa: F401 -- pytest fixture re-export
    post_mcp,
    required_settings_env,  # noqa: F401 -- autouse pytest fixture
    seeded_operator_tenant,  # noqa: F401 -- pytest fixture re-export
)

pytestmark = [
    pytest.mark.parametrize("client_with_operator", [TenantRole.OPERATOR], indirect=True),
    pytest.mark.usefixtures("seeded_operator_tenant"),
]


@pytest.fixture(autouse=True)
def _stub_embedding() -> Iterator[None]:
    with patch(
        "meho_backplane.retrieval.indexer.get_embedding_service",
        return_value=fake_embedding_service(),
    ):
        yield


def _call(client: TestClient, method: str, params: dict[str, Any]) -> dict[str, Any]:
    answer = post_mcp(client, {"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
    return dict(answer.json())


def _tool(client: TestClient, name: str = "search_knowledge", **arguments: Any) -> dict[str, Any]:
    return _call(client, "tools/call", {"name": name, "arguments": arguments})


def _data(answer: dict[str, Any]) -> dict[str, Any]:
    return dict(json.loads(answer["result"]["content"][0]["text"]))


async def _two_revisions(tenant: uuid.UUID, actor: str = "ana") -> tuple[KbEntry, KbEntry]:
    service = KbService()
    one, _ = await service.create_entry(
        tenant, "entry", "old 192.0.2.14", {"tags": ["a"]}, actor_sub=actor
    )
    two, _ = await service.create_entry(
        tenant, "entry", "new 192.0.2.140", {}, actor_sub=actor, expected_revision=one.revision_id
    )
    return one, two


async def test_exact_mode_names_itself_and_wraps_the_text(
    client_with_operator: tuple[TestClient, Operator],  # noqa: F811
) -> None:
    client, op = client_with_operator
    await _two_revisions(op.tenant_id)
    hit = _data(_tool(client, query="192.0.2.140", mode="exact"))
    assert (hit["mode"], hit["complete"]) == ("exact", True)
    assert [h["slug"] for h in hit["hits"]] == ["entry"]
    assert hit["hits"][0]["snippet"] == wrap_untrusted_text("new 192.0.2.140")
    assert _data(_tool(client, query="192.0.2.14", mode="exact"))["hits"] == []
    filtered = _tool(client, query="192.0.2.140", mode="exact", filters={"kind": "other"})
    assert _data(filtered)["hits"] == []
    assert "pass `query`" in _tool(client, query="  ", mode="exact")["error"]["message"]
    assert "error" in _tool(client, query="x", mode="fuzzy")


async def test_an_exact_answer_cut_for_size_is_not_complete(
    client_with_operator: tuple[TestClient, Operator],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, op = client_with_operator
    for number in range(5):
        await KbService().create_entry(
            op.tenant_id, f"entry-{number}", "host 192.0.2.14 " + "x" * 400, {}, actor_sub="ana"
        )
    whole = _data(_tool(client, query="192.0.2.14", mode="exact"))
    assert (whole["delivery"], whole["complete"], len(whole["hits"])) == ("complete", True, 5)
    # The smallest cap the settings allow is larger than this answer, so cut here.
    cap = measure_delivered_wire_bytes(whole, structured=False) - 1
    monkeypatch.setattr(
        "meho_backplane.mcp.tools.knowledge._bounded_search_response",
        lambda hits, _max_bytes, **more: _bounded_search_response(hits, cap, **more),
    )
    cut = _data(_tool(client, query="192.0.2.14", mode="exact"))
    assert (cut["delivery"], cut["complete"]) == ("partial", False)
    assert len(cut["hits"]) + cut["omitted_hits"] == 5
    assert measure_delivered_wire_bytes(cut, structured=False) <= cap
    # A ranked answer never had the field, and does not get it.
    assert "complete" not in _bounded_search_response(whole["hits"], cap, extra={"mode": "ranked"})


async def test_an_agent_lists_reads_and_restores_an_old_revision(
    client_with_operator: tuple[TestClient, Operator],  # noqa: F811
) -> None:
    client, op = client_with_operator
    one, two = await _two_revisions(op.tenant_id, actor=op.sub)
    page = _data(_tool(client, slug="entry", revision="list", limit=1))
    assert [r["revision_number"] for r in page["revisions"]] == [2]
    assert page["revisions"][0]["written_by"] == wrap_untrusted_text(op.sub)
    older = _data(_tool(client, slug="entry", revision="list", before=page["next_before"]))
    assert [r["revision_id"] for r in older["revisions"]] == [str(one.revision_id)]
    assert older["next_before"] is None
    for before in (0, 2147483648):
        answer = _tool(client, slug="entry", revision="list", before=before)
        assert answer["error"]["code"] == -32602

    old = _data(_tool(client, slug="entry", revision=str(one.revision_id)))["revision"]
    assert old["body"] == wrap_untrusted_text("old 192.0.2.14")
    assert old["metadata"]["tags"] == [wrap_untrusted_text("a")]
    _tool(
        client,
        "add_to_knowledge",
        slug="entry",
        body="old 192.0.2.14",
        metadata={"tags": ["a"]},
        expected_revision=str(two.revision_id),
    )
    now = await KbService().get_entry(op.tenant_id, "entry")
    assert now is not None
    assert (now.body, now.metadata["tags"]) == ("old 192.0.2.14", ["a"])


async def test_the_resource_lists_the_revisions(
    client_with_operator: tuple[TestClient, Operator],  # noqa: F811
) -> None:
    client, op = client_with_operator
    one, two = await _two_revisions(op.tenant_id)
    answer = _call(client, "resources/read", {"uri": f"meho://kb/id/{one.id}/revisions"})
    page = json.loads(answer["result"]["contents"][0]["text"])
    assert page["current_revision_id"] == str(two.revision_id)
    assert [r["revision_number"] for r in page["revisions"]] == [2, 1]
    # The older resource still finds its own handler, now with the header.
    uri = f"meho://kb/id/{one.id}/revision/{one.revision_id}"
    shown = json.loads(
        _call(client, "resources/read", {"uri": uri})["result"]["contents"][0]["text"]
    )
    assert shown["metadata"]["tags"] == [wrap_untrusted_text("a")]


async def test_unknown_ids_and_another_tenant_get_the_same_answer(
    client_with_operator: tuple[TestClient, Operator],  # noqa: F811
) -> None:
    client, _op = client_with_operator
    foreign, _ = await _two_revisions(uuid.uuid4())
    revisions = [str(foreign.revision_id), str(uuid.uuid4()), "not-an-id"]
    messages = {
        _tool(client, slug="entry", revision=revision)["error"]["message"] for revision in revisions
    }
    assert len(messages) == 1
    assert "not found" in _tool(client, slug="entry", revision="list")["error"]["message"]
    assert "needs `slug`" in _tool(client, revision="list")["error"]["message"]
    for entry in (str(foreign.id), "not-an-id"):
        answer = _call(client, "resources/read", {"uri": f"meho://kb/id/{entry}/revisions"})
        assert answer["error"]["message"] == "kb entry not found"
