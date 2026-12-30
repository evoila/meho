# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""How an agent gets a connector guide.

``list_operation_groups`` carries ``agent_guide`` and the MCP resource
``meho://connectors/{connector_id}/guide`` gives the same guides. These tests
check, mostly through ``POST /mcp``:

* which guide fits: product, version of the caller's own targets, and every
  other connector the guide names;
* a second tenant's targets and connectors change nothing;
* no guide, a guide that is too long, and a guide file that cannot be read;
* an unknown connector, a connector with no operations yet, tool profiles,
  the read scope of a service login;
* a connector ID that cannot be one, and a database that does not answer;
* the size limits and paging of the listing;
* the guides that ship with MEHO: they fit whole and name real operations.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Callable, Iterator
from typing import Any

import jsonschema
import pytest
from fastapi.testclient import TestClient
from kubernetes_asyncio import client as k8s
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from meho_backplane import answer_limits
from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.connectors.guides import Guide, GuideError, validate_guide_operations
from meho_backplane.connectors.kubernetes.ops_workload import deployment_info
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import EndpointDescriptor
from meho_backplane.mcp import registry as mcp_registry
from meho_backplane.mcp.handlers import handle_resources_read
from meho_backplane.mcp.resources import connector_guide as resource
from meho_backplane.mcp.server import McpInternalError, McpInvalidParamsError
from meho_backplane.operations import _connector_guides as surface
from meho_backplane.operations import reset_dispatcher_caches
from meho_backplane.operations._group_listing_operations import ANSWER_MAX_BYTES, compact_size
from meho_backplane.operations._target_connector_limit import connector_limit
from meho_backplane.operations.meta_tools import UnknownConnectorError, list_operation_groups
from meho_backplane.operations.typed_register import run_typed_op_registrars
from meho_backplane.settings import get_settings
from tests._capability_label_helpers import embedding_service
from tests._robot_vswitch_fixtures import ingest_shipped_spec, make_embedding_service
from tests.connector_guide_helpers import (
    guide,
    operator,
    register_class,
    seed_connector,
    seed_target,
    set_read_scope,
)
from tests.mcp_test_fixtures import (
    OPERATOR_TENANT_ID,
    client_with_operator,  # noqa: F401 — pytest-discovered fixture
    isolated_registry,  # noqa: F401 — pytest-discovered autouse fixture
    post_mcp,
    required_settings_env,  # noqa: F401 — pytest-discovered autouse fixture
)

_TENANT_A = OPERATOR_TENANT_ID
_TENANT_B = uuid.UUID("00000000-0000-0000-0000-00000000b0b0")
_MADE_UP_SECRET = "made-up-secret-7f3a"

type Ship = Callable[..., None]


@pytest.fixture(autouse=True)
def _clean_state(required_settings_env: None) -> Iterator[None]:  # noqa: F811
    reset_dispatcher_caches()
    yield
    reset_dispatcher_caches()
    get_settings.cache_clear()


@pytest.fixture
def ship(monkeypatch: pytest.MonkeyPatch) -> Ship:
    """Make MEHO ship exactly the given guides, or fail to read them."""

    def _ship(*guides: Guide, error: GuideError | None = None) -> None:
        def _guides() -> tuple[Guide, ...]:
            if error is not None:
                raise error
            return guides

        monkeypatch.setattr(surface, "shipped_guides", _guides)

    return _ship


async def _listing(connector_id: str, tenant_id: uuid.UUID = _TENANT_A, **extra: Any) -> Any:
    return await list_operation_groups(operator(tenant_id), {"connector_id": connector_id, **extra})


async def _read(connector_id: str, tenant_id: uuid.UUID = _TENANT_A, **who: Any) -> Any:
    answer = await handle_resources_read(
        operator(tenant_id, **who), {"uri": f"meho://connectors/{connector_id}/guide"}
    )
    return json.loads(answer["contents"][0]["text"])


async def _ids(connector_id: str, tenant_id: uuid.UUID = _TENANT_A) -> list[str]:
    """The guide IDs of both surfaces, which must agree."""
    listed = (await _listing(connector_id, tenant_id)).get("agent_guide", {"guides": []})
    read = await _read(connector_id, tenant_id)
    assert listed["guides"] == read["guides"]
    return [entry["id"] for entry in read["guides"]]


# ---------------------------------------------------------------------------
# Through the MCP route
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("client_with_operator", [TenantRole.OPERATOR], indirect=True)
@pytest.mark.asyncio
async def test_an_agent_gets_the_guide_on_its_first_call(
    client_with_operator: tuple[TestClient, Operator],  # noqa: F811
    ship: Ship,
) -> None:
    ship(guide(body="Run `acme.thing00.list` first."))
    connector_id = await seed_connector()

    called = post_mcp(
        client_with_operator[0],
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "list_operation_groups",
                "arguments": {"connector_id": connector_id},
            },
        },
    ).json()["result"]
    answer = json.loads(called["content"][0]["text"])
    schema = mcp_registry._TOOLS["list_operation_groups"][0].outputSchema
    jsonschema.validate(answer, schema)
    assert answer["groups"]
    block = answer["agent_guide"]
    assert block == {
        "uri": f"meho://connectors/{connector_id}/guide",
        "guides": [
            {
                "id": "acme.one",
                "title": "Title of acme.one",
                "when_to_use": "Before a change.",
                "applies_to": [{"connector": "acme", "versions": "*"}],
                "body": "Run `acme.thing00.list` first.",
            }
        ],
    }

    read = post_mcp(
        client_with_operator[0],
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "resources/read",
            "params": {"uri": block["uri"]},
        },
    ).json()["result"]["contents"][0]
    assert json.loads(read["text"]) == {"connector_id": connector_id, "guides": block["guides"]}


@pytest.mark.parametrize("client_with_operator", [TenantRole.OPERATOR], indirect=True)
@pytest.mark.asyncio
async def test_an_unknown_connector_is_an_error_on_the_resource(
    client_with_operator: tuple[TestClient, Operator],  # noqa: F811
    ship: Ship,
) -> None:
    ship(guide())
    error = post_mcp(
        client_with_operator[0],
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "resources/read",
            "params": {"uri": "meho://connectors/acme-rest-9.0/guide"},
        },
    ).json()["error"]
    assert error["code"] == -32602
    assert error["data"]["reason"] == "unknown_connector"


# ---------------------------------------------------------------------------
# Which guide fits
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_no_guide_for_the_connector(ship: Ship) -> None:
    ship(guide("other.one", ("other", "*")))
    connector_id = await seed_connector()
    assert "agent_guide" not in await _listing(connector_id)
    assert await _read(connector_id) == {"connector_id": connector_id, "guides": []}


@pytest.mark.parametrize(
    ("version", "versions", "fits"),
    [
        ("9.0", ">=9.0,<10.0", True),
        ("9.0", "<9.0", False),
        ("9.0", "*", True),
        ("9.x", ">=9.0", False),
        ("9.x", "*", True),
    ],
)
@pytest.mark.asyncio
async def test_without_targets_the_version_of_the_connector_id_counts(
    ship: Ship, version: str, versions: str, fits: bool
) -> None:
    ship(guide("acme.one", ("acme", versions)))
    assert await _ids(await seed_connector(version=version)) == (["acme.one"] if fits else [])


@pytest.mark.asyncio
async def test_the_versions_of_the_targets_count(ship: Ship) -> None:
    ship(
        guide("acme.new", ("acme", ">=9.1")),
        guide("acme.old", ("acme", "<9.1")),
        guide("acme.other-line", ("acme", ">=10")),
    )
    register_class("acme", "9.x", ">=9.0,<10.0")
    connector_id = await seed_connector(version="9.x")
    assert await _ids(connector_id) == []
    # Not this connector's range, removed, and not a version: none counts.
    await seed_target(_TENANT_A, "10.2")
    await seed_target(_TENANT_A, "9.0", deleted=True)
    await seed_target(_TENANT_A, "nightly")
    assert await _ids(connector_id) == []
    # Build text after the number does not hide the version.
    await seed_target(_TENANT_A, "v9.2.1-build.77")
    assert await _ids(connector_id) == ["acme.new"]
    # The version the operator set counts when no probe ran.
    await seed_target(_TENANT_A, None, asserted="9.0")
    assert await _ids(connector_id) == ["acme.new", "acme.old"]


@pytest.mark.asyncio
async def test_a_second_tenants_targets_never_count(ship: Ship) -> None:
    ship(guide("acme.new", ("acme", ">=9.1")), guide("acme.old", ("acme", "<9.1")))
    register_class("acme", "9.x", ">=9.0,<10.0")
    connector_id = await seed_connector(version="9.x")
    await seed_target(_TENANT_A, "9.0")
    await seed_target(_TENANT_B, "9.5")
    assert await _ids(connector_id, _TENANT_A) == ["acme.old"]
    assert await _ids(connector_id, _TENANT_B) == ["acme.new"]


@pytest.mark.asyncio
async def test_a_second_tenants_connector_is_unknown(ship: Ship) -> None:
    ship(guide())
    connector_id = await seed_connector(tenant_id=_TENANT_B)
    assert await _ids(connector_id, _TENANT_B) == ["acme.one"]
    with pytest.raises(UnknownConnectorError):
        await _listing(connector_id, _TENANT_A)
    with pytest.raises(McpInvalidParamsError) as refused:
        await _read(connector_id, _TENANT_A)
    assert refused.value.data["reason"] == "unknown_connector"


@pytest.mark.asyncio
async def test_every_other_connector_of_a_guide_must_be_there(ship: Ship) -> None:
    ship(guide("acme.with-store", ("acme", "*"), ("store", ">=2.0")))
    connector_id = await seed_connector()
    assert await _ids(connector_id) == []
    # Another tenant's, one from a package that is gone, one without code.
    await seed_connector("store", "2.1", tenant_id=_TENANT_B)
    await seed_connector("store", "2.2", owner_package="acme-pkg-gone")
    await seed_connector("store", "2.3", handler_ref="no_such_module.handler")
    assert await _ids(connector_id) == []
    await seed_connector("store", "1.0")
    assert await _ids(connector_id) == []
    await seed_connector("store", "2.0")
    assert await _ids(connector_id) == ["acme.with-store"]


@pytest.mark.asyncio
async def test_a_connector_without_code_has_no_guide(ship: Ship) -> None:
    ship(guide())
    assert await _ids(await seed_connector(handler_ref="no_such_module.handler")) == []


@pytest.mark.asyncio
async def test_a_connector_with_no_operations_yet_is_an_error(ship: Ship) -> None:
    ship(guide())
    register_class("acme", "9.0", ">=9.0,<10.0")
    with pytest.raises(McpInvalidParamsError) as refused:
        await _read("acme-rest-9.0")
    assert refused.value.data["reason"] == "connector_not_ingested"


# ---------------------------------------------------------------------------
# Tool profiles
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_profile_with_a_connector_list_limits_the_guides(
    ship: Ship, monkeypatch: pytest.MonkeyPatch
) -> None:
    ship(guide("acme.one"), guide("acme.with-store", ("acme", "*"), ("store", "*")))
    profiles = {"acme-only": {"tools": "investigate", "connectors": ["acme-rest"]}}
    monkeypatch.setenv("MCP_CONNECTOR_PROFILES", json.dumps(profiles))
    get_settings.cache_clear()
    acme, store = await seed_connector(), await seed_connector("store", "2.0")

    whole = await _read(acme)
    limited = await _read(acme, profile="acme-only")
    assert [g["id"] for g in whole["guides"]] == ["acme.one", "acme.with-store"]
    assert [g["id"] for g in limited["guides"]] == ["acme.one"]
    # A percent sign does not get around the check.
    for name in (store, store.replace("s", "%73", 1)):
        with pytest.raises(McpInvalidParamsError) as refused:
            await _read(name, profile="acme-only")
        assert refused.value.data["reason"] == "connector_not_in_profile"


@pytest.mark.asyncio
async def test_only_what_a_limited_caller_may_see_counts(
    ship: Ship, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A target on a connector outside the list never picks the guide."""
    ship(
        guide("acme.new", ("acme", ">=9.1")),
        guide("acme.with-store", ("acme", "*"), ("store", "*")),
    )
    # The target runs on 9.x; the asked 8.x entry has no range, so it fits too.
    register_class("acme", "9.x", ">=9.0,<10.0")
    register_class("acme", "8.x", None)
    asked, store = await seed_connector(version="8.x"), await seed_connector("store", "2.0")
    await seed_target(_TENANT_A, "9.5")
    assert await _ids(asked) == ["acme.new", "acme.with-store"]

    with connector_limit(frozenset({asked})):
        assert await _ids(asked) == []
    with connector_limit(frozenset({asked, store})):
        assert await _ids(asked) == ["acme.with-store"]

    profiles = {"old-only": {"tools": "investigate", "connectors": [asked]}}
    monkeypatch.setenv("MCP_CONNECTOR_PROFILES", json.dumps(profiles))
    get_settings.cache_clear()
    assert (await _read(asked, profile="old-only"))["guides"] == []


@pytest.mark.asyncio
async def test_a_hosted_agent_cannot_read_a_connector_outside_its_list(ship: Ship) -> None:
    ship(guide("acme.one"), guide("store.one", ("store", "*")))
    acme, store = await seed_connector(), await seed_connector("store", "2.0")
    with connector_limit(frozenset({acme})):
        assert await _ids(acme) == ["acme.one"]
        # One that exists and one that does not get the same refusal.
        for name in (store, "store-rest-7.7"):
            with pytest.raises(McpInvalidParamsError) as refused:
                await _read(name)
            assert refused.value.data == {"reason": "connector_not_allowed"}


@pytest.mark.asyncio
async def test_a_target_outside_the_read_scope_never_picks_the_guide(ship: Ship) -> None:
    ship(guide("acme.new", ("acme", ">=9.1")), guide("acme.old", ("acme", "<9.1")))
    register_class("acme", "9.x", ">=9.0,<10.0")
    connector_id = await seed_connector(version="9.x")
    in_scope = await seed_target(_TENANT_A, "9.0")
    await seed_target(_TENANT_A, "9.5")
    await seed_target(_TENANT_B, "9.5")

    async def ids(tenant_id: uuid.UUID, kind: PrincipalKind) -> list[str]:
        who = operator(tenant_id, kind=kind)
        listed = await list_operation_groups(who, {"connector_id": connector_id})
        read = await _read(connector_id, tenant_id, kind=kind)
        assert listed.get("agent_guide", {"guides": []})["guides"] == read["guides"]
        return [entry["id"] for entry in read["guides"]]

    # Without a scope a service login sees every target of its tenant.
    assert await ids(_TENANT_A, PrincipalKind.SERVICE) == ["acme.new", "acme.old"]
    await set_read_scope(_TENANT_A, [{"target_id": str(in_scope)}])
    assert await ids(_TENANT_A, PrincipalKind.SERVICE) == ["acme.old"]
    # The scope is of one login in one tenant.
    assert await ids(_TENANT_A, PrincipalKind.USER) == ["acme.new", "acme.old"]
    assert await ids(_TENANT_B, PrincipalKind.SERVICE) == ["acme.new"]
    # A scope that covers no target leaves the version of the connector ID.
    await set_read_scope(_TENANT_B, [{"target_name_pattern": "no-such-*"}])
    assert await ids(_TENANT_B, PrincipalKind.SERVICE) == []


# ---------------------------------------------------------------------------
# A connector ID that cannot be one, and a database that does not answer
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw",
    [
        "%00",
        "acme-rest-9.0%00",
        "%20",
        "%0A",
        "%7F",
        "..",
        "..%2F",
        "..%2F..%2Fetc",
        "acme%5Crest-9.0",
        "a" * 257,
    ],
)
@pytest.mark.asyncio
async def test_a_connector_id_that_cannot_be_one_never_reaches_the_database(
    ship: Ship, monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    ship(guide())

    async def _must_not_run(**_: Any) -> None:
        raise AssertionError("the ID was looked up")

    monkeypatch.setattr(resource, "_require_dispatchable_connector", _must_not_run)
    with pytest.raises(McpInvalidParamsError) as refused:
        await _read(raw)
    assert refused.value.data == {"reason": "unknown_connector"}
    assert "a" * 257 not in str(refused.value)


def test_half_a_character_is_not_a_connector_id() -> None:
    """Checked on its own: no database can store it, the audit row included."""
    with pytest.raises(McpInvalidParamsError):
        resource._checked_connector_id("acme-\ud800-9.0")


@pytest.mark.parametrize("uri_id", ["", "../x", "a/b"])
@pytest.mark.asyncio
async def test_an_address_with_an_extra_slash_is_no_guide_address(uri_id: str) -> None:
    with pytest.raises(McpInvalidParamsError, match="resource not found"):
        await _read(uri_id)


@pytest.mark.asyncio
async def test_a_failed_database_read_is_an_error_and_not_an_empty_answer(
    ship: Ship, monkeypatch: pytest.MonkeyPatch
) -> None:
    ship(guide())
    connector_id = await seed_connector()

    def _down() -> None:
        raise OperationalError("SELECT 1", {}, Exception("the database is down"))

    monkeypatch.setattr(surface, "get_sessionmaker", _down)
    with pytest.raises(OperationalError):
        await _read(connector_id)
    with pytest.raises(OperationalError):
        await _listing(connector_id)


# ---------------------------------------------------------------------------
# Sizes and paging
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_guide_that_is_too_long_is_named_and_the_resource_has_it(ship: Ship) -> None:
    long_text = "Step. " * 2000
    ship(guide("acme.long", body=long_text), guide("acme.short"))
    connector_id = await seed_connector()
    block = (await _listing(connector_id))["agent_guide"]
    assert [(g["id"], g["body"]) for g in block["guides"]] == [
        ("acme.long", None),
        ("acme.short", "Do this first."),
    ]
    assert compact_size(block) < surface.GUIDE_BLOCK_MAX_BYTES
    read = await _read(connector_id)
    assert [g["body"] for g in read["guides"]] == [long_text, "Do this first."]


def test_guides_that_cannot_even_be_named_are_counted() -> None:
    guides = [guide(f"acme.g{n:02d}", when_to_use="Use it. " * 60) for n in range(20)]
    fitted = surface.fit_guides({"uri": "u"}, guides, surface.GUIDE_BLOCK_MAX_BYTES)
    assert compact_size(fitted) < surface.GUIDE_BLOCK_MAX_BYTES
    assert 0 < len(fitted["guides"]) < 20
    assert fitted["guides_more"] == 20 - len(fitted["guides"])


@pytest.mark.asyncio
async def test_the_resource_stays_under_the_limit_as_it_is_sent(
    ship: Ship, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Quotes and line ends take more bytes on the wire than in the text."""
    monkeypatch.setattr(answer_limits, "COMPLETE_ANSWER_WIRE_BYTES", 4096)
    ship(guide("acme.a", body='"\n' * 700), guide("acme.b", body='"\n' * 100))
    connector_id = await seed_connector()
    answer = await handle_resources_read(
        operator(_TENANT_A), {"uri": f"meho://connectors/{connector_id}/guide"}
    )
    text = answer["contents"][0]["text"]
    # The text alone fits; the text as a JSON string would not have.
    assert compact_size({"body": '"\n' * 700}) < 4096 < len(json.dumps(json.dumps('"\n' * 700)))
    assert len(json.dumps(text)) < 4096
    assert [g["body"] for g in json.loads(text)["guides"]] == [None, '"\n' * 100]


@pytest.mark.asyncio
async def test_the_guide_is_on_the_first_page_and_every_group_is_listed_once(ship: Ship) -> None:
    ship(guide(body="x" * 3000))
    connector_id = await seed_connector(groups=30)
    seen: list[str] = []
    cursor: str | None = None
    while True:
        page = await _listing(connector_id, cursor=cursor)
        assert compact_size(page) < ANSWER_MAX_BYTES
        assert ("agent_guide" in page) is (cursor is None)
        seen += [g["group_key"] for g in page["groups"]]
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert seen == [f"group{n:02d}" for n in range(30)]
    assert "agent_guide" not in await _listing(connector_id, group="group03")


# ---------------------------------------------------------------------------
# A guide file that cannot be read
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_bad_guide_file_is_an_error_and_not_an_empty_answer(ship: Ship) -> None:
    ship(error=GuideError(f"/made-up/{_MADE_UP_SECRET}.md", f"has {_MADE_UP_SECRET}"))
    connector_id = await seed_connector()
    listed = await _listing(connector_id)
    assert listed["groups"]
    assert listed["agent_guide"] == {
        "uri": f"meho://connectors/{connector_id}/guide",
        "error": surface.GUIDE_ERROR_TEXT,
    }
    with pytest.raises(McpInternalError) as failed:
        await _read(connector_id)
    assert failed.value.data == {"reason": "guides_unreadable"}
    assert _MADE_UP_SECRET not in json.dumps(listed) + str(failed.value)


def test_a_failed_read_of_the_guides_is_tried_again(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []

    def _discover() -> list[Guide]:
        calls.append(1)
        if len(calls) == 1:
            raise GuideError("/made-up/a.md", "is a link")
        return [guide("b.two"), guide("a.one")]

    monkeypatch.setattr(surface, "discover_connector_guides", _discover)
    surface.shipped_guides.cache_clear()
    try:
        with pytest.raises(GuideError):
            surface.shipped_guides()
        assert [g.id for g in surface.shipped_guides()] == ["a.one", "b.two"]
        surface.shipped_guides()
        assert len(calls) == 2
    finally:
        surface.shipped_guides.cache_clear()


# ---------------------------------------------------------------------------
# The guides that ship with MEHO
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_shipped_guides_fit_whole_and_name_real_operations() -> None:
    await run_typed_op_registrars(embedding_service=embedding_service())
    await ingest_shipped_spec(make_embedding_service())
    async with get_sessionmaker()() as session:
        op_ids = set((await session.execute(select(EndpointDescriptor.op_id))).scalars())
    guides = surface.shipped_guides()
    assert guides
    assert validate_guide_operations(guides, op_ids) == []
    for shipped in guides:
        block = surface.fit_guides({"uri": "u" * 200}, [shipped], surface.GUIDE_BLOCK_MAX_BYTES)
        assert block["guides"][0]["body"] == shipped.body, shipped.source
    # The real connector ID, with the operations MEHO registers at start.
    assert await _ids("k8s-1.x") == ["k8s.deployment.safe-change"]
    assert await _ids("vault-1.x") == ["vault.kv.replace-password"]


@pytest.mark.parametrize(
    "seen",
    [
        {"version": None},
        {"version": None, "probed_product": "vault"},
        {"version": None, "probed_product": "openbao"},
        {"version": "", "probed_product": "openbao"},
        {"version": "not-a-version"},
        {"version": "1.20.4+ent"},
        {"version": "2.2.0", "probed_product": "openbao"},
    ],
    ids=["never-probed", "vault", "openbao", "empty", "no-number", "vault-1.20", "openbao-2.2"],
)
@pytest.mark.asyncio
async def test_the_vault_guide_is_there_whatever_the_probe_found(seen: dict[str, Any]) -> None:
    await run_typed_op_registrars(embedding_service=embedding_service())
    await seed_target(_TENANT_A, product="vault", **seen)

    listed = (await _listing("vault-1.x"))["agent_guide"]["guides"]
    assert [entry["id"] for entry in listed] == ["vault.kv.replace-password"]
    assert "`vault.kv.generate`" in listed[0]["body"]
    assert (await _read("vault-1.x"))["guides"] == listed


@pytest.mark.asyncio
async def test_the_vault_guide_does_not_depend_on_a_second_tenant() -> None:
    await run_typed_op_registrars(embedding_service=embedding_service())
    await seed_target(_TENANT_A, None, product="vault")
    await seed_target(_TENANT_B, "1.20.4", product="vault")
    for tenant_id in (_TENANT_A, _TENANT_B):
        assert await _ids("vault-1.x", tenant_id) == ["vault.kv.replace-password"]


@pytest.mark.asyncio
async def test_the_vault_guide_stays_hidden_from_a_caller_without_vault() -> None:
    await run_typed_op_registrars(embedding_service=embedding_service())
    await seed_target(_TENANT_A, None, product="vault")
    with (
        connector_limit(frozenset({"k8s-1.x"})),
        pytest.raises(McpInvalidParamsError) as refused,
    ):
        await _read("vault-1.x")
    assert refused.value.data == {"reason": "connector_not_allowed"}


#: Connector ID -> the guide it ships, and a version string as the product sends it.
_VERSION_FREE = {
    "keycloak-admin-26.x": ("keycloak.user.find-sign-in-problem", "26.4.7"),
    "argocd-api-3.x": ("argocd.app.fix-out-of-sync", "v3.3.9+abc1234"),
    "harbor-rest-2.x": ("harbor.artifact.check-and-copy", "v2.11.0"),
    # phpIPAM reports no version, so an operator may have set one by hand.
    "phpipam-rest-1.x": ("phpipam.address.book", "1.7.3"),
}


@pytest.mark.asyncio
async def test_each_tenant_gets_these_guides_with_and_without_a_known_version() -> None:
    await run_typed_op_registrars(embedding_service=embedding_service())
    # No target yet: the connector ID holds no version number.
    for connector_id, (guide_id, _version) in _VERSION_FREE.items():
        assert await _ids(connector_id) == [guide_id]
    # Tenant A never probed its targets; tenant B knows the version of its own.
    for connector_id, (_guide_id, version) in _VERSION_FREE.items():
        product = connector_id.split("-", 1)[0]
        await seed_target(_TENANT_A, None, product=product)
        await seed_target(_TENANT_B, version, product=product)
    for connector_id, (guide_id, _version) in _VERSION_FREE.items():
        for tenant_id in (_TENANT_A, _TENANT_B):
            assert await _ids(connector_id, tenant_id) == [guide_id]
    # A caller that may use one of the connectors gets no guide of the others.
    with connector_limit(frozenset({"harbor-rest-2.x"})):
        assert await _ids("harbor-rest-2.x") == ["harbor.artifact.check-and-copy"]
        for connector_id in _VERSION_FREE.keys() - {"harbor-rest-2.x"}:
            with pytest.raises(McpInvalidParamsError) as refused:
                await _read(connector_id)
            assert refused.value.data == {"reason": "connector_not_allowed"}


@pytest.mark.asyncio
async def test_observability_and_host_guides_fit_each_tenants_own_targets() -> None:
    """The guide is there with no version, and another tenant changes nothing."""
    expected = {
        "linux-ssh-1.x": ("linux", "24.04", "linux.service.repair"),
        "loki-api-3.x": ("loki", "3.5.7", "loki.logs.find-lines"),
        "prometheus-api-2.x": ("prometheus", "3.1.0", "prometheus.alert.find-cause"),
        "rke2-ssh-1.x": ("rke2", "v1.34.2+rke2r1", "rke2.node.safe-change"),
        "tempo-api-2.x": ("tempo", "2.6.1", "tempo.trace.find-slow-request"),
    }
    await run_typed_op_registrars(embedding_service=embedding_service())
    for connector_id, (product, version, guide_id) in expected.items():
        assert await _ids(connector_id) == [guide_id]
        await seed_target(_TENANT_A, None, product=product)
        await seed_target(_TENANT_B, version, product=product)
        for tenant_id in (_TENANT_A, _TENANT_B):
            assert await _ids(connector_id, tenant_id) == [guide_id]
        with (
            connector_limit(frozenset({"k8s-1.x"})),
            pytest.raises(McpInvalidParamsError) as refused,
        ):
            await _read(connector_id)
        assert refused.value.data == {"reason": "connector_not_allowed"}


def test_the_kubernetes_guide_names_real_status_fields() -> None:
    """Step "Check" of the guide must not send an agent to a field that is not there."""
    info = deployment_info(k8s.V1Deployment(status=k8s.V1DeploymentStatus(replicas=1)))
    named = {
        field
        for shipped in surface.shipped_guides()
        if shipped.id == "k8s.deployment.safe-change"
        for field in re.findall(r"`status\.(\w+)`", shipped.body)
    }
    assert named
    assert named <= info["status"].keys()
