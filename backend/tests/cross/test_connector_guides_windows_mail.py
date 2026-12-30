# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The guides of the Microsoft connectors and of the mail connector are true.

``test_connector_guides_catalog.py`` checks that every guide names real
operations. These tests also read the parameters, the answer fields and the
approvals that these seven guides name, and check what an agent of each
tenant gets.
"""

from __future__ import annotations

import inspect
import json
import re
import uuid
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select

from meho_backplane.connectors.guides import (
    Guide,
    discover_connector_guides,
    filter_guides_for_estate,
    validate_guide_operations,
)
from meho_backplane.connectors.hyperv import ops_vms as hyperv_vms
from meho_backplane.connectors.mail import transport
from meho_backplane.connectors.msad import ops_groups as msad_groups
from meho_backplane.connectors.msad import ops_users as msad_users
from meho_backplane.connectors.windows_dns import WindowsDnsConnector
from meho_backplane.connectors.winsrv import ops_storage as winsrv_storage
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import ApprovalRequest, EndpointDescriptor, Target
from meho_backplane.mcp.handlers import handle_resources_read
from meho_backplane.mcp.server import McpInvalidParamsError
from meho_backplane.operations import reset_dispatcher_caches
from meho_backplane.operations._target_connector_limit import connector_limit
from meho_backplane.operations.caller_waits import token_call_waits
from meho_backplane.operations.meta_tools import (
    call_operation,
    list_operation_groups,
    preview_operation,
)
from meho_backplane.operations.typed_register import run_typed_op_registrars
from meho_backplane.settings import get_settings
from tests._capability_label_helpers import embedding_service
from tests.connector_guide_helpers import operator, seed_target

_TENANT_A = uuid.UUID("00000000-0000-0000-0000-00000000a0a0")
_TENANT_B = uuid.UUID("00000000-0000-0000-0000-00000000b0b0")

#: Guide by connector ID, with a version that a probe can find.
SHIPPED: dict[str, tuple[str, str, str]] = {
    "hyperv-ssh-2022.x": ("hyperv", "10.0.20348", "hyperv.vm.change-with-checkpoint"),
    "mail-smtp-1.x": ("mail", "1.0", "mail.message.send"),
    "msad-ssh-2022.x": ("msad", "Windows2016Domain", "msad.group.change-membership"),
    "mssql-tds-2022.x": ("mssql", "16.0.4135.4", "mssql.database.back-up-and-restore"),
    "windns-ssh-2016.x": ("windns", "2.0.0.0", "windns.record.safe-change"),
    "winsrv-ssh-2022.x": ("winsrv", "10.0.20348", "winsrv.service.repair"),
    "wsfc-ssh-2022.x": ("wsfc", "10.0.20348", "wsfc.node.maintenance"),
}
GUIDE_IDS = sorted(guide_id for _, _, guide_id in SHIPPED.values())

#: The parameters a guide tells an agent to send, by operation.
NAMED_PARAMETERS: dict[str, set[str]] = {
    "hyperv.checkpoints.create": {"vm_name", "checkpoint_name"},
    "hyperv.export.vm": {"timeout_seconds"},
    "mail.send": {"to", "subject", "body"},
    "msad.user.search": {"query", "limit"},
    "msad.group.add-member": {"identity", "members"},
    "msad.group.remove-member": {"identity", "members"},
    "mssql.backup.history": {"database", "limit"},
    "mssql.backup.database": {"path"},
    "mssql.backup.restore": {"replace"},
    "windns.record.get": {"zone", "name", "type"},
    "windns.record.add": {"type", "ip", "target", "ttl"},
    "windns.record.remove": {"type"},
    "winsrv.service.get": {"name"},
    "winsrv.power.reboot": {"delay_seconds", "message"},
    "wsfc.nodes.pause": {"name", "drain"},
    "wsfc.nodes.resume": {"failback"},
    "wsfc.nodes.state": {"name"},
    "wsfc.groups.state": {"name"},
}

#: The answer fields a guide tells an agent to read, by operation.
NAMED_FIELDS: dict[str, set[str]] = {
    "hyperv.checkpoints.create": {"checkpoint_name"},
    "hyperv.disks.vm.list": {"DiskNumber", "SupportPersistentReservations"},
    "hyperv.vms.state": {"Heartbeat", "Status"},
    "mail.send": {"sent", "reason"},
    "msad.domain.replication": {"LastReplicationResult"},
    "msad.group.members": {"objectClass"},
    "msad.user.password-expiry": {"password_expired"},
    "mssql.instance.about": {"is_clustered", "is_hadr_enabled"},
    "mssql.databases.list": {"state_desc", "size_mb", "recovery_model_desc"},
    "windns.zone.get": {"zone_type", "dynamic_update", "soa_minimum_ttl_seconds"},
    "winsrv.service.get": {"Status", "StartType"},
    "winsrv.service.list": {"Name", "DisplayName"},
    "winsrv.time.get": {"source"},
    "wsfc.cluster.get": {
        "nodes_up",
        "nodes_total",
        "nodes_down",
        "nodes_paused",
        "groups_failed",
        "resources_failed",
    },
    "wsfc.groups.list": {"State", "OwnerNode"},
    "wsfc.witness.get": {"quorum_type", "online"},
}

#: The operations that wait for approval, as the guide texts say. Every other
#: operation of these guides must be a plain read.
WAITS_FOR_APPROVAL: set[str] = {
    "hyperv.checkpoints.create",
    "hyperv.checkpoints.delete",
    "hyperv.checkpoints.revert",
    "hyperv.export.vm",
    "hyperv.power.start",
    "mail.send",
    "msad.group.add-member",
    "msad.group.remove-member",
    "mssql.backup.database",
    "mssql.backup.restore",
    "windns.record.add",
    "windns.record.remove",
    "winsrv.power.reboot",
    "winsrv.service.restart",
    "winsrv.service.start",
    "winsrv.service.stop",
    "wsfc.groups.move",
    "wsfc.groups.offline",
    "wsfc.nodes.evict",
    "wsfc.nodes.pause",
    "wsfc.nodes.resume",
}


@pytest.fixture(autouse=True)
def _settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    reset_dispatcher_caches()
    yield
    reset_dispatcher_caches()
    get_settings.cache_clear()


def _guides() -> dict[str, Guide]:
    return {guide.id: guide for guide in discover_connector_guides() if guide.id in GUIDE_IDS}


def _guide_of(op_id: str) -> Guide:
    """Return the one guide of these seven that lists *op_id*."""
    (guide,) = [guide for guide in _guides().values() if op_id in guide.operations]
    return guide


async def _operations() -> dict[str, EndpointDescriptor]:
    await run_typed_op_registrars(embedding_service=embedding_service())
    async with get_sessionmaker()() as session:
        rows = (await session.execute(select(EndpointDescriptor))).scalars().all()
        session.expunge_all()
    return {row.op_id: row for row in rows if row.tenant_id is None}


async def test_the_guides_match_the_registered_operations() -> None:
    guides = _guides()
    assert sorted(guides) == GUIDE_IDS
    operations = await _operations()
    assert validate_guide_operations(guides.values(), operations) == []

    for op_id, names in NAMED_PARAMETERS.items():
        assert names <= operations[op_id].parameter_schema["properties"].keys(), op_id
        for name in names:
            assert re.search(rf"`{name}[`:]", _guide_of(op_id).body), (op_id, name)

    for op_id, fields in NAMED_FIELDS.items():
        row = operations[op_id]
        answer = json.dumps([row.response_schema, row.llm_instructions, row.description])
        for field in fields:
            assert re.search(rf"\b{field}\b", answer), (op_id, field)
            assert re.search(rf"`{field}[`:]", _guide_of(op_id).body), (op_id, field)

    listed = {op_id for guide in guides.values() for op_id in guide.operations}
    waits = {
        op_id
        for op_id in listed
        if token_call_waits(operations[op_id].safety_level, operations[op_id].requires_approval)
    }
    assert waits == WAITS_FOR_APPROVAL
    assert {op_id for op_id in listed if operations[op_id].safety_level != "safe"} == waits


@pytest.mark.parametrize("guide_id", GUIDE_IDS)
def test_a_missing_operation_is_reported(guide_id: str) -> None:
    guide = _guides()[guide_id]
    gone, *rest = guide.operations
    errors = validate_guide_operations([guide], rest)
    assert {(e.op_id, e.where) for e in errors} == {(gone, "operations"), (gone, "body")}


@pytest.mark.parametrize("guide_id", GUIDE_IDS)
@pytest.mark.parametrize("version", [None, "", "not-a-version", "10.0.20348"])
def test_the_guide_fits_any_version_of_its_own_connector_only(
    guide_id: str, version: str | None
) -> None:
    guide = _guides()[guide_id]
    product = guide.applies_to[0].connector
    assert filter_guides_for_estate([guide], {product}, {product: [version]}) == [guide]
    assert filter_guides_for_estate([guide], {"k8s"}, {"k8s": [version]}) == []


@pytest.mark.parametrize(
    ("guide_id", "field", "projection"),
    [
        ("msad.group.change-membership", "Enabled", msad_users._USER_SELECT),
        ("msad.group.change-membership", "GroupCategory", msad_groups._GROUP_SELECT),
        ("winsrv.service.repair", "SizeRemaining", winsrv_storage._VOLUME_SELECT),
        (
            "hyperv.vm.change-with-checkpoint",
            "CheckpointType",
            inspect.getsource(hyperv_vms.hyperv_vms_config),
        ),
    ],
)
def test_a_field_that_only_the_script_names_is_real(
    guide_id: str, field: str, projection: str
) -> None:
    """The contracts of these operations do not list every field they give."""
    assert f"`{field}`" in _guides()[guide_id].body
    assert re.search(rf"\b{field}\b", projection)


def test_the_mail_guide_explains_every_reason_the_mail_code_can_give() -> None:
    code = inspect.getsource(transport._send_sync) + inspect.getsource(transport.send_email)
    given = set(re.findall(r'(?:return |reason=)"(\w+)"', code))
    assert "smtp_error" in given
    body = _guides()["mail.message.send"].body
    assert set(re.findall(r"`(smtp_\w+|not_in_\w+)`", body)) == given


async def _seed_dns_target(tenant_id: uuid.UUID) -> str:
    """Store a Windows DNS target with the same name in every tenant."""
    target_id = await seed_target(tenant_id, "2.0.0.0", product="windns")
    async with get_sessionmaker()() as session, session.begin():
        target = await session.get(Target, target_id)
        assert target is not None
        target.name = "dns-one"
    return "dns-one"


async def _approval_requests() -> list[ApprovalRequest]:
    async with get_sessionmaker()() as session:
        return list((await session.execute(select(ApprovalRequest))).scalars().all())


async def test_a_dns_removal_shows_its_values_on_the_approval_and_not_in_the_preview(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The order of the DNS guide: preview, keep the hash, call with the hash."""
    values = ["192.0.2.30", "192.0.2.31"]
    rows = [{"type": "A", "rdata": value} for value in values]
    answers = {"now": json.dumps({"ok": False, "category": "PermissionDenied"})}
    asked: list[str] = []

    async def answer(self: Any, target: Any, cmd: str, **kw: Any) -> Any:
        asked.append(cmd)
        return SimpleNamespace(stdout=answers["now"], stderr="", exit_status=0)

    monkeypatch.setattr(WindowsDnsConnector, "_run_command", answer)
    operations = await _operations()
    listed = {op_id for guide in _guides().values() for op_id in guide.operations}
    # Only this operation needs the hash. The other guides do not name it.
    assert {op for op in listed if operations[op].safety_level == "destructive"} == {
        "windns.record.remove"
    }

    call = {
        "connector_id": "windns-ssh-2016.x",
        "op_id": "windns.record.remove",
        "target": await _seed_dns_target(_TENANT_A),
        "params": {"zone": "example.test", "name": "www", "type": "A"},
    }
    await _seed_dns_target(_TENANT_B)

    preview = await preview_operation(operator(_TENANT_A), call)
    assert preview["status"] == "ok", preview
    assert preview["plan_shown"] is False
    assert "proposed_effect" not in preview
    assert preview["preview_hash"]
    other = await preview_operation(operator(_TENANT_B), call)
    assert asked == [], "the preview must not ask the DNS server"

    async def refusal(**extra: Any) -> str:
        refused = await call_operation(operator(_TENANT_A), {**call, **extra})
        assert refused["status"] == "denied", refused
        code: str = refused["extras"]["error_code"]
        return code

    bound = {"preview_hash": preview["preview_hash"]}
    # The DNS server refuses the read: MEHO sends nothing for approval.
    assert await refusal(**bound) == "blast_radius_required"
    answers["now"] = json.dumps({"ok": True, "rows": rows, "total": len(rows)})
    assert await refusal() == "preview_binding_required"
    assert await refusal(preview_hash=other["preview_hash"]) == "preview_hash_mismatch"
    assert await _approval_requests() == []

    waiting = await call_operation(operator(_TENANT_A), {**call, **bound})
    assert waiting["status"] == "awaiting_approval", waiting
    (request,) = await _approval_requests()
    assert request.tenant_id == _TENANT_A
    children = request.proposed_effect["blast_radius"]["children"]
    assert [child["rdata"] for child in children] == values

    _, change = _guides()["windns.record.safe-change"].body.split("## Change or remove")
    first, third = (re.search(rf"^{n}\. .*?(?=^\d\. )", change, re.M | re.S) for n in (1, 3))
    assert first and third
    assert "`preview_operation`" in first[0] and "approval request" in first[0]
    assert "`preview_hash`" in first[0] and "`preview_hash`" in third[0]
    assert "`windns.record.remove`" in third[0]


async def _listed(connector_id: str, tenant_id: uuid.UUID) -> list[dict[str, Any]]:
    answer = await list_operation_groups(operator(tenant_id), {"connector_id": connector_id})
    guides: list[dict[str, Any]] = answer["agent_guide"]["guides"]
    return guides


async def test_each_tenant_gets_the_whole_guide_whatever_the_other_one_has() -> None:
    await run_typed_op_registrars(embedding_service=embedding_service())
    guides = _guides()
    for connector_id, (product, version, guide_id) in SHIPPED.items():
        await seed_target(_TENANT_A, None, product=product)
        await seed_target(_TENANT_B, version, product=product)
        for tenant_id in (_TENANT_A, _TENANT_B):
            (entry,) = await _listed(connector_id, tenant_id)
            assert entry["id"] == guide_id
            # A guide that is too long for the listing comes with no body.
            assert entry["body"] == guides[guide_id].body, guide_id


async def test_a_caller_limited_to_another_connector_gets_no_guide() -> None:
    await run_typed_op_registrars(embedding_service=embedding_service())
    for connector_id in SHIPPED:
        with (
            connector_limit(frozenset({"k8s-1.x"})),
            pytest.raises(McpInvalidParamsError) as refused,
        ):
            await handle_resources_read(
                operator(_TENANT_A), {"uri": f"meho://connectors/{connector_id}/guide"}
            )
        assert refused.value.data == {"reason": "connector_not_allowed"}
