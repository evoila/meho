# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A tool profile with a connector list also covers the target (#6099).

The dispatcher runs a call on the connector that the target resolves to,
not on the ``connector_id`` argument. These tests check, with the real
dispatcher and real target rows:

* ``call_operation`` and ``preview_operation`` with a ``connector_id`` of
  the profile and a target of another connector get the answer of a name
  that no target has, field by field, for an operation from an API file, a
  typed operation whose handler is a class method, and one whose handler
  is a module-level function. Nothing is sent and no approval request is
  made;
* a call that names a connector outside the profile and a target of the
  profile is refused by the profile; with a target outside the profile it
  gets the answer of a name that no target has;
* ``list_targets`` shows only the targets of the profile's connectors, and
  its ``next_cursor`` never names another target;
* a background run is read only under the profile that started it, and it
  and an approval request only while the connector is on the profile's list;
* every tool of a built-in tool list that may change something is in the
  write tool list.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from typing import Any, ClassVar
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select

from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.connectors.base import Connector
from meho_backplane.connectors.registry import clear_registry, register_connector_v2
from meho_backplane.connectors.result_handle_store import result_profile_scope
from meho_backplane.connectors.schemas import FingerprintResult, OperationResult, ProbeResult
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import (
    ApprovalRequest,
    EndpointDescriptor,
    OperationRunOrigin,
    Tenant,
)
from meho_backplane.db.models import Target as TargetORM
from meho_backplane.flight_recorder.config import reset_flight_recorder_config_cache_for_testing
from meho_backplane.mcp.profiles import MEHO_WRITE_TOOLS, TOOL_PROFILES, profile_target_denial
from meho_backplane.mcp.registry import get_tool
from meho_backplane.mcp.server import McpInvalidParamsError
from meho_backplane.mcp.tools._call_operation_async import poll_call
from meho_backplane.operations import operation_run as run_lifecycle
from meho_backplane.operations import register_typed_operation, reset_dispatcher_caches
from meho_backplane.operations._validate import compute_params_hash
from meho_backplane.operations.approval_queue import create_pending_request
from meho_backplane.operations.ingest import parse_openapi, register_ingested_operations
from meho_backplane.operations.meta_tools import call_operation, preview_operation
from meho_backplane.settings import get_settings
from tests.mcp_test_fixtures import (
    isolated_registry,  # noqa: F401 — pytest-discovered autouse fixture
)

_PROFILES = {"fence-only": {"tools": "operate", "connectors": ["fence"], "read_only": False}}
_CONNECTOR_ID = "fence-1.0"
_INGESTED_OP = "GET:/items"
_METHOD_OP = "fence.items.method"
_MODULE_OP = "fence.items.module"

_SPEC = """
openapi: 3.0.3
info: {title: fence fixture, version: '1.0'}
paths:
  /items:
    get:
      operationId: items.list
      responses:
        '200': {description: ok}
"""

#: Every vendor call; a refused call leaves it empty.
_SENT: list[str] = []


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    monkeypatch.setenv("MCP_CONNECTOR_PROFILES", json.dumps(_PROFILES))
    get_settings.cache_clear()
    reset_flight_recorder_config_cache_for_testing()
    reset_dispatcher_caches()
    clear_registry()
    _SENT.clear()
    yield
    reset_dispatcher_caches()
    clear_registry()
    reset_flight_recorder_config_cache_for_testing()
    get_settings.cache_clear()


class _BaseConnector(Connector):
    """Both connectors share the method handler, so the method fits either class."""

    accepts_ingested_operations: ClassVar[bool] = True

    async def fingerprint(self, target: Any, operator: Any = None) -> FingerprintResult:  # type: ignore[override]
        raise NotImplementedError

    async def probe(self, target: Any) -> ProbeResult:  # type: ignore[override]
        raise NotImplementedError

    async def execute(self, target: Any, op_id: str, params: dict[str, Any]) -> OperationResult:  # type: ignore[override]
        raise NotImplementedError

    async def _request_json(self, target: Any, method: str, path: str, **_: Any) -> Any:
        _SENT.append(f"{type(self).product} {method}:{path}")
        return []

    async def list_items(
        self, operator: Operator, target: Any, params: dict[str, Any]
    ) -> dict[str, Any]:
        _SENT.append(f"{type(self).product} method")
        return {"items": []}


class _FenceConnector(_BaseConnector):
    product = "fence"
    version = "1.0"
    impl_id = "fence"


class _OtherConnector(_BaseConnector):
    product = "other"
    version = "1.0"
    impl_id = "other"


async def _module_handler(
    operator: Operator, target: Any, params: dict[str, Any]
) -> dict[str, Any]:
    _SENT.append("module")
    return {"items": []}


@pytest.fixture
def embedding() -> AsyncMock:
    service = AsyncMock()
    service.encode_one.return_value = [0.1] * 384
    service.encode.return_value = [[0.1] * 384]
    service.dimension = 384
    return service


async def _seed(embedding: AsyncMock) -> uuid.UUID:
    """A tenant, a target per connector, and three ops that wait for approval."""
    register_connector_v2(product="fence", version="", impl_id="", cls=_FenceConnector)
    register_connector_v2(product="other", version="", impl_id="", cls=_OtherConnector)
    tenant_id = uuid.uuid4()
    async with get_sessionmaker()() as session, session.begin():
        session.add(Tenant(id=tenant_id, slug=f"t-{tenant_id.hex[:8]}", name="t"))
        for name, product in (("fence-target", "fence"), ("other-target", "other")):
            session.add(
                TargetORM(
                    tenant_id=tenant_id,
                    name=name,
                    aliases=[],
                    product=product,
                    host=f"{name}.example.test",
                    port=443,
                    secret_ref="targets/fixture",
                    auth_model="shared_service_account",
                )
            )
    for op_id, handler in ((_METHOD_OP, _BaseConnector.list_items), (_MODULE_OP, _module_handler)):
        await register_typed_operation(
            product="fence",
            version="1.0",
            impl_id="fence",
            op_id=op_id,
            handler=handler,
            summary="List items.",
            description="Lists the items.",
            parameter_schema={"type": "object"},
            safety_level="caution",
            requires_approval=True,
            when_to_use=None,
            embedding_service=embedding,
        )
    await register_ingested_operations(
        product="fence",
        version="1.0",
        impl_id="fence",
        spec_source="fence.yaml",
        operations=parse_openapi("file:///fence.yaml", content=_SPEC),
        embedding_service=embedding,
    )
    async with get_sessionmaker()() as session, session.begin():
        row = (
            await session.execute(
                select(EndpointDescriptor).where(EndpointDescriptor.op_id == _INGESTED_OP)
            )
        ).scalar_one()
        row.is_enabled = True
        row.safety_level, row.requires_approval = "caution", True
    return tenant_id


def _operator(tenant_id: uuid.UUID, profile: str | None = "fence-only") -> Operator:
    return Operator(
        sub="op-profile-target",
        raw_jwt="header.payload.signature",
        tenant_id=tenant_id,
        tenant_role=TenantRole.OPERATOR,
        principal_kind=PrincipalKind.USER,
        mcp_tool_profile=profile,
    )


async def _approval_count() -> int:
    async with get_sessionmaker()() as session:
        return int(await session.scalar(select(func.count()).select_from(ApprovalRequest)) or 0)


def _args(op_id: str, target: str) -> dict[str, Any]:
    return {"connector_id": _CONNECTOR_ID, "op_id": op_id, "target": target, "params": {}}


_OPS = pytest.mark.parametrize("op_id", [_INGESTED_OP, _METHOD_OP, _MODULE_OP])


def _same_answer(answer: Any, name: str, other: Any, other_name: str) -> bool:
    """True when *answer* for *name* is *other* for *other_name*, field by field."""

    def cut(found: Any, value: str) -> Any:
        shown = {
            key: field for key, field in found.items() if key not in ("audit_id", "duration_ms")
        }
        return json.loads(json.dumps(shown, sort_keys=True).replace(value, "<target>"))

    return bool(cut(answer, name) == cut(other, other_name))


# ---------------------------------------------------------------------------
# The target of a call
# ---------------------------------------------------------------------------


@_OPS
@pytest.mark.asyncio
async def test_call_on_a_target_of_another_connector_is_refused(
    embedding: AsyncMock, op_id: str
) -> None:
    """The target is outside the profile: the answer of a name that no target has."""
    tenant_id = await _seed(embedding)

    result = await call_operation(_operator(tenant_id), _args(op_id, "other-target"))
    no_target = await call_operation(_operator(tenant_id), _args(op_id, "no-such-target"))

    assert result["extras"]["error_code"] == "no_target", result
    assert _same_answer(result, "other-target", no_target, "no-such-target")
    assert "fence-only" not in json.dumps(result)
    assert _SENT == []
    assert await _approval_count() == 0


@pytest.mark.asyncio
async def test_a_call_that_names_a_connector_outside_the_profile_is_refused_by_the_profile(
    embedding: AsyncMock,
) -> None:
    """The caller names the connector itself, so the profile refusal tells nothing new."""
    tenant_id = await _seed(embedding)
    await register_typed_operation(
        product="other",
        version="1.0",
        impl_id="other",
        op_id=_METHOD_OP,
        handler=_BaseConnector.list_items,
        summary="List items.",
        description="Lists the items.",
        parameter_schema={"type": "object"},
        safety_level="caution",
        requires_approval=True,
        when_to_use=None,
        embedding_service=embedding,
    )
    arguments = {**_args(_METHOD_OP, "fence-target"), "connector_id": "other-1.0"}

    result = await call_operation(_operator(tenant_id), arguments)

    assert result["status"] == "denied", result
    assert "the connector is not in your 'fence-only' profile" in result["error"]
    assert _SENT == []
    assert await _approval_count() == 0


@pytest.mark.asyncio
async def test_a_call_that_names_a_connector_outside_the_profile_and_its_target_says_no_target(
    embedding: AsyncMock,
) -> None:
    """At function level, a target outside the profile is a name that no target has.

    Also when the call names that target's own connector, which is outside
    the profile too: ``call_operation`` looks up the target first. Through
    MCP the tool call refuses the connector by the profile first, whatever
    the target (``test_target_view_answers.py``).
    """
    tenant_id = await _seed(embedding)
    await register_typed_operation(
        product="other",
        version="1.0",
        impl_id="other",
        op_id=_METHOD_OP,
        handler=_BaseConnector.list_items,
        summary="List items.",
        description="Lists the items.",
        parameter_schema={"type": "object"},
        safety_level="caution",
        requires_approval=True,
        when_to_use=None,
        embedding_service=embedding,
    )
    named = {**_args(_METHOD_OP, "other-target"), "connector_id": "other-1.0"}
    missing = {**_args(_METHOD_OP, "no-such-target"), "connector_id": "other-1.0"}

    result = await call_operation(_operator(tenant_id), named)
    no_target = await call_operation(_operator(tenant_id), missing)

    assert result["extras"]["error_code"] == "no_target", result
    assert _same_answer(result, "other-target", no_target, "no-such-target")
    assert "fence-only" not in json.dumps(result)
    assert _SENT == []
    assert await _approval_count() == 0


@_OPS
@pytest.mark.asyncio
async def test_call_on_a_target_of_the_profile_goes_on(embedding: AsyncMock, op_id: str) -> None:
    """The control: the same op on a target of the profile waits for approval as usual."""
    tenant_id = await _seed(embedding)

    result = await call_operation(_operator(tenant_id), _args(op_id, "fence-target"))

    assert result["status"] == "awaiting_approval", result
    assert await _approval_count() == 1


@_OPS
@pytest.mark.asyncio
async def test_without_a_profile_the_target_is_not_checked(
    embedding: AsyncMock, op_id: str
) -> None:
    tenant_id = await _seed(embedding)

    result = await call_operation(_operator(tenant_id, None), _args(op_id, "other-target"))

    assert result["status"] != "denied", result


@_OPS
@pytest.mark.asyncio
async def test_preview_on_a_target_of_another_connector_is_refused(
    embedding: AsyncMock, op_id: str
) -> None:
    """The target is outside the profile: the preview of a name that no target has."""
    tenant_id = await _seed(embedding)

    result = await preview_operation(_operator(tenant_id), _args(op_id, "other-target"))
    no_target = await preview_operation(_operator(tenant_id), _args(op_id, "no-such-target"))

    assert result["status"] == "error", result
    assert result["extras"]["error_code"] == "no_target"
    assert _same_answer(result, "other-target", no_target, "no-such-target")
    assert "other-target.example.test" not in json.dumps(result)
    assert "fence-only" not in json.dumps(result)
    assert _SENT == []
    assert await _approval_count() == 0


@_OPS
@pytest.mark.asyncio
async def test_preview_on_a_target_of_the_profile_is_not_refused(
    embedding: AsyncMock, op_id: str
) -> None:
    tenant_id = await _seed(embedding)

    result = await preview_operation(_operator(tenant_id), _args(op_id, "fence-target"))

    assert result.get("extras", {}).get("error_code") != "denied", result
    assert _SENT == []


@_OPS
@pytest.mark.asyncio
async def test_a_reveal_on_a_target_of_another_connector_gets_one_answer(
    embedding: AsyncMock, op_id: str
) -> None:
    """The target is outside the profile: the call and the preview answer as for no target."""
    tenant_id = await _seed(embedding)
    arguments = {**_args(op_id, "other-target"), "params": {"reveal_secret": True}}
    missing = {**_args(op_id, "no-such-target"), "params": {"reveal_secret": True}}

    preview = await preview_operation(_operator(tenant_id), arguments)
    call = await call_operation(_operator(tenant_id), arguments)
    no_target_preview = await preview_operation(_operator(tenant_id), missing)
    no_target_call = await call_operation(_operator(tenant_id), missing)

    assert call["extras"]["error_code"] == "no_target", call
    assert _same_answer(call, "other-target", no_target_call, "no-such-target")
    assert _same_answer(preview, "other-target", no_target_preview, "no-such-target")
    assert "fence-only" not in json.dumps(preview)
    assert "fence-only" not in json.dumps(call)
    assert _SENT == []
    assert await _approval_count() == 0


@pytest.mark.asyncio
async def test_a_target_without_a_connector_is_refused(embedding: AsyncMock) -> None:
    await _seed(embedding)
    target = type("T", (), {"product": "nothing", "preferred_impl_id": None, "tenant_id": None})()
    target.fingerprint = type("F", (), {"version": None})()  # type: ignore[attr-defined]

    assert await profile_target_denial("fence-only", target) is not None
    assert await profile_target_denial(None, target) is None
    assert await profile_target_denial("investigate", target) is None
    assert await profile_target_denial("fence-only", None) is None


# ---------------------------------------------------------------------------
# list_targets
# ---------------------------------------------------------------------------


async def _list_targets(operator: Operator, arguments: dict[str, Any]) -> list[str]:
    entry = get_tool("list_targets")
    assert entry is not None
    page = await entry[1](operator, arguments)
    return [target["name"] for target in page["targets"]]


@pytest.mark.parametrize("arguments", [{}, {"connector_id": _CONNECTOR_ID}])
@pytest.mark.asyncio
async def test_list_targets_shows_only_the_profile_targets(
    embedding: AsyncMock, arguments: dict[str, Any]
) -> None:
    tenant_id = await _seed(embedding)

    assert await _list_targets(_operator(tenant_id), arguments) == ["fence-target"]


@pytest.mark.asyncio
async def test_list_targets_without_a_profile_shows_every_target(embedding: AsyncMock) -> None:
    tenant_id = await _seed(embedding)

    names = await _list_targets(_operator(tenant_id, None), {})

    assert names == ["fence-target", "other-target"]


async def _add_targets(tenant_id: uuid.UUID, rows: dict[str, str]) -> None:
    """Add one target per (name, product) of *rows*."""
    async with get_sessionmaker()() as session, session.begin():
        for name, product in rows.items():
            session.add(
                TargetORM(
                    tenant_id=tenant_id,
                    name=name,
                    aliases=[],
                    product=product,
                    host=f"{name}.example.test",
                    port=443,
                    secret_ref="targets/fixture",
                    auth_model="shared_service_account",
                )
            )


async def _pages(
    operator: Operator, limit: int, cursor: str | None = None
) -> list[tuple[list[str], str | None]]:
    """Every page of ``list_targets`` from *cursor* on: (names, next_cursor)."""
    entry = get_tool("list_targets")
    assert entry is not None
    pages: list[tuple[list[str], str | None]] = []
    while True:
        page = await entry[1](operator, {"limit": limit, "cursor": cursor})
        cursor = page["next_cursor"]
        pages.append(([target["name"] for target in page["targets"]], cursor))
        if cursor is None:
            return pages


@pytest.mark.asyncio
async def test_list_targets_cursor_never_names_a_target_outside_the_profile(
    embedding: AsyncMock,
) -> None:
    """Hidden targets before, between and after the ones of the profile."""
    tenant_id = await _seed(embedding)
    await _add_targets(
        tenant_id, {"a-hidden": "other", "g-hidden": "other", "no-connector": "none", "z": "fence"}
    )
    operator = _operator(tenant_id)

    assert await _pages(operator, 1) == [
        (["fence-target"], "fence-target"),
        (["z"], "z"),
        ([], None),
    ]
    assert await _pages(operator, 2) == [(["fence-target", "z"], "z"), ([], None)]
    assert await _pages(operator, 3) == [(["fence-target", "z"], None)]
    # A cursor the caller makes up, also the name of a hidden target, only
    # says where to go on.
    assert await _pages(operator, 5, "g-hidden") == [(["z"], None)]


@pytest.mark.asyncio
async def test_list_targets_reads_past_many_hidden_targets(
    embedding: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """More hidden targets than one read takes: the page still finds the last one."""
    monkeypatch.setattr("meho_backplane.mcp.tools.topology._LIMITED_TARGET_READ_ROWS", 2)
    tenant_id = await _seed(embedding)
    await _add_targets(tenant_id, {**{f"h-{n}": "other" for n in range(5)}, "z": "fence"})

    assert await _pages(_operator(tenant_id), 2) == [(["fence-target", "z"], "z"), ([], None)]


@pytest.mark.asyncio
async def test_list_targets_with_only_hidden_targets_has_no_cursor(embedding: AsyncMock) -> None:
    tenant_id = await _seed(embedding)

    assert await _pages(_operator(tenant_id), 1, "fence-target") == [([], None)]
    # A profile that MEHO does not know may use no connector.
    assert await _pages(_operator(tenant_id, "removed"), 1) == [([], None)]


@pytest.mark.asyncio
async def test_list_targets_pages_of_a_profile_stay_in_the_tenant(embedding: AsyncMock) -> None:
    tenant_id = await _seed(embedding)
    other_tenant = uuid.uuid4()
    async with get_sessionmaker()() as session, session.begin():
        session.add(Tenant(id=other_tenant, slug=f"t-{other_tenant.hex[:8]}", name="t"))
    # The same name in both tenants, and one that only the second has.
    await _add_targets(other_tenant, {"fence-target": "fence", "fence-foreign": "fence"})

    assert await _pages(_operator(tenant_id), 5) == [(["fence-target"], None)]
    assert await _pages(_operator(other_tenant), 5) == [(["fence-foreign", "fence-target"], None)]


@pytest.mark.parametrize("profile", [None, "operate"])
@pytest.mark.asyncio
async def test_list_targets_without_a_connector_list_keeps_the_row_cursor(
    embedding: AsyncMock, profile: str | None
) -> None:
    tenant_id = await _seed(embedding)

    assert await _pages(_operator(tenant_id, profile), 1) == [
        (["fence-target"], "fence-target"),
        (["other-target"], "other-target"),
        ([], None),
    ]


# ---------------------------------------------------------------------------
# Background runs
# ---------------------------------------------------------------------------


async def _run(
    tenant_id: uuid.UUID, profile: str | None, *, connector_id: str = _CONNECTOR_ID
) -> uuid.UUID:
    async with get_sessionmaker()() as session, session.begin():
        session.add(Tenant(id=tenant_id, slug=f"t-{tenant_id.hex[:8]}", name="t"))
        await session.flush()
        row = await run_lifecycle.create_run(
            session,
            tenant_id=tenant_id,
            identity_sub="op-profile-target",
            origin=OperationRunOrigin.DIRECT,
            connector_id=connector_id,
            op_id=_INGESTED_OP,
            mcp_profile=result_profile_scope(profile),
        )
        return row.id


async def _poll(operator: Operator, run_id: uuid.UUID) -> dict[str, Any]:
    return await poll_call(operator, str(run_id))


@pytest.mark.parametrize(
    ("started_under", "read_under", "readable"),
    [
        ("fence-only", "fence-only", True),
        ("fence-only", None, False),
        ("fence-only", "operate", False),
        (None, "fence-only", False),
        ("operate", "fence-only", False),
        (None, None, True),
        ("operate", None, True),
        (None, "investigate", True),
    ],
)
@pytest.mark.asyncio
async def test_a_run_is_read_only_under_the_profile_that_started_it(
    started_under: str | None, read_under: str | None, readable: bool
) -> None:
    tenant_id = uuid.uuid4()
    run_id = await _run(tenant_id, started_under)
    operator = _operator(tenant_id, read_under)

    if readable:
        assert (await _poll(operator, run_id))["status"] == "pending"
        return
    with pytest.raises(McpInvalidParamsError) as caught:
        await _poll(operator, run_id)
    assert caught.value.data["reason"] == "unknown_run"


@pytest.mark.asyncio
async def test_a_run_on_a_connector_that_left_the_profile_list_is_unknown() -> None:
    """The profile's list can get shorter after the run started: the list of now counts."""
    tenant_id = uuid.uuid4()
    run_id = await _run(tenant_id, "fence-only", connector_id="outside-rest-1.0")

    with pytest.raises(McpInvalidParamsError) as caught:
        await _poll(_operator(tenant_id, "fence-only"), run_id)
    assert caught.value.data["reason"] == "unknown_run"
    assert "outside-rest" not in str(caught.value)


@pytest.mark.parametrize(
    ("connector_id", "reason"),
    [
        (_CONNECTOR_ID, "run_id_is_approval_request"),
        ("outside-rest-1.0", "unknown_run"),
    ],
)
@pytest.mark.asyncio
async def test_an_approval_request_id_names_the_request_only_while_its_connector_is_on_the_list(
    connector_id: str, reason: str
) -> None:
    """The pointer to the caller's own request follows the same list as a run."""
    tenant_id = uuid.uuid4()
    operator = _operator(tenant_id, "fence-only")
    async with get_sessionmaker()() as session, session.begin():
        session.add(Tenant(id=tenant_id, slug=f"t-{tenant_id.hex[:8]}", name="t"))
        await session.flush()
        request = await create_pending_request(
            session,
            operator=operator,
            connector_id=connector_id,
            op_id=_INGESTED_OP,
            target=None,
            params={},
            params_hash=compute_params_hash({}),
        )
        request_id = request.id

    with pytest.raises(McpInvalidParamsError) as caught:
        await _poll(operator, request_id)
    assert caught.value.data["reason"] == reason
    assert "outside-rest" not in str(caught.value)


# ---------------------------------------------------------------------------
# The write tool list
# ---------------------------------------------------------------------------

#: Tools of a built-in list that are not marked read-only but need not be in
#: the write tool list, each with why.
_NOT_MEHO_WRITES: dict[str, str] = {
    "call_operation": "the policy gate checks every operation, also the profile's rules",
}


def test_every_tool_that_may_write_is_in_the_write_tool_list() -> None:
    """A new tool that writes in a built-in list fails here until it is in ``MEHO_WRITE_TOOLS``."""
    missing = []
    for name in sorted(set().union(*TOOL_PROFILES.values())):
        entry = get_tool(name)
        assert entry is not None, name
        annotations = entry[0].annotations
        read_only = annotations is not None and annotations.readOnlyHint is True
        if not read_only and name not in MEHO_WRITE_TOOLS and name not in _NOT_MEHO_WRITES:
            missing.append(name)
    assert missing == [], (
        f"{missing} may change something: add them to MEHO_WRITE_TOOLS in mcp/profiles.py"
    )
