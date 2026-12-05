# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The approval request and the agent preview of the 16 newly marked writes say what the call does.

The 16 operations are ``operations/preview_needs_switch.LEVEL_MOVE_OPS``. Each
registers a sentence next to its handler
(:mod:`meho_backplane.operations.effect_sentence`). This file checks, for
each of them:

* the approval request (the card the park stores) holds the sentence, and the
  sentence names the effect;
* the agent preview (``preview_operation``, ``PREVIEW_TYPED_WRITES`` on)
  holds the same sentence, sends zero calls, makes no connector (so it reads
  no stored credential) and shows no secret value;
* the sentence says "cannot undo" exactly when the operation declares
  ``cannot_be_undone``;
* a default the call uses is in the request, with its value.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from typing import Any
from unittest.mock import patch

import pytest
import respx
from sqlalchemy import select

from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import ApprovalRequest, EndpointDescriptor
from meho_backplane.operations import dispatch, reset_dispatcher_caches
from meho_backplane.operations._request_preview import preview_dispatch
from meho_backplane.operations.dispatcher import _build_proposed_effect
from meho_backplane.operations.effect_sentence import SENTENCE_KEY
from meho_backplane.operations.preview_needs_switch import LEVEL_MOVE_OPS
from meho_backplane.operations.typed_register import clear_typed_op_snapshot
from meho_backplane.policy.store import connector_id_of
from meho_backplane.settings import get_settings
from tests.approval_table import register_all_descriptors
from tests.cross.test_op_texts_match_declared_attributes import CAN_BE_UNDONE
from tests.test_operations_request_preview import _FakeTarget

_TENANT = uuid.UUID("00000000-0000-0000-0000-000000007834")

#: The caller's token. It must show nowhere.
_RAW_JWT = "<test-raw-jwt-7834>"

#: For each operation: the params of the call, and words the sentence must
#: hold because they name what the call does.
_CASES: dict[str, tuple[dict[str, Any], tuple[str, ...]]] = {
    "bind9.config.reload": ({}, ("read its config files", "stops being served")),
    "gh.composite.sub_issue_move": (
        {
            "owner": "example-org",
            "repo": "example-repo",
            "issue_number": 80,
            "sub_issue_number": 88,
        },
        ("Moves the issue #88", "parent issue #80", "leaves its old parent"),
    ),
    "hyperv.power.stop": ({"vm_name": "vm-a"}, ("Stops the virtual machine vm-a", "shut down")),
    "linux.service.control": (
        {"action": "stop", "unit": "nginx.service"},
        ("systemctl stop nginx.service", "The unit stops"),
    ),
    "msad.computer.unjoin": (
        {"identity": "PC-01"},
        ("Disables the computer account PC-01", "does not take the machine out of the domain"),
    ),
    "msad.user.disable": (
        {"identity": "jdoe"},
        ("Disables the user account jdoe", "can no longer sign in"),
    ),
    "mssql.backup.database": (
        {"database": "sales", "path": "D:\\backup\\sales.bak"},
        ("Backs up the database sales", "are overwritten"),
    ),
    "pfsense.route.static.add": (
        {"network": "10.9.0.0/24", "gateway": "WAN_GW"},
        ("Adds a static route to 10.9.0.0/24", "gateway WAN_GW"),
    ),
    "topology.annotate": (
        {"from_name": "svc-a", "kind": "depends-on", "to_name": "db-a"},
        ("Adds the link 'svc-a depends-on db-a'", "changes nothing on any target"),
    ),
    "topology.bulk_import": (
        {
            "rows": [
                {"from_name": "a", "kind": "depends-on", "to_name": "b"},
                {"from_name": "c", "kind": "depends-on", "to_name": "d"},
            ]
        },
        ("Adds 2 links", "or none"),
    ),
    "topology.create_node": (
        {"kind": "dns-record", "name": "www"},
        ("Adds the node 'www' of kind dns-record", "changes nothing on any target"),
    ),
    "topology.delete_node": (
        {"node_id": "8d0b8a5e-8a4e-4c55-9d1f-0b8e0c1d7834"},
        ("Deletes the node", "for good"),
    ),
    "topology.unannotate": (
        {"edge_id": "3f2d0f1e-4b8a-4c1e-9a55-0e2b7c9d7834"},
        ("Deletes the link 3f2d0f1e-4b8a-4c1e-9a55-0e2b7c9d7834", "for good"),
    ),
    "winsrv.localuser.set": (
        {"name": "svc-backup", "enabled": False},
        ("Changes the local user svc-backup", "disables the account"),
    ),
    "winsrv.service.stop": ({"name": "Spooler"}, ("Stops the Windows service Spooler",)),
    "winsrv.storage.disk.format": (
        {"disk_number": 2},
        ("initialises the disk", "makes one partition", "formats that partition as NTFS"),
    ),
}


@pytest.fixture(autouse=True)
def _settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    clear_typed_op_snapshot()
    reset_dispatcher_caches()
    yield
    clear_typed_op_snapshot()
    get_settings.cache_clear()
    reset_dispatcher_caches()


def _operator(kind: PrincipalKind) -> Operator:
    return Operator(
        sub=f"{kind.value}:sentence",
        name=None,
        email=None,
        raw_jwt=_RAW_JWT,
        tenant_id=_TENANT,
        tenant_role=TenantRole.TENANT_ADMIN,
        principal_kind=kind,
        client_id="agent:sentence" if kind is PrincipalKind.AGENT else None,
    )


async def _rows() -> dict[str, EndpointDescriptor]:
    rows = {
        d.op_id: d
        for d in await register_all_descriptors()
        if d.tenant_id is None and (connector_id_of(d), d.op_id) in LEVEL_MOVE_OPS
    }
    assert set(rows) == set(_CASES) == {op_id for _, op_id in LEVEL_MOVE_OPS}
    return rows


def _target(row: EndpointDescriptor) -> _FakeTarget:
    return _FakeTarget(product=row.product, version=row.version, name="t1", host="t1.test")


def _check_sentence(row: EndpointDescriptor, sentence: Any, words: tuple[str, ...]) -> None:
    assert isinstance(sentence, str), row.op_id
    for word in words:
        assert word in sentence, (row.op_id, word, sentence)
    if row.cannot_be_undone is False:
        assert "cannot" not in sentence, (row.op_id, sentence)
    else:
        assert "cannot" in sentence and not CAN_BE_UNDONE.search(sentence), (row.op_id, sentence)


@pytest.mark.asyncio
@pytest.mark.parametrize("op_id", sorted(_CASES))
async def test_the_approval_request_says_what_the_call_does(op_id: str) -> None:
    row = (await _rows())[op_id]
    params, words = _CASES[op_id]
    with respx.mock(assert_all_called=False) as router:
        effect = await _build_proposed_effect(
            op_id=op_id,
            connector_id=connector_id_of(row),
            descriptor=row,
            operator=_operator(PrincipalKind.USER),
            target=_target(row),
            params=dict(params),
        )
    assert router.calls.call_count == 0
    assert effect is not None
    _check_sentence(row, effect["preview"][SENTENCE_KEY], words)


@pytest.mark.asyncio
@pytest.mark.parametrize("op_id", sorted(_CASES))
async def test_the_agent_preview_says_it_sends_nothing_and_shows_no_secret(
    monkeypatch: pytest.MonkeyPatch, op_id: str
) -> None:
    row = (await _rows())[op_id]
    params, words = _CASES[op_id]
    monkeypatch.setenv("PREVIEW_TYPED_WRITES", "true")
    get_settings.cache_clear()
    reset_dispatcher_caches()
    # No connector is made, so no stored credential of the target is read.
    no_connector = patch(
        "meho_backplane.operations.dispatcher._resolve_connector_instance",
        side_effect=AssertionError("the preview made a connector"),
    )
    with respx.mock(assert_all_called=False) as router, no_connector:
        answer = await preview_dispatch(
            operator=_operator(PrincipalKind.AGENT),
            connector_id=connector_id_of(row),
            op_id=op_id,
            target=_target(row),
            params=dict(params),
        )
    assert router.calls.call_count == 0
    assert answer["status"] == "ok", (answer.get("error"), answer.get("extras"))
    assert answer["plan_shown"] is True
    _check_sentence(row, answer["proposed_effect"]["preview"][SENTENCE_KEY], words)
    assert _RAW_JWT not in json.dumps(answer, default=str)


@pytest.mark.asyncio
async def test_a_secret_shaped_value_is_hidden_in_the_sentence_and_the_echo() -> None:
    row = (await _rows())["winsrv.localuser.set"]
    # A made-up token, put together here so a secret scan of the file sees no token.
    token = "Bearer " + ".".join(("eyJhbGciOiJIUzI1NiJ9", "eyJzdWIiOiI3ODM0In0", "c2lnLTc4MzQ"))
    effect = await _build_proposed_effect(
        op_id=row.op_id,
        connector_id=connector_id_of(row),
        descriptor=row,
        operator=_operator(PrincipalKind.USER),
        target=_target(row),
        params={"name": "svc-backup", "description": token},
    )
    assert effect is not None
    assert "eyJzdWIiOiI3ODM0In0" not in json.dumps(effect)
    assert "Changes the local user svc-backup" in effect["preview"][SENTENCE_KEY]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("op_id", "params", "default", "words"),
    [
        ("hyperv.power.stop", {"vm_name": "vm-a"}, {"mode": "shutdown"}, "with mode shutdown"),
        (
            "pfsense.route.static.add",
            {"network": "10.9.0.5/24", "gateway": "WAN_GW"},
            {"descr": "meho: static route 10.9.0.0/24"},
            "'meho: static route 10.9.0.0/24'",
        ),
        (
            "winsrv.storage.disk.format",
            {"disk_number": 2},
            {"filesystem": "NTFS", "force": False},
            "as NTFS",
        ),
        (
            "linux.service.control",
            {"action": "restart", "unit": "nginx.service"},
            {"daemon_reload": False},
            "Runs systemctl restart",
        ),
    ],
)
async def test_a_default_the_call_uses_is_in_the_request(
    op_id: str, params: dict[str, Any], default: dict[str, Any], words: str
) -> None:
    row = (await _rows())[op_id]
    effect = await _build_proposed_effect(
        op_id=op_id,
        connector_id=connector_id_of(row),
        descriptor=row,
        operator=_operator(PrincipalKind.USER),
        target=_target(row),
        params=dict(params),
    )
    assert effect is not None
    card = effect["preview"]
    for key, value in default.items():
        assert card["params_echo"][key] == value, (op_id, key)
    assert words in card[SENTENCE_KEY]


@pytest.mark.asyncio
async def test_a_sent_value_wins_over_the_default() -> None:
    row = (await _rows())["hyperv.power.stop"]
    effect = await _build_proposed_effect(
        op_id=row.op_id,
        connector_id=connector_id_of(row),
        descriptor=row,
        operator=_operator(PrincipalKind.USER),
        target=_target(row),
        params={"vm_name": "vm-a", "mode": "turnoff"},
    )
    assert effect is not None
    assert effect["preview"]["params_echo"]["mode"] == "turnoff"
    assert "data the guest did not save is lost" in effect["preview"][SENTENCE_KEY]


@pytest.mark.asyncio
async def test_a_parked_call_stores_the_sentence_on_its_approval_request() -> None:
    """The whole call: an agent's ``topology.delete_node`` waits; its request holds the sentence."""
    await _rows()
    params = {"node_id": "8d0b8a5e-8a4e-4c55-9d1f-0b8e0c1d7834"}
    result = await dispatch(
        operator=_operator(PrincipalKind.AGENT),
        connector_id="topology-graph-1.x",
        op_id="topology.delete_node",
        target=None,
        params=params,
    )
    assert result.status == "awaiting_approval", result.error
    async with get_sessionmaker()() as session:
        row = (await session.execute(select(ApprovalRequest))).scalars().one()
    sentence = row.proposed_effect["preview"][SENTENCE_KEY]
    assert "Deletes the node 8d0b8a5e-8a4e-4c55-9d1f-0b8e0c1d7834" in sentence
    assert "for good" in sentence
