# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``search_operations`` with a ``group`` and no ``query`` lists the group.

Small models send ``connector_id`` and ``group`` only. That call must work
on the first try, must stay inside the caller's tenant, and must say when
the list is cut. A call with nothing to look for is still refused, and the
refusal names the missing inputs.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import jsonschema
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic_ai import ModelRetry

from meho_backplane.agent.meta_tool import MetaToolSpec
from meho_backplane.agent.toolset_operations import build_operation_meta_tools
from meho_backplane.api.v1.operations import get_search
from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import EndpointDescriptor, OperationGroup, TenantOperationSetting
from meho_backplane.mcp.registry import get_tool
from meho_backplane.mcp.schemas import INVALID_PARAMS
from meho_backplane.operation_picks.recorder import _mode
from meho_backplane.operations import reset_dispatcher_caches
from meho_backplane.operations.meta_tools import (
    SEARCH_LIMIT_MAX,
    UnknownConnectorError,
    search_operations,
)
from tests.mcp_test_fixtures import (
    client_with_operator,  # noqa: F401 — pytest-discovered fixture
    isolated_registry,  # noqa: F401 — pytest-discovered autouse fixture
    post_mcp,
    required_settings_env,  # noqa: F401 — pytest-discovered autouse fixture
)

_TENANT_A = UUID("00000000-0000-0000-0000-0000000000aa")
_TENANT_B = UUID("00000000-0000-0000-0000-0000000000bb")
_CONNECTOR = "vault-1.x"
_TRIPLE = {"product": "vault", "version": "1.x", "impl_id": "vault"}
_OPERATOR = [TenantRole.OPERATOR]
#: A made-up secret: it must not come back in a refusal.
_SECRET = "made-up-" + "secret-value-42"


async def _handler(operator: Operator, target: Any, params: dict[str, Any]) -> dict[str, Any]:
    """Typed handler the seeded rows point at; never run here."""
    return {}


@pytest.fixture(autouse=True)
def _fresh_dispatcher() -> Iterator[None]:
    reset_dispatcher_caches()
    yield
    reset_dispatcher_caches()


@pytest.fixture(autouse=True)
def _no_embedding(monkeypatch: pytest.MonkeyPatch) -> None:
    """A group listing has no query, so it must never ask for an embedding."""

    def _refuse() -> Any:
        raise AssertionError("a group listing must not embed anything")

    monkeypatch.setattr("meho_backplane.operations._search.get_embedding_service", _refuse)


def _operator(tenant_id: UUID = _TENANT_A, role: TenantRole = TenantRole.OPERATOR) -> Operator:
    return Operator(
        sub="op-test",
        name="Test Operator",
        email=None,
        raw_jwt="<test-raw-jwt>",
        tenant_id=tenant_id,
        tenant_role=role,
    )


async def _group(group_key: str, *, tenant_id: UUID | None = None) -> UUID:
    group_id = uuid.uuid4()
    async with get_sessionmaker()() as s, s.begin():
        s.add(
            OperationGroup(
                id=group_id,
                tenant_id=tenant_id,
                group_key=group_key,
                name=group_key.title(),
                when_to_use=f"Use for {group_key}.",
                review_status="enabled",
                **_TRIPLE,
            )
        )
    return group_id


async def _op(
    op_id: str,
    group_id: UUID | None,
    *,
    raw: bool = False,
    tenant_id: UUID | None = None,
    enabled: bool = True,
    owner_package: str | None = None,
) -> None:
    now = datetime.now(UTC)
    async with get_sessionmaker()() as s, s.begin():
        s.add(
            EndpointDescriptor(
                id=uuid.uuid4(),
                tenant_id=tenant_id,
                op_id=op_id,
                source_kind="ingested" if raw else "typed",
                method=op_id.split(":", 1)[0] if raw else None,
                path=op_id.split(":", 1)[1] if raw else None,
                handler_ref=None if raw else "tests.test_search_group_list._handler",
                summary=f"Summary of {op_id}.",
                description=f"Description of {op_id}.",
                group_id=group_id,
                tags=[],
                parameter_schema={"type": "object", "required": ["path"]},
                safety_level="safe",
                requires_approval=False,
                is_enabled=enabled,
                owner_package=owner_package,
                embedding=None,
                created_at=now,
                updated_at=now,
                # A high-risk target: the made-up operation declares no change of rights.
                changes_rights=False,
                **_TRIPLE,
            )
        )


async def _list(arguments: dict[str, Any], operator: Operator | None = None) -> dict[str, Any]:
    return await search_operations(
        operator or _operator(), {"connector_id": _CONNECTOR, **arguments}
    )


def _ids(answer: dict[str, Any]) -> list[str]:
    return [hit["op_id"] for hit in answer["hits"]]


async def _seed_kv() -> UUID:
    """Two operations that are on, one that is off, and one of another group."""
    kv = await _group("kv")
    await _op("vault.kv.read", kv)
    await _op("vault.kv.list", kv)
    await _op("vault.kv.off", kv, enabled=False)
    await _op("vault.sys.health", await _group("sys"))
    return kv


@pytest.mark.parametrize("query", [{}, {"query": ""}, {"query": "   "}, {"query": None}])
async def test_group_without_query_lists_only_that_group(query: dict[str, Any]) -> None:
    await _seed_kv()

    answer = await _list({"group": "kv", **query})

    assert _ids(answer) == ["vault.kv.list", "vault.kv.read"]
    assert answer["outcome"] == "listed"
    assert "not ranked" in answer["advisory"]
    assert answer["narrowing"] == []
    assert "operations_more" not in answer
    hit = answer["hits"][0]
    assert hit["group_key"] == "kv"
    assert hit["required_params"] == ["path"]
    assert hit["safety_level"] == "safe"


async def test_listing_answer_fits_the_registered_output_schema() -> None:
    await _seed_kv()
    entry = get_tool("search_operations")
    assert entry is not None and entry[0].outputSchema is not None

    answer = await _list({"group": "kv", "limit": 1})

    assert answer["operations_more"] == 1
    jsonschema.validate(answer, entry[0].outputSchema)


async def test_scores_are_never_shown_for_a_listing() -> None:
    """A tenant admin who asks for scores gets none: nothing was ranked."""
    await _seed_kv()

    answer = await _list(
        {"group": "kv", "include_scores": True}, _operator(role=TenantRole.TENANT_ADMIN)
    )

    assert answer["hits"]
    for hit in answer["hits"]:
        assert not {"fused_score", "bm25_score", "cosine_score"} & set(hit)


async def test_a_cut_list_says_how_many_are_left_out() -> None:
    group_id = await _group("big")
    for i in range(SEARCH_LIMIT_MAX + 3):
        await _op(f"vault.big.op{i:03d}", group_id)

    default = await _list({"group": "big"})
    assert len(default["hits"]) == 10
    assert default["operations_more"] == SEARCH_LIMIT_MAX + 3 - 10
    assert "43 more are not shown" in default["advisory"]
    assert len(default["narrowing"]) == 2

    # The limit is capped, and the answer still says that it is not complete.
    capped = await _list({"group": "big", "limit": 1000})
    assert len(capped["hits"]) == SEARCH_LIMIT_MAX
    assert capped["operations_more"] == 3
    assert capped["narrowing"] == ["Add a `query` to find an operation that is not shown."]


async def test_unknown_group_names_the_visible_groups() -> None:
    await _seed_kv()

    answer = await _list({"group": "nope"})

    assert answer["outcome"] == "unknown_group"
    assert answer["hits"] == []
    assert answer["narrowing"] == ["kv", "sys"]


async def test_unknown_connector_is_still_an_error() -> None:
    with pytest.raises(UnknownConnectorError):
        await search_operations(_operator(), {"connector_id": "nope-1.x", "group": "kv"})


async def test_group_with_every_operation_off_lists_nothing() -> None:
    group_id = await _group("kv")
    await _op("vault.kv.off", group_id, enabled=False)

    nothing_on = await _list({"group": "kv"})
    assert nothing_on["outcome"] == "zero_enabled_operations"

    await _op("vault.sys.health", await _group("sys"))
    other_on = await _list({"group": "kv"})
    assert other_on["outcome"] == "no_match"
    assert other_on["hits"] == []
    assert "no operation to show" in other_on["advisory"]
    assert "vault.kv.off" not in json.dumps([nothing_on, other_on])


async def test_raw_operations_stay_hidden_and_are_counted() -> None:
    mixed = await _group("mixed")
    await _op("vault.kv.read", mixed)
    await _op("GET:/v1/a", mixed, raw=True)
    await _op("GET:/v1/b", await _group("raw-only"), raw=True)

    typed = await _list({"group": "mixed"})
    assert _ids(typed) == ["vault.kv.read"]
    assert typed["raw_operations"]["included"] is False
    assert typed["raw_operations"]["hidden_matches"] == 1
    assert "operations_more" not in typed

    everything = await _list({"group": "mixed", "include_raw": True})
    assert _ids(everything) == ["GET:/v1/a", "vault.kv.read"]

    raw_only = await _list({"group": "raw-only"})
    assert raw_only["outcome"] == "no_match"
    assert raw_only["raw_operations"]["hidden_matches"] == 1
    assert "include_raw: true" in raw_only["raw_operations"]["note"]


async def test_another_tenant_never_sees_a_private_group() -> None:
    """Tenant B's own rows, and their number, stay out of tenant A's answer."""
    shared = await _group("kv")
    await _op("vault.kv.read", shared)
    private = await _group("kv", tenant_id=_TENANT_B)
    await _op("vault.kv.private", private, tenant_id=_TENANT_B)
    await _op("vault.kv.private2", private, tenant_id=_TENANT_B)
    await _op("vault.b.only", await _group("b-only", tenant_id=_TENANT_B), tenant_id=_TENANT_B)

    for_a = await _list({"group": "kv"})
    assert _ids(for_a) == ["vault.kv.read"]
    assert "operations_more" not in for_a
    assert for_a["raw_operations"]["hidden_matches"] == 0

    hidden = await _list({"group": "b-only"})
    assert hidden["outcome"] == "unknown_group"
    assert hidden["narrowing"] == ["kv"]

    for_b = await _list({"group": "kv"}, _operator(_TENANT_B))
    assert _ids(for_b) == ["vault.kv.private", "vault.kv.private2"]


async def test_operations_of_a_package_that_is_not_installed_stay_hidden() -> None:
    """Neither the rows nor their number show; the answer says which package is missing."""
    kv = await _group("kv")
    await _op("vault.kv.gone", kv, owner_package="made-up-package")

    all_gone = await _list({"group": "kv"})
    assert all_gone["hits"] == []
    assert all_gone["outcome"] == "package_not_installed"
    assert "made-up-package" in all_gone["advisory"]

    await _op("vault.kv.read", kv)
    some_left = await _list({"group": "kv", "limit": 1})
    assert _ids(some_left) == ["vault.kv.read"]
    assert "operations_more" not in some_left
    assert "vault.kv.gone" not in json.dumps([all_gone, some_left])


async def test_an_operation_one_tenant_turned_off_is_hidden_for_that_tenant_only() -> None:
    kv = await _group("kv")
    await _op("vault.kv.list", kv)
    await _op("vault.kv.read", kv)
    async with get_sessionmaker()() as s, s.begin():
        s.add(
            TenantOperationSetting(
                tenant_id=_TENANT_A,
                op_id="vault.kv.list",
                enabled=False,
                set_by_sub="admin-test",
                set_at=datetime.now(UTC),
                **_TRIPLE,
            )
        )

    for_a = await _list({"group": "kv", "limit": 1})
    assert _ids(for_a) == ["vault.kv.read"]
    assert "operations_more" not in for_a

    for_b = await _list({"group": "kv"}, _operator(_TENANT_B))
    assert _ids(for_b) == ["vault.kv.list", "vault.kv.read"]


async def test_an_empty_listing_reads_no_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _refuse(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("nothing to read for an empty group")

    monkeypatch.setattr("meho_backplane.operations._search_group_list._hydrate_hits", _refuse)
    await _op("vault.sys.health", await _group("sys"))
    await _group("kv")

    answer = await _list({"group": "kv"})

    assert answer["hits"] == []
    assert answer["outcome"] == "no_match"


@pytest.mark.parametrize("group", ["", "  "])
async def test_blank_group_with_a_query_does_not_filter(
    monkeypatch: pytest.MonkeyPatch, group: str
) -> None:
    """A blank group counts as not given: the search covers the whole connector."""
    await _seed_kv()
    asked: list[Any] = []

    async def _search(_session: Any, **given: Any) -> list[Any]:
        asked.append(given["group_id"])
        return []

    monkeypatch.setattr("meho_backplane.operations.meta_tools.hybrid_search", _search)

    answer = await _list({"group": group, "query": "read"})

    assert asked and set(asked) == {None}
    assert answer["outcome"] == "no_match"


def _call(client: TestClient, arguments: dict[str, Any]) -> dict[str, Any]:
    body: dict[str, Any] = post_mcp(
        client,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "search_operations", "arguments": arguments},
        },
    ).json()
    return body


@pytest.mark.parametrize("client_with_operator", _OPERATOR, indirect=True)
@pytest.mark.parametrize("extra", [{}, {"query": ""}])
async def test_mcp_group_only_call_works_on_the_first_try(
    client_with_operator: tuple[TestClient, Operator],  # noqa: F811 — pytest fixture
    extra: dict[str, Any],
) -> None:
    """The started app has the real Vault connector, so its own ``kv`` group is listed."""
    client, _ = client_with_operator

    body = _call(client, {"connector_id": _CONNECTOR, "group": "kv", **extra})

    assert "error" not in body, body
    assert body["result"]["isError"] is False
    answer = json.loads(body["result"]["content"][0]["text"])
    assert answer["outcome"] == "listed"
    assert "vault.kv.read" in _ids(answer)
    assert _ids(answer) == sorted(_ids(answer))
    assert {hit["group_key"] for hit in answer["hits"]} == {"kv"}


@pytest.mark.parametrize("client_with_operator", _OPERATOR, indirect=True)
@pytest.mark.parametrize("extra", [{}, {"group": None}, {"group": ""}, {"group": "  "}])
async def test_mcp_call_with_nothing_to_look_for_names_the_missing_inputs(
    client_with_operator: tuple[TestClient, Operator],  # noqa: F811 — pytest fixture
    extra: dict[str, Any],
) -> None:
    client, _ = client_with_operator

    body = _call(client, {"connector_id": _SECRET, **extra})

    assert body["error"]["code"] == INVALID_PARAMS
    message = body["error"]["message"]
    assert 'add at least one of: "query", "op_id", "group"' in message
    assert _SECRET not in message


def _hosted() -> MetaToolSpec:
    (spec,) = (s for s in build_operation_meta_tools() if s.name == "search_operations")
    return spec


@pytest.mark.parametrize("extra", [{}, {"query": ""}, {"query": "  ", "op_id": ""}])
async def test_hosted_agent_lists_a_group_on_the_first_try(extra: dict[str, Any]) -> None:
    await _seed_kv()

    answer = await _hosted().handler(
        _operator(), {"connector_id": _CONNECTOR, "group": "kv", **extra}
    )

    assert answer["outcome"] == "listed"
    assert _ids(answer) == ["vault.kv.list", "vault.kv.read"]


@pytest.mark.parametrize(
    "extra", [{}, {"group": None}, {"group": ""}, {"group": "  "}, {"group": " ", "query": ""}]
)
async def test_hosted_agent_reads_which_inputs_are_missing(extra: dict[str, Any]) -> None:
    with pytest.raises(ModelRetry) as refused:
        await _hosted().handler(_operator(), {"connector_id": _SECRET, **extra})
    assert 'add at least one of: "query", "op_id", "group"' in str(refused.value)
    assert _SECRET not in str(refused.value)


async def test_hosted_agent_still_refuses_an_empty_required_field() -> None:
    with pytest.raises(ModelRetry) as refused:
        await _hosted().handler(_operator(), {"connector_id": "", "group": "kv"})
    assert "connector_id" in str(refused.value)


@pytest.mark.parametrize("group", [None, "", "  ", "\t\n"])
def test_the_input_schema_itself_refuses_a_blank_group(group: str | None) -> None:
    """The rule holds also where nobody drops blank text before the check."""
    entry = get_tool("search_operations")
    assert entry is not None
    check = jsonschema.Draft202012Validator(entry[0].inputSchema)
    assert not check.is_valid({"connector_id": _CONNECTOR, "group": group})
    assert check.is_valid({"connector_id": _CONNECTOR, "group": "kv"})
    assert check.is_valid({"connector_id": _CONNECTOR, "group": group, "query": "read"})


async def _rest(**given: Any) -> dict[str, Any]:
    defaults: dict[str, Any] = {
        "connector_id": _CONNECTOR,
        "q": None,
        "query": None,
        "group": None,
        "limit": 10,
        "op_id": None,
        "include_scores": False,
        "include_raw": False,
        "operator": _operator(),
    }
    return await get_search(**{**defaults, **given})


@pytest.mark.parametrize("q", [None, "  "])
async def test_rest_lists_a_group_without_q(q: str | None) -> None:
    await _seed_kv()
    answer = await _rest(group="kv", q=q)
    assert _ids(answer) == ["vault.kv.list", "vault.kv.read"]


@pytest.mark.parametrize("q", [None, "  "])
@pytest.mark.parametrize("group", [None, "", "  "])
async def test_rest_without_q_and_group_is_refused(group: str | None, q: str | None) -> None:
    with pytest.raises(HTTPException) as refused:
        await _rest(group=group, q=q)
    assert refused.value.status_code == 422
    assert "missing_query" in str(refused.value.detail)


@pytest.mark.parametrize(
    ("op_id", "query", "group_key", "mode"),
    [
        (None, None, "kv", "group"),
        (None, " ", "kv", "group"),
        (None, "read", "kv", "ranked"),
        (None, "read", None, "ranked"),
        (None, None, "  ", "ranked"),
        ("vault.kv.read", None, None, "exact"),
    ],
)
def test_search_record_mode(
    op_id: str | None, query: str | None, group_key: str | None, mode: str
) -> None:
    assert _mode(op_id, query, group_key) == mode
