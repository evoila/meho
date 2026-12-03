# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A package marks its own generic operations for its own connector.

One small API file is ingested into two generic connectors, ``alpha`` and
``beta``, so both have operations with the same op ids. The package of
``alpha`` marks them with ``product=`` and ``impl_id=``. The calls go
through the real dispatcher, and the grant and run approval checks run
through their services.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any, ClassVar, cast
from unittest.mock import AsyncMock

import httpx
import pytest
import structlog
from sqlalchemy import Update, select
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.connectors.adapters.http import HttpConnector, _SameOriginRedirectClient
from meho_backplane.connectors.registry import clear_registry, register_connector_v2
from meho_backplane.connectors.schemas import FingerprintResult, OperationResult, ProbeResult
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import EndpointDescriptor, Tenant
from meho_backplane.db.models import Target as TargetORM
from meho_backplane.op_classes import (
    GENERIC_OP_METHODS,
    declare_op_classes,
    declare_per_call_approval,
    needs_per_call_approval,
    unscoped_generic_marks,
)
from meho_backplane.operations import dispatch, reset_dispatcher_caches
from meho_backplane.operations.ingest import (
    connector_op_classes,
    openapi,
    parse_openapi,
    register_ingested_operations,
)
from meho_backplane.operations.ingest.connector_op_classes import apply_connector_op_classes
from meho_backplane.operations.run_approval_schemas import RunApprovalCreate, RunApprovalEntry
from meho_backplane.operations.run_approvals import (
    RunApprovalService,
    RunApprovalValidationError,
)
from meho_backplane.operations.service_grant_schemas import ServiceGrantCreate
from meho_backplane.operations.service_grants import (
    GrantValidationError,
    ServicePrincipalGrantService,
)
from meho_backplane.settings import get_settings
from tests._op_class_state import kept_op_class_state

_TENANT = uuid.UUID("00000000-0000-0000-0000-00000000ab01")
_SERVICE = "svc-generic-marks"
_USERS = "POST:/v1/users"
_CLUSTER = "PATCH:/v1/clusters/{clusterId}"

_SPEC = """
openapi: 3.0.3
info: {title: t, version: '1.0'}
paths:
  /v1/users:
    post:
      requestBody:
        content:
          application/json:
            schema:
              type: object
              properties: {name: {type: string}, role: {type: string}}
      responses: {'200': {description: ok}}
  /v1/clusters/{clusterId}:
    patch:
      parameters:
        - {name: clusterId, in: path, required: true, schema: {type: string}}
      requestBody:
        content:
          application/json:
            schema:
              type: object
              properties: {size: {type: integer}}
      responses: {'200': {description: ok}}
"""

_PARAMS: dict[str, dict[str, Any]] = {
    _USERS: {"body": {"name": "user-one", "role": "viewer"}},
    _CLUSTER: {"clusterId": "c-1", "body": {"size": 3}},
}


class _Base(HttpConnector):
    version = "1.0"
    accepts_ingested_operations = True
    sent: ClassVar[list[str]] = []

    async def auth_headers(self, target: Any, operator: Any) -> dict[str, str]:
        return {}

    async def fingerprint(self, target: Any, operator: Any = None) -> FingerprintResult:
        raise NotImplementedError

    async def probe(self, target: Any) -> ProbeResult:
        raise NotImplementedError

    async def execute(self, target: Any, op_id: str, params: dict[str, Any]) -> OperationResult:
        raise AssertionError("an ingested operation runs through the HTTP client")

    async def _http_client(self, target: Any) -> httpx.AsyncClient:
        def handler(request: httpx.Request) -> httpx.Response:
            _Base.sent.append(request.url.path)
            return httpx.Response(200, json={"ok": True})

        return _SameOriginRedirectClient(
            base_url="https://target.test", transport=httpx.MockTransport(handler)
        )


class _Alpha(_Base):
    product = "alpha"
    impl_id = "alpha-rest"


class _Beta(_Base):
    product = "beta"
    impl_id = "beta-rest"


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    reset_dispatcher_caches()
    clear_registry()
    _Base.sent = []
    with kept_op_class_state():
        yield
    reset_dispatcher_caches()
    clear_registry()
    get_settings.cache_clear()


def _person() -> Operator:
    return Operator(
        sub="sub-person",
        name="person",
        raw_jwt="<test-raw-jwt>",
        tenant_id=_TENANT,
        tenant_role=TenantRole.OPERATOR,
        principal_kind=PrincipalKind.USER,
        web_session=True,
    )


def _service() -> Operator:
    return Operator(
        sub=_SERVICE,
        raw_jwt="<test-raw-jwt>",
        tenant_id=_TENANT,
        tenant_role=TenantRole.OPERATOR,
        principal_kind=PrincipalKind.SERVICE,
    )


async def _ingest() -> None:
    embedder = AsyncMock()
    embedder.encode_one.return_value = [0.25] * 384
    embedder.encode.return_value = [[0.25] * 384]
    embedder.dimension = 384
    async with get_sessionmaker()() as session, session.begin():
        session.add(Tenant(id=_TENANT, slug="t-ab01", name="t"))
    for cls in (_Alpha, _Beta):
        register_connector_v2(product=cls.product, version="1.0", impl_id=cls.impl_id, cls=cls)
        await register_ingested_operations(
            product=cls.product,
            version="1.0",
            impl_id=cls.impl_id,
            spec_source="t.yaml",
            operations=parse_openapi("file:///t.yaml", content=_SPEC),
            embedding_service=embedder,
        )
    async with get_sessionmaker()() as session, session.begin():
        rows = (
            await session.scalars(
                select(EndpointDescriptor).where(EndpointDescriptor.product.in_(["alpha", "beta"]))
            )
        ).all()
        for row in rows:
            row.is_enabled = True


async def _start_step() -> int:
    async with get_sessionmaker()() as session, session.begin():
        return await apply_connector_op_classes(session)


async def _store_class(product: str, op_id: str, op_class: str) -> None:
    async with get_sessionmaker()() as session, session.begin():
        row = await session.scalar(
            select(EndpointDescriptor).where(
                EndpointDescriptor.product == product, EndpointDescriptor.op_id == op_id
            )
        )
        assert row is not None
        row.op_class = op_class


async def _stored_class(product: str, op_id: str) -> str | None:
    async with get_sessionmaker()() as session:
        return await session.scalar(
            select(EndpointDescriptor.op_class).where(
                EndpointDescriptor.product == product, EndpointDescriptor.op_id == op_id
            )
        )


async def _call(product: str, op_id: str) -> str:
    async with get_sessionmaker()() as session:
        target = TargetORM(
            tenant_id=_TENANT,
            name=f"{product}-t-{uuid.uuid4().hex[:6]}",
            aliases=[],
            product=product,
            host="target.test",
            port=443,
            fqdn=None,
            secret_ref=None,
            auth_model="shared_service_account",
            vpn_required=False,
            extras={},
            fingerprint={"version": "1.0"},
            preferred_impl_id=f"{product}-rest",
        )
        session.add(target)
        await session.commit()
        await session.refresh(target)
        session.expunge(target)
    result = await dispatch(
        operator=_person(),
        connector_id=f"{product}-rest-1.0",
        op_id=op_id,
        target=target,
        params=_PARAMS[op_id],
    )
    return result.status


def _declare_alpha_classes() -> None:
    declare_op_classes(
        credential_write=(_USERS, "PATCH:/v1/clusters/{id}"),
        product="alpha",
        impl_id="alpha-rest",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("op_id", [_USERS, _CLUSTER])
async def test_class_mark_holds_for_its_own_connector_only(op_id: str) -> None:
    _declare_alpha_classes()
    await _ingest()

    assert await _stored_class("alpha", op_id) == "credential_write"
    assert await _stored_class("beta", op_id) is None
    assert await _call("alpha", op_id) == "awaiting_approval"
    assert await _call("beta", op_id) == "ok"
    assert _Base.sent == [f"/v1/{'users' if op_id == _USERS else 'clusters/c-1'}"]


@pytest.mark.asyncio
async def test_start_stores_the_class_on_rows_ingested_before_the_mark() -> None:
    await _ingest()
    assert await _stored_class("alpha", _CLUSTER) is None

    _declare_alpha_classes()
    changed = await _start_step()

    assert changed == 2
    assert await _stored_class("alpha", _CLUSTER) == "credential_write"
    assert await _stored_class("beta", _CLUSTER) is None
    assert await _call("alpha", _CLUSTER) == "awaiting_approval"
    assert await _call("beta", _CLUSTER) == "ok"
    assert await _start_step() == 0


@pytest.mark.asyncio
async def test_start_keeps_a_stored_secret_class() -> None:
    await _ingest()
    await _store_class("alpha", _USERS, "credential_read")

    declare_op_classes(write=(_USERS,), product="alpha", impl_id="alpha-rest")
    await _start_step()

    assert await _stored_class("alpha", _USERS) == "credential_read"


class _IngestSavesBeforeTheWrite:
    """A session in which an ingest saves a secret class after the step read the rows."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._calls = 0

    async def execute(self, statement: Any, *args: Any, **kwargs: Any) -> Any:
        self._calls += 1
        if self._calls == 2:
            await _store_class("alpha", _USERS, "credential_read")
        return await self._session.execute(statement, *args, **kwargs)


@pytest.mark.asyncio
async def test_start_keeps_a_secret_class_an_ingest_saved_after_the_read() -> None:
    await _ingest()
    declare_op_classes(write=(_USERS,), product="alpha", impl_id="alpha-rest")

    async with get_sessionmaker()() as session, session.begin():
        changed = await apply_connector_op_classes(
            cast(AsyncSession, _IngestSavesBeforeTheWrite(session))
        )

    assert changed == 0
    assert await _stored_class("alpha", _USERS) == "credential_read"


class _CountsWrites:
    """A session that counts the writes of the start step."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self.writes = 0

    async def execute(self, statement: Any, *args: Any, **kwargs: Any) -> Any:
        if isinstance(statement, Update):
            self.writes += 1
        return await self._session.execute(statement, *args, **kwargs)


async def _start_step_counting_writes() -> tuple[int, int]:
    """Run the start step; return the changed rows and the number of writes."""
    async with get_sessionmaker()() as session, session.begin():
        counting = _CountsWrites(session)
        changed = await apply_connector_op_classes(cast(AsyncSession, counting))
    return changed, counting.writes


@pytest.mark.asyncio
async def test_start_writes_one_row_more_than_the_batch_size_in_two_batches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _ingest()
    monkeypatch.setattr(connector_op_classes, "_BATCH_SIZE", 1)
    _declare_alpha_classes()

    assert await _start_step_counting_writes() == (2, 2)
    assert await _stored_class("alpha", _USERS) == "credential_write"
    assert await _stored_class("alpha", _CLUSTER) == "credential_write"
    assert await _stored_class("beta", _USERS) is None


@pytest.mark.asyncio
async def test_a_row_with_the_class_already_is_in_no_write_and_a_second_start_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _ingest()
    await _store_class("alpha", _USERS, "write")
    monkeypatch.setattr(connector_op_classes, "_BATCH_SIZE", 1)
    declare_op_classes(
        write=(_USERS, "PATCH:/v1/clusters/{id}"), product="alpha", impl_id="alpha-rest"
    )

    assert await _start_step_counting_writes() == (1, 1)
    assert await _stored_class("alpha", _CLUSTER) == "write"
    assert await _start_step_counting_writes() == (0, 0)


async def _grant(connector_id: str, op_id: str) -> None:
    await ServicePrincipalGrantService().create(
        _TENANT,
        "op-admin",
        ServiceGrantCreate(
            principal_sub=_SERVICE,
            op_id=op_id,
            connector_id=connector_id,
            reason="unattended build",
        ),
        creator_role=TenantRole.TENANT_ADMIN,
    )


async def _run_approval(connector_id: str, op_id: str) -> None:
    await RunApprovalService().request(
        _service(),
        RunApprovalCreate(
            work_ref=f"run-{uuid.uuid4().hex[:8]}",
            entries=[RunApprovalEntry(connector_id=connector_id, op_id=op_id)],
            reason="one build",
        ),
    )


@pytest.mark.asyncio
async def test_per_call_mark_holds_for_its_own_connector_only() -> None:
    declare_per_call_approval(("PATCH:/v1/clusters/{id}",), product="alpha", impl_id="alpha-rest")
    await _ingest()

    with pytest.raises(GrantValidationError, match="a person approves each call"):
        await _grant("alpha-rest-1.0", _CLUSTER)
    with pytest.raises(RunApprovalValidationError, match="a person approves each call"):
        await _run_approval("alpha-rest-1.0", _CLUSTER)
    await _grant("beta-rest-1.0", _CLUSTER)
    await _run_approval("beta-rest-1.0", _CLUSTER)

    assert needs_per_call_approval(_CLUSTER, "alpha", "alpha-rest")
    assert not needs_per_call_approval(_CLUSTER, "beta", "beta-rest")
    assert needs_per_call_approval(_CLUSTER)


@pytest.mark.asyncio
async def test_mark_without_connector_holds_for_every_connector_and_logs_a_warning() -> None:
    declare_op_classes(credential_write=(_USERS,))
    declare_per_call_approval((_CLUSTER,))
    await _ingest()

    with structlog.testing.capture_logs() as logs:
        await _start_step()

    warned = {
        entry["op_id"]
        for entry in logs
        if entry["event"] == "generic_op_marked_without_connector"
        and entry["log_level"] == "warning"
    }
    assert {_USERS, _CLUSTER} <= warned
    assert await _call("alpha", _USERS) == "awaiting_approval"
    assert await _call("beta", _USERS) == "awaiting_approval"
    for connector_id in ("alpha-rest-1.0", "beta-rest-1.0"):
        with pytest.raises(GrantValidationError, match="a person approves each call"):
            await _grant(connector_id, _CLUSTER)


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"write": ("example.cache.flush",)}, "not a generic operation"),
        ({"credential_use": (_USERS,)}, "cannot be declared for one connector"),
        ({"credential_write": ("POTS:/v1/users",)}, "not an HTTP method MEHO imports"),
    ],
)
def test_mark_for_one_connector_refuses_what_it_cannot_store(
    kwargs: dict[str, Any], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        declare_op_classes(product="alpha", impl_id="alpha-rest", **kwargs)


def test_mark_for_one_connector_needs_product_and_impl_id() -> None:
    with pytest.raises(ValueError, match="both product and impl_id"):
        declare_per_call_approval((_USERS,), product="alpha")
    with pytest.raises(ValueError, match="both product and impl_id"):
        declare_op_classes(write=(_USERS,), impl_id="alpha-rest")


def test_two_spellings_of_one_path_cannot_disagree() -> None:
    declare_op_classes(write=("PATCH:/v1/clusters/{id}",), product="alpha", impl_id="alpha-rest")
    with pytest.raises(ValueError, match="already declared"):
        declare_op_classes(credential_write=(_CLUSTER,), product="alpha", impl_id="alpha-rest")


def test_a_per_call_mark_for_one_connector_needs_a_known_method() -> None:
    with pytest.raises(ValueError, match="not an HTTP method MEHO imports"):
        declare_per_call_approval(
            ("PTACH:/v1/clusters/{id}",), product="alpha", impl_id="alpha-rest"
        )


def test_the_methods_are_the_ones_the_importer_reads() -> None:
    assert {verb.upper() for verb in openapi._VERBS} == GENERIC_OP_METHODS


def test_a_mark_without_connector_and_an_unknown_method_still_marks_and_warns() -> None:
    declare_op_classes(credential_write=("POTS:/v1/users",))
    declare_per_call_approval(("POTS:/v1/clusters",))

    assert needs_per_call_approval("POTS:/v1/clusters")
    assert {"POTS:/v1/users", "POTS:/v1/clusters"} <= set(unscoped_generic_marks())


def test_an_operator_before_a_path_parameter_is_part_of_the_key() -> None:
    declare_per_call_approval(("GET:/files/{path}",), product="alpha", impl_id="alpha-rest")
    declare_per_call_approval(("GET:/blobs/{+name}",), product="alpha", impl_id="alpha-rest")

    assert needs_per_call_approval("GET:/files/{name}", "alpha", "alpha-rest")
    assert not needs_per_call_approval("GET:/files/{+path}", "alpha", "alpha-rest")
    assert needs_per_call_approval("GET:/blobs/{+path}", "alpha", "alpha-rest")
    assert not needs_per_call_approval("GET:/blobs/{path}", "alpha", "alpha-rest")
