# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Writes that change who may log in or reach something carry ``changes_rights``.

A call changes rights when it changes who or what may reach or use something
in the target system: a login, a group or role, an access list, or a
firewall rule. The operations below fit that sentence, so their stored rows
say ``changes_rights`` is true. Two of them delete a firewall object, so
they also carry ``hard_to_undo="deletes"``; the other three carry no
``hard_to_undo``.

No rule of MEHO reads ``changes_rights``. A whole call proves it: a
service login calls an operation with the mark through ``call_operation``,
under a standing grant or under a run approval, and the call runs at once.

An operation at the level ``destructive`` that deletes an object carries
``hard_to_undo="deletes"``. The mark does not change its call answers: a
person's token and a service login with a standing grant both wait for
approval.

The approval answers of the five operations are the ones in
``tests/snapshots/approval_table.json``: whether a call needs approval, and
why no standing grant or run approval covers it.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.connectors.bind9 import Bind9Connector
from meho_backplane.connectors.bind9 import ops_record as bind9_ops_record
from meho_backplane.connectors.bind9 import ops_record_delete_preview as bind9_preview
from meho_backplane.connectors.pfsense import PfSenseConnector
from meho_backplane.connectors.pfsense import ops_user_write as pfsense_ops_user_write
from meho_backplane.connectors.registry import clear_registry, register_connector_v2
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import ApprovalRequest, RunApproval, ServicePrincipalGrant
from meho_backplane.db.models import Target as TargetORM
from meho_backplane.operations import reset_dispatcher_caches
from meho_backplane.operations._handler_resolve import reset_handler_cache
from meho_backplane.operations.meta_tools import call_operation, preview_operation
from meho_backplane.operations.typed_register import clear_typed_op_snapshot
from meho_backplane.settings import get_settings
from tests.approval_table import build_rows, register_all_descriptors

_TABLE = Path(__file__).parent / "snapshots" / "approval_table.json"

_RIGHTS_WRITES = frozenset(
    {
        "pfsense.user.enable",
        "pfsense.filter.rule.delete",
        "pfsense.nat.delete",
        "pfsense.alias.member.remove",
        "pfsense.openvpn.csc.sync",
    }
)

#: The two of the five that delete a firewall object.
_RIGHTS_DELETES = frozenset({"pfsense.filter.rule.delete", "pfsense.nat.delete"})

#: Operations at the level ``destructive`` that delete an object.
_DELETES = frozenset(
    {
        "bind9.record.remove",
        "bind9.record.delete",
        "pfsense.filter.rule.delete",
        "pfsense.nat.delete",
        "pfsense.alias.delete",
        "pfsense.route.static.delete",
        "pfsense.gateway.delete",
    }
)

_TENANT = uuid.UUID("00000000-0000-0000-0000-000000007168")
_SERVICE_SUB = "svc:rights-marks"
_RUN_REF = "run-rights-marks"


@pytest.fixture(autouse=True)
def _settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    clear_typed_op_snapshot()
    yield
    clear_typed_op_snapshot()
    get_settings.cache_clear()


@pytest.mark.asyncio
async def test_the_stored_rows_say_the_call_changes_rights() -> None:
    rows = [
        row
        for row in await register_all_descriptors()
        if row.tenant_id is None and row.op_id in _RIGHTS_WRITES
    ]
    assert sorted(row.op_id for row in rows) == sorted(_RIGHTS_WRITES)
    for row in rows:
        assert row.changes_rights is True, row.op_id
        expected = "deletes" if row.op_id in _RIGHTS_DELETES else None
        assert row.hard_to_undo == expected, row.op_id
        assert row.safety_level != "safe", row.op_id


@pytest.mark.asyncio
async def test_the_stored_rows_of_a_delete_say_deletes() -> None:
    rows = [
        row
        for row in await register_all_descriptors()
        if row.tenant_id is None and row.op_id in _DELETES
    ]
    assert sorted(row.op_id for row in rows) == sorted(_DELETES)
    for row in rows:
        assert row.hard_to_undo == "deletes", row.op_id
        assert row.safety_level == "destructive", row.op_id
        assert row.requires_approval is True, row.op_id


@pytest.mark.asyncio
async def test_the_approval_answers_are_the_ones_of_the_table() -> None:
    expected = [
        row
        for row in json.loads(_TABLE.read_text(encoding="utf-8"))
        if row["op_id"] in _RIGHTS_WRITES
    ]
    actual = [
        row
        for row in await build_rows(await register_all_descriptors())
        if row["op_id"] in _RIGHTS_WRITES
    ]
    assert len(expected) == len(_RIGHTS_WRITES)
    assert actual == expected


# ---------------------------------------------------------------------------
# Whole calls through ``call_operation``
# ---------------------------------------------------------------------------

#: Each call of a stand-in handler. A typed handler is a module-level
#: function, so the calls go to a module-level list that each test clears.
_HANDLER_CALLS: list[str] = []


async def _pfsense_user_enable(
    connector: Any, target: Any, params: dict[str, Any], operator: Operator | None = None
) -> dict[str, Any]:
    _HANDLER_CALLS.append("pfsense.user.enable")
    return {"name": params["name"], "ok": True}


_ZONE = (
    "$TTL 3600\n"
    "@ IN SOA ns1.example.test. admin.example.test. ( 1 3600 600 604800 86400 )\n"
    "@ IN NS ns1.example.test.\n"
    "ns1 IN A 192.0.2.1\n"
    "www IN A 192.0.2.10\n"
)


async def _bind9_read_zone(*args: Any, **kwargs: Any) -> tuple[str, str | None, str]:
    """The zone read of the delete's preview: one value at the name."""
    return "example.test", None, _ZONE


async def _bind9_record_remove(
    connector: Any, target: Any, params: dict[str, Any], operator: Operator | None = None
) -> dict[str, Any]:
    _HANDLER_CALLS.append("bind9.record.remove")
    return {"fqdn": params["fqdn"]}


@pytest.fixture
def handler_calls(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """The two handlers swapped for stand-ins, and the two connectors registered.

    The swap comes after the stored rows are written, so the rows keep the
    real handler path; the dispatcher then finds the stand-in under it.
    """
    _HANDLER_CALLS.clear()
    reset_dispatcher_caches()
    reset_handler_cache()
    clear_registry()
    register_connector_v2(
        product="pfsense", version="2.7", impl_id="pfsense-ssh", cls=PfSenseConnector
    )
    register_connector_v2(product="bind9", version="9.x", impl_id="bind9-ssh", cls=Bind9Connector)
    monkeypatch.setattr(pfsense_ops_user_write, "pfsense_user_enable", _pfsense_user_enable)
    monkeypatch.setattr(bind9_ops_record, "bind9_record_remove", _bind9_record_remove)
    monkeypatch.setattr(bind9_preview, "_resolve_zone_and_read", _bind9_read_zone)
    yield _HANDLER_CALLS
    _HANDLER_CALLS.clear()
    reset_dispatcher_caches()
    reset_handler_cache()
    clear_registry()


def _caller(kind: PrincipalKind) -> Operator:
    return Operator(
        sub=_SERVICE_SUB if kind is PrincipalKind.SERVICE else "person-rights-marks",
        name=None,
        email=None,
        raw_jwt="fixture-jwt-not-real",
        tenant_id=_TENANT,
        tenant_role=TenantRole.OPERATOR,
        principal_kind=kind,
    )


async def _seed_target(product: str, impl_id: str, version: str) -> tuple[str, uuid.UUID]:
    """A target of *product*; the name for the call, the id for a grant."""
    name = f"{product}-rights-marks"
    target_id = uuid.uuid4()
    async with get_sessionmaker()() as session:
        session.add(
            TargetORM(
                id=target_id,
                tenant_id=_TENANT,
                name=name,
                aliases=[],
                product=product,
                host="host.test.invalid",
                port=22,
                fqdn=None,
                secret_ref=f"targets/test/{product}",
                auth_model="shared_service_account",
                vpn_required=False,
                extras={},
                fingerprint={"version": version},
                preferred_impl_id=impl_id,
                notes="seeded by test_rights_marks_of_login_and_firewall_writes",
            )
        )
        await session.commit()
    return name, target_id


async def _seed_grant(connector_id: str, op_id: str, target_id: uuid.UUID) -> None:
    async with get_sessionmaker()() as session:
        session.add(
            ServicePrincipalGrant(
                id=uuid.uuid4(),
                tenant_id=_TENANT,
                principal_sub=_SERVICE_SUB,
                op_id=op_id,
                connector_id=connector_id,
                target_id=target_id,
                reason="fixture: standing grant",
                created_by_sub="fixture-admin",
            )
        )
        await session.commit()


async def _seed_run_approval(connector_id: str, op_id: str, target_id: uuid.UUID) -> None:
    now = datetime.now(UTC)
    async with get_sessionmaker()() as session:
        session.add(
            RunApproval(
                id=uuid.uuid4(),
                tenant_id=_TENANT,
                principal_sub=_SERVICE_SUB,
                work_ref=_RUN_REF,
                entries=[
                    {"connector_id": connector_id, "op_id": op_id, "target_id": str(target_id)}
                ],
                reason="fixture: run approval",
                requested_at=now,
                expires_at=now + timedelta(hours=1),
                approved_at=now,
                approved_by_sub="person-approver",
                approver_role="Platform Admin",
                approver_relation="any_agent",
            )
        )
        await session.commit()


async def _waiting_ops() -> list[str]:
    async with get_sessionmaker()() as session:
        return list(await session.scalars(select(ApprovalRequest.op_id)))


_PFSENSE = "pfsense-ssh-2.7"
_ENABLE = "pfsense.user.enable"
_BIND9 = "bind9-ssh-9.x"
_REMOVE = "bind9.record.remove"


@pytest.mark.asyncio
@pytest.mark.parametrize("cover", ["standing_grant", "run_approval"])
async def test_a_grant_or_a_run_approval_covers_a_call_that_changes_rights(
    handler_calls: list[str], cover: str
) -> None:
    """A ``dangerous``, rights-changing operation and a service login's grant or run approval.

    The call runs at once: a change of rights adds no wait by itself.
    """
    (row,) = [
        row
        for row in await register_all_descriptors()
        if row.tenant_id is None and row.op_id == _ENABLE
    ]
    assert (row.safety_level, row.changes_rights) == ("dangerous", True)
    target, target_id = await _seed_target("pfsense", "pfsense-ssh", "2.7.2")
    arguments: dict[str, Any] = {
        "connector_id": _PFSENSE,
        "op_id": _ENABLE,
        "target": target,
        "params": {"name": "jdoe"},
    }
    if cover == "standing_grant":
        await _seed_grant(_PFSENSE, _ENABLE, target_id)
    else:
        await _seed_run_approval(_PFSENSE, _ENABLE, target_id)
        arguments["work_ref"] = _RUN_REF

    answer = await call_operation(_caller(PrincipalKind.SERVICE), arguments)

    # The call is ``dangerous`` on a target that is not high risk: a cover runs
    # it by level.
    assert answer["status"] == "ok", answer
    assert handler_calls == [_ENABLE]
    assert await _waiting_ops() == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind", [PrincipalKind.USER, PrincipalKind.SERVICE], ids=["person", "service"]
)
async def test_a_delete_with_the_mark_waits_for_a_person(
    handler_calls: list[str], kind: PrincipalKind
) -> None:
    """A delete with the ``deletes`` mark waits for a person."""
    (row,) = [
        row
        for row in await register_all_descriptors()
        if row.tenant_id is None and row.op_id == _REMOVE
    ]
    assert row.hard_to_undo == "deletes"
    target, target_id = await _seed_target("bind9", "bind9-ssh", "9.18.1")
    if kind is PrincipalKind.SERVICE:
        await _seed_grant(_BIND9, _REMOVE, target_id)

    arguments: dict[str, Any] = {
        "connector_id": _BIND9,
        "op_id": _REMOVE,
        "target": target,
        "params": {"fqdn": "www.example.test"},
    }
    preview = await preview_operation(_caller(kind), dict(arguments))
    arguments["preview_hash"] = preview["preview_hash"]
    answer = await call_operation(_caller(kind), arguments)

    assert answer["status"] == "awaiting_approval", answer
    assert answer["extras"]["error_code"] == "awaiting_approval", answer
    assert handler_calls == []
    assert await _waiting_ops() == [_REMOVE]
