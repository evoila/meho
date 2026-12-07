# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Route tests: ``GET /api/v1/connectors/imported-groups``.

One read lists every group that holds an imported operation, with its
confirmation and its counts, and per connector the imported operations in no
group. The count query is :mod:`meho_backplane.operations.ingest.imported_groups`.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
import respx
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

from meho_backplane.api.v1.connectors_imported_groups import router as imported_groups_router
from meho_backplane.auth.jwt import clear_jwks_cache
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import EndpointDescriptor, OperationGroup
from meho_backplane.middleware import RequestContextMiddleware
from meho_backplane.operations.ingest.imported_groups import imported_counts
from meho_backplane.settings import get_settings

from ._oidc_jwt_helpers import AUDIENCE as _AUDIENCE
from ._oidc_jwt_helpers import ISSUER as _ISSUER
from ._oidc_jwt_helpers import make_rsa_keypair as _make_rsa_keypair
from ._oidc_jwt_helpers import mint_token as _mint_token
from ._oidc_jwt_helpers import mock_discovery_and_jwks as _mock_discovery_and_jwks
from ._oidc_jwt_helpers import public_jwks as _public_jwks

_PRODUCT = "example"
_VERSION = "1.0"
_IMPL_ID = "example-rest"
_CONNECTOR_ID = f"{_IMPL_ID}-{_VERSION}"
_PATH = "/api/v1/connectors/imported-groups"
_CONFIRMED_AT = datetime(2026, 11, 29, 10, 0, tzinfo=UTC)
_FACTS: dict[str, Any] = {
    "effect": "read",
    "changes_rights": False,
    "cannot_be_undone": False,
    "runs_caller_code": False,
    "turns_off_safeguard": False,
    "interrupts_service": False,
    "deletes": False,
}


@pytest.fixture(autouse=True)
def _settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Pin every env var :class:`Settings` reads."""
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", _ISSUER)
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", _AUDIENCE)
    monkeypatch.setenv("KEYCLOAK_JWKS_CACHE_TTL_SECONDS", "300")
    monkeypatch.setenv("KEYCLOAK_JWT_LEEWAY_SECONDS", "30")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture(autouse=True)
def _isolated_jwks_cache() -> Iterator[None]:
    """Empty the module-level JWKS cache around every test."""
    clear_jwks_cache()
    yield
    clear_jwks_cache()


@pytest.fixture
def client() -> Iterator[TestClient]:
    app = FastAPI()
    app.add_middleware(RequestContextMiddleware)
    app.include_router(imported_groups_router)
    yield TestClient(app)


def _get(
    client: TestClient,
    *,
    tenant_id: uuid.UUID,
    role: str = "operator",
    params: dict[str, Any] | None = None,
) -> Any:
    key = _make_rsa_keypair("kid-imported-groups")
    token = _mint_token(key, sub=f"op-{role}", tenant_id=str(tenant_id), tenant_role=role)
    with respx.mock as mock_router:
        _mock_discovery_and_jwks(mock_router, _public_jwks(key))
        return client.get(_PATH, headers={"Authorization": f"Bearer {token}"}, params=params)


def _op(
    group_id: uuid.UUID | None,
    op_id: str,
    *,
    tenant_id: uuid.UUID | None,
    impl_id: str = _IMPL_ID,
    version: str = _VERSION,
    facts: bool = True,
    enabled: bool = False,
    source_kind: str = "ingested",
) -> EndpointDescriptor:
    return EndpointDescriptor(
        tenant_id=tenant_id,
        product=_PRODUCT,
        version=version,
        impl_id=impl_id,
        op_id=op_id,
        source_kind=source_kind,
        method="GET",
        path=f"/{op_id}",
        summary=op_id,
        group_id=group_id,
        tags=["test"],
        parameter_schema={"type": "object"},
        safety_level="safe",
        requires_approval=False,
        is_enabled=enabled,
        **(_FACTS if facts else {}),
    )


def _group(
    group_key: str,
    *,
    tenant_id: uuid.UUID | None,
    impl_id: str = _IMPL_ID,
    version: str = _VERSION,
    confirmed: bool,
) -> OperationGroup:
    return OperationGroup(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        product=_PRODUCT,
        version=version,
        impl_id=impl_id,
        group_key=group_key,
        name=group_key.title(),
        when_to_use=f"Use for {group_key}.",
        review_status="enabled",
        attributes_confirmed_by="person-1" if confirmed else None,
        attributes_confirmed_at=_CONFIRMED_AT if confirmed else None,
    )


async def _seed_connector(
    *, tenant_id: uuid.UUID | None, impl_id: str = _IMPL_ID, version: str = _VERSION
) -> None:
    """Seed the four cases of one connector.

    * ``done``: confirmed, every fact stored, one typed row (not counted).
    * ``new_op``: confirmed, and one new operation with empty facts.
    * ``open``: not confirmed.
    * one imported operation in no group.
    """
    where: dict[str, Any] = {"tenant_id": tenant_id, "impl_id": impl_id, "version": version}
    done = _group("done", confirmed=True, **where)
    new_op = _group("new_op", confirmed=True, **where)
    open_ = _group("open", confirmed=False, **where)
    async with get_sessionmaker()() as session:
        session.add_all([done, new_op, open_])
        await session.flush()
        kw = where
        session.add_all(
            [
                _op(done.id, "done-1", enabled=True, **kw),
                _op(done.id, "done-2", **kw),
                _op(done.id, "done-typed", source_kind="typed", facts=False, **kw),
                _op(new_op.id, "new-1", enabled=True, **kw),
                _op(new_op.id, "new-2", facts=False, **kw),
                _op(open_.id, "open-1", facts=False, **kw),
                _op(None, "loose-1", facts=False, **kw),
            ]
        )
        await session.commit()


def _by_key(body: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {row["group_key"]: row for row in body["items"]}


@pytest.mark.asyncio
async def test_lists_each_group_with_its_mark_and_counts(client: TestClient) -> None:
    tenant = uuid.uuid4()
    await _seed_connector(tenant_id=tenant)

    response = _get(client, tenant_id=tenant)

    assert response.status_code == 200, response.text
    groups = _by_key(response.json())
    assert set(groups) == {"done", "new_op", "open"}
    assert groups["done"] == {
        "connector_id": _CONNECTOR_ID,
        "product": _PRODUCT,
        "scope": "tenant",
        "group_key": "done",
        "name": "Done",
        "review_status": "enabled",
        "attributes_confirmed_by": "person-1",
        "attributes_confirmed_at": "2026-11-29T10:00:00Z",
        "imported_op_count": 2,
        "enabled_op_count": 1,
        "undeclared_op_count": 0,
    }
    assert groups["new_op"]["attributes_confirmed_by"] == "person-1"
    assert groups["new_op"]["imported_op_count"] == 2
    assert groups["new_op"]["undeclared_op_count"] == 1
    assert groups["open"]["attributes_confirmed_by"] is None
    assert groups["open"]["attributes_confirmed_at"] is None
    assert groups["open"]["undeclared_op_count"] == 1
    assert response.json()["connectors"] == [
        {
            "connector_id": _CONNECTOR_ID,
            "product": _PRODUCT,
            "scope": "tenant",
            "ungrouped_imported_op_count": 1,
            "ungrouped_undeclared_op_count": 1,
        }
    ]


@pytest.mark.asyncio
async def test_unconfirmed_keeps_only_the_groups_that_still_wait(client: TestClient) -> None:
    tenant = uuid.uuid4()
    await _seed_connector(tenant_id=tenant)

    response = _get(client, tenant_id=tenant, params={"unconfirmed": "true"})

    assert response.status_code == 200, response.text
    assert set(_by_key(response.json())) == {"new_op", "open"}


@pytest.mark.asyncio
async def test_connector_id_narrows_the_read(client: TestClient) -> None:
    tenant = uuid.uuid4()
    await _seed_connector(tenant_id=tenant)
    await _seed_connector(tenant_id=tenant, impl_id="other-rest")

    response = _get(client, tenant_id=tenant, params={"connector_id": "other-rest-1.0"})

    assert response.status_code == 200, response.text
    body = response.json()
    assert {row["connector_id"] for row in body["items"]} == {"other-rest-1.0"}
    assert [row["connector_id"] for row in body["connectors"]] == ["other-rest-1.0"]


@pytest.mark.asyncio
async def test_a_listed_id_with_a_hyphen_in_its_version_finds_its_groups(
    client: TestClient,
) -> None:
    tenant = uuid.uuid4()
    await _seed_connector(tenant_id=tenant, version="2026-04")
    await _seed_connector(tenant_id=tenant, impl_id="other-rest")

    listed = _get(client, tenant_id=tenant).json()
    ids = {row["connector_id"] for row in listed["items"]}
    assert ids == {"example-rest-2026-04", "other-rest-1.0"}
    clear_jwks_cache()

    response = _get(client, tenant_id=tenant, params={"connector_id": "example-rest-2026-04"})

    assert response.status_code == 200, response.text
    body = response.json()
    assert set(_by_key(body)) == {"done", "new_op", "open"}
    assert {row["connector_id"] for row in body["items"]} == {"example-rest-2026-04"}
    assert [row["connector_id"] for row in body["connectors"]] == ["example-rest-2026-04"]


@pytest.mark.asyncio
async def test_a_listed_id_whose_impl_id_has_a_hyphen_finds_its_groups(
    client: TestClient,
) -> None:
    tenant = uuid.uuid4()
    await _seed_connector(tenant_id=tenant, impl_id="example-2fa")
    await _seed_connector(tenant_id=tenant, impl_id="other-rest")

    listed = _get(client, tenant_id=tenant).json()
    ids = {row["connector_id"] for row in listed["items"]}
    assert ids == {"example-2fa-1.0", "other-rest-1.0"}
    clear_jwks_cache()

    response = _get(client, tenant_id=tenant, params={"connector_id": "example-2fa-1.0"})

    assert response.status_code == 200, response.text
    body = response.json()
    assert set(_by_key(body)) == {"done", "new_op", "open"}
    assert {row["connector_id"] for row in body["items"]} == {"example-2fa-1.0"}
    assert [row["connector_id"] for row in body["connectors"]] == ["example-2fa-1.0"]


@pytest.mark.asyncio
async def test_ids_that_share_a_start_do_not_mix(client: TestClient) -> None:
    tenant = uuid.uuid4()
    await _seed_connector(tenant_id=tenant, impl_id="example-2fa", version="1.0")
    await _seed_connector(tenant_id=tenant, impl_id="example-2fa", version="1.0.1")

    for connector_id in ("example-2fa-1.0", "example-2fa-1.0.1"):
        clear_jwks_cache()
        response = _get(client, tenant_id=tenant, params={"connector_id": connector_id})

        assert response.status_code == 200, response.text
        body = response.json()
        assert len(body["items"]) == 3
        assert {row["connector_id"] for row in body["items"]} == {connector_id}
        assert [row["connector_id"] for row in body["connectors"]] == [connector_id]


@pytest.mark.asyncio
async def test_an_id_that_is_not_listed_finds_nothing(client: TestClient) -> None:
    tenant = uuid.uuid4()
    await _seed_connector(tenant_id=tenant)

    response = _get(client, tenant_id=tenant, params={"connector_id": "example-rest"})

    assert response.status_code == 200, response.text
    assert response.json() == {"items": [], "connectors": []}


@pytest.mark.asyncio
async def test_groups_and_ungrouped_counts_come_from_one_statement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant = uuid.uuid4()
    await _seed_connector(tenant_id=tenant)
    async with get_sessionmaker()() as session:
        statements: list[Any] = []
        execute = session.execute

        async def _counting_execute(stmt: Any, *args: Any, **kwargs: Any) -> Any:
            statements.append(stmt)
            return await execute(stmt, *args, **kwargs)

        monkeypatch.setattr(session, "execute", _counting_execute)
        counts = await imported_counts(session, tenant_id=tenant)

    assert len(statements) == 1
    assert {g.group_key for g in counts.groups} == {"done", "new_op", "open"}
    assert [c.ungrouped_imported_op_count for c in counts.connectors] == [1]


@pytest.mark.asyncio
async def test_a_caller_sees_its_own_tenant_and_the_install_only(client: TestClient) -> None:
    tenant = uuid.uuid4()
    other_tenant = uuid.uuid4()
    await _seed_connector(tenant_id=None, impl_id="builtin-rest")
    await _seed_connector(tenant_id=tenant)
    await _seed_connector(tenant_id=other_tenant, impl_id="foreign-rest")

    response = _get(client, tenant_id=tenant)

    assert response.status_code == 200, response.text
    body = response.json()
    assert {(row["connector_id"], row["scope"]) for row in body["items"]} == {
        ("builtin-rest-1.0", "builtin"),
        (_CONNECTOR_ID, "tenant"),
    }
    assert {(row["connector_id"], row["scope"]) for row in body["connectors"]} == {
        ("builtin-rest-1.0", "builtin"),
        (_CONNECTOR_ID, "tenant"),
    }


@pytest.mark.asyncio
async def test_a_reader_is_refused(client: TestClient) -> None:
    tenant = uuid.uuid4()
    await _seed_connector(tenant_id=tenant)

    response = _get(client, tenant_id=tenant, role="read_only")

    assert response.status_code == 403, response.text


@pytest.mark.asyncio
async def test_a_group_with_only_typed_operations_is_not_listed(client: TestClient) -> None:
    tenant = uuid.uuid4()
    typed = _group("typed", tenant_id=tenant, confirmed=False)
    async with get_sessionmaker()() as session:
        session.add(typed)
        await session.flush()
        session.add(_op(typed.id, "typed-1", tenant_id=tenant, source_kind="typed", facts=False))
        await session.commit()

    response = _get(client, tenant_id=tenant)

    assert response.status_code == 200, response.text
    assert response.json() == {"items": [], "connectors": []}


@pytest.mark.asyncio
async def test_an_old_copy_under_a_former_product_name_is_told_apart(
    client: TestClient,
) -> None:
    tenant = uuid.uuid4()
    await _seed_connector(tenant_id=tenant)
    old = _group("open", confirmed=False, tenant_id=tenant)
    old.product = "formerexample"
    async with get_sessionmaker()() as session:
        session.add(old)
        await session.flush()
        row = _op(old.id, "old-1", facts=False, tenant_id=tenant)
        row.product = "formerexample"
        session.add(row)
        await session.commit()

    response = _get(client, tenant_id=tenant, params={"unconfirmed": "true"})

    assert response.status_code == 200, response.text
    open_rows = [
        (row["connector_id"], row["scope"], row["product"])
        for row in response.json()["items"]
        if row["group_key"] == "open"
    ]
    assert sorted(open_rows) == [
        (_CONNECTOR_ID, "tenant", "example"),
        (_CONNECTOR_ID, "tenant", "formerexample"),
    ]


def test_a_database_error_gives_a_clean_error_not_a_broken_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _fail(*_args: Any, **_kwargs: Any) -> Any:
        raise OperationalError("SELECT", {}, Exception("the database is gone"))

    monkeypatch.setattr("meho_backplane.api.v1.connectors_imported_groups.imported_counts", _fail)
    app = FastAPI()
    app.add_middleware(RequestContextMiddleware)
    app.include_router(imported_groups_router)
    failing = TestClient(app, raise_server_exceptions=False)

    response = _get(failing, tenant_id=uuid.uuid4())

    assert response.status_code == 500
    assert "items" not in response.text
    assert "the database is gone" not in response.text
