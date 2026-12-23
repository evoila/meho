# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""End-to-end tests for target safe-character rules, --unsafe-names, and approval cards."""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import func, select

from meho_backplane.api.v1.health import _unsafe_target_names_count
from meho_backplane.auth.jwt import clear_jwks_cache
from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.connectors.targets.card_view import (
    targets_update_card_as_read,
)
from meho_backplane.connectors.targets.ops import (
    TARGETS_REGISTER_OP_ID,
    TARGETS_REGISTRY_CONNECTOR_ID,
    register_targets_registry_operations,
)
from meho_backplane.connectors.targets.update import (
    TARGETS_UPDATE_OP_ID,
    register_targets_update_operation,
)
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import ApprovalRequest, Tenant
from meho_backplane.db.models import Target as TargetORM
from meho_backplane.main import app
from meho_backplane.operations import dispatch, reset_dispatcher_caches
from meho_backplane.operations.platform_admin_card import card_for_reader
from meho_backplane.settings import get_settings
from meho_backplane.targets.field_rules import (
    UNSAFE_CARD_VALUE_WARNING,
    check_target_name,
    check_target_secret_ref,
    is_safe_secret_ref,
    is_safe_target_name,
    target_has_unsafe_names,
)
from meho_backplane.targets.resolver import resolve_target
from meho_backplane.targets.schemas import TargetCreate, TargetUpdate
from meho_backplane.ui.templating import get_templates

from ._oidc_jwt_helpers import AUDIENCE as _AUDIENCE
from ._oidc_jwt_helpers import ISSUER as _ISSUER

_UNSAFE_INPUTS = (
    "bad name",
    "bad'quote",
    "bad;id",
    "bad$(whoami)",
    "-leading-dash",
    "bad\nline",
    "bad\x1b[2K",
)

_TENANT_A = uuid.UUID("00000000-0000-0000-0000-00000000aa01")
_TENANT_B = uuid.UUID("00000000-0000-0000-0000-00000000bb02")


@pytest.fixture(autouse=True)
def _settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", _ISSUER)
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", _AUDIENCE)
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    clear_jwks_cache()
    reset_dispatcher_caches()
    yield
    get_settings.cache_clear()
    clear_jwks_cache()
    reset_dispatcher_caches()


@pytest_asyncio.fixture
async def _registered(_settings_env: None) -> AsyncIterator[None]:
    embedding = AsyncMock()
    embedding.encode_one.return_value = [0.1] * 384
    embedding.encode.return_value = [[0.1] * 384]
    embedding.dimension = 384
    await register_targets_registry_operations(embedding_service=embedding)
    await register_targets_update_operation(embedding_service=embedding)
    yield


def _op(
    *,
    tenant_id: uuid.UUID = _TENANT_A,
    role: TenantRole = TenantRole.TENANT_ADMIN,
    kind: PrincipalKind = PrincipalKind.USER,
    platform_admin: bool = False,
    sub: str = "person-1",
) -> Operator:
    return Operator(
        sub=sub,
        email=f"{sub}@example.test",
        roles=frozenset({role.value}),
        raw_jwt="stub-jwt",
        tenant_id=tenant_id,
        tenant_role=role,
        principal_kind=kind,
        platform_admin=platform_admin,
        client_id=sub if kind is PrincipalKind.AGENT else None,
        auth_time=int(datetime.now(UTC).timestamp()),
    )


async def _seed_tenants() -> None:
    now = datetime.now(UTC)
    async with get_sessionmaker()() as s, s.begin():
        for tid, slug in ((_TENANT_A, "tenant-a"), (_TENANT_B, "tenant-b")):
            if await s.get(Tenant, tid) is None:
                s.add(
                    Tenant(
                        id=tid,
                        slug=slug,
                        name=slug,
                        created_at=now,
                    )
                )


async def _insert_raw_target(
    *,
    tenant_id: uuid.UUID,
    name: str,
    aliases: list[str] | None = None,
    secret_ref: str | None = None,
    product: str = "ssh",
    host: str = "10.0.0.10",
) -> TargetORM:
    now = datetime.now(UTC)
    row = TargetORM(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        name=name,
        aliases=aliases or [],
        product=product,
        host=host,
        secret_ref=secret_ref,
        auth_model="shared_service_account",
        vpn_required=False,
        verify_tls=True,
        extras={},
        created_at=now,
        updated_at=now,
    )
    async with get_sessionmaker()() as s, s.begin():
        s.add(row)
    return row


def test_field_rules_accept_safe_and_refuse_unsafe() -> None:
    for good_name in ("prod-01", "db_main.eu", "A1"):
        assert is_safe_target_name(good_name)
        assert check_target_name(good_name, "name") == good_name

    for good_ref in (
        "tenants/00000000-0000-0000-0000-00000000aa01/prod-01",
        "tenants/00000000-0000-0000-0000-00000000aa01/prod-01#password",
        "vault:tenants/00000000-0000-0000-0000-00000000aa01/prod-01#password",
        "gsm:my-gcp-project/vcf-logs/versions/latest#password",
    ):
        assert is_safe_secret_ref(good_ref)
        assert check_target_secret_ref(good_ref) == good_ref

    for bad in (*_UNSAFE_INPUTS, ".", "..", "a/b", "a:b", "café"):
        assert not is_safe_target_name(bad)
        with pytest.raises(Exception, match="name"):
            check_target_name(bad, "name")

    for bad_ref in (
        *_UNSAFE_INPUTS,
        "tenants/t/../other",
        "tenants/./t",
        "tenants//t",
        "tenants/t/",
        "tenants/t/sec#-field",
        "tenants/t/sec#..",
        "tenants/t/sec#",
        "gsm:my-proj/sec#bad;field",
        "gsm:-bad/sec",
        "gsm:my-proj/../sec#password",
        "vault:",
    ):
        assert not is_safe_secret_ref(bad_ref)
        with pytest.raises(Exception, match="secret_ref"):
            check_target_secret_ref(bad_ref)


@pytest.mark.parametrize("bad", _UNSAFE_INPUTS)
def test_target_create_and_update_models_refuse_unsafe_name_alias_and_secret_ref(bad: str) -> None:
    with pytest.raises(ValidationError, match="name"):
        TargetCreate(name=bad, product="ssh", host="ssh.example.com")

    with pytest.raises(ValidationError, match="aliases"):
        TargetCreate(name="good-name", aliases=[bad], product="ssh", host="ssh.example.com")

    with pytest.raises(ValidationError, match="secret_ref"):
        TargetCreate(
            name="good-name",
            product="ssh",
            host="ssh.example.com",
            secret_ref=bad if bad.startswith("-") else f"tenants/tid/{bad}",
        )

    with pytest.raises(ValidationError, match="aliases"):
        TargetUpdate(aliases=[bad])

    with pytest.raises(ValidationError, match="secret_ref"):
        TargetUpdate(secret_ref=bad if bad.startswith("-") else f"tenants/tid/{bad}")


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", _UNSAFE_INPUTS)
async def test_targets_register_and_update_refuse_before_approval(
    bad: str,
    _registered: None,
) -> None:
    await _seed_tenants()
    existing = await _insert_raw_target(tenant_id=_TENANT_A, name="existing-good")
    admin = _op(tenant_id=_TENANT_A, role=TenantRole.TENANT_ADMIN)

    for bad_params in (
        {"name": bad, "product": "ssh", "host": "ssh.example.com"},
        {"name": "good-one", "aliases": [bad], "product": "ssh", "host": "ssh.example.com"},
        {
            "name": "good-two",
            "product": "ssh",
            "host": "ssh.example.com",
            "secret_ref": bad if bad.startswith("-") else f"tenants/{_TENANT_A}/{bad}",
        },
    ):
        res = await dispatch(
            operator=admin,
            connector_id=TARGETS_REGISTRY_CONNECTOR_ID,
            op_id=TARGETS_REGISTER_OP_ID,
            target=None,
            params=bad_params,
        )
        assert res.status == "error"
        assert res.error is not None

    for bad_upd in (
        {"target_id": str(existing.id), "aliases": [bad]},
        {
            "target_id": str(existing.id),
            "secret_ref": bad if bad.startswith("-") else f"tenants/{_TENANT_A}/{bad}",
        },
    ):
        res = await dispatch(
            operator=admin,
            connector_id=TARGETS_REGISTRY_CONNECTOR_ID,
            op_id=TARGETS_UPDATE_OP_ID,
            target=None,
            params=bad_upd,
        )
        assert res.status == "error"
        assert res.error is not None

    async with get_sessionmaker()() as s:
        pending_count = await s.scalar(select(func.count(ApprovalRequest.id)))
    assert pending_count == 0


@pytest.mark.asyncio
async def test_legacy_unsafe_target_resolves_lists_and_counts_for_admins() -> None:
    await _seed_tenants()
    await _insert_raw_target(tenant_id=_TENANT_A, name="safe-a", secret_ref="tenants/a/safe-a")
    legacy = await _insert_raw_target(
        tenant_id=_TENANT_A, name="legacy;bad", secret_ref="tenants/a/legacy;bad"
    )
    legacy_alias = await _insert_raw_target(
        tenant_id=_TENANT_A, name="safe-with-bad-alias", aliases=["bad alias"]
    )
    await _insert_raw_target(
        tenant_id=_TENANT_B, name="other-tenant;bad", secret_ref="tenants/b/other;bad"
    )

    # Legacy row still resolves by name.
    from meho_backplane.targets.caller_view import caller_view

    admin = _op(tenant_id=_TENANT_A, role=TenantRole.TENANT_ADMIN)
    with caller_view(admin):
        async with get_sessionmaker()() as s:
            resolved = await resolve_target(s, _TENANT_A, "legacy;bad")
    assert resolved.id == legacy.id
    assert target_has_unsafe_names(legacy.name, legacy.aliases, legacy.secret_ref)
    assert target_has_unsafe_names(legacy_alias.name, legacy_alias.aliases, legacy_alias.secret_ref)

    # Health count: visible to tenant_admin & platform_admin, hidden from plain operator.
    assert await _unsafe_target_names_count(admin) == 2
    assert (
        await _unsafe_target_names_count(
            _op(tenant_id=_TENANT_A, role=TenantRole.OPERATOR, platform_admin=True)
        )
        == 2
    )
    plain_op = _op(tenant_id=_TENANT_A, role=TenantRole.OPERATOR)
    assert await _unsafe_target_names_count(plain_op) is None

    # REST GET /api/v1/targets?unsafe_names=true returns only caller's tenant unsafe targets.
    from meho_backplane.api.v1.targets import _require_operator

    app.dependency_overrides[_require_operator.dependency] = lambda: admin
    try:
        client = TestClient(app)
        page1 = client.get("/api/v1/targets", params={"unsafe_names": "true", "limit": 1})
        assert page1.status_code == 200
        body1 = page1.json()
        assert [item["name"] for item in body1["items"]] == ["legacy;bad"]
        assert body1["next_cursor"] == "legacy;bad"

        page2 = client.get(
            "/api/v1/targets",
            params={"unsafe_names": "true", "limit": 1, "cursor": body1["next_cursor"]},
        )
        assert page2.status_code == 200
        body2 = page2.json()
        assert [item["name"] for item in body2["items"]] == ["safe-with-bad-alias"]
        assert body2["next_cursor"] is None
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_approval_card_quotes_values_and_warns_only_for_unsafe_across_views() -> None:
    safe_register_effect = {
        "op_id": TARGETS_REGISTER_OP_ID,
        "preview": {
            "action": TARGETS_REGISTER_OP_ID,
            "target": {
                "name": "safe-db",
                "aliases": ["db-primary"],
                "secret_ref": "tenants/tid/safe-db",
                "background_secret_ref": "tenants/tid/bg/safe-db",
            },
        },
    }
    safe_view = card_for_reader(
        TARGETS_REGISTER_OP_ID, safe_register_effect, reader=_op(), whole=True
    )
    assert safe_view["preview"]["quoted_values"] == {
        "name": "'safe-db'",
        "aliases": ["'db-primary'"],
        "secret_ref": "'tenants/tid/safe-db'",
        "background_secret_ref": "'tenants/tid/bg/safe-db'",
    }
    assert "target_warnings" not in safe_view

    unsafe_register_effect = {
        "op_id": TARGETS_REGISTER_OP_ID,
        "params_echo": {
            "name": "db;id\n\x1b[2K",
            "aliases": ["ok-alias", "$(whoami)"],
            "secret_ref": "tenants/tid/bad ref",
            "background_secret_ref": "tenants/tid/bad bg",
        },
        "preview": {
            "action": TARGETS_REGISTER_OP_ID,
            "target": {
                "name": "db;id\n\x1b[2K",
                "aliases": ["ok-alias", "$(whoami)"],
                "secret_ref": "tenants/tid/bad ref",
                "background_secret_ref": "tenants/tid/bad bg",
            },
        },
    }
    # Human Console/REST view (whole=True) quotes name, aliases, and both secret refs.
    human_view = card_for_reader(
        TARGETS_REGISTER_OP_ID, unsafe_register_effect, reader=_op(), whole=True
    )
    qv = human_view["preview"]["quoted_values"]
    assert qv["name"] == "'db;id\\n\\x1b[2K'"
    assert qv["aliases"] == ["'ok-alias'", "'$(whoami)'"]
    assert qv["secret_ref"] == "'tenants/tid/bad ref'"
    assert qv["background_secret_ref"] == "'tenants/tid/bad bg'"
    warnings = human_view["target_warnings"]
    assert len(warnings) == 4
    assert all(UNSAFE_CARD_VALUE_WARNING in w for w in warnings)
    assert "\x1b" not in str(qv)
    assert "\n" not in qv["name"]

    # Restricted MCP/agent view (whole=False) NEVER exposes secret_ref or background_secret_ref
    # anywhere in the projected card (params_echo, preview.target, quoted_values, target_warnings).
    agent_reader = _op(kind=PrincipalKind.AGENT, role=TenantRole.OPERATOR, sub="agent-1")
    agent_view = card_for_reader(
        TARGETS_REGISTER_OP_ID, unsafe_register_effect, reader=agent_reader, whole=False
    )
    agent_qv = agent_view["preview"]["quoted_values"]
    assert agent_qv["name"] == "'db;id\\n\\x1b[2K'"
    assert agent_qv["aliases"] == ["'ok-alias'", "'$(whoami)'"]
    assert "secret_ref" not in agent_qv
    assert "background_secret_ref" not in agent_qv
    assert "secret_ref" not in agent_view["params_echo"]
    assert "background_secret_ref" not in agent_view["params_echo"]
    assert "secret_ref" not in agent_view["preview"]["target"]
    assert "background_secret_ref" not in agent_view["preview"]["target"]
    agent_warnings = agent_view["target_warnings"]
    assert len(agent_warnings) == 2
    assert all(
        "secret_ref" not in w and "bad ref" not in w and "bad bg" not in w for w in agent_warnings
    )
    agent_serialized = json.dumps(agent_view)
    assert "tenants/tid/bad ref" not in agent_serialized
    assert "tenants/tid/bad bg" not in agent_serialized
    # Stored effect dict must not be mutated.
    assert unsafe_register_effect["params_echo"]["background_secret_ref"] == "tenants/tid/bad bg"
    assert (
        unsafe_register_effect["preview"]["target"]["background_secret_ref"] == "tenants/tid/bad bg"
    )
    # Human view still displays both fields in full.
    assert human_view["params_echo"]["background_secret_ref"] == "tenants/tid/bad bg"
    assert human_view["preview"]["target"]["background_secret_ref"] == "tenants/tid/bad bg"

    # targets.update view: whole=True includes both secret refs (including stored from values);
    # whole=False omits both from params_echo, preview.target, preview.changes, quoted_values,
    # and target_warnings.
    stored_old_main = "tenants/tid/stored-old-main"
    stored_old_bg = "tenants/tid/stored-old-bg"
    unsafe_update_effect = {
        "op_id": TARGETS_UPDATE_OP_ID,
        "params_echo": {
            "aliases": ["bad;alias"],
            "secret_ref": "-bad-ref",
            "background_secret_ref": "-bad-bg",
        },
        "preview": {
            "action": TARGETS_UPDATE_OP_ID,
            "target": {"id": str(uuid.uuid4()), "name": "legacy;name", "host": "10.0.0.1"},
            "changes": {
                "aliases": {"from": [], "to": ["bad;alias"]},
                "secret_ref": {"from": stored_old_main, "to": "-bad-ref"},
                "background_secret_ref": {"from": stored_old_bg, "to": "-bad-bg"},
            },
        },
    }
    upd_human = targets_update_card_as_read(unsafe_update_effect, whole=True)
    assert upd_human["preview"]["quoted_values"]["name"] == "'legacy;name'"
    assert upd_human["preview"]["quoted_values"]["aliases"] == ["'bad;alias'"]
    assert upd_human["preview"]["quoted_values"]["secret_ref"] == "'-bad-ref'"
    assert upd_human["preview"]["quoted_values"]["background_secret_ref"] == "'-bad-bg'"
    assert upd_human["preview"]["changes"]["secret_ref"] == {
        "from": stored_old_main,
        "to": "-bad-ref",
    }
    assert upd_human["preview"]["changes"]["background_secret_ref"] == {
        "from": stored_old_bg,
        "to": "-bad-bg",
    }
    assert len(upd_human["target_warnings"]) == 4
    assert all(UNSAFE_CARD_VALUE_WARNING in w for w in upd_human["target_warnings"])

    upd_restricted = targets_update_card_as_read(unsafe_update_effect, whole=False)
    assert "secret_ref" not in upd_restricted["preview"]["quoted_values"]
    assert "background_secret_ref" not in upd_restricted["preview"]["quoted_values"]
    assert "secret_ref" not in upd_restricted["params_echo"]
    assert "background_secret_ref" not in upd_restricted["params_echo"]
    assert "secret_ref" not in upd_restricted["preview"]["changes"]
    assert "background_secret_ref" not in upd_restricted["preview"]["changes"]
    assert "aliases" in upd_restricted["preview"]["changes"]
    assert len(upd_restricted["target_warnings"]) == 2
    assert all(
        "secret_ref" not in w and "-bad-ref" not in w and "-bad-bg" not in w
        for w in upd_restricted["target_warnings"]
    )
    upd_serialized = json.dumps(upd_restricted)
    for leaked in (stored_old_main, stored_old_bg, "-bad-ref", "-bad-bg"):
        assert leaked not in upd_serialized
    assert unsafe_update_effect["preview"]["changes"]["background_secret_ref"] == {
        "from": stored_old_bg,
        "to": "-bad-bg",
    }

    # Console view projection + modal template render quoted values and warning cleanly.
    from meho_backplane.operations.approval_context import ReviewerContext
    from meho_backplane.ui.routes.approvals.render import (
        RESULT_STATE_PILL,
        STATUS_PILL_CLASS,
        project_request_to_view,
    )

    now = datetime.now(UTC)
    row = ApprovalRequest(
        id=uuid.uuid4(),
        tenant_id=_TENANT_A,
        principal_sub="agent:demo",
        connector_id=TARGETS_REGISTRY_CONNECTOR_ID,
        op_id=TARGETS_REGISTER_OP_ID,
        status="pending",
        params_hash="abc",
        proposed_effect=unsafe_register_effect,
        created_at=now,
        expires_at=now + timedelta(minutes=10),
    )
    req_view = project_request_to_view(row, None, None, reader=_op())
    assert req_view["proposed_effect"]["preview"]["quoted_values"]["name"] == "'db;id\\n\\x1b[2K'"
    assert len(req_view["proposed_effect"]["target_warnings"]) == 4

    tpl = get_templates().get_template("approvals/_modal.html")
    rendered = tpl.render(
        request=req_view,
        topology_impact=None,
        reviewer_context=ReviewerContext(
            target_name=None,
            target_product=None,
            target_version=None,
            subject=None,
            parent_composite_op_id=None,
            work_ref=None,
            run_id=None,
            blast_radius=None,
            summary=None,
        ),
        approve_right=SimpleNamespace(may_approve=False, reason=None, detail="", message=""),
        approve_blocked=True,
        approve_cannot_run=None,
        own_request=False,
        self_approval_blocked=False,
        self_approval_error=None,
        fresh_sign_in_error=None,
        approve_needs_sign_in=False,
        sign_in_url=None,
        approve_with_touch=False,
        inline_touch=False,
        card_hash="",
        touch_required=False,
        operator_sub="person-1",
        status_pill_class=STATUS_PILL_CLASS,
        result_state_pill=RESULT_STATE_PILL,
        csrf_token="tok",
        error_status=None,
        error_message=None,
        error_hint=None,
        reason="",
    )
    assert "Target values (quoted)" in rendered
    assert "&#39;db;id\\n\\x1b[2K&#39;" in rendered or "'db;id\\n\\x1b[2K'" in rendered
    assert UNSAFE_CARD_VALUE_WARNING in rendered


@pytest.mark.asyncio
async def test_unsafe_names_pagination_across_batches_and_agent_secret_ref_hiding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``?unsafe_names=true`` scans past full safe batches and hides ``secret_ref`` from agents."""
    await _seed_tenants()
    # 6 safe rows interleaved with 3 unsafe rows (1 has only an unsafe secret_ref).
    for idx in range(1, 7):
        await _insert_raw_target(
            tenant_id=_TENANT_A,
            name=f"a-safe-{idx:02d}",
            secret_ref=f"tenants/a/safe-{idx:02d}",
        )
    await _insert_raw_target(
        tenant_id=_TENANT_A,
        name="a-safe-02;bad",
        secret_ref="tenants/a/ok-ref",
    )
    await _insert_raw_target(
        tenant_id=_TENANT_A,
        name="a-safe-05-badref",
        secret_ref="tenants/a/bad ref",
    )
    await _insert_raw_target(
        tenant_id=_TENANT_A,
        name="z-unsafe;end",
        secret_ref="tenants/a/ok-end",
    )

    from meho_backplane.api.v1 import targets as targets_api

    monkeypatch.setattr(targets_api, "_UNSAFE_NAMES_SCAN_BATCH_SIZE", 2)

    admin = _op(tenant_id=_TENANT_A, role=TenantRole.TENANT_ADMIN)
    agent = _op(
        tenant_id=_TENANT_A,
        role=TenantRole.OPERATOR,
        kind=PrincipalKind.AGENT,
        sub="agent-scanner",
    )

    app.dependency_overrides[targets_api._require_operator.dependency] = lambda: admin
    try:
        client = TestClient(app)
        seen: list[str] = []
        cursor: str | None = None
        while True:
            params: dict[str, str | int] = {"unsafe_names": "true", "limit": 2}
            if cursor is not None:
                params["cursor"] = cursor
            resp = client.get("/api/v1/targets", params=params)
            assert resp.status_code == 200
            body = resp.json()
            seen.extend(item["name"] for item in body["items"])
            cursor = body["next_cursor"]
            if cursor is None:
                break
        assert seen == ["a-safe-02;bad", "a-safe-05-badref", "z-unsafe;end"]

        # Agent caller must NOT see the target whose only unsafe field is its hidden secret_ref.
        app.dependency_overrides[targets_api._require_operator.dependency] = lambda: agent
        agent_resp = client.get("/api/v1/targets", params={"unsafe_names": "true", "limit": 10})
        assert agent_resp.status_code == 200
        agent_body = agent_resp.json()
        assert [item["name"] for item in agent_body["items"]] == ["a-safe-02;bad", "z-unsafe;end"]
        assert all(item["secret_ref"] is None for item in agent_body["items"])
        assert agent_body["next_cursor"] is None
    finally:
        app.dependency_overrides.clear()


def test_strip_restricted_preview_envelope_removes_secret_refs_without_mutating() -> None:
    """Direct restricted preview filter strips secret refs from body and proposed_effect."""
    from meho_backplane.connectors.targets.card_view import strip_restricted_preview_envelope

    stored_main = "tenants/t1/stored-main"
    stored_bg = "tenants/t1/stored-bg"
    proposed_main = "tenants/t1/proposed-main"
    proposed_bg = "tenants/t1/proposed-bg"
    envelope = {
        "status": "ok",
        "op_id": TARGETS_UPDATE_OP_ID,
        "preview_hash": "abc123",
        "redacted_body": {
            "target_id": str(uuid.uuid4()),
            "secret_ref": proposed_main,
            "background_secret_ref": proposed_bg,
            "notes": "after",
        },
        "proposed_effect": {
            "op_class": "write",
            "params_echo": {
                "secret_ref": proposed_main,
                "background_secret_ref": proposed_bg,
                "notes": "after",
            },
            "preview": {
                "action": TARGETS_UPDATE_OP_ID,
                "target": {"id": str(uuid.uuid4()), "name": "box-01", "host": "10.0.0.1"},
                "changes": {
                    "secret_ref": {"from": stored_main, "to": proposed_main},
                    "background_secret_ref": {"from": stored_bg, "to": proposed_bg},
                    "notes": {"from": "before", "to": "after"},
                },
            },
        },
    }

    cleaned = strip_restricted_preview_envelope(envelope)
    assert cleaned["preview_hash"] == "abc123"
    assert cleaned["redacted_body"] == {
        "target_id": envelope["redacted_body"]["target_id"],
        "notes": "after",
    }
    assert cleaned["proposed_effect"]["params_echo"] == {"notes": "after"}
    assert cleaned["proposed_effect"]["preview"]["changes"] == {
        "notes": {"from": "before", "to": "after"}
    }
    serialized = json.dumps(cleaned)
    for leaked in (stored_main, stored_bg, proposed_main, proposed_bg):
        assert leaked not in serialized
    # Original envelope is not mutated.
    assert envelope["redacted_body"]["background_secret_ref"] == proposed_bg
    assert envelope["proposed_effect"]["preview"]["changes"]["background_secret_ref"] == {
        "from": stored_bg,
        "to": proposed_bg,
    }
