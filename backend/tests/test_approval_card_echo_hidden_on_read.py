# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Each reader of an approval card sees the params echo with secrets hidden.

* **A card stored under an older rule** -- the REST get, the MCP tool
  ``meho_approvals_get`` and the console read the ``params_echo`` of the
  card, and the one inside its ``preview``, after the secret rule of
  today. A number under ``password`` is hidden. The stored row is not
  changed.
* **A call whose params go to the one-time store** -- the row keeps no
  params, so the card keeps a copy with each secret value hidden. The
  caller's card of ``targets.register`` (its builder switch is off) shows a
  ``params_echo`` with the target name, the product and the hidden mark,
  and no secret value.
* **The copy on the card** gets both hide passes of the echo: secret
  names and secret-shaped text. A credential write keeps no copy. No
  reader gets the copy, also not a person in the console.
* **The approved run** uses the params from the one-time store, not the
  hidden copy.
* **Every spelling of a known secret name** hides a number the same way.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import select

from meho_backplane.api.v1.approvals import get_approval_request
from meho_backplane.auth.jwt import clear_jwks_cache
from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.connectors.targets.ops import (
    TARGETS_REGISTER_OP_ID,
    TARGETS_REGISTRY_CONNECTOR_ID,
    register_targets_registry_operations,
)
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AgentPermission, ApprovalRequest, Tenant
from meho_backplane.db.models import Target as TargetORM
from meho_backplane.mcp.tools.approvals import _get_handler
from meho_backplane.op_classes import _DECLARED, declare_op_classes
from meho_backplane.operations import dispatch, reset_dispatcher_caches
from meho_backplane.operations._preview import (
    HIDDEN_PARAMS_KEY,
    _scrub_secret_param_keys,
    card_with_params_echo_hidden,
)
from meho_backplane.operations.approval_queue import (
    approve_request,
    create_pending_request,
    holds_secret_named_value,
    resume_dispatch_after_approval,
)
from meho_backplane.settings import get_settings
from meho_backplane.ui.routes.approvals.render import project_request_to_view

from ._oidc_jwt_helpers import AUDIENCE as _AUDIENCE
from ._oidc_jwt_helpers import DEFAULT_TENANT_ID
from ._oidc_jwt_helpers import ISSUER as _ISSUER

_TENANT_ID = uuid.UUID(DEFAULT_TENANT_ID)
_AGENT_SUB = "agent:card-reader"
_NUMBER = 5839217
_TEXT = "made-up-text-q7"
_MARK = "***REDACTED***"

#: A card as an older rule stored it: a number under ``password`` in clear.
_OLD_CARD: dict[str, Any] = {
    "op_id": "vsphere.vm.create",
    "connector_id": "vsphere-1.x",
    "safety_level": "caution",
    "params_echo": {"vm": "vm-42", "password": _NUMBER},
    "preview": {"params_echo": {"vm": "vm-42", "extras": {"password": _NUMBER}}},
}


@pytest.fixture(autouse=True)
def _settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", _ISSUER)
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", _AUDIENCE)
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    monkeypatch.delenv("PREVIEW_TYPED_WRITES", raising=False)
    get_settings.cache_clear()
    clear_jwks_cache()
    reset_dispatcher_caches()
    yield
    get_settings.cache_clear()
    clear_jwks_cache()
    reset_dispatcher_caches()


@pytest_asyncio.fixture(autouse=True)
async def _tenant(_settings_env: None) -> AsyncIterator[None]:
    async with get_sessionmaker()() as session, session.begin():
        session.add(Tenant(id=_TENANT_ID, slug="tenant-a", name="Tenant A"))
    yield


def _operator(sub: str, kind: PrincipalKind, role: TenantRole) -> Operator:
    return Operator(
        sub=sub,
        name=None,
        email=None,
        raw_jwt="fixture-jwt-not-real",
        tenant_id=_TENANT_ID,
        tenant_role=role,
        principal_kind=kind,
    )


_PERSON = _operator("approver-person", PrincipalKind.USER, TenantRole.TENANT_ADMIN)
_AGENT = _operator(_AGENT_SUB, PrincipalKind.AGENT, TenantRole.OPERATOR)


async def _seed_old_card() -> uuid.UUID:
    rid = uuid.uuid4()
    async with get_sessionmaker()() as session, session.begin():
        session.add(
            ApprovalRequest(
                id=rid,
                tenant_id=_TENANT_ID,
                principal_sub="requester-person",
                op_id="vsphere.vm.create",
                connector_id="vsphere-1.x",
                params_hash="0" * 64,
                params={"vm": "vm-42"},
                proposed_effect=_OLD_CARD,
                status="pending",
                created_at=datetime.now(UTC),
                expires_at=datetime.now(UTC) + timedelta(days=1),
            )
        )
    return rid


async def _row(rid: uuid.UUID) -> ApprovalRequest:
    async with get_sessionmaker()() as session:
        row = await session.get(ApprovalRequest, rid)
        assert row is not None
        return row


@pytest.mark.parametrize("reader", [_PERSON, _AGENT], ids=["person", "agent"])
async def test_the_rest_get_hides_a_number_on_a_card_stored_earlier(reader: Operator) -> None:
    rid = await _seed_old_card()

    view = await get_approval_request(rid, operator=reader)

    card = view.model_dump(mode="json")["proposed_effect"]
    assert card["params_echo"] == {"vm": "vm-42", "password": _MARK}
    assert card["preview"]["params_echo"] == {"vm": "vm-42", "extras": {"password": _MARK}}
    assert str(_NUMBER) not in json.dumps(card)


@pytest.mark.parametrize("reader", [_PERSON, _AGENT], ids=["person", "agent"])
async def test_meho_approvals_get_hides_a_number_on_a_card_stored_earlier(
    reader: Operator,
) -> None:
    rid = await _seed_old_card()

    got = await _get_handler(reader, {"approval_request_id": str(rid)})

    assert got["proposed_effect"]["params_echo"] == {"vm": "vm-42", "password": _MARK}
    assert str(_NUMBER) not in json.dumps(got)


async def test_the_console_hides_a_number_and_the_stored_card_is_not_changed() -> None:
    rid = await _seed_old_card()
    row = await _row(rid)

    shown = project_request_to_view(row, reader=_PERSON)["proposed_effect"]

    assert shown["params_echo"]["password"] == _MARK
    assert str(_NUMBER) not in json.dumps(shown)
    assert (await _row(rid)).proposed_effect == _OLD_CARD


def test_a_card_without_an_echo_comes_back_as_it_is() -> None:
    card = {"op_id": "x.y", "preview": {"target": {"password": _NUMBER}}}

    assert card_with_params_echo_hidden(card) is card
    assert card_with_params_echo_hidden(None) is None


# ---------------------------------------------------------------------------
# A call whose params go to the one-time store
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def _register_ops(_tenant: None) -> AsyncIterator[None]:
    embedding = AsyncMock()
    embedding.encode_one.return_value = [0.1] * 384
    embedding.encode.return_value = [[0.1] * 384]
    embedding.dimension = 384
    await register_targets_registry_operations(embedding_service=embedding)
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
    yield


async def _register(extras: dict[str, Any]) -> ApprovalRequest:
    result = await dispatch(
        operator=_AGENT,
        connector_id=TARGETS_REGISTRY_CONNECTOR_ID,
        op_id=TARGETS_REGISTER_OP_ID,
        target=None,
        params={
            "name": "store-only",
            "product": "vault",
            "host": "store-only.example",
            "port": 8200,
            "extras": extras,
        },
    )
    assert result.status == "awaiting_approval", result
    async with get_sessionmaker()() as session:
        (row,) = (await session.execute(select(ApprovalRequest))).scalars()
    return row


@pytest.mark.parametrize(
    ("extras", "secret"),
    [({"password_confirm": _NUMBER}, str(_NUMBER)), ({"password": _TEXT}, _TEXT)],
    ids=["number", "text"],
)
async def test_the_agent_card_shows_what_is_asked_without_the_secret(
    _register_ops: None, extras: dict[str, Any], secret: str
) -> None:
    row = await _register(extras)
    assert row.params is None
    assert row.execution_handle is not None

    got = await _get_handler(_AGENT, {"approval_request_id": str(row.id)})

    echo = got["proposed_effect"]["params_echo"]
    assert echo["name"] == "store-only"
    assert echo["product"] == "vault"
    assert echo["extras"] == {next(iter(extras)): _MARK}
    assert got["proposed_effect"]["preview_populated"] is True
    assert HIDDEN_PARAMS_KEY not in got["proposed_effect"]
    assert secret not in json.dumps(got)
    assert secret not in json.dumps(row.proposed_effect)


async def test_the_rest_card_of_a_person_has_no_hidden_params_key(_register_ops: None) -> None:
    row = await _register({"password": _TEXT})

    view = await get_approval_request(row.id, operator=_PERSON)

    card = view.model_dump(mode="json")["proposed_effect"]
    assert HIDDEN_PARAMS_KEY not in card
    assert _TEXT not in json.dumps(card)


async def test_the_approved_run_uses_the_params_from_the_one_time_store(
    _register_ops: None,
) -> None:
    row = await _register({"password": _TEXT})
    approver = _operator("approver-person", PrincipalKind.USER, TenantRole.TENANT_ADMIN)
    approver = approver.model_copy(update={"web_session": True})
    async with get_sessionmaker()() as session:
        request = await approve_request(session, row.id, operator=approver)
        await session.commit()

    ran = await resume_dispatch_after_approval(operator=approver, request=request)

    assert ran.status == "ok", ran
    async with get_sessionmaker()() as session:
        target = await session.scalar(select(TargetORM).where(TargetORM.name == "store-only"))
    assert target is not None
    assert target.extras == {"password": _TEXT}


# ---------------------------------------------------------------------------
# The copy on the card
# ---------------------------------------------------------------------------

_SECRET_WRITE_OP = "fixture.secret.write"
_PLAIN_OP = "fixture.notes.write"
_SHAPED = "made-up-bearer-value-a1b2c3d4e5f6g7h8i9"


@pytest.fixture
def _secret_write_op() -> Iterator[None]:
    declare_op_classes(credential_write=(_SECRET_WRITE_OP,))
    try:
        yield
    finally:
        _DECLARED.pop(_SECRET_WRITE_OP, None)


async def _park(
    op_id: str, params: dict[str, Any], *, resume_parent: dict[str, Any] | None = None
) -> ApprovalRequest:
    async with get_sessionmaker()() as session:
        request = await create_pending_request(
            session,
            operator=_AGENT,
            connector_id="fixture-1.x",
            op_id=op_id,
            target=None,
            params=params,
            params_hash="0" * 64,
            proposed_effect={"op_id": op_id, "safety_level": "caution"},
            resume_parent=resume_parent,
        )
        await session.commit()
    return await _row(request.id)


async def test_a_credential_write_keeps_no_copy_on_the_card(_secret_write_op: None) -> None:
    row = await _park(_SECRET_WRITE_OP, {"password": "sample-a", "value": "sample-b"})

    assert row.params is None
    assert row.execution_handle is not None
    assert HIDDEN_PARAMS_KEY not in row.proposed_effect
    shown = project_request_to_view(row, reader=_PERSON)["proposed_effect"]
    for value in ("sample-a", "sample-b"):
        assert value not in json.dumps(row.proposed_effect)
        assert value not in json.dumps(shown)


async def test_a_step_of_a_credential_write_keeps_no_copy_on_the_card(
    _secret_write_op: None,
) -> None:
    parent = {"op_id": _SECRET_WRITE_OP, "params": {"name": "svc"}, "request_sent": False}
    row = await _park(_PLAIN_OP, {"password": "sample-a", "vm": "vm-42"}, resume_parent=parent)

    assert row.params is None
    assert row.execution_handle is not None
    assert HIDDEN_PARAMS_KEY not in row.proposed_effect
    assert "sample-a" not in json.dumps(row.proposed_effect)


async def test_the_copy_on_the_card_hides_secret_shaped_text_under_a_plain_name() -> None:
    row = await _park(_PLAIN_OP, {"password": _TEXT, "note": f"Bearer {_SHAPED}", "vm": "vm-42"})

    assert row.params is None
    copy = row.proposed_effect[HIDDEN_PARAMS_KEY]
    assert copy["vm"] == "vm-42"
    assert _TEXT not in json.dumps(row.proposed_effect)
    assert _SHAPED not in json.dumps(row.proposed_effect)


async def test_the_console_card_has_no_hidden_params_key(_register_ops: None) -> None:
    row = await _register({"password": _TEXT})
    assert HIDDEN_PARAMS_KEY in row.proposed_effect

    shown = project_request_to_view(row, reader=_PERSON)["proposed_effect"]

    assert HIDDEN_PARAMS_KEY not in shown
    assert _TEXT not in json.dumps(shown)


# ---------------------------------------------------------------------------
# Every spelling of a known secret name
# ---------------------------------------------------------------------------

_SPELLINGS = ["api_key", "apiKey", "access_key", "accessKey", "private_key", "privateKey"]


@pytest.mark.parametrize("name", _SPELLINGS)
def test_a_number_under_each_spelling_of_a_secret_name_is_hidden(name: str) -> None:
    params = {name: _NUMBER}

    assert holds_secret_named_value(params)
    assert _scrub_secret_param_keys(params) == {name: _MARK}
