# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A ``null`` for each field of a target change gets a clear answer, never 500.

A field whose column may be empty clears the stored value (200). A field
whose column must have a value is refused with 422 that names the field,
and nothing is stored. The published schema says the same: ``null`` is in
the type of a field only when ``null`` clears it.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any

import pytest
import respx
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import inspect, select

from meho_backplane.api.v1.targets import router as targets_router
from meho_backplane.audit import AuditMiddleware
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import ApprovalRequest
from meho_backplane.db.models import Target as TargetORM
from meho_backplane.middleware import RequestContextMiddleware
from meho_backplane.targets.schemas import TargetCreate, TargetUpdate

from ._oidc_jwt_helpers import make_rsa_keypair, mock_discovery_and_jwks, public_jwks
from ._rest_write_helpers import run_writes_at_once
from ._targets_helpers import (
    _admin_token,
    _empty_connector_registry,  # noqa: F401
    _insert_target,
    _isolated_jwks_cache,  # noqa: F401
    _settings_env,  # noqa: F401
)

_KEY = make_rsa_keypair("kid-A")
_NAME = "null-target"

# The answer to ``{field: null}`` on PATCH, for every field of TargetUpdate.
_PATCH_ANSWER: dict[str, int] = {
    "aliases": 422,
    "auth_model": 422,
    "background_secret_ref": 200,
    "extras": 422,
    "extras_changes": 422,
    "flight_recorder_capture": 200,
    "fqdn": 200,
    "host": 422,
    "notes": 200,
    "port": 200,
    "preferred_impl_id": 200,
    "product": 422,
    "secret_field_map": 200,
    "secret_ref": 200,
    "tls_ca_pin": 200,
    "tls_server_name": 200,
    "verify_tls": 422,
    "version": 200,
    "vpn_required": 422,
}
_REFUSED = sorted(f for f, code in _PATCH_ANSWER.items() if code == 422)
_CLEARED = sorted(f for f, code in _PATCH_ANSWER.items() if code == 200)

# The fields that refuse ``null`` when a target is made. The others may be empty.
_CREATE_REFUSED = {
    "aliases",
    "auth_model",
    "extras",
    "host",
    "product",
    "secret_field_map",
    "verify_tls",
    "vpn_required",
}

# A stored target where every field that may be empty holds a value.
_STORED: dict[str, Any] = {
    "host": "example.com",
    "aliases": ["null-alias"],
    "version": "1.0",
    "port": 443,
    "fqdn": "box.example.com",
    "secret_ref": "tenants/a/null-target",
    "background_secret_ref": "tenants/a/null-target-background",
    "tls_ca_pin": "stored-pem",
    "tls_server_name": "box.example.com",
    "secret_field_map": {"username": "user"},
    "extras": {"site": "a"},
    "notes": "keep me",
    "preferred_impl_id": "ssh-impl",
    "flight_recorder_capture": True,
}


def _app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(AuditMiddleware)
    app.add_middleware(RequestContextMiddleware)
    app.include_router(targets_router)
    return app


@pytest.fixture
def console() -> Iterator[TestClient]:
    yield TestClient(run_writes_at_once(_app()), raise_server_exceptions=False)


def _send(client: TestClient, method: str, path: str, body: dict[str, Any]) -> Any:
    headers = {"Authorization": f"Bearer {_admin_token(_KEY)}"}
    with respx.mock as mock_router:
        mock_discovery_and_jwks(mock_router, public_jwks(_KEY))
        return client.request(method, path, json=body, headers=headers)


def _fields_refused(response: Any) -> list[str]:
    """The field each mistake is about. ``product`` is refused later, in one record."""
    detail = response.json()["detail"]
    if isinstance(detail, dict):
        assert detail["kind"] == "invalid_null"
        return [detail["field"]]
    assert all(entry["loc"][0] == "body" and len(entry["loc"]) == 2 for entry in detail)
    return [entry["loc"][1] for entry in detail]


async def _stored_row(target_id: uuid.UUID) -> dict[str, Any]:
    async with get_sessionmaker()() as session:
        row = await session.get(TargetORM, target_id)
        assert row is not None
        return {c.key: getattr(row, c.key) for c in inspect(TargetORM).column_attrs}


def test_the_table_names_every_field_of_the_update_schema() -> None:
    assert set(_PATCH_ANSWER) == set(TargetUpdate.model_fields)


@pytest.mark.parametrize("field", _REFUSED)
async def test_null_for_a_field_that_must_have_a_value_is_refused_and_changes_nothing(
    console: TestClient, field: str
) -> None:
    row = await _insert_target(name=_NAME, **_STORED)
    before = await _stored_row(row.id)

    response = _send(console, "PATCH", f"/api/v1/targets/{_NAME}", {field: None})

    assert response.status_code == 422, response.text
    assert _fields_refused(response) == [field]
    assert await _stored_row(row.id) == before


@pytest.mark.parametrize("field", _CLEARED)
async def test_null_for_a_field_that_may_be_empty_clears_it(
    console: TestClient, field: str
) -> None:
    row = await _insert_target(name=_NAME, **_STORED)
    before = await _stored_row(row.id)

    response = _send(console, "PATCH", f"/api/v1/targets/{_NAME}", {field: None})

    assert response.status_code == 200, response.text
    after = await _stored_row(row.id)
    assert before[field] is not None
    assert after[field] is None


@pytest.mark.parametrize("field", ["aliases", "auth_model", "host", "verify_tls", "vpn_required"])
async def test_a_token_call_with_null_is_refused_before_it_waits(field: str) -> None:
    row = await _insert_target(name=_NAME, **_STORED)
    before = await _stored_row(row.id)
    client = TestClient(_app(), raise_server_exceptions=False)

    response = _send(client, "PATCH", f"/api/v1/targets/{_NAME}", {field: None})

    assert response.status_code == 422, response.text
    [error] = response.json()["detail"]
    assert error["loc"] == ["body", field]
    assert f"{field} may not be null: leave the field out" in error["msg"]
    assert await _stored_row(row.id) == before
    async with get_sessionmaker()() as session:
        assert (await session.execute(select(ApprovalRequest))).first() is None


@pytest.mark.parametrize("field", sorted(TargetUpdate.model_fields))
def test_the_update_schema_allows_null_only_where_null_clears(field: str) -> None:
    schema = TargetUpdate.model_json_schema()["properties"][field]
    allows_null = {"type": "null"} in schema.get("anyOf", [])

    assert allows_null is (_PATCH_ANSWER[field] == 200)


@pytest.mark.parametrize("field", sorted(set(TargetCreate.model_fields) - {"name"}))
async def test_null_on_create_is_refused_only_for_a_field_that_must_have_a_value(
    console: TestClient, field: str
) -> None:
    body = {"name": "new-target", "product": "ssh", "host": "example.com", field: None}

    response = _send(console, "POST", "/api/v1/targets", body)

    async with get_sessionmaker()() as session:
        made = (await session.execute(select(TargetORM.name))).scalars().all()
    if field in _CREATE_REFUSED:
        assert response.status_code == 422, response.text
        assert _fields_refused(response) == [field]
        assert made == []
    else:
        assert response.status_code == 201, response.text
        assert response.json()[field] is None
        assert made == ["new-target"]
