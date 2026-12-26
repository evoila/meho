# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Making a new target and changing one: who waits, and what a cover runs.

* **A wait** -- an agent with a grant that allows ``targets.register``, and
  a person with a token: each call waits, makes one approval request and
  writes no target. After a person approves, the target exists with the
  values the approval card showed.
* **A cover** -- ``targets.register`` declares all nine facts and is
  ``dangerous``. For a service login, a standing grant on it, or a run
  approval that lists it, runs the call at once and stores the target.
* **The approval card** of ``targets.register`` shows the name, product,
  host, ``fqdn``, port, the login reference (``secret_ref``, the default one
  when the call leaves it out) and every ``extras`` key and value; a value
  under a secret-like name is hidden.
* **``extras``** -- a ``targets.update`` call that changes only ``extras``
  waits too, also under a standing grant (``targets.update`` is
  ``destructive``), and its card shows the current and the new ``extras`` with
  secret-like values hidden.
* **Guard** -- every operation of the target registry that makes or changes
  a target needs approval.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import select

from meho_backplane.auth.jwt import clear_jwks_cache
from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.connectors.targets.ops import (
    TARGETS_REGISTER_OP_ID,
    TARGETS_REGISTRY_CONNECTOR_ID,
    register_targets_registry_operations,
)
from meho_backplane.connectors.targets.update import (
    TARGETS_UPDATE_OP_ID,
    register_targets_update_operation,
)
from meho_backplane.connectors.vault.tenant_paths import tenant_secret_ref
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import (
    AgentPermission,
    ApprovalRequest,
    EndpointDescriptor,
    RunApproval,
    ServicePrincipalGrant,
    Tenant,
)
from meho_backplane.db.models import Target as TargetORM
from meho_backplane.operations import dispatch, reset_dispatcher_caches
from meho_backplane.operations._audit import work_ref_var
from meho_backplane.operations.approval_queue import (
    approve_request,
    resume_dispatch_after_approval,
)
from meho_backplane.settings import get_settings

from ._oidc_jwt_helpers import AUDIENCE as _AUDIENCE
from ._oidc_jwt_helpers import DEFAULT_TENANT_ID
from ._oidc_jwt_helpers import ISSUER as _ISSUER
from ._targets_helpers import _insert_target

_TENANT_ID = uuid.UUID(DEFAULT_TENANT_ID)
_SERVICE_SUB = "svc:onboarding"
_AGENT_SUB = "agent:onboarder"
_RUN = "run-onboarding"
_SECRET = "made-up-value-1"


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


@pytest_asyncio.fixture(autouse=True)
async def _registered(_settings_env: None) -> AsyncIterator[None]:
    embedding = AsyncMock()
    embedding.encode_one.return_value = [0.1] * 384
    embedding.encode.return_value = [[0.1] * 384]
    embedding.dimension = 384
    await register_targets_registry_operations(embedding_service=embedding)
    await register_targets_update_operation(embedding_service=embedding)
    async with get_sessionmaker()() as session, session.begin():
        session.add(Tenant(id=_TENANT_ID, slug="tenant-a", name="Tenant A"))
    yield


def _operator(
    sub: str,
    *,
    kind: PrincipalKind = PrincipalKind.USER,
    role: TenantRole = TenantRole.TENANT_ADMIN,
    web_session: bool = False,
) -> Operator:
    return Operator(
        sub=sub,
        name=None,
        email=None,
        raw_jwt="fixture-jwt-not-real",
        tenant_id=_TENANT_ID,
        tenant_role=role,
        principal_kind=kind,
        web_session=web_session,
    )


def _service() -> Operator:
    return _operator(_SERVICE_SUB, kind=PrincipalKind.SERVICE)


def _agent() -> Operator:
    return _operator(_AGENT_SUB, kind=PrincipalKind.AGENT, role=TenantRole.OPERATOR)


async def _standing_grant(op_id: str) -> None:
    """A standing grant row, written straight to the table (as one made earlier)."""
    async with get_sessionmaker()() as session, session.begin():
        session.add(
            ServicePrincipalGrant(
                id=uuid.uuid4(),
                tenant_id=_TENANT_ID,
                principal_sub=_SERVICE_SUB,
                op_id=op_id,
                connector_id=TARGETS_REGISTRY_CONNECTOR_ID,
                target_id=None,
                reason="test: onboarding service",
                created_by_sub="admin-person",
                creator_role="Admin",
            )
        )


async def _run_approval() -> None:
    """A live run approval that lists ``targets.register``, straight to the table."""
    now = datetime.now(UTC)
    async with get_sessionmaker()() as session, session.begin():
        session.add(
            RunApproval(
                id=uuid.uuid4(),
                tenant_id=_TENANT_ID,
                principal_sub=_SERVICE_SUB,
                work_ref=_RUN,
                entries=[
                    {"connector_id": TARGETS_REGISTRY_CONNECTOR_ID, "op_id": TARGETS_REGISTER_OP_ID}
                ],
                reason="test: a run that registers targets",
                requested_at=now,
                expires_at=now + timedelta(hours=1),
                approved_at=now,
                approved_by_sub="admin-person",
                approver_role="Platform Admin",
                approver_relation="any_agent",
            )
        )


async def _agent_grant() -> None:
    """A grant that lets the agent run ``targets.register`` at once."""
    async with get_sessionmaker()() as session, session.begin():
        session.add(
            AgentPermission(
                tenant_id=_TENANT_ID,
                principal_sub=_AGENT_SUB,
                op_pattern=TARGETS_REGISTER_OP_ID,
                target_scope="*",
                verdict="auto-execute",
                created_by_sub="admin-person",
            )
        )


async def _requests() -> list[ApprovalRequest]:
    async with get_sessionmaker()() as session:
        return list((await session.execute(select(ApprovalRequest))).scalars())


async def _target(name: str) -> TargetORM | None:
    async with get_sessionmaker()() as session:
        return await session.scalar(select(TargetORM).where(TargetORM.name == name))


async def _approve_and_run(request_id: uuid.UUID) -> Any:
    approver = _operator("approver-person", web_session=True)
    async with get_sessionmaker()() as session:
        request = await approve_request(session, request_id, operator=approver)
        await session.commit()
    return await resume_dispatch_after_approval(operator=approver, request=request)


def _new_target(name: str, **extra: Any) -> dict[str, Any]:
    return {
        "name": name,
        "product": "vault",
        "host": f"{name}.example",
        "fqdn": f"{name}.example",
        "port": 8200,
        "extras": {"file_hosts": ["files.example"]},
        **extra,
    }


async def _register(operator: Operator, params: dict[str, Any]) -> Any:
    return await dispatch(
        operator=operator,
        connector_id=TARGETS_REGISTRY_CONNECTOR_ID,
        op_id=TARGETS_REGISTER_OP_ID,
        target=None,
        params=params,
    )


async def _service_with_grant() -> Any:
    await _standing_grant(TARGETS_REGISTER_OP_ID)
    return await _register(_service(), _new_target("svc-granted"))


async def _service_in_approved_run() -> Any:
    await _run_approval()
    token = work_ref_var.set(_RUN)
    try:
        return await _register(_service(), _new_target("svc-run"))
    finally:
        work_ref_var.reset(token)


async def _agent_with_grant() -> Any:
    await _agent_grant()
    return await _register(_agent(), _new_target("agent-granted"))


async def _person_with_token() -> Any:
    return await _register(_operator("person-token"), _new_target("person-token"))


@pytest.mark.parametrize(
    ("call", "name"),
    [
        (_agent_with_grant, "agent-granted"),
        (_person_with_token, "person-token"),
    ],
    ids=["agent-grant", "person-token"],
)
async def test_an_agent_grant_and_a_token_call_wait_and_the_approved_target_has_the_card_values(
    call: Any, name: str
) -> None:
    result = await call()

    assert result.status == "awaiting_approval", result
    (request,) = await _requests()
    assert request.op_id == TARGETS_REGISTER_OP_ID
    assert await _target(name) is None
    assert request.proposed_effect is not None
    card = request.proposed_effect["preview"]["target"]
    assert card == {**_new_target(name), "secret_ref": tenant_secret_ref(_TENANT_ID, name)}
    assert request.proposed_effect["preview"]["secret_ref_derived"] is True

    ran = await _approve_and_run(request.id)

    assert ran.status == "ok", ran
    row = await _target(name)
    assert row is not None
    stored = {
        key: getattr(row, key) for key in ("name", "product", "host", "fqdn", "port", "secret_ref")
    }
    assert stored == {key: card[key] for key in stored}
    assert row.extras == card["extras"]


@pytest.mark.parametrize(
    ("call", "name"),
    [
        (_service_with_grant, "svc-granted"),
        (_service_in_approved_run, "svc-run"),
    ],
    ids=["service-standing-grant", "service-run-approval"],
)
async def test_a_cover_runs_the_register_call_of_a_service_login(call: Any, name: str) -> None:
    """A standing grant or a run approval runs ``targets.register`` at once.

    The operation declares all nine facts and is ``dangerous``, so its level
    decides the cover.
    """
    result = await call()

    assert result.status == "ok", result
    assert await _requests() == []
    assert await _target(name) is not None


async def test_the_card_shows_a_given_secret_ref_as_sent() -> None:
    ref = tenant_secret_ref(_TENANT_ID, "shared-login")

    result = await _register(_operator("person-token"), _new_target("given-ref", secret_ref=ref))

    assert result.status == "awaiting_approval", result
    (request,) = await _requests()
    assert request.proposed_effect is not None
    assert request.proposed_effect["preview"]["target"]["secret_ref"] == ref
    assert request.proposed_effect["preview"]["secret_ref_derived"] is False


async def test_the_card_shows_the_background_login_path() -> None:
    """The approver sees the path the hourly topology refresh would use (#7447)."""
    ref = tenant_secret_ref(_TENANT_ID, "background-login")

    params = _new_target("background-ref", background_secret_ref=ref)
    result = await _register(_operator("person-token"), params)

    assert result.status == "awaiting_approval", result
    (request,) = await _requests()
    assert request.proposed_effect is not None
    assert request.proposed_effect["preview"]["target"]["background_secret_ref"] == ref


async def test_the_card_hides_a_secret_like_extras_value() -> None:
    params = _new_target(
        "with-secret", extras={"file_hosts": ["files.example"], "password": _SECRET}
    )

    result = await _register(_operator("person-token"), params)

    assert result.status == "awaiting_approval", result
    (request,) = await _requests()
    assert request.proposed_effect is not None
    card = request.proposed_effect["preview"]
    assert card["target"]["extras"]["file_hosts"] == ["files.example"]
    assert card["target"]["extras"]["password"] != _SECRET
    assert _SECRET not in str(request.proposed_effect)
    assert card["result_if_run"] == "created"


async def test_the_card_says_a_taken_name_fails() -> None:
    await _insert_target(tenant_id=_TENANT_ID, name="taken", host="taken.example")

    result = await _register(_operator("person-token"), _new_target("taken"))

    assert result.status == "awaiting_approval", result
    (request,) = await _requests()
    assert request.proposed_effect is not None
    assert request.proposed_effect["preview"]["result_if_run"] == "fails"


async def test_an_extras_only_change_waits_under_a_standing_grant() -> None:
    row = await _insert_target(
        tenant_id=_TENANT_ID,
        name="avi-01",
        host="avi-01.example",
        extras={"file_hosts": ["old.example"], "token": _SECRET},
    )
    await _standing_grant(TARGETS_UPDATE_OP_ID)
    new_extras = {"file_hosts": ["new.example"], "token": "made-up-value-2"}

    result = await dispatch(
        operator=_service(),
        connector_id=TARGETS_REGISTRY_CONNECTOR_ID,
        op_id=TARGETS_UPDATE_OP_ID,
        target=None,
        params={"target_id": str(row.id), "extras": new_extras},
    )

    assert result.status == "awaiting_approval", result
    (request,) = await _requests()
    stored = await _target("avi-01")
    assert stored is not None and stored.extras == row.extras
    assert request.proposed_effect is not None
    change = request.proposed_effect["preview"]["changes"]["extras"]
    assert change["from"]["file_hosts"] == ["old.example"]
    assert change["to"]["file_hosts"] == ["new.example"]
    assert _SECRET not in str(request.proposed_effect)
    assert "made-up-value-2" not in str(request.proposed_effect)


async def _target_writes() -> list[EndpointDescriptor]:
    async with get_sessionmaker()() as session:
        rows = (
            await session.execute(
                select(EndpointDescriptor).where(EndpointDescriptor.product == "targets")
            )
        ).scalars()
        return [row for row in rows if "write" in (row.tags or [])]


async def test_every_op_that_makes_or_changes_a_target_needs_approval() -> None:
    writes = await _target_writes()

    assert {TARGETS_REGISTER_OP_ID, TARGETS_UPDATE_OP_ID} <= {row.op_id for row in writes}
    for row in writes:
        # requires_approval keeps an agent grant from running the call at once.
        assert row.requires_approval is True, row.op_id


@pytest.mark.parametrize("preview_typed_writes", ["false", "true"])
async def test_rest_and_mcp_approval_views_hide_background_secret_ref_for_restricted_readers(
    monkeypatch: pytest.MonkeyPatch,
    preview_typed_writes: str,
) -> None:
    """REST agent and MCP approval responses omit background_secret_ref (and secret_ref).

    Covers both ``targets.register`` (including ``params_echo`` and ``preview.target``)
    and ``targets.update`` (including stored ``from`` and proposed ``to`` values in
    ``preview.changes``), while human REST views (``whole=True``) still show them.
    """
    from fastapi.testclient import TestClient

    from meho_backplane.main import app
    from meho_backplane.mcp.auth import verify_mcp_jwt_and_bind
    from meho_backplane.mcp.registry import MCP_ADMIN_SCOPE
    from meho_backplane.mcp.session_binding import issue_session_id
    from meho_backplane.middleware import verify_jwt_and_bind

    monkeypatch.setenv("PREVIEW_TYPED_WRITES", preview_typed_writes)
    get_settings.cache_clear()

    reg_main_ref = tenant_secret_ref(_TENANT_ID, "canary-reg-main")
    reg_bg_ref = tenant_secret_ref(_TENANT_ID, "canary-reg-bg")
    upd_old_main_ref = tenant_secret_ref(_TENANT_ID, "canary-upd-main-old")
    upd_new_main_ref = tenant_secret_ref(_TENANT_ID, "canary-upd-main-new")
    upd_old_bg_ref = tenant_secret_ref(_TENANT_ID, "canary-upd-bg-old")
    upd_new_bg_ref = tenant_secret_ref(_TENANT_ID, "canary-upd-bg-new")

    # 1. Park targets.register with explicit secret_ref and background_secret_ref.
    reg_res = await _register(
        _operator("person-token"),
        _new_target("bg-reg-target", secret_ref=reg_main_ref, background_secret_ref=reg_bg_ref),
    )
    assert reg_res.status == "awaiting_approval", reg_res
    reg_req_id = str(reg_res.extras["approval_request_id"])

    # 2. Seed an existing target with stored secret_ref + background_secret_ref and park update.
    existing = await _insert_target(
        tenant_id=_TENANT_ID,
        name="bg-upd-target",
        host="bg-upd.example",
        secret_ref=upd_old_main_ref,
        background_secret_ref=upd_old_bg_ref,
        notes="before",
    )
    upd_res = await dispatch(
        operator=_operator("person-token"),
        connector_id=TARGETS_REGISTRY_CONNECTOR_ID,
        op_id=TARGETS_UPDATE_OP_ID,
        target=None,
        params={
            "target_id": str(existing.id),
            "secret_ref": upd_new_main_ref,
            "background_secret_ref": upd_new_bg_ref,
            "notes": "after",
        },
    )
    assert upd_res.status == "awaiting_approval", upd_res
    upd_req_id = str(upd_res.extras["approval_request_id"])

    all_secret_refs = (
        reg_main_ref,
        reg_bg_ref,
        upd_old_main_ref,
        upd_new_main_ref,
        upd_old_bg_ref,
        upd_new_bg_ref,
    )

    human_reader = _operator(
        "human-admin", kind=PrincipalKind.USER, role=TenantRole.TENANT_ADMIN
    ).model_copy(update={"scopes": frozenset({MCP_ADMIN_SCOPE})})
    agent_reader = _operator(
        "agent-reader", kind=PrincipalKind.AGENT, role=TenantRole.OPERATOR
    ).model_copy(update={"scopes": frozenset({MCP_ADMIN_SCOPE})})

    def _set_reader(who: Operator) -> dict[str, str]:
        async def _verify() -> Operator:
            return who

        app.dependency_overrides[verify_jwt_and_bind] = _verify
        app.dependency_overrides[verify_mcp_jwt_and_bind] = _verify
        return {"Mcp-Session-Id": str(issue_session_id(who))}

    client = TestClient(app)
    try:
        # Human REST views (whole=True) still display both secret_ref and background_secret_ref.
        _set_reader(human_reader)
        h_reg = client.get(
            f"/api/v1/approvals/{reg_req_id}", headers={"Authorization": "Bearer stub"}
        )
        assert h_reg.status_code == 200, h_reg.text
        h_reg_preview = h_reg.json()["proposed_effect"]["preview"]
        assert h_reg_preview["target"]["secret_ref"] == reg_main_ref
        assert h_reg_preview["target"]["background_secret_ref"] == reg_bg_ref
        assert h_reg_preview["quoted_values"]["background_secret_ref"] == f"'{reg_bg_ref}'"

        h_upd = client.get(
            f"/api/v1/approvals/{upd_req_id}", headers={"Authorization": "Bearer stub"}
        )
        assert h_upd.status_code == 200, h_upd.text
        h_upd_preview = h_upd.json()["proposed_effect"]["preview"]
        assert h_upd_preview["changes"]["secret_ref"] == {
            "from": upd_old_main_ref,
            "to": upd_new_main_ref,
        }
        assert h_upd_preview["changes"]["background_secret_ref"] == {
            "from": upd_old_bg_ref,
            "to": upd_new_bg_ref,
        }
        assert h_upd_preview["quoted_values"]["background_secret_ref"] == f"'{upd_new_bg_ref}'"

        # Agent REST views (whole=False) must NOT leak any secret_ref or background_secret_ref.
        mcp_headers = _set_reader(agent_reader)
        a_reg = client.get(
            f"/api/v1/approvals/{reg_req_id}", headers={"Authorization": "Bearer stub"}
        )
        a_upd = client.get(
            f"/api/v1/approvals/{upd_req_id}", headers={"Authorization": "Bearer stub"}
        )
        a_list = client.get(
            "/api/v1/approvals",
            params={"status": "pending"},
            headers={"Authorization": "Bearer stub"},
        )
        assert (a_reg.status_code, a_upd.status_code, a_list.status_code) == (200, 200, 200)
        assert a_upd.json()["proposed_effect"]["preview"]["changes"] == {
            "notes": {"from": "before", "to": "after"}
        }
        for resp in (a_reg, a_upd, a_list):
            for leaked in all_secret_refs:
                assert leaked not in resp.text, (leaked, resp.text)

        # MCP approval responses (whole=False) must NOT leak either secret_ref path.
        for tool_name, arguments in (
            ("meho_approvals_get", {"approval_request_id": reg_req_id}),
            ("meho_approvals_get", {"approval_request_id": upd_req_id}),
            ("meho_approvals_list", {"status": "pending"}),
        ):
            mcp_resp = client.post(
                "/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": tool_name, "arguments": arguments},
                },
                headers=mcp_headers,
            )
            assert mcp_resp.status_code == 200, mcp_resp.text
            body = mcp_resp.json()
            assert "error" not in body, body
            assert not body["result"].get("isError"), body
            if tool_name == "meho_approvals_get":
                assert arguments["approval_request_id"] in mcp_resp.text
            else:
                assert reg_req_id in mcp_resp.text
                assert upd_req_id in mcp_resp.text
            for leaked in all_secret_refs:
                assert leaked not in mcp_resp.text, (tool_name, leaked, mcp_resp.text)

        # Stored DB rows stay intact for the human approval view and execution.
        stored_by_id = {str(r.id): r for r in await _requests()}
        assert stored_by_id[reg_req_id].proposed_effect is not None
        assert (
            stored_by_id[reg_req_id].proposed_effect["preview"]["target"]["background_secret_ref"]
            == reg_bg_ref
        )
        assert stored_by_id[upd_req_id].proposed_effect is not None
        assert stored_by_id[upd_req_id].proposed_effect["preview"]["changes"][
            "background_secret_ref"
        ] == {"from": upd_old_bg_ref, "to": upd_new_bg_ref}
    finally:
        app.dependency_overrides.pop(verify_jwt_and_bind, None)
        app.dependency_overrides.pop(verify_mcp_jwt_and_bind, None)
        get_settings.cache_clear()


async def test_direct_rest_and_mcp_previews_hide_background_secret_ref_for_restricted_callers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Direct REST/MCP ``preview_operation`` with ``PREVIEW_TYPED_WRITES=true`` hides secret refs.

    Covers:
    * ``targets.update`` on a target with stored ``secret_ref`` and
      ``background_secret_ref`` — both when clearing (probing stored ``from``)
      and when proposing new paths (stored ``from`` and proposed ``to``).
    * ``targets.register`` — both with explicit paths and with derived
      ``secret_ref``.
    * Agent REST previews, hosted-run REST previews, and MCP previews (for both
      agent and human MCP tokens) never expose any secret-ref path, while human
      admin REST previews still show them.
    * Cross-tenant ``targets.update`` preview never leaks another tenant's target.
    """
    from fastapi.testclient import TestClient

    from meho_backplane.agent.invoke import current_agent_run_id_var
    from meho_backplane.main import app
    from meho_backplane.mcp.auth import verify_mcp_jwt_and_bind
    from meho_backplane.mcp.registry import MCP_ADMIN_SCOPE
    from meho_backplane.mcp.session_binding import issue_session_id
    from meho_backplane.middleware import verify_jwt_and_bind

    monkeypatch.setenv("PREVIEW_TYPED_WRITES", "true")
    get_settings.cache_clear()

    upd_old_main_ref = tenant_secret_ref(_TENANT_ID, "preview-upd-main-old")
    upd_new_main_ref = tenant_secret_ref(_TENANT_ID, "preview-upd-main-new")
    upd_old_bg_ref = tenant_secret_ref(_TENANT_ID, "preview-upd-bg-old")
    upd_new_bg_ref = tenant_secret_ref(_TENANT_ID, "preview-upd-bg-new")
    reg_main_ref = tenant_secret_ref(_TENANT_ID, "preview-reg-main")
    reg_bg_ref = tenant_secret_ref(_TENANT_ID, "preview-reg-bg")
    reg_derived_ref = tenant_secret_ref(_TENANT_ID, "preview-reg-derived")
    other_tenant_id = uuid.uuid4()
    other_tenant_bg_ref = tenant_secret_ref(other_tenant_id, "preview-other-tenant-bg")

    existing = await _insert_target(
        tenant_id=_TENANT_ID,
        name="preview-bg-upd-target",
        host="preview-bg-upd.example",
        secret_ref=upd_old_main_ref,
        background_secret_ref=upd_old_bg_ref,
        notes="before",
    )
    other_target = await _insert_target(
        tenant_id=other_tenant_id,
        name="preview-other-tenant-target",
        host="preview-other.example",
        secret_ref=tenant_secret_ref(other_tenant_id, "preview-other-main"),
        background_secret_ref=other_tenant_bg_ref,
    )

    all_secret_refs = (
        upd_old_main_ref,
        upd_new_main_ref,
        upd_old_bg_ref,
        upd_new_bg_ref,
        reg_main_ref,
        reg_bg_ref,
        reg_derived_ref,
        other_tenant_bg_ref,
    )

    human_admin = _operator(
        "human-preview-admin", kind=PrincipalKind.USER, role=TenantRole.TENANT_ADMIN
    ).model_copy(update={"scopes": frozenset({MCP_ADMIN_SCOPE})})
    agent_caller = _operator(
        "agent-preview", kind=PrincipalKind.AGENT, role=TenantRole.OPERATOR
    ).model_copy(update={"scopes": frozenset({MCP_ADMIN_SCOPE})})

    def _set_caller(who: Operator) -> dict[str, str]:
        async def _verify() -> Operator:
            return who

        app.dependency_overrides[verify_jwt_and_bind] = _verify
        app.dependency_overrides[verify_mcp_jwt_and_bind] = _verify
        return {"Mcp-Session-Id": str(issue_session_id(who))}

    upd_clear_payload = {
        "connector_id": TARGETS_REGISTRY_CONNECTOR_ID,
        "op_id": TARGETS_UPDATE_OP_ID,
        "params": {
            "target_id": str(existing.id),
            "secret_ref": None,
            "background_secret_ref": None,
            "notes": "after",
        },
    }
    upd_replace_payload = {
        "connector_id": TARGETS_REGISTRY_CONNECTOR_ID,
        "op_id": TARGETS_UPDATE_OP_ID,
        "params": {
            "target_id": str(existing.id),
            "secret_ref": upd_new_main_ref,
            "background_secret_ref": upd_new_bg_ref,
            "notes": "after",
        },
    }
    reg_explicit_payload = {
        "connector_id": TARGETS_REGISTRY_CONNECTOR_ID,
        "op_id": TARGETS_REGISTER_OP_ID,
        "params": _new_target(
            "preview-reg-explicit",
            secret_ref=reg_main_ref,
            background_secret_ref=reg_bg_ref,
        ),
    }
    reg_derived_payload = {
        "connector_id": TARGETS_REGISTRY_CONNECTOR_ID,
        "op_id": TARGETS_REGISTER_OP_ID,
        "params": _new_target("preview-reg-derived"),
    }
    cross_tenant_payload = {
        "connector_id": TARGETS_REGISTRY_CONNECTOR_ID,
        "op_id": TARGETS_UPDATE_OP_ID,
        "params": {
            "target_id": str(other_target.id),
            "background_secret_ref": None,
        },
    }

    client = TestClient(app)
    try:
        # 1. Human admin REST preview still shows stored from / proposed to / derived paths.
        human_mcp_headers = _set_caller(human_admin)
        h_upd = client.post(
            "/api/v1/operations/preview",
            json=upd_replace_payload,
            headers={"Authorization": "Bearer stub"},
        )
        assert h_upd.status_code == 200, h_upd.text
        h_upd_body = h_upd.json()
        assert h_upd_body["status"] == "ok", h_upd_body
        h_changes = h_upd_body["proposed_effect"]["preview"]["changes"]
        assert h_changes["secret_ref"] == {"from": upd_old_main_ref, "to": upd_new_main_ref}
        assert h_changes["background_secret_ref"] == {
            "from": upd_old_bg_ref,
            "to": upd_new_bg_ref,
        }
        assert h_changes["notes"] == {"from": "before", "to": "after"}

        h_reg = client.post(
            "/api/v1/operations/preview",
            json=reg_explicit_payload,
            headers={"Authorization": "Bearer stub"},
        )
        assert h_reg.status_code == 200, h_reg.text
        h_reg_target = h_reg.json()["proposed_effect"]["preview"]["target"]
        assert h_reg_target["secret_ref"] == reg_main_ref
        assert h_reg_target["background_secret_ref"] == reg_bg_ref

        h_reg_derived = client.post(
            "/api/v1/operations/preview",
            json=reg_derived_payload,
            headers={"Authorization": "Bearer stub"},
        )
        assert h_reg_derived.status_code == 200, h_reg_derived.text
        assert h_reg_derived.json()["proposed_effect"]["preview"]["target"]["secret_ref"] == (
            reg_derived_ref
        )

        # 2. Hosted agent run (human admin token inside active run) REST preview hides all paths.
        run_tok = current_agent_run_id_var.set(uuid.uuid4())
        try:
            hosted_upd = client.post(
                "/api/v1/operations/preview",
                json=upd_clear_payload,
                headers={"Authorization": "Bearer stub"},
            )
            assert hosted_upd.status_code == 200, hosted_upd.text
            assert hosted_upd.json()["status"] == "ok", hosted_upd.json()
            assert hosted_upd.json()["proposed_effect"]["preview"]["changes"] == {
                "notes": {"from": "before", "to": "after"}
            }
            for leaked in all_secret_refs:
                assert leaked not in hosted_upd.text, (leaked, hosted_upd.text)
        finally:
            current_agent_run_id_var.reset(run_tok)

        # 3. MCP preview_operation hides all paths even for a human admin token.
        for payload in (
            upd_clear_payload,
            upd_replace_payload,
            reg_explicit_payload,
            reg_derived_payload,
        ):
            mcp_human = client.post(
                "/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "preview_operation", "arguments": payload},
                },
                headers=human_mcp_headers,
            )
            assert mcp_human.status_code == 200, mcp_human.text
            body = mcp_human.json()
            assert "error" not in body, body
            assert not body["result"].get("isError"), body
            for leaked in all_secret_refs:
                assert leaked not in mcp_human.text, (payload["op_id"], leaked, mcp_human.text)

        # 4. Agent REST preview_operation hides all paths across update, register, and cross-tenant.
        agent_mcp_headers = _set_caller(agent_caller)
        for payload in (
            upd_clear_payload,
            upd_replace_payload,
            reg_explicit_payload,
            reg_derived_payload,
            cross_tenant_payload,
        ):
            resp = client.post(
                "/api/v1/operations/preview",
                json=payload,
                headers={"Authorization": "Bearer stub"},
            )
            assert resp.status_code == 200, resp.text
            data = resp.json()
            assert data["status"] == "ok", data
            assert "secret_ref" not in (data.get("redacted_body") or {})
            assert "background_secret_ref" not in (data.get("redacted_body") or {})
            if payload is upd_clear_payload or payload is upd_replace_payload:
                assert data["proposed_effect"]["preview"]["changes"] == {
                    "notes": {"from": "before", "to": "after"}
                }
            elif payload is reg_derived_payload:
                assert data["proposed_effect"]["preview"]["secret_ref_derived"] is True
                assert "secret_ref" not in data["proposed_effect"]["preview"]["target"]
            elif payload is reg_explicit_payload:
                assert "secret_ref" not in data["proposed_effect"]["preview"]["target"]
                assert "background_secret_ref" not in data["proposed_effect"]["preview"]["target"]
            elif payload is cross_tenant_payload:
                assert data["proposed_effect"]["preview"]["result_if_run"] == "fails"
            for leaked in all_secret_refs:
                assert leaked not in resp.text, (payload["op_id"], leaked, resp.text)

        # 5. Agent MCP preview_operation hides all paths (stored from, proposed to, derived).
        for payload in (
            upd_clear_payload,
            upd_replace_payload,
            reg_explicit_payload,
            reg_derived_payload,
        ):
            mcp_agent = client.post(
                "/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "preview_operation", "arguments": payload},
                },
                headers=agent_mcp_headers,
            )
            assert mcp_agent.status_code == 200, mcp_agent.text
            body = mcp_agent.json()
            assert "error" not in body, body
            assert not body["result"].get("isError"), body
            for leaked in all_secret_refs:
                assert leaked not in mcp_agent.text, (payload["op_id"], leaked, mcp_agent.text)
    finally:
        app.dependency_overrides.pop(verify_jwt_and_bind, None)
        app.dependency_overrides.pop(verify_mcp_jwt_and_bind, None)
        get_settings.cache_clear()
