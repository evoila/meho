# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Each reader of an approval card sees the params echo with secrets hidden.

* **A card stored under an older rule** -- the REST get, the MCP tool
  ``meho_approvals_get`` and the console read the ``params_echo`` of the
  card, and the one inside its ``preview``, after the secret rule of
  today. A number under ``password`` is hidden. The stored row is not
  changed.
* **Every spelling of a known secret name** hides a number the same way.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import pytest_asyncio

from meho_backplane.api.v1.approvals import get_approval_request
from meho_backplane.auth.jwt import clear_jwks_cache
from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import ApprovalRequest, Tenant
from meho_backplane.mcp.tools.approvals import _get_handler
from meho_backplane.operations import reset_dispatcher_caches
from meho_backplane.operations._preview import (
    _scrub_secret_param_keys,
    card_with_params_echo_hidden,
)
from meho_backplane.operations.approval_queue import holds_secret_named_value
from meho_backplane.settings import get_settings
from meho_backplane.ui.routes.approvals.render import project_request_to_view

from ._oidc_jwt_helpers import AUDIENCE as _AUDIENCE
from ._oidc_jwt_helpers import DEFAULT_TENANT_ID
from ._oidc_jwt_helpers import ISSUER as _ISSUER

_TENANT_ID = uuid.UUID(DEFAULT_TENANT_ID)
_AGENT_SUB = "agent:card-reader"
_NUMBER = 5839217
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
# Every spelling of a known secret name
# ---------------------------------------------------------------------------

_SPELLINGS = ["api_key", "apiKey", "access_key", "accessKey", "private_key", "privateKey"]


@pytest.mark.parametrize("name", _SPELLINGS)
def test_a_number_under_each_spelling_of_a_secret_name_is_hidden(name: str) -> None:
    params = {name: _NUMBER}

    assert holds_secret_named_value(params)
    assert _scrub_secret_param_keys(params) == {name: _MARK}
