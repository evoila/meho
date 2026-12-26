# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``policy.read``: an Admin's own assistant reads the policy of the tenant.

* Who may read: an Admin or a platform admin, in the web console or with
  their own token. Agent, service and runner logins, a hosted agent run, a
  login MEHO's own code builds, a Reader and an Operator are refused, and
  the refusal holds no part of a policy. The same holds for a large answer
  that was stored and is read back with ``result_query``.
* The answer holds the caller's tenant only. A second tenant and the
  install's own texts never show.
* A stored policy that MEHO cannot read is an error.
* A made-up secret in the policy is in no answer, error, log or audit row.
* The whole way: read, draft, ask with ``policy.apply``, approve, read again.
"""

from __future__ import annotations

import json
import uuid
from typing import Any
from unittest.mock import AsyncMock

import pytest
import respx
import structlog
import yaml
from fastapi.testclient import TestClient
from sqlalchemy import select

from meho_backplane.auth.delegation import actor_delegation
from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.connectors.policy.read import (
    HIDDEN_VALUES_NOTE,
    POLICY_READ_OP_ID,
    READ_NEEDS_PERSON,
    READ_NEEDS_TENANT,
    STORED_POLICY_NOT_READABLE,
    policy_read,
    policy_read_refusal,
    register_policy_read_operation,
)
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import ApprovalRequest, AuditLog, Tenant, TenantPolicy
from meho_backplane.operations import dispatcher, result_query
from meho_backplane.operations.dispatcher import dispatch
from meho_backplane.operations.jsonflux_reducer import JsonFluxReducer
from meho_backplane.policy import service as policy_service
from meho_backplane.policy.document import file_sha256
from meho_backplane.policy.service import PolicyExportError, stored_policy_sha256

from . import _install_limits_helpers as h
from ._agent_grants import give_read_everything
from ._install_limits_helpers import (
    client_fixture,  # noqa: F401
    embedding_fixture,  # noqa: F401
    switch_on_fixture,  # noqa: F401
)
from ._oidc_jwt_helpers import make_rsa_keypair, mint_token, mock_discovery_and_jwks, public_jwks
from ._result_store_helpers import MemoryResultStore
from ._targets_helpers import (
    _empty_connector_registry,  # noqa: F401
    _isolated_jwks_cache,  # noqa: F401
    _settings_env,  # noqa: F401
)

_KEYPAIR = make_rsa_keypair("kid-policy-read")
_OTHER_TENANT = uuid.UUID("99999999-9999-4999-8999-999999999999")
_AGENT = "agent:reader"
_SECRET = "made-up-" + "value-Zx81Qq"

_DOCUMENT: dict[str, Any] = {
    "description": "Rules of the network team",
    "classifications": [{"match": {"connector": "inslim-1.x"}, "category": "network"}],
    "agents": [
        {
            "name": "helper",
            "caller": "personal_agent",
            "roles": ["Admin", "Operator"],
            "up_to": "dangerous",
        },
        {
            "name": "only-one-connector",
            "caller": "service_agent",
            "roles": ["Operator"],
            "up_to": "caution",
            "connectors": ["inslim-1.x"],
        },
    ],
    "approvals": {
        "levels": {"caution": "Admin"},
        "operations": [{"op_id": "inslim.vm.restart", "approver": "Admin", "preview": False}],
    },
}


@pytest.fixture(autouse=True)
async def _ops(_settings_env: None, switch_on: None, embedding: AsyncMock) -> None:  # noqa: F811
    await h.setup_ops(embedding)
    await register_policy_read_operation(embedding_service=embedding)


def _operator(**changes: Any) -> Operator:
    """A tenant admin who is no platform admin, with their own token."""
    base: dict[str, Any] = {
        "sub": "tenant-admin-a",
        "tenant_id": h.TENANT,
        "tenant_role": TenantRole.TENANT_ADMIN,
        "raw_jwt": "header.payload.signature",
        "token_checked": True,
    }
    return Operator(**{**base, **changes})


async def _store(tenant_id: uuid.UUID | None, document: Any) -> None:
    async with get_sessionmaker()() as session, session.begin():
        if tenant_id is not None and await session.get(Tenant, tenant_id) is None:
            session.add(Tenant(id=tenant_id, slug=f"t-{tenant_id.hex[:8]}", name="A tenant"))
            await session.flush()
        session.add(TenantPolicy(tenant_id=tenant_id, document=document, set_by_sub="fixture"))


async def _read(operator: Operator, params: dict[str, Any] | None = None) -> Any:
    return await dispatch(
        operator=operator,
        connector_id=h.CONNECTOR,
        op_id=POLICY_READ_OP_ID,
        target=None,
        params=params or {},
    )


async def _audit_text() -> str:
    """Every column of every audit row and waiting request, as text."""
    async with get_sessionmaker()() as session:
        rows = [
            *(await session.execute(select(AuditLog))).scalars(),
            *(await session.execute(select(ApprovalRequest))).scalars(),
        ]
    assert rows
    return json.dumps(
        [{c.name: getattr(row, c.key) for c in row.__table__.columns} for row in rows], default=str
    )


# ---------------------------------------------------------------------------
# Who may read
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "changes",
    [
        {},
        {"web_session": True},
        {"platform_admin": True, "tenant_role": TenantRole.READ_ONLY},
    ],
    ids=["own-token", "web-console", "platform-admin"],
)
async def test_an_admin_reads_the_policy(changes: dict[str, Any]) -> None:
    await _store(h.TENANT, _DOCUMENT)
    result = await _read(_operator(**changes))
    assert result.status == "ok", result
    assert yaml.safe_load(result.result["policy_file"]) == {"policy": "v1", **_DOCUMENT}


@pytest.mark.parametrize(
    "changes",
    [
        {"principal_kind": PrincipalKind.AGENT, "client_id": _AGENT, "sub": _AGENT},
        {"principal_kind": PrincipalKind.SERVICE, "client_id": "pipeline"},
        {"principal_kind": PrincipalKind.SERVICE, "client_id": "pipeline", "platform_admin": True},
        {"principal_kind": PrincipalKind.RUNNER, "runner_id": uuid.uuid4()},
        {"token_checked": False},
        {"in_code_kind": "system"},
    ],
    ids=["agent", "service", "service-platform-admin", "runner", "built-in-code", "system"],
)
async def test_a_login_that_is_no_person_is_refused_with_the_admin_role(
    changes: dict[str, Any],
) -> None:
    """Refused at once: no policy, no empty policy, and no request that waits."""
    await _store(h.TENANT, _DOCUMENT)
    await give_read_everything(h.TENANT, _AGENT)
    operator = _operator(**changes)
    result = await _read(operator)
    assert result.status == "denied", result
    assert READ_NEEDS_PERSON in str(result.error)
    assert not result.result
    assert "Rules of the network team" not in str(result)
    assert await h.requests() == []
    with pytest.raises(PermissionError, match="Only a person"):
        await policy_read(operator, None, {})


@pytest.mark.parametrize("changes", [{}, {"web_session": True}, {"platform_admin": True}])
async def test_a_hosted_run_that_an_admin_started_is_refused(changes: dict[str, Any]) -> None:
    await _store(h.TENANT, _DOCUMENT)
    await give_read_everything(h.TENANT, _AGENT)
    operator = _operator(**changes)
    with actor_delegation(_AGENT):
        result = await _read(operator)
        assert policy_read_refusal(operator, {}) == READ_NEEDS_PERSON
        with pytest.raises(PermissionError, match="Only a person"):
            await policy_read(operator, None, {})
    assert result.status == "denied", result
    assert not result.result
    assert "Rules of the network team" not in str(result)


@pytest.mark.parametrize("role", [TenantRole.READ_ONLY, TenantRole.OPERATOR])
@pytest.mark.parametrize("web", [True, False], ids=["console", "token"])
async def test_a_person_below_the_admin_role_is_refused(role: TenantRole, web: bool) -> None:
    await _store(h.TENANT, _DOCUMENT)
    operator = _operator(tenant_role=role, web_session=web)
    result = await _read(operator)
    assert result.status == "denied", result
    assert "needs the Admin role" in str(result.error)
    assert not result.result
    with pytest.raises(PermissionError, match="needs the Admin role"):
        await policy_read(operator, None, {})


async def test_a_person_without_a_chosen_tenant_is_refused() -> None:
    await _store(h.TENANT, _DOCUMENT)
    operator = _operator(tenant_chosen=False)
    assert policy_read_refusal(operator, {}) == READ_NEEDS_TENANT
    result = await _read(operator)
    assert result.status == "denied", result
    assert not result.result
    with pytest.raises(PermissionError, match="Choose a tenant first"):
        await policy_read(operator, None, {})


# ---------------------------------------------------------------------------
# One tenant only
# ---------------------------------------------------------------------------


async def test_each_admin_reads_only_the_own_tenant() -> None:
    await _store(h.TENANT, {"description": "text of tenant one", "classifications": []})
    await _store(_OTHER_TENANT, {"description": "text of tenant two", "classifications": []})
    await _store(
        None,
        {
            "description": "text of the install",
            "classifications": [
                {"match": {"connector": "hidden-from-tenants-1.x"}, "category": "network"}
            ],
            "limits": {"personal_agent": "caution"},
        },
    )
    one = await _read(_operator())
    two = await _read(_operator(tenant_id=_OTHER_TENANT, sub="tenant-admin-b"))
    assert "text of tenant one" in one.result["policy_file"]
    assert "text of tenant two" in two.result["policy_file"]
    assert one.result["based_on"] != two.result["based_on"]
    assert "tenant two" not in str(one) and str(_OTHER_TENANT) not in str(one)
    assert "tenant one" not in str(two) and str(h.TENANT) not in str(two)
    for answer in (str(one), str(two)):
        assert "text of the install" not in answer
        assert "hidden-from-tenants" not in answer
    # The outer limit of the install shows, as on the Policy page of the console.
    assert one.result["summary"]["outer_limits"] == {
        "personal_agent": "caution",
        "service_agent": "safe",
    }


@pytest.mark.parametrize(
    "params",
    [{"tenant_id": str(_OTHER_TENANT)}, {"scope": "install"}, {"tenant": None}],
    ids=["tenant-id", "install", "null"],
)
async def test_no_parameter_names_another_tenant_or_the_install(params: dict[str, Any]) -> None:
    await _store(_OTHER_TENANT, {"description": "text of tenant two", "classifications": []})
    result = await _read(_operator(platform_admin=True), params)
    assert result.status == "error", result
    assert "text of tenant two" not in str(result)


async def test_a_tenant_without_a_policy_says_so() -> None:
    """Also when another tenant has one: nothing of it shows."""
    await _store(_OTHER_TENANT, _DOCUMENT)
    result = await _read(_operator())
    assert result.status == "ok", result
    assert result.result["stored"] is False
    assert yaml.safe_load(result.result["policy_file"]) == {"policy": "v1", "classifications": []}
    assert set(result.result["summary"]["counts"].values()) == {0}


# ---------------------------------------------------------------------------
# The summary, and a policy that cannot be read
# ---------------------------------------------------------------------------


async def test_the_summary_says_what_runs_inside_the_limits() -> None:
    await _store(None, {"classifications": [], "limits": {"personal_agent": "caution"}})
    await _store(h.TENANT, _DOCUMENT)
    result = await _read(_operator())
    assert result.result["summary"] == {
        "agents_run_at_once_up_to": {
            # The rule says dangerous; the outer limit is caution.
            "personal_agent": {"Reader": "safe", "Operator": "caution", "Admin": "caution"},
            # The rule names one connector, so it does not count in general.
            "service_agent": {"Reader": "safe", "Operator": "safe", "Admin": "safe"},
        },
        "outer_limits": {"personal_agent": "caution", "service_agent": "safe"},
        "stricter_approvers": {"caution": "Admin"},
        "counts": {
            "classifications": 1,
            "agent_rules": 2,
            "agent_rules_for_named_connectors": 1,
            "operations_that_always_wait": 1,
            "bindings": 0,
            "risk_level_edits": 0,
        },
    }
    assert result.result["has_hidden_values"] is False
    assert result.result["note"] is None


@pytest.mark.parametrize(
    "document",
    [
        ["not", "a", "mapping"],
        [],
        "text",
        123,
        {"classifications": "not a list"},
        {"classifications": 123},
        {"classifications": True},
        {"classifications": [None]},
        {"classifications": [123]},
        {"classifications": [], "routing": 123},
        {"routing": 123},
        {"routing": True},
        {"classifications": [], "bindings": 123},
        {"classifications": [], "taxonomy": {"categories": 123}},
        {"classifications": [], "agents": [{"name": ["x"]}]},
        {"classifications": [], "agents": "all"},
        {"classifications": [], "approvals": "none"},
        {"classifications": [], "approvals": {"levels": {"caution": _SECRET}}},
        # The export leaves out an empty value, so these must fail before it.
        {"classifications": False},
        {"classifications": 0},
        {"classifications": ""},
        {"classifications": {}},
        {"routing": False},
        {"routing": 0},
        {"routing": ""},
        {"routing": {}},
        {"bindings": False},
        {"bindings": 0},
        {"bindings": ""},
        {"bindings": {}},
        {"taxonomy": False},
        {"taxonomy": ""},
        {"taxonomy": []},
        {"taxonomy": {"categories": ""}},
        {"agents": False},
        {"agents": ""},
        {"approvals": False},
        {"approvals": []},
        {"limits": ""},
        {"limits": []},
    ],
)
async def test_a_stored_policy_that_cannot_be_read_is_an_error(document: Any) -> None:
    """The console Admin asks: a broken approvals part makes a token's call wait."""
    await _store(h.TENANT, document)
    operator = _operator(web_session=True)
    with pytest.raises(ValueError, match="cannot read the stored policy") as caught:
        await policy_read(operator, None, {})
    assert str(caught.value) == STORED_POLICY_NOT_READABLE
    result = await _read(operator)
    assert result.status != "ok", result
    assert not (result.result or {}).get("policy_file")
    assert _SECRET not in str(result)


_BINDING = {"match": {"group": "/Made-Up/Network"}, "kind": "Operators", "categories": ["network"]}


@pytest.mark.parametrize(
    ("document", "bindings"),
    [
        ({}, 0),
        ({"classifications": [], "routing": [], "bindings": [], "agents": []}, 0),
        (dict.fromkeys(("classifications", "routing", "bindings", "taxonomy", "agents")), 0),
        ({"classifications": [], "bindings": [_BINDING]}, 1),
    ],
    ids=["no-parts", "empty-lists", "null-parts", "a-binding"],
)
async def test_an_empty_part_and_a_list_of_bindings_are_readable(
    document: dict[str, Any], bindings: int
) -> None:
    await _store(h.TENANT, document)
    answer = await policy_read(_operator(), None, {})
    assert answer["stored"] is True
    assert answer["summary"]["counts"]["bindings"] == bindings
    assert yaml.safe_load(answer["policy_file"]).get("bindings", []) == [_BINDING][:bindings]


@pytest.mark.parametrize(
    "document",
    [
        ["not", "a", "mapping"],
        [],
        "text",
        {"classifications": [], "approvals": "none"},
        {"classifications": [], "limits": "broken"},
        {"classifications": [], "limits": []},
        {"classifications": [], "limits": False},
        {"classifications": [], "limits": {"personal_agent": _SECRET}},
        {"classifications": [], "limits": {"personal_agent": "destructive"}},
        {"classifications": [], "limits": {"service_agent": 1}},
        {"classifications": [], "limits": {"unknown_agent": "safe"}},
        {
            "classifications": [],
            "limits": {"personal_agent": "safe", "personal_agent_up_to": "safe"},
        },
    ],
)
async def test_an_install_policy_that_cannot_be_read_is_an_error(document: Any) -> None:
    """Never the limit ``safe`` that a decision falls back to."""
    await _store(None, document)
    await _store(h.TENANT, _DOCUMENT)
    operator = _operator(web_session=True)
    with pytest.raises(ValueError, match="cannot read the stored policy") as caught:
        await policy_read(operator, None, {})
    assert str(caught.value) == STORED_POLICY_NOT_READABLE
    result = await _read(operator)
    assert result.status != "ok", result
    assert not (result.result or {}).get("policy_file")
    assert _SECRET not in str(result)


@pytest.mark.parametrize("limits", [{}, {"limits": None}, {"limits": {}}])
async def test_an_install_policy_without_limits_shows_the_default(limits: dict[str, Any]) -> None:
    await _store(None, {"classifications": [], **limits})
    answer = await policy_read(_operator(), None, {})
    assert answer["summary"]["outer_limits"] == {"personal_agent": "safe", "service_agent": "safe"}


async def test_a_policy_too_large_for_an_export_keeps_its_own_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _store(h.TENANT, _DOCUMENT)
    monkeypatch.setattr(policy_service, "MAX_POLICY_BYTES", 10)
    with pytest.raises(PolicyExportError) as caught:
        await policy_read(_operator(), None, {})
    assert str(caught.value) == policy_service.POLICY_TOO_LARGE_TO_EXPORT


_LARGE = [
    {"match": {"connector": f"made-up-{n:03d}-1.x"}, "category": "network"} for n in range(200)
]


@pytest.fixture
def result_store(monkeypatch: pytest.MonkeyPatch) -> MemoryResultStore:
    store = MemoryResultStore()
    monkeypatch.setattr(dispatcher, "_DEFAULT_REDUCER", JsonFluxReducer(store=store))
    monkeypatch.setattr(result_query, "get_result_handle_store", lambda: store)
    return store


async def test_a_large_policy_is_read_whole_by_its_reader_only(
    result_store: MemoryResultStore,
) -> None:
    """The file is too large for the answer: it is behind a link to the stored result."""
    entries = _LARGE
    await _store(h.TENANT, {"classifications": entries})
    result = await _read(_operator())
    assert result.status == "ok", result
    assert "made-up-199" not in str(result.result)
    async with get_sessionmaker()() as session:
        assert result.result["based_on"] == await stored_policy_sha256(session, "tenant", h.TENANT)
    text, spec = "", result_query.ResultQuerySpec(path="/policy_file")
    while True:
        part = await result_query.run_result_query(
            _operator(), result.handle.handle_id, spec, offset=len(text), limit=5000
        )
        text += part["value"]
        if not part["truncated"]:
            break
    assert yaml.safe_load(text)["classifications"] == entries
    for other in (_operator(sub="tenant-admin-b"), _operator(tenant_id=_OTHER_TENANT)):
        with pytest.raises(result_query.ResultHandleNotFoundError):
            await result_query.run_result_query(other, result.handle.handle_id, spec)


async def _refused_read_back(operator: Operator, handle_id: uuid.UUID) -> None:
    """Every way to read the stored answer is a miss, and the miss shows nothing."""
    path = result_query.ResultQuerySpec(path="/policy_file")
    rows = result_query.ResultQuerySpec(select=["policy_file"])
    for read in (
        lambda: result_query.run_result_query(operator, handle_id, path),
        lambda: result_query.run_result_query(operator, handle_id, path, for_agent=True),
        lambda: result_query.run_result_query(operator, handle_id, rows),
        lambda: result_query.read_result_window(operator, handle_id),
    ):
        with pytest.raises(result_query.ResultHandleNotFoundError) as caught:
            await read()
        assert "made-up-" not in str(caught.value)


@pytest.mark.parametrize(
    "changes",
    [
        {"tenant_role": TenantRole.OPERATOR},
        {"tenant_role": TenantRole.READ_ONLY, "web_session": True},
        {"principal_kind": PrincipalKind.SERVICE, "client_id": "pipeline"},
        {"principal_kind": PrincipalKind.AGENT, "client_id": _AGENT},
        {"token_checked": False},
        {"tenant_chosen": False},
    ],
    ids=["now-operator", "now-reader", "service", "agent", "built-in-code", "no-chosen-tenant"],
)
async def test_a_stored_policy_answer_checks_its_reader_again(
    result_store: MemoryResultStore, changes: dict[str, Any]
) -> None:
    """The ``sub`` is the one of the Admin who read the policy, and still there is no answer."""
    await _store(h.TENANT, {"classifications": _LARGE})
    result = await _read(_operator())
    await _refused_read_back(_operator(**changes), result.handle.handle_id)


@pytest.mark.parametrize("changes", [{}, {"web_session": True}, {"platform_admin": True}])
async def test_a_hosted_run_cannot_read_the_stored_answer_of_its_admin(
    result_store: MemoryResultStore, changes: dict[str, Any]
) -> None:
    await _store(h.TENANT, {"classifications": _LARGE})
    operator = _operator(**changes)
    handle_id = (await _read(operator)).handle.handle_id
    with actor_delegation(_AGENT):
        await _refused_read_back(operator, handle_id)
        # The answer of an operation without this check stays readable in the run.
        other = uuid.uuid4()
        assert await result_store.spill_document(
            tenant_id=h.TENANT,
            operator_sub=operator.sub,
            handle_id=other,
            op_id="test.op",
            document={"policy_file": "plain"},
            ttl_seconds=60,
        )
        spec = result_query.ResultQuerySpec(path="/policy_file")
        assert (await result_query.run_result_query(operator, other, spec))["value"] == "plain"
    # After the run the Admin reads it as before.
    part = await result_query.run_result_query(operator, handle_id, spec)
    assert "made-up-000" in part["value"]


# ---------------------------------------------------------------------------
# A made-up secret
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "document",
    [
        {"description": f"password={_SECRET}", "classifications": []},
        {
            "classifications": [
                {"match": {"connector": "inslim-1.x"}, "labels": {"password": _SECRET}}
            ]
        },
    ],
    ids=["description", "label"],
)
async def test_a_secret_in_the_policy_shows_nowhere(document: dict[str, Any]) -> None:
    await _store(h.TENANT, document)
    with structlog.testing.capture_logs() as logs:
        good = await _read(_operator())
        refused = await _read(_operator(tenant_role=TenantRole.OPERATOR))
        wrong = await _read(_operator(), {"scope": "install"})
    assert good.status == "ok", good
    assert good.result["has_hidden_values"] is True
    assert good.result["note"] == HIDDEN_VALUES_NOTE
    assert "[REDACTED" in good.result["policy_file"]
    for text in (str(good), str(refused), str(wrong), str(logs), await _audit_text()):
        assert _SECRET not in text


async def test_every_read_and_every_refusal_has_its_audit_row() -> None:
    await _store(h.TENANT, _DOCUMENT)
    await _read(_operator())
    await _read(_operator(tenant_role=TenantRole.OPERATOR, sub="operator-a"))
    await _read(_operator(principal_kind=PrincipalKind.SERVICE, client_id="p", sub="service-a"))
    rows = {row.operator_sub: row for row in await h.audit_rows("DISPATCH", POLICY_READ_OP_ID)}
    assert set(rows) == {"tenant-admin-a", "operator-a", "service-a"}
    assert {row.tenant_id for row in rows.values()} == {h.TENANT}
    assert rows["service-a"].policy_rule == "gate:requester_check"


# ---------------------------------------------------------------------------
# The whole way: read, draft, ask, approve, read again
# ---------------------------------------------------------------------------


def _bearer(sub: str = "tenant-admin-a", **claims: Any) -> str:
    return h.token(_KEYPAIR, sub=sub, platform_admin=False, **claims)


def _call(client: TestClient, bearer: str, op_id: str, params: dict[str, Any]) -> Any:
    response = client.post(
        "/api/v1/operations/call",
        json={"connector_id": h.CONNECTOR, "op_id": op_id, "params": params},
        headers={"Authorization": f"Bearer {bearer}"},
    )
    assert response.status_code == 200, response.text
    return response.json()


def _draft(read: dict[str, Any]) -> dict[str, Any]:
    """The change an assistant drafts: one more rule, and every other entry as it is."""
    document = yaml.safe_load(read["policy_file"])
    document["agents"].append(
        {"name": "drafted", "caller": "personal_agent", "roles": ["Admin"], "up_to": "safe"}
    )
    text = yaml.safe_dump(document, sort_keys=False)
    return {
        "scope": "tenant",
        "file": text,
        "file_sha256": file_sha256(text.encode()),
        "based_on": read["based_on"],
    }


async def test_an_assistant_reads_drafts_and_asks_and_the_admin_approves(
    client: TestClient,
) -> None:
    await _store(None, {"classifications": [], "limits": {"personal_agent": "dangerous"}})
    small = {**_DOCUMENT, "agents": _DOCUMENT["agents"][:1]}
    await _store(h.TENANT, small)
    with respx.mock as router:
        mock_discovery_and_jwks(router, public_jwks(_KEYPAIR))
        read = _call(client, _bearer(), POLICY_READ_OP_ID, {})
        assert read["status"] == "ok", read
        shown = client.post(
            "/api/v1/operations/preview",
            json={
                "connector_id": h.CONNECTOR,
                "op_id": "policy.apply",
                "params": _draft(read["result"]),
            },
            headers={"Authorization": f"Bearer {_bearer()}"},
        ).json()
        added = shown["proposed_effect"]["preview"]["diff"]["agents"]["added"]
        assert [item["entry"]["name"] for item in added] == ["drafted"], shown
        assert await h.requests() == []
        asked = _call(client, _bearer(), "policy.apply", _draft(read["result"]))
        assert asked["status"] == "awaiting_approval", asked
        # Nothing changed yet.
        assert _call(client, _bearer(), POLICY_READ_OP_ID, {})["result"] == read["result"]
        (request,) = await h.pending_requests()
        clicked = await h.console_approve(
            client, _KEYPAIR, request.id, sub="tenant-admin-a", platform_admin=False
        )
        assert clicked.status_code == 200, clicked.text
        after = _call(client, _bearer(), POLICY_READ_OP_ID, {})["result"]
        # A second draft from the first answer is out of date now.
        late = _call(client, _bearer(), "policy.apply", _draft(read["result"]))
    document = yaml.safe_load(after["policy_file"])
    assert [rule["name"] for rule in document["agents"]] == ["helper", "drafted"]
    assert document["classifications"] == small["classifications"]
    assert document["approvals"] == small["approvals"]
    assert after["based_on"] != read["result"]["based_on"]
    async with get_sessionmaker()() as session:
        assert after["based_on"] == await stored_policy_sha256(session, "tenant", h.TENANT)
    assert late["status"] != "awaiting_approval", late
    assert "The policy changed" in str(late["error"])


@pytest.mark.parametrize("kind", ["agent", "service"])
async def test_a_machine_token_is_refused_over_rest(client: TestClient, kind: str) -> None:
    await _store(h.TENANT, _DOCUMENT)
    await give_read_everything(h.TENANT, _AGENT)
    bearer = mint_token(
        _KEYPAIR,
        sub=_AGENT,
        tenant_id=str(h.TENANT),
        tenant_role=TenantRole.TENANT_ADMIN.value,
        principal_kind=kind,
        extra_claims={"client_id": _AGENT},
    )
    with respx.mock as router:
        mock_discovery_and_jwks(router, public_jwks(_KEYPAIR))
        answer = _call(client, bearer, POLICY_READ_OP_ID, {})
    assert answer["status"] == "denied", answer
    assert READ_NEEDS_PERSON in str(answer["error"])
    assert "Rules of the network team" not in json.dumps(answer)
