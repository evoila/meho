# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The guides of the public connectors, from Azure and BIND to Proxmox and RabbitMQ.

``tests/cross/test_connector_guides_catalog.py`` checks the operations that
every shipped guide names. This file checks what the guides below say about
them: the parameters and answer fields, and which calls wait for approval. It
also checks that each tenant gets the guide with and without a known version,
and that the delete of a pfSense rule goes as its guide says.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select, update

from meho_backplane.connectors.guides import Guide
from meho_backplane.connectors.hetzner_robot import ROBOT_CONNECTOR_ID, ROBOT_CORE_OPS
from meho_backplane.connectors.pfsense import PfSenseConnector
from meho_backplane.connectors.registry import all_connectors_v2, register_connector_v2
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import ApprovalRequest, EndpointDescriptor, OperationGroup, Target
from meho_backplane.mcp.handlers import handle_resources_read
from meho_backplane.mcp.server import McpInvalidParamsError
from meho_backplane.operations import _connector_guides as surface
from meho_backplane.operations import reset_dispatcher_caches
from meho_backplane.operations._target_connector_limit import connector_limit
from meho_backplane.operations.meta_tools import (
    call_operation,
    list_operation_groups,
    preview_operation,
)
from meho_backplane.operations.typed_register import run_typed_op_registrars
from meho_backplane.settings import get_settings
from tests._capability_label_helpers import embedding_service
from tests._robot_vswitch_fixtures import ingest_shipped_spec, make_embedding_service
from tests.connector_guide_helpers import operator, seed_target
from tests.mcp_test_fixtures import (
    isolated_registry,  # noqa: F401 — pytest-discovered autouse fixture
    required_settings_env,  # noqa: F401 — pytest-discovered autouse fixture
)

_TENANT_A = uuid.UUID("00000000-0000-0000-0000-00000000a0a0")
_TENANT_B = uuid.UUID("00000000-0000-0000-0000-00000000b0b0")

PFSENSE = "pfsense.firewall.change-rule"
NET = "net.service.find-unreachable"
GITHUB = "gh.branch.change-files"
GCLOUD = "gcloud.bucket.give-access"
HETZNER = "hetzner.vswitch.change-servers"
ENTRA = "entra.app.find-expiring-secrets"
AZURE = "azure.dns.change-record"
POSTGRES = "postgres.server.find-slowdown"
MONGODB = "mongodb.server.find-slowdown"
RABBITMQ = "rabbitmq.queue.find-backlog"
PROXMOX = "proxmox.vm.safe-change"
BIND9 = "bind9.record.safe-change"
FREEIPA = "freeipa.access.find-login-refusal"

#: Connector ID -> its product, its guide, and a version a target may have.
CONNECTORS = {
    "pfsense-ssh-2.7": ("pfsense", PFSENSE, "2.8.1-RELEASE"),
    "net-probe-1.x": ("net", NET, "1.0"),
    "gh-rest-3": ("gh", GITHUB, "2022-11-28"),
    "gcloud-rest-1.0": ("gcloud", GCLOUD, "v1"),
    ROBOT_CONNECTOR_ID: ("hetzner", HETZNER, "2026.04"),
    "entra-graph-1.0": ("entra", ENTRA, "v1.0"),
    "azure-arm-2026.10": ("azure", AZURE, "2026.10"),
    "postgres-wire-16": ("postgres", POSTGRES, "17.2"),
    "mongodb-wire-7": ("mongodb", MONGODB, "8.0.4"),
    "rabbitmq-management-3.x": ("rabbitmq", RABBITMQ, "4.1.0"),
    "proxmox-api-8.x": ("proxmox", PROXMOX, "8.4.1"),
    "bind9-ssh-9.x": ("bind9", BIND9, "9.18.24"),
    "freeipa-jsonrpc-4.x": ("freeipa", FREEIPA, "4.12.2"),
}

#: The operations that wait for approval, as the guide text says.
WAITS_FOR_APPROVAL: dict[str, set[str]] = {
    PFSENSE: {"pfsense.config.show", "pfsense.filter.rule.add", "pfsense.filter.rule.delete"},
    NET: set(),
    GITHUB: {"gh.composite.branch_commit_files"},
    GCLOUD: {"gcloud.storage.buckets.access.add", "gcloud.storage.buckets.access.remove"},
    HETZNER: {"POST:/vswitch/{vswitch-id}/server", "DELETE:/vswitch/{vswitch-id}/server"},
    ENTRA: set(),
    AZURE: {"azure.network.dns.recordset.upsert", "azure.network.dns.recordset.delete"},
    POSTGRES: set(),
    MONGODB: set(),
    RABBITMQ: {"rabbitmq.request"},
    PROXMOX: {"proxmox.api.write", "proxmox.api.get_secret"},
    BIND9: {"bind9.record.delete", "bind9.record.remove"},
    FREEIPA: {
        "freeipa.group.member.add",
        "freeipa.hbacrule.create",
        "freeipa.hbacrule.user.add",
        "freeipa.hbacrule.host.add",
        "freeipa.hbacrule.service.add",
        "freeipa.hbacrule.disable",
    },
}

#: Changes that wait for approval unless a policy rule lets them run. The guide
#: says that they "normally" wait.
NORMALLY_WAITS: dict[str, set[str]] = {BIND9: {"bind9.record.add"}}

#: MEHO's own tools, and fields and values in their answers.
_MEHO_TOOLS = {
    "blast_radius",
    "blast_radius_required",
    "denied",
    "plan_shown",
    "preview_hash",
    "preview_operation",
    "redacted_body",
    "resolved_path",
    "result_query",
    "search_operations",
}

#: Names in a guide that no contract of its operations holds.
NAMES_FROM_ELSEWHERE: dict[str, set[str]] = {
    # A system name of a network card, and the first interface of every pfSense
    PFSENSE: {"igb0", "wan"},
    # Two words of a made-up repository name
    GITHUB: {"octo", "web"},
    # The start of a bucket address, and a role of Google Cloud Storage
    GCLOUD: {"gs", "objectViewer"},
    # The word true in truncated: true
    ENTRA: {"true"},
    # Values of pg_stat_activity, a column of the guide's own SQL, and a setting
    POSTGRES: {"Lock", "active", "blocked_by", "max_connections"},
    # Values that MongoDB gives for a member and for a query plan
    MONGODB: {"ARBITER", "COLLSCAN", "PRIMARY", "SECONDARY"},
    # Connection states, a policy key (max-length) and two RabbitMQ user tags
    RABBITMQ: {"blocked", "blocking", "length", "max", "monitoring", "policymaker"},
    # Fields and values of the Proxmox API, whose answer comes back as it is
    PROXMOX: {"backup", "lock", "lxc", "migrate", "quorate", "snapname", "snapshot"},
    # Zone types, and two settings: allow-update and update-policy
    BIND9: {"allow", "primary", "secondary", "update"},
    # Attributes of a user, a host and a rule in FreeIPA
    FREEIPA: {"has_keytab", "ipaenabledflag", "krbpasswordexpiration", "nsaccountlock"},
}


@pytest.fixture(autouse=True)
def _clean_state(required_settings_env: None) -> Iterator[None]:  # noqa: F811
    reset_dispatcher_caches()
    yield
    reset_dispatcher_caches()
    get_settings.cache_clear()


def _guide(guide_id: str) -> Guide:
    return next(guide for guide in surface.shipped_guides() if guide.id == guide_id)


async def _operations() -> dict[str, EndpointDescriptor]:
    """Every operation MEHO registers at start, and the shipped Robot API spec."""
    await run_typed_op_registrars(embedding_service=embedding_service())
    await ingest_shipped_spec(make_embedding_service())
    async with get_sessionmaker()() as session:
        rows = (await session.execute(select(EndpointDescriptor))).scalars().all()
        session.expunge_all()
    return {row.op_id: row for row in rows if row.tenant_id is None}


async def _ids(connector_id: str, tenant_id: uuid.UUID) -> list[str]:
    """The guide IDs an agent gets from the group listing and from the resource."""
    listed = await list_operation_groups(operator(tenant_id), {"connector_id": connector_id})
    answer = await handle_resources_read(
        operator(tenant_id), {"uri": f"meho://connectors/{connector_id}/guide"}
    )
    guides = json.loads(answer["contents"][0]["text"])["guides"]
    assert listed["agent_guide"]["guides"] == guides
    return [entry["id"] for entry in guides]


@pytest.mark.asyncio
async def test_the_guides_are_right_about_names_and_approval() -> None:
    """A made-up field name sends an agent to a value that is never there."""
    operations = await _operations()
    for guide_id, waits in WAITS_FOR_APPROVAL.items():
        guide = _guide(guide_id)
        rows = [operations[op_id] for op_id in guide.operations]
        assert {row.op_id for row in rows if row.requires_approval} == waits, guide_id
        normally = NORMALLY_WAITS.get(guide_id, set())
        assert {row.op_id for row in rows if row.safety_level != "safe"} == waits | normally
        assert ("normally waits for approval" in guide.body) == bool(normally), guide_id
        needs_preview = any(row.safety_level == "destructive" for row in rows)
        assert ("`preview_hash`" in guide.body) == needs_preview, guide_id

        named = {
            name
            for span in re.findall(r"`([^`\n]+)`", guide.body)
            if span not in guide.operations
            for name in re.findall(r"[A-Za-z_]\w+", span)
        }
        contracts = json.dumps(
            [
                (row.description, row.parameter_schema, row.response_schema, row.llm_instructions)
                for row in rows
            ]
            # What the review of the imported Robot operations adds to them.
            + [op.llm_instructions for op in ROBOT_CORE_OPS if op.op_id in guide.operations]
        )
        unknown = named - set(re.findall(r"\w+", contracts)) - _MEHO_TOOLS
        assert unknown == NAMES_FROM_ELSEWHERE.get(guide_id, set()), guide_id


def test_the_hetzner_guide_uses_only_operations_that_meho_switches_on() -> None:
    assert set(_guide(HETZNER).operations) <= {op.op_id for op in ROBOT_CORE_OPS}


@pytest.mark.asyncio
async def test_each_tenant_gets_the_guides_with_and_without_a_known_version() -> None:
    await _operations()
    async with get_sessionmaker()() as session, session.begin():
        # An operator switches the imported Robot groups on after a review.
        await session.execute(
            update(OperationGroup)
            .where(OperationGroup.product == "hetzner")
            .values(review_status="enabled")
        )
    for connector_id, (product, guide_id, version) in CONNECTORS.items():
        assert await _ids(connector_id, _TENANT_A) == [guide_id]
        # Tenant A never probed its target. Tenant B knows the version of its own.
        await seed_target(_TENANT_A, None, product=product)
        await seed_target(_TENANT_B, version, product=product)
        for tenant_id in (_TENANT_A, _TENANT_B):
            assert await _ids(connector_id, tenant_id) == [guide_id]
    # A caller that may use one of the connectors gets no guide of the others.
    with connector_limit(frozenset({"entra-graph-1.0"})):
        assert await _ids("entra-graph-1.0", _TENANT_A) == [ENTRA]
        for connector_id in CONNECTORS.keys() - {"entra-graph-1.0"}:
            with pytest.raises(McpInvalidParamsError) as refused:
                await _ids(connector_id, _TENANT_A)
            assert refused.value.data == {"reason": "connector_not_allowed"}


_RULE_ID = "123456789"
_RULE = (
    f"<rule><tracker>{_RULE_ID}</tracker><type>block</type><interface>lan</interface>"
    "<ipprotocol>inet</ipprotocol><source><any></any></source>"
    "<destination><address>192.0.2.10</address></destination><descr>made-up rule</descr></rule>"
)


async def _pfsense_target(tenant_id: uuid.UUID) -> str:
    target_id = await seed_target(tenant_id, "2.7.2-RELEASE", product="pfsense")
    async with get_sessionmaker()() as session:
        target = await session.get(Target, target_id)
        assert target is not None
        return target.name


async def _requests() -> list[ApprovalRequest]:
    async with get_sessionmaker()() as session:
        return list((await session.execute(select(ApprovalRequest))).scalars().all())


@pytest.fixture
def pfsense(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """A made-up pfSense: the rules it has, and the commands that MEHO sent to it."""
    box = SimpleNamespace(rules=_RULE, exit_status=0, commands=[])

    async def run(self: Any, target: Any, command: str, operator: Any = None) -> Any:
        box.commands.append(command)
        xml = f"<pfsense><filter>{box.rules}</filter></pfsense>"
        return SimpleNamespace(
            stdout="" if box.exit_status else xml, stderr="", exit_status=box.exit_status
        )

    monkeypatch.setattr(PfSenseConnector, "_run_command", run)
    if ("pfsense", "2.7", "pfsense-ssh") not in all_connectors_v2():
        register_connector_v2(
            product="pfsense", version="2.7", impl_id="pfsense-ssh", cls=PfSenseConnector
        )
    return box


def _delete_call(target: str, ridentifier: str = _RULE_ID) -> dict[str, Any]:
    return {
        "connector_id": "pfsense-ssh-2.7",
        "op_id": "pfsense.filter.rule.delete",
        "target": target,
        "params": {"ridentifier": ridentifier},
    }


@pytest.mark.asyncio
async def test_only_the_approval_request_names_the_pfsense_rule(pfsense: SimpleNamespace) -> None:
    """The preview gives a hash and asks pfSense nothing. The request shows the rule."""
    await PfSenseConnector.register_operations()
    caller = operator(_TENANT_A)
    call = _delete_call(await _pfsense_target(_TENANT_A))

    preview = await preview_operation(caller, call)
    assert preview["status"] == "ok", preview
    assert preview["preview_hash"]
    assert preview["plan_shown"] is False
    assert "blast_radius" not in json.dumps(preview)
    assert "192.0.2.10" not in json.dumps(preview)
    assert pfsense.commands == []

    # Tenant B has a pfSense of its own and cannot use the target of tenant A.
    await _pfsense_target(_TENANT_B)
    other = await call_operation(
        operator(_TENANT_B), {**call, "preview_hash": preview["preview_hash"]}
    )
    assert other["status"] == "error", other
    assert pfsense.commands == []
    assert await _requests() == []

    parked = await call_operation(caller, {**call, "preview_hash": preview["preview_hash"]})
    assert parked["status"] == "awaiting_approval", parked
    assert pfsense.commands == ["cat /cf/conf/config.xml"]
    (request,) = await _requests()
    assert request.tenant_id == _TENANT_A
    rule = request.proposed_effect["blast_radius"]["object"]
    assert (rule["ridentifier"], rule["type"]) == (_RULE_ID, "block")
    assert (rule["destination"], rule["descr"]) == ("192.0.2.10", "made-up rule")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("rules", "exit_status"),
    [("", 0), (_RULE * 2, 0), (_RULE, 1)],
    ids=["no rule", "two rules with one ID", "pfSense cannot be read"],
)
async def test_no_approval_request_without_the_one_pfsense_rule(
    pfsense: SimpleNamespace, rules: str, exit_status: int
) -> None:
    """The preview is fine in each case, so the guide must not trust it."""
    pfsense.rules, pfsense.exit_status = rules, exit_status
    await PfSenseConnector.register_operations()
    caller = operator(_TENANT_A)
    call = _delete_call(await _pfsense_target(_TENANT_A))
    preview = await preview_operation(caller, call)
    assert preview["status"] == "ok", preview
    refused = await call_operation(caller, {**call, "preview_hash": preview["preview_hash"]})
    assert refused["status"] == "denied", refused
    assert refused["extras"]["error_code"] == "blast_radius_required"
    assert await _requests() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("ridentifier", ["012345678", "12345678", "", None])
async def test_the_preview_refuses_a_wrong_pfsense_rule_id(
    pfsense: SimpleNamespace, ridentifier: Any
) -> None:
    await PfSenseConnector.register_operations()
    call = _delete_call(await _pfsense_target(_TENANT_A), ridentifier)
    preview = await preview_operation(operator(_TENANT_A), call)
    assert preview["status"] == "error", preview
    assert not preview.get("preview_hash")
    assert pfsense.commands == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("connector_id", "op_id", "params", "wrong"),
    [
        (
            "proxmox-api-8.x",
            "proxmox.api.write",
            {"method": "POST", "path": "nodes/pve1/qemu/100/status/shutdown"},
            {"path": "/api2/json/nodes/pve1/qemu/100/status/shutdown"},
        ),
        (
            "bind9-ssh-9.x",
            "bind9.record.add",
            {"fqdn": "web.example.test", "ip": "192.0.2.20", "type": "A"},
            {"fqdn": ""},
        ),
        (
            "bind9-ssh-9.x",
            "bind9.record.delete",
            {"fqdn": "web.example.test", "type": "A", "rdata": "192.0.2.10"},
            {"type": None},
        ),
        (
            "freeipa-jsonrpc-4.x",
            "freeipa.group.member.add",
            {"name": "web-admins", "users": ["made-up"]},
            {"name": None},
        ),
    ],
)
async def test_the_preview_a_guide_asks_for_works_and_asks_nobody(
    connector_id: str, op_id: str, params: dict[str, Any], wrong: dict[str, Any]
) -> None:
    """The preview gives the hash, stores no approval request and keeps tenants apart."""
    await run_typed_op_registrars(embedding_service=embedding_service())
    product = CONNECTORS[connector_id][0]
    target_id = await seed_target(_TENANT_A, None, product=product)
    async with get_sessionmaker()() as session:
        target = await session.get(Target, target_id)
        assert target is not None
    call = {"connector_id": connector_id, "op_id": op_id, "target": target.name}

    preview = await preview_operation(operator(_TENANT_A), {**call, "params": params})
    assert preview["status"] == "ok", preview
    assert preview["preview_hash"]

    refused = await preview_operation(operator(_TENANT_A), {**call, "params": {**params, **wrong}})
    other = await preview_operation(operator(_TENANT_B), {**call, "params": params})
    for answer in (refused, other):
        assert answer["status"] == "error", answer
        assert not answer.get("preview_hash")
    assert await _requests() == []
