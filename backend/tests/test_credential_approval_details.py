# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests for allowlisted approval details on credential-class operations (#7878)."""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from sqlalchemy import select

from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import ApprovalRequest, AuditLog, EndpointDescriptor
from meho_backplane.operations import dispatch, reset_dispatcher_caches
from meho_backplane.operations._preview import (
    PREVIEW_REASON_CREDENTIAL_REDACTED,
    PREVIEW_REASON_CREDENTIAL_USE_REDACTED,
    PreviewContext,
    build_proposed_effect,
    describe_preview_provenance,
    proposed_effect_for_agent,
)
from meho_backplane.operations.approval_detail import (
    APPROVAL_DETAIL_MARKER,
    extract_approval_details,
    validate_approval_detail_inputs,
)
from tests.mcp_test_fixtures import required_settings_env  # noqa: F401

pytestmark = pytest.mark.usefixtures("required_settings_env")

_TENANT_A = uuid.UUID("00000000-0000-0000-0000-00000000787a")
_TENANT_B = uuid.UUID("00000000-0000-0000-0000-00000000787b")
_CANARY_RAW = "madeUpOpaqueSecretValue_7878_X9q"
_CANARY_BEARER = (
    "Bearer " + "eyJhbGciOiJIUzI1NiJ9." + "eyJzdWIiOiJ0ZXN0In0." + "madeUpSig7878"
)  # gitleaks:allow -- synthetic JWT


@pytest.fixture(autouse=True)
def _clean_caches() -> Iterator[None]:
    reset_dispatcher_caches()
    yield
    reset_dispatcher_caches()


def _op(tenant_id: uuid.UUID, sub: str = "op-1") -> Operator:
    return Operator(
        sub=sub,
        tenant_id=tenant_id,
        tenant_role=TenantRole.OPERATOR,
        principal_kind=PrincipalKind.USER,
        raw_jwt="test-jwt",
    )


async def _fake_cred_handler(target: Any, params: dict[str, Any]) -> dict[str, Any]:
    return {"ok": True}


# ---------------------------------------------------------------------------
# 1. Registration-time schema validation (fail fast on unsafe marks)
# ---------------------------------------------------------------------------


def test_validate_accepts_scalar_scalar_list_and_nested_object_properties() -> None:
    schema = {
        "type": "object",
        "properties": {
            "username": {"type": "string", APPROVAL_DETAIL_MARKER: True},
            "roles": {
                "type": "array",
                "items": {"type": "string"},
                APPROVAL_DETAIL_MARKER: True,
            },
            "scope": {
                "type": "object",
                "properties": {
                    "realm": {"type": "string", APPROVAL_DETAIL_MARKER: True},
                    "body": {"type": "string"},
                },
            },
            "entries": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string", APPROVAL_DETAIL_MARKER: True},
                        "payload": {"type": "string"},
                    },
                },
            },
            "password": {"type": "string"},
        },
    }
    marked = validate_approval_detail_inputs("demo.cred.write", schema)
    assert marked == frozenset({"username", "roles", "scope", "entries"})


@pytest.mark.parametrize(
    ("bad_schema", "match"),
    [
        # Non-bool value
        (
            {
                "type": "object",
                "properties": {"username": {"type": "string", APPROVAL_DETAIL_MARKER: "yes"}},
            },
            "must be true or false",
        ),
        # Outside properties (root)
        (
            {
                "type": "object",
                APPROVAL_DETAIL_MARKER: True,
                "properties": {"username": {"type": "string"}},
            },
            "outside properties",
        ),
        # Inside oneOf outside properties
        (
            {
                "type": "object",
                "properties": {"username": {"type": "string"}},
                "oneOf": [{"required": ["username"], APPROVAL_DETAIL_MARKER: True}],
            },
            "outside properties",
        ),
        # Secret-named input
        (
            {
                "type": "object",
                "properties": {"password": {"type": "string", APPROVAL_DETAIL_MARKER: True}},
            },
            "secret-named",
        ),
        # Secret-named nested input
        (
            {
                "type": "object",
                "properties": {
                    "auth": {
                        "type": "object",
                        "properties": {
                            "api_token": {"type": "string", APPROVAL_DETAIL_MARKER: True}
                        },
                    }
                },
            },
            "secret-named",
        ),
        # SNMP community input
        (
            {
                "type": "object",
                "properties": {
                    "snmp_host": {"type": "string"},
                    "community": {"type": "string", APPROVAL_DETAIL_MARKER: True},
                },
            },
            "secret-named",
        ),
        # Object container itself marked
        (
            {
                "type": "object",
                "properties": {"data": {"type": "object", APPROVAL_DETAIL_MARKER: True}},
            },
            "object input",
        ),
        # Array of objects marked on the array itself
        (
            {
                "type": "object",
                "properties": {
                    "items": {
                        "type": "array",
                        "items": {"type": "object", "properties": {"k": {"type": "string"}}},
                        APPROVAL_DETAIL_MARKER: True,
                    }
                },
            },
            "object-list input",
        ),
    ],
)
def test_validate_rejects_unsafe_or_malformed_approval_detail_marks(
    bad_schema: dict[str, Any], match: str
) -> None:
    with pytest.raises(ValueError, match=match):
        validate_approval_detail_inputs("demo.cred.write", bad_schema)


# ---------------------------------------------------------------------------
# 2. Extraction fail-closed & call-time preview / approval card / audit tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("op_class", ["credential_write", "credential_use", "credential_read"])
async def test_marked_credential_op_shows_only_allowlisted_details_and_hides_unmarked_secrets(
    op_class: str,
) -> None:
    """Allowlisted non-secret fields show on approval card & agent preview; unmarked never leak."""
    op_id = f"demo.{op_class}.op"
    schema = {
        "type": "object",
        "properties": {
            "realm": {"type": "string", APPROVAL_DETAIL_MARKER: True},
            "username": {"type": "string", APPROVAL_DETAIL_MARKER: True},
            "note": {"type": "string", APPROVAL_DETAIL_MARKER: True},
            "scope": {
                "type": "object",
                "properties": {
                    "env": {"type": "string", APPROVAL_DETAIL_MARKER: True},
                    "raw_blob": {"type": "string"},
                },
            },
            # Non-secret-named payload holding an opaque secret value
            "body": {"type": "string"},
            "password": {"type": "string"},
        },
        "additionalProperties": False,
    }
    async with get_sessionmaker()() as session:
        session.add(
            EndpointDescriptor(
                id=uuid.uuid4(),
                tenant_id=None,
                product="demo7878",
                version="1.x",
                impl_id="demo7878",
                op_id=op_id,
                description="Credential op with allowlisted approval details",
                parameter_schema=schema,
                response_schema={"type": "object"},
                safety_level="dangerous",
                requires_approval=True,
                source_kind="typed",
                op_class=op_class,
                handler_ref=f"{__name__}._fake_cred_handler",
                is_enabled=True,
            )
        )
        await session.commit()

    params = {
        "realm": "corp",
        "username": "alice",
        # Secret accidentally typed into an allowlisted field must still be scrubbed
        "note": f"rotate {_CANARY_BEARER} for alice",
        "scope": {"env": "staging", "raw_blob": _CANARY_RAW},
        "body": _CANARY_RAW,
        "password": _CANARY_RAW,
    }

    # Test across two tenants + verify cross-tenant isolation on parked request reads
    parked_ids: dict[uuid.UUID, uuid.UUID] = {}
    for tid, sub in ((_TENANT_A, "op-a"), (_TENANT_B, "op-b")):
        parked = await dispatch(
            operator=_op(tid, sub=sub),
            connector_id="demo7878-1.x",
            op_id=op_id,
            target=None,
            params=params,
        )
        assert parked.status == "awaiting_approval", (parked.status, parked.error)
        req_id = uuid.UUID(str(parked.extras["approval_request_id"]))
        parked_ids[tid] = req_id

        async with get_sessionmaker()() as session:
            req = await session.get(ApprovalRequest, req_id)
            assert req is not None
            assert req.tenant_id == tid
            audits = (
                (await session.execute(select(AuditLog).where(AuditLog.tenant_id == tid)))
                .scalars()
                .all()
            )

        effect = req.proposed_effect
        assert effect["preview_populated"] is True
        assert "preview_reason" not in effect
        echo = effect["params_echo"]
        assert echo["realm"] == "corp"
        assert echo["username"] == "alice"
        assert echo["scope"] == {"env": "staging"}
        assert "body" not in echo
        assert "password" not in echo
        assert "raw_blob" not in echo["scope"]

        # Zero secret leakage across stored proposed_effect, agent preview, and audit log
        agent_view = proposed_effect_for_agent(
            op_id, effect, params=params, connector_id="demo7878-1.x", tenant=str(tid)
        )
        assert agent_view is not None
        assert agent_view["params_echo"]["realm"] == "corp"
        for blob in (effect, agent_view, [r.payload for r in audits]):
            dumped = json.dumps(blob, default=str)
            assert _CANARY_RAW not in dumped
            assert "madeUpSig7878" not in dumped

    # Tenant B cannot read Tenant A's parked approval request
    from meho_backplane.operations.approval_queue import ApprovalNotFoundError, get_request

    async with get_sessionmaker()() as session:
        with pytest.raises(ApprovalNotFoundError):
            await get_request(session, tenant_id=_TENANT_B, request_id=parked_ids[_TENANT_A])

    # Agent preview_operation path (build_proposed_effect with agent_preview=True)
    async with get_sessionmaker()() as session:
        desc = (
            await session.execute(
                select(EndpointDescriptor).where(EndpointDescriptor.op_id == op_id)
            )
        ).scalar_one()
    agent_built = await build_proposed_effect(
        PreviewContext(
            descriptor=desc,
            connector_instance=None,
            operator=_op(_TENANT_A),
            target=None,
            params=params,
            connector_id="demo7878-1.x",
            agent_preview=True,
        )
    )
    assert agent_built is not None
    assert agent_built["params_echo"]["realm"] == "corp"
    assert "body" not in agent_built["params_echo"]
    assert _CANARY_RAW not in json.dumps(agent_built)
    assert "madeUpSig7878" not in json.dumps(agent_built)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("op_class", "expected_reason"),
    [
        ("credential_write", PREVIEW_REASON_CREDENTIAL_REDACTED),
        ("credential_use", PREVIEW_REASON_CREDENTIAL_USE_REDACTED),
    ],
)
async def test_unmarked_credential_op_stays_suppressed_and_broken_schema_fails_closed(
    op_class: str, expected_reason: str
) -> None:
    """Unmarked credential ops keep redacted provenance; broken stored marks fail closed."""
    unmarked = EndpointDescriptor(
        id=uuid.uuid4(),
        tenant_id=None,
        product="demo7878",
        version="1.x",
        impl_id="demo7878",
        op_id=f"demo.{op_class}.unmarked",
        description="Unmarked credential op",
        parameter_schema={
            "type": "object",
            "properties": {"username": {"type": "string"}, "body": {"type": "string"}},
        },
        response_schema={"type": "object"},
        safety_level="dangerous",
        requires_approval=True,
        source_kind="typed",
        op_class=op_class,
        handler_ref=f"{__name__}._fake_cred_handler",
        is_enabled=True,
    )
    preview = await build_proposed_effect(
        PreviewContext(
            descriptor=unmarked,
            connector_instance=None,
            operator=_op(_TENANT_A),
            target=None,
            params={"username": "alice", "body": _CANARY_RAW},
            connector_id="demo7878-1.x",
        )
    )
    assert preview is None
    populated, reason = describe_preview_provenance(
        preview, op_id=unmarked.op_id, stored_op_class=op_class
    )
    assert populated is False
    assert reason == expected_reason

    # Tampered/broken stored schema (marking password or non-bool) fails closed to {}
    broken = EndpointDescriptor(
        id=uuid.uuid4(),
        tenant_id=None,
        product="demo7878",
        version="1.x",
        impl_id="demo7878",
        op_id=f"demo.{op_class}.broken",
        description="Broken schema mark",
        parameter_schema={
            "type": "object",
            "properties": {
                "username": {"type": "string", APPROVAL_DETAIL_MARKER: True},
                "password": {"type": "string", APPROVAL_DETAIL_MARKER: True},
            },
        },
        response_schema={"type": "object"},
        safety_level="dangerous",
        requires_approval=True,
        source_kind="typed",
        op_class=op_class,
        handler_ref=f"{__name__}._fake_cred_handler",
        is_enabled=True,
    )
    assert extract_approval_details(broken, {"username": "alice", "password": _CANARY_RAW}) == {}

    # Runtime type mismatch (dict passed for marked scalar input) is omitted fail-closed
    valid_desc = EndpointDescriptor(
        id=uuid.uuid4(),
        tenant_id=None,
        product="demo7878",
        version="1.x",
        impl_id="demo7878",
        op_id=f"demo.{op_class}.mismatch",
        description="Scalar mark",
        parameter_schema={
            "type": "object",
            "properties": {"username": {"type": "string", APPROVAL_DETAIL_MARKER: True}},
        },
        response_schema={"type": "object"},
        safety_level="dangerous",
        requires_approval=True,
        source_kind="typed",
        op_class=op_class,
        handler_ref=f"{__name__}._fake_cred_handler",
        is_enabled=True,
    )
    assert extract_approval_details(valid_desc, {"username": {"secret": _CANARY_RAW}}) == {}


async def test_allowlisted_value_preserves_secret_pair_context_before_extraction() -> None:
    """Allowlisting 'value' without 'name' still redacts secret pairs (top-level & nested)."""
    op_id = "demo.credential_write.kv_pair"
    schema = {
        "type": "object",
        "properties": {
            "name": {"type": "string"},
            "value": {"type": "string", APPROVAL_DETAIL_MARKER: True},
            "entry": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "value": {"type": "string", APPROVAL_DETAIL_MARKER: True},
                },
            },
            "items": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "value": {"type": "string", APPROVAL_DETAIL_MARKER: True},
                    },
                },
            },
        },
    }
    desc = EndpointDescriptor(
        id=uuid.uuid4(),
        tenant_id=None,
        product="demo7878",
        version="1.x",
        impl_id="demo7878",
        op_id=op_id,
        description="Key-value pair credential write",
        parameter_schema=schema,
        response_schema={"type": "object"},
        safety_level="dangerous",
        requires_approval=True,
        source_kind="typed",
        op_class="credential_write",
        handler_ref=f"{__name__}._fake_cred_handler",
        is_enabled=True,
    )
    top_secret = "madeUpOpaqueTopValue7878"
    nested_secret = "madeUpOpaqueNestedValue7878"
    list_secret = "madeUpOpaqueListValue7878"
    params = {
        "name": "PASSWORD",
        "value": top_secret,
        "entry": {"name": "API_TOKEN", "value": nested_secret},
        "items": [
            {"name": "client_secret", "value": list_secret},
            {"name": "region", "value": "eu-central-1"},
        ],
    }

    for agent_preview in (False, True):
        built = await build_proposed_effect(
            PreviewContext(
                descriptor=desc,
                connector_instance=None,
                operator=_op(_TENANT_A),
                connector_id="demo7878-1.x",
                target=None,
                params=params,
                agent_preview=agent_preview,
            )
        )
        assert built is not None
        dumped = json.dumps(built, default=str)
        assert top_secret not in dumped
        assert nested_secret not in dumped
        assert list_secret not in dumped
        # Non-secret item value still shows cleanly, and unmarked 'name'/'key' stay omitted.
        echo = built["params_echo"]
        assert "name" not in echo
        assert "name" not in echo["entry"]
        assert echo["items"][1] == {"value": "eu-central-1"}


async def test_list_entries_preserve_positions_and_malformed_rows_fail_closed() -> None:
    """Object-list extraction never silently drops unmarked or malformed rows."""
    desc = EndpointDescriptor(
        id=uuid.uuid4(),
        tenant_id=None,
        product="demo7878",
        version="1.x",
        impl_id="demo7878",
        op_id="demo.credential_write.list_rows",
        description="List rows credential write",
        parameter_schema={
            "type": "object",
            "properties": {
                "entries": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string", APPROVAL_DETAIL_MARKER: True},
                            "payload": {"type": "string"},
                        },
                    },
                },
                "tags": {
                    "type": "array",
                    "items": {"type": "string", APPROVAL_DETAIL_MARKER: True},
                },
            },
        },
        response_schema={"type": "object"},
        safety_level="dangerous",
        requires_approval=True,
        source_kind="typed",
        op_class="credential_write",
        handler_ref=f"{__name__}._fake_cred_handler",
        is_enabled=True,
    )

    # 1. Valid two-entry list where the second row has only unmarked fields preserves
    #    exact row count and positions without leaking opaque payloads.
    mixed = await build_proposed_effect(
        PreviewContext(
            descriptor=desc,
            connector_instance=None,
            operator=_op(_TENANT_A),
            connector_id="demo7878-1.x",
            target=None,
            params={
                "entries": [
                    {"name": "alice", "payload": "madeUpOpaqueRowA"},
                    {"payload": "madeUpOpaqueRowB"},
                ]
            },
        )
    )
    assert mixed is not None
    assert mixed["params_echo"] == {"entries": [{"name": "alice"}, {}]}
    assert "madeUpOpaqueRowA" not in json.dumps(mixed)
    assert "madeUpOpaqueRowB" not in json.dumps(mixed)

    # 2. All-unmarked object list fails closed to unavailable preview (never [{}]).
    only_unmarked = await build_proposed_effect(
        PreviewContext(
            descriptor=desc,
            connector_instance=None,
            operator=_op(_TENANT_A),
            connector_id="demo7878-1.x",
            target=None,
            params={"entries": [{"payload": "madeUpOpaqueRowA"}, {"payload": "madeUpOpaqueRowB"}]},
        )
    )
    assert only_unmarked is None
    assert describe_preview_provenance(
        only_unmarked, op_id=desc.op_id, stored_op_class="credential_write"
    ) == (False, "credential_write_redacted")

    # 3. Malformed rows (non-mapping element, wrong-typed marked field, or malformed
    #    scalar-list element) fail closed to unavailable preview instead of dropping rows.
    for bad_params in (
        {"entries": [{"name": "alice"}, "not-a-dict"]},
        {"entries": [{"name": "alice"}, {"name": {"nested": "unexpected"}}]},
        {"tags": ["ok", {"nested": "unexpected"}]},
    ):
        built = await build_proposed_effect(
            PreviewContext(
                descriptor=desc,
                connector_instance=None,
                operator=_op(_TENANT_A),
                connector_id="demo7878-1.x",
                target=None,
                params=bad_params,
            )
        )
        assert built is None, f"expected fail-closed None for {bad_params!r}, got {built!r}"
        assert describe_preview_provenance(
            built, op_id=desc.op_id, stored_op_class="credential_write"
        ) == (False, "credential_write_redacted")
