# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests for ``msad.ou.delete``: only an empty, unprotected OU goes, and only the approved one."""

from __future__ import annotations

import base64
import json
import uuid
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import func, select

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.connectors._shared.pwsh import PwshRunError
from meho_backplane.connectors.msad import MsadConnector, register_msad_typed_operations
from meho_backplane.connectors.msad.ops_ou_delete import OU_DELETE_OP_ID, OU_DELETE_OPS
from meho_backplane.connectors.registry import clear_registry, register_connector_v2
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import ApprovalRequest
from meho_backplane.db.models import Target as TargetORM
from meho_backplane.operations import reset_dispatcher_caches
from meho_backplane.operations._handler_resolve import (
    get_or_create_connector_instance,
    reset_handler_cache,
)
from meho_backplane.operations._preview import approved_preview_var
from meho_backplane.operations.approval_queue import approve_request, resume_dispatch_after_approval
from meho_backplane.operations.meta_tools import call_operation, preview_operation
from meho_backplane.settings import get_settings

_DN = "OU=Old Servers,DC=example,DC=test"
_GUID = "1b228aa5-2c14-48b8-ad8a-2685dc22e055"
_OTHER_GUID = "aaaaaaaa-2c14-48b8-ad8a-2685dc22e055"
_TARGET = SimpleNamespace(name="msad-ou-test", host="dc.test.invalid", port=22)
_CARD = {"blast_radius": {"object": {"object_guid": _GUID, "distinguished_name": _DN}}}


class _Dc:
    """Decides like the script does, from the text of the script. Records what it removed."""

    def __init__(self, *, guid: str = _GUID, state: str = "empty", children: Any = ()) -> None:
        self.guid, self.state, self.children = guid, state, list(children)
        self.removed: list[str] = []
        self.scripts: list[str] = []
        self.exit_status = 0

    async def run(self, _target: Any, command: str, **_: Any) -> Any:
        script = base64.b64decode(command.rsplit(" ", 1)[1]).decode("utf-16-le")
        self.scripts.append(script)
        state = self.state
        if state == "empty" and "'other_ou'" in script and f"-ne '{self.guid}'" not in script:
            state = "other_ou"
        if state == "empty" and "Remove-ADOrganizationalUnit" in script and not self.exit_status:
            self.removed.append(self.guid)
            state = "deleted"
        answer = {
            "state": state,
            "distinguished_name": _DN,
            "object_guid": self.guid,
            "children": self.children,
        }
        return SimpleNamespace(
            stdout=json.dumps(answer), stderr="refused", exit_status=self.exit_status
        )


@pytest.fixture(autouse=True)
def _settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


async def _delete(dc: _Dc, card: dict[str, Any] | None = None, identity: Any = _DN) -> Any:
    connector = MsadConnector()
    token = approved_preview_var.set(None if card is None else (OU_DELETE_OP_ID, card))
    try:
        with patch.object(connector, "_run_command", dc.run):
            return await connector.msad_ou_delete(_TARGET, {"identity": identity})
    finally:
        approved_preview_var.reset(token)


async def test_an_empty_ou_is_deleted_by_its_guid() -> None:
    dc = _Dc()
    assert await _delete(dc, _CARD) == {
        "identity": _DN,
        "distinguished_name": _DN,
        "object_guid": _GUID,
        "action": "delete",
        "op_class": "write",
    }
    assert dc.removed == [_GUID]
    script = dc.scripts[0]
    assert "Remove-ADOrganizationalUnit -Identity $guid -Confirm:$false" in script
    assert "-Recursive" not in script
    assert "Set-AD" not in script  # it never takes the protection off


@pytest.mark.parametrize(
    ("state", "children", "message"),
    [
        ("not_empty", ["pc1", "users"], r"not empty \(pc1, users\)"),
        ("not_empty", list("abcdef"), r"\(a, b, c, d, e, \.\.\.\)"),
        ("protected", [], "protected from accidental deletion"),
        ("unknown", [], "could not read whether it is protected"),
        ("something new", [], "could not read whether it is protected"),
    ],
)
async def test_an_ou_that_must_stay_is_refused_with_the_reason(
    state: str, children: list[str], message: str
) -> None:
    dc = _Dc(state=state, children=children)
    with pytest.raises(ValueError, match=message):
        await _delete(dc, _CARD)
    assert dc.removed == []


async def test_an_ou_made_again_under_the_same_name_is_left_alone() -> None:
    dc = _Dc(guid=_OTHER_GUID)
    with pytest.raises(ValueError, match="not the OU that was approved"):
        await _delete(dc, _CARD)
    assert dc.removed == []


@pytest.mark.parametrize(
    "card", [{}, {"blast_radius": None}, {"blast_radius": {"object": {"object_guid": "x"}}}]
)
async def test_an_approval_without_the_guid_deletes_nothing(card: dict[str, Any]) -> None:
    dc = _Dc()
    with pytest.raises(ValueError, match="does not say which OU was approved"):
        await _delete(dc, card)
    assert dc.removed == []


async def test_a_refusal_by_active_directory_is_an_error() -> None:
    """An object that somebody adds after the check: the cmdlet refuses, the script fails."""
    dc = _Dc()
    dc.exit_status = 1
    with pytest.raises(PwshRunError):
        await _delete(dc, _CARD)


@pytest.mark.parametrize("identity", [None, "", 5, "Old Servers", "CN=Users,DC=example,DC=test"])
async def test_a_name_that_is_not_an_ou_stops_the_call_before_the_server(identity: Any) -> None:
    dc = _Dc()
    with pytest.raises(ValueError, match="distinguished name of an OU"):
        await _delete(dc, _CARD, identity)
    assert dc.scripts == []


async def test_a_quote_in_the_name_stays_text() -> None:
    dc = _Dc()
    await _delete(dc, _CARD, "OU=O'Neil; Remove-ADUser x,DC=example,DC=test")
    assert "-Identity 'OU=O''Neil; Remove-ADUser x,DC=example,DC=test'" in dc.scripts[0]


def test_the_op_is_destructive_and_waits_for_a_person() -> None:
    op = OU_DELETE_OPS[0]
    assert (op.safety_level, op.requires_approval) == ("destructive", True)
    assert (op.deletes, op.cannot_be_undone) == (True, True)


# ---------------------------------------------------------------------------
# Through the dispatcher
# ---------------------------------------------------------------------------

_TENANT = uuid.UUID("00000000-0000-0000-0000-0000000424a1")
_OTHER_TENANT = uuid.UUID("00000000-0000-0000-0000-0000000424b2")


@pytest.fixture
async def _registered(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(
        "meho_backplane.operations.typed_register.encode_endpoint_text",
        AsyncMock(return_value=[0.1] * 384),
    )
    reset_dispatcher_caches()
    reset_handler_cache()
    clear_registry()
    register_connector_v2(product="msad", version="2022.x", impl_id="msad-ssh", cls=MsadConnector)
    await register_msad_typed_operations()
    async with get_sessionmaker()() as session:
        session.add(
            TargetORM(
                tenant_id=_TENANT,
                name=_TARGET.name,
                aliases=[],
                product="msad",
                host=_TARGET.host,
                port=22,
                fqdn=None,
                secret_ref=f"tenants/{_TENANT}/{_TARGET.name}",
                auth_model="shared_service_account",
                vpn_required=False,
                extras={},
                fingerprint={"version": "2022"},
                notes="seeded by test_connectors_msad_ou_delete",
            )
        )
        await session.commit()
    yield
    reset_dispatcher_caches()
    reset_handler_cache()
    clear_registry()


def _operator(
    tenant: uuid.UUID = _TENANT,
    *,
    sub: str = "op-requester",
    role: TenantRole = TenantRole.OPERATOR,
) -> Operator:
    return Operator(
        sub=sub, name=None, email=None, raw_jwt="op.ou.jwt", tenant_id=tenant, tenant_role=role
    )


_ARGS: dict[str, Any] = {
    "connector_id": "msad-ssh-2022.x",
    "op_id": OU_DELETE_OP_ID,
    "target": {"name": _TARGET.name},
    "params": {"identity": _DN},
}


async def _request(dc: _Dc, tenant: uuid.UUID = _TENANT) -> dict[str, Any]:
    """Preview the call, then make it with the hash of the preview."""
    connector = get_or_create_connector_instance(MsadConnector)
    operator = _operator(tenant)
    with patch.object(connector, "_run_command", dc.run):
        preview = await preview_operation(operator, _ARGS)
        if preview.get("status") != "ok":
            return preview
        return await call_operation(operator, {**_ARGS, "preview_hash": preview["preview_hash"]})


async def _approve_and_run(dc: _Dc, request_id: uuid.UUID) -> Any:
    approver = _operator(sub="op-approver", role=TenantRole.TENANT_ADMIN)
    connector = get_or_create_connector_instance(MsadConnector)
    with patch.object(connector, "_run_command", dc.run):
        async with get_sessionmaker()() as session:
            await approve_request(session, request_id, operator=approver, params=None)
            await session.commit()
        async with get_sessionmaker()() as session:
            row = await session.get(ApprovalRequest, request_id)
            assert row is not None
            return await resume_dispatch_after_approval(operator=approver, request=row, params=None)


@pytest.mark.usefixtures("_registered")
async def test_a_second_person_approves_and_the_ou_on_the_card_is_deleted() -> None:
    dc = _Dc()
    call = await _request(dc)
    assert call["status"] == "awaiting_approval", call
    assert dc.removed == []
    request_id = uuid.UUID(call["extras"]["approval_request_id"])
    async with get_sessionmaker()() as session:
        row = await session.get(ApprovalRequest, request_id)
        assert row is not None
        card = row.proposed_effect["blast_radius"]
    assert card == {
        "object": {"kind": "organizational_unit", "distinguished_name": _DN, "object_guid": _GUID},
        "children": [],
        "irreversibility": "permanent",
    }

    result = await _approve_and_run(dc, request_id)
    assert result.status == "ok", result.error
    assert result.result["object_guid"] == _GUID
    assert dc.removed == [_GUID]


@pytest.mark.usefixtures("_registered")
@pytest.mark.parametrize(
    "change",
    [
        {"guid": _OTHER_GUID},
        {"state": "not_empty", "children": ["pc1"]},
        {"state": "protected"},
    ],
)
async def test_an_ou_that_changed_after_the_approval_card_stays(change: dict[str, Any]) -> None:
    dc = _Dc()
    call = await _request(dc)
    for name, value in change.items():
        setattr(dc, name, value)
    result = await _approve_and_run(dc, uuid.UUID(call["extras"]["approval_request_id"]))
    assert result.status != "ok", result
    assert dc.removed == []


@pytest.mark.usefixtures("_registered")
@pytest.mark.parametrize(
    ("state", "children", "reason"),
    [
        ("not_empty", ["pc1"], "it is not empty (pc1)"),
        ("protected", [], "it is protected from accidental deletion"),
    ],
)
async def test_an_ou_that_must_stay_reaches_no_approver_and_the_caller_reads_why(
    state: str, children: list[str], reason: str
) -> None:
    dc = _Dc(state=state, children=children)
    call = await _request(dc)
    assert call["status"] not in ("ok", "awaiting_approval"), call
    assert reason in json.dumps(call)
    async with get_sessionmaker()() as session:
        assert (await session.scalar(select(func.count()).select_from(ApprovalRequest))) == 0


@pytest.mark.usefixtures("_registered")
async def test_a_second_tenant_cannot_reach_the_server() -> None:
    dc = _Dc()
    call = await _request(dc, _OTHER_TENANT)
    assert call.get("status") != "awaiting_approval", call
    assert dc.scripts == []
