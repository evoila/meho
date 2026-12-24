# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The client secret of a Keycloak client as a reference to a stored secret.

``keycloak.client.create`` and ``keycloak.client.update`` take
``client_secret_ref`` (``vault:<path>#<field>``). These tests run the ops
through ``dispatch`` against a mocked Keycloak and a fake Vault and prove:

* MEHO reads the value under the caller's identity and Keycloak gets it as
  ``secret``; the result, the approval request, the audit row, the flight
  recorder and the event outbox never hold it;
* a waiting request reads nothing from Vault, and its card shows the
  reference; its params, also a plain ``representation.secret``, are only in
  the encrypted one-time store;
* the approved run of an update changes the client on the approval card, or
  nothing;
* a bad reference, or a reference next to ``representation.secret``, is
  refused before it waits and again when it runs;
* another tenant's path, a refused read and a missing or empty field stop
  the call before Keycloak gets a write;
* an error text of Keycloak that repeats the secret reaches neither the caller
  nor a log line;
* the call contract names the parameter.
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import AsyncIterator, Iterator
from typing import Any

import httpx
import hvac.exceptions
import pytest
import respx
from sqlalchemy import select
from structlog.testing import capture_logs

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.connectors.keycloak import KeycloakConnector  # also loads the registry
from meho_backplane.connectors.keycloak.ops_write_client_secret import (
    client_secret_card_fields,
    client_secret_ref_problem,
    requested_with_secret_mark,
)
from meho_backplane.connectors.keycloak.session import KeycloakClientCredentials
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import (
    ApprovalRequest,
    AuditLog,
    DispatchTrace,
    DispatchTraceSpan,
    EndpointDescriptor,
    EventOutbox,
    Tenant,
)
from meho_backplane.db.models import Target as TargetORM
from meho_backplane.flight_recorder.config import reset_flight_recorder_config_cache_for_testing
from meho_backplane.operations import dispatch, reset_dispatcher_caches
from meho_backplane.operations._preview import proposed_effect_for_agent
from meho_backplane.operations._request_preview import preview_dispatch
from meho_backplane.operations.approval_handoff import ApprovalExecutionPayload
from meho_backplane.operations.approval_queue import (
    approve_request,
    composite_resume_binding,
    resume_dispatch_after_approval,
)
from meho_backplane.operations.dispatcher import set_default_reducer
from meho_backplane.operations.reducer import PassThroughReducer
from meho_backplane.settings import get_settings
from meho_backplane.targets.caller_view import WHOLE_TENANT, bound_target_view
from meho_backplane.targets.resolver import resolve_target
from tests.conftest import MehoLogs

from ._vault_fakes import install_fake_client

_CREATE = "keycloak.client.create"
_UPDATE = "keycloak.client.update"
_CONNECTOR_ID = "keycloak-admin-26.x"
_TARGET_NAME = "keycloak-client-secret"
_KC_BASE_URL = "https://keycloak-client-secret.test.invalid"
_REALM = "example-realm"
_CLIENTS_PATH = f"/admin/realms/{_REALM}/clients"
_CLIENT_UUID = "11111111-2222-3333-4444-555555555555"
_CLIENT_PATH = f"{_CLIENTS_PATH}/{_CLIENT_UUID}"

_TENANT_A = uuid.UUID("0000aaaa-0000-0000-0000-000000000499")
_TENANT_B = uuid.UUID("0000bbbb-0000-0000-0000-000000000499")
#: Another client that got the name of the first one later.
_OTHER_UUID = "99999999-2222-3333-4444-555555555555"
_OTHER_PATH = f"{_CLIENTS_PATH}/{_OTHER_UUID}"
_PATH = f"tenants/{_TENANT_A}/apps/web"
_REF = f"vault:{_PATH}#web_secret"

#: A made-up client secret, built from parts so no scanner reads it as a real one.
_VALUE = "made-up" + "-client-value-0499-abcdef"
_OLD_VALUE = "made-up" + "-old-client-value-0499"

_CLIENT_BEFORE: dict[str, Any] = {
    "id": _CLIENT_UUID,
    "clientId": "app-a",
    "enabled": True,
    "publicClient": False,
    "secret": _OLD_VALUE,
}


@pytest.fixture(autouse=True)
def _settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name, value in {
        "KEYCLOAK_ISSUER_URL": "https://keycloak.test/realms/meho",
        "KEYCLOAK_AUDIENCE": "meho-backplane",
        "VAULT_ADDR": "https://vault.test",
        "VAULT_OIDC_ROLE": "meho-mcp",
        "VAULT_OIDC_MOUNT_PATH": "jwt",
    }.items():
        monkeypatch.setenv(name, value)
    for name in ("VAULT_KV_TENANT_SCOPE_PREFIX", "CREDENTIAL_BACKEND"):
        monkeypatch.delenv(name, raising=False)
    get_settings.cache_clear()
    reset_flight_recorder_config_cache_for_testing()
    reset_dispatcher_caches()
    yield
    get_settings.cache_clear()
    reset_flight_recorder_config_cache_for_testing()
    reset_dispatcher_caches()


def _operator(tenant_id: uuid.UUID = _TENANT_A) -> Operator:
    return Operator(
        sub="keycloak-client-secret-operator",
        name="Keycloak client secret operator",
        email=None,
        raw_jwt="<caller-jwt>",
        tenant_id=tenant_id,
        tenant_role=TenantRole.OPERATOR,
    )


def _approver() -> Operator:
    """A second person, a tenant admin who approves in the web console."""
    return _operator().model_copy(
        update={
            "sub": "keycloak-client-secret-approver",
            "tenant_role": TenantRole.TENANT_ADMIN,
            "web_session": True,
        }
    )


async def _admin_login(_target: Any, _operator: Operator) -> KeycloakClientCredentials:
    return KeycloakClientCredentials(client_id="admin-cli", client_secret="stub-secret")


@pytest.fixture(autouse=True)
async def _connector(_settings_env: None) -> AsyncIterator[None]:
    """Register the ops; give two tenants the recorder and a Keycloak target each."""
    set_default_reducer(PassThroughReducer())
    await KeycloakConnector.register_operations()
    for tenant_id, slug in ((_TENANT_A, "kc-secret-a"), (_TENANT_B, "kc-secret-b")):
        async with get_sessionmaker()() as session:
            session.add(Tenant(id=tenant_id, slug=slug, name=slug, flight_recorder_enabled=True))
            await session.commit()
        async with get_sessionmaker()() as session:
            session.add(
                TargetORM(
                    tenant_id=tenant_id,
                    name=_TARGET_NAME,
                    aliases=[],
                    product="keycloak",
                    host=_KC_BASE_URL.removeprefix("https://"),
                    port=443,
                    secret_ref="example/keycloak/admin",
                    auth_model="shared_service_account",
                    vpn_required=False,
                    extras={"managed_realm": _REALM},
                    fingerprint={"version": "26.0.5"},
                )
            )
            await session.commit()
    connector = KeycloakConnector(credentials_loader=_admin_login)
    from meho_backplane.operations._handler_resolve import _CONNECTOR_INSTANCE_CACHE

    _CONNECTOR_INSTANCE_CACHE[KeycloakConnector] = connector  # type: ignore[assignment]
    yield
    await connector.aclose()


async def _target(operator: Operator) -> Any:
    async with get_sessionmaker()() as session:
        with bound_target_view(WHOLE_TENANT):
            return await resolve_target(session, operator.tenant_id, _TARGET_NAME)


async def _dispatch(
    op_id: str, params: dict[str, Any], *, approved: bool, operator: Operator | None = None
) -> Any:
    caller = operator or _operator()
    return await dispatch(
        operator=caller,
        connector_id=_CONNECTOR_ID,
        op_id=op_id,
        target=await _target(caller),
        params=params,
        _approved=approved,
    )


def _params(op_id: str, **extra: Any) -> dict[str, Any]:
    if op_id == _CREATE:
        return {"representation": {"clientId": "app-a", "publicClient": False}, **extra}
    return {"id": _CLIENT_UUID, "representation": {"enabled": True}, **extra}


class _Keycloak:
    """A mocked Keycloak with one client."""

    def __init__(self, mock: respx.MockRouter) -> None:
        mock.post("/realms/master/protocol/openid-connect/token").respond(
            200, json={"access_token": "kc-admin-token", "expires_in": 300}
        )
        mock.get(f"/admin/realms/{_REALM}").respond(200, json={"realm": _REALM})
        self.by_name = mock.get(_CLIENTS_PATH).respond(200, json=[_CLIENT_BEFORE])
        self.client = mock.get(_CLIENT_PATH).respond(200, json=_CLIENT_BEFORE)
        mock.get(_OTHER_PATH).respond(200, json={**_CLIENT_BEFORE, "id": _OTHER_UUID})
        self.create = mock.post(_CLIENTS_PATH).respond(
            201, headers={"Location": f"{_KC_BASE_URL}{_CLIENT_PATH}"}
        )
        self.update = mock.put(_CLIENT_PATH).respond(204)
        self.other_update = mock.put(_OTHER_PATH).respond(204)

    def write(self, op_id: str) -> Any:
        return self.create if op_id == _CREATE else self.update

    @property
    def writes(self) -> int:
        routes = (self.create, self.update, self.other_update)
        return int(sum(route.call_count for route in routes))

    def give_the_name_to_another_client(self) -> None:
        self.by_name.respond(200, json=[{**_CLIENT_BEFORE, "id": _OTHER_UUID}])


@pytest.fixture
def kc() -> Iterator[_Keycloak]:
    with respx.mock(base_url=_KC_BASE_URL, assert_all_called=False) as mock:
        yield _Keycloak(mock)


async def _rows(model: Any) -> list[Any]:
    async with get_sessionmaker()() as session:
        return list((await session.execute(select(model))).scalars().all())


async def _assert_stored_nowhere(*values: str) -> None:
    for model in (
        ApprovalRequest,
        ApprovalExecutionPayload,
        AuditLog,
        DispatchTrace,
        DispatchTraceSpan,
        EventOutbox,
    ):
        for row in await _rows(model):
            text = repr({c.key: getattr(row, c.key) for c in row.__table__.columns})
            for value in values:
                assert value not in text, model.__name__


def _assert_not_logged(events: list[Any], logs: MehoLogs) -> None:
    """Neither the structured events (*events*) nor any other log line holds a secret."""
    assert events
    for text in (repr(events), logs.text()):
        assert _VALUE not in text
        assert _OLD_VALUE not in text


async def _wait(op_id: str, params: dict[str, Any]) -> ApprovalRequest:
    """Send the call; returns the request that waits for a person."""
    result = await _dispatch(op_id, params, approved=False)
    assert result.status == "awaiting_approval", result.error
    (request,) = await _rows(ApprovalRequest)
    return request  # type: ignore[no-any-return]


async def _approve_and_run(request: ApprovalRequest) -> Any:
    async with get_sessionmaker()() as session:
        await approve_request(session, request.id, operator=_approver())
        await session.commit()
    async with get_sessionmaker()() as session:
        row = await session.get(ApprovalRequest, request.id)
        assert row is not None
        return await resume_dispatch_after_approval(operator=_approver(), request=row)


both_ops = pytest.mark.parametrize("op_id", [_CREATE, _UPDATE])


# ---------------------------------------------------------------------------
# The approved call
# ---------------------------------------------------------------------------


@both_ops
async def test_the_stored_value_reaches_keycloak_and_nothing_else(
    op_id: str,
    kc: _Keycloak,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    meho_logs: MehoLogs,
) -> None:
    caplog.set_level(logging.DEBUG)
    vault = install_fake_client(monkeypatch, secret={"web_secret": f" {_VALUE}\n", "other": "x"})
    with capture_logs() as events:
        result = await _dispatch(op_id, _params(op_id, client_secret_ref=_REF), approved=True)

    assert result.status == "ok", result.error
    # Vault was read as the caller, at the path without the field name.
    assert [call["jwt"] for call in vault.auth.jwt.login_calls] == ["<caller-jwt>"]
    assert [call["path"] for call in vault.secrets.kv.v2.read_calls] == [_PATH]
    body = json.loads(kc.write(op_id).calls.last.request.content)
    assert body["secret"] == _VALUE
    assert "client_secret_ref" not in body
    assert _VALUE not in result.model_dump_json()
    # The recorder is on, so the call left a trace to search.
    spans = await _rows(DispatchTraceSpan)
    assert "vendor_call" in {span.span_kind for span in spans}
    await _assert_stored_nowhere(_VALUE, _OLD_VALUE)
    _assert_not_logged(events, meho_logs)


async def test_an_update_names_the_secret_as_a_changed_field(
    kc: _Keycloak, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_client(monkeypatch, secret={"web_secret": _VALUE})
    params = {"id": _CLIENT_UUID, "representation": {}, "client_secret_ref": _REF}
    result = await _dispatch(_UPDATE, params, approved=True)

    assert result.status == "ok", result.error
    assert result.result["changed_fields"] == ["secret"]


@both_ops
async def test_the_field_and_the_mount_have_defaults(
    op_id: str, kc: _Keycloak, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = install_fake_client(monkeypatch, secret={"client_secret": _VALUE})
    result = await _dispatch(op_id, _params(op_id, client_secret_ref=_PATH), approved=True)

    assert result.status == "ok", result.error
    assert vault.secrets.kv.v2.read_calls[0]["mount_point"] == "secret"
    assert json.loads(kc.write(op_id).calls.last.request.content)["secret"] == _VALUE


@both_ops
async def test_a_blank_mount_is_the_default_mount(
    op_id: str, kc: _Keycloak, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = install_fake_client(monkeypatch, secret={"web_secret": _VALUE})
    params = _params(op_id, client_secret_ref=_REF, client_secret_mount="  ")
    result = await _dispatch(op_id, params, approved=True)

    assert result.status == "ok", result.error
    assert vault.secrets.kv.v2.read_calls[0]["mount_point"] == "secret"


@both_ops
async def test_a_call_without_a_reference_reads_no_vault(
    op_id: str, kc: _Keycloak, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = install_fake_client(monkeypatch, secret={"client_secret": _VALUE})
    result = await _dispatch(op_id, _params(op_id), approved=True)

    assert result.status == "ok", result.error
    assert vault.auth.jwt.login_calls == []
    body = json.loads(kc.write(op_id).calls.last.request.content)
    assert body.get("secret") == (None if op_id == _CREATE else _OLD_VALUE)


async def test_a_create_of_a_client_that_exists_says_so(
    kc: _Keycloak, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_client(monkeypatch, secret={"web_secret": _VALUE})
    kc.create.respond(409, json={"errorMessage": "Client app-a already exists"})
    result = await _dispatch(_CREATE, _params(_CREATE, client_secret_ref=_REF), approved=True)

    assert result.status == "ok", result.error
    assert (result.result["created"], result.result["conflict"]) == (False, True)
    assert kc.update.call_count == 0


# ---------------------------------------------------------------------------
# The waiting request
# ---------------------------------------------------------------------------


@both_ops
async def test_a_waiting_request_shows_the_reference_and_reads_no_vault(
    op_id: str, kc: _Keycloak, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = install_fake_client(monkeypatch, secret={"web_secret": _VALUE})
    request = await _wait(
        op_id, _params(op_id, client_secret_ref=_REF, client_secret_mount="secret")
    )

    assert vault.auth.jwt.login_calls == []
    assert kc.writes == 0
    # The params are only in the encrypted one-time store.
    assert request.params is None
    assert request.execution_handle is not None
    card = request.proposed_effect["preview"]
    assert card["client_secret_ref"] == _REF
    assert card["client_secret_mount"] == "secret"
    assert _VALUE not in json.dumps(request.proposed_effect)
    await _assert_stored_nowhere(_VALUE, _OLD_VALUE)


@both_ops
async def test_the_caller_sees_the_reference_on_its_own_request(op_id: str, kc: _Keycloak) -> None:
    params = _params(op_id, client_secret_ref=_REF)
    request = await _wait(op_id, params)
    shown = proposed_effect_for_agent(
        op_id,
        request.proposed_effect,
        params=request.params,
        connector_id=_CONNECTOR_ID,
        tenant=str(_TENANT_A),
    )

    assert shown is not None
    assert shown["preview"]["client_secret_ref"] == _REF
    assert shown["preview"]["new_values"] == params["representation"]
    assert {"current_values", "current_values_available", "grant"}.isdisjoint(shown["preview"])


@both_ops
async def test_a_plain_secret_is_not_stored_in_clear_and_still_reaches_keycloak(
    op_id: str, kc: _Keycloak
) -> None:
    params = _params(op_id)
    params["representation"]["secret"] = _VALUE
    request = await _wait(op_id, params)

    assert request.params is None
    assert request.execution_handle is not None
    await _assert_stored_nowhere(_VALUE, _OLD_VALUE)

    result = await _approve_and_run(request)

    assert result.status == "ok", result.error
    assert json.loads(kc.write(op_id).calls.last.request.content)["secret"] == _VALUE
    assert _VALUE not in result.model_dump_json()
    await _assert_stored_nowhere(_VALUE, _OLD_VALUE)


# ---------------------------------------------------------------------------
# The approved run changes the client on the card
# ---------------------------------------------------------------------------

_BY_NAME = {"client_id": "app-a", "representation": {"enabled": True}, "client_secret_ref": _REF}


async def test_the_approved_run_changes_the_client_on_the_card(
    kc: _Keycloak, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_client(monkeypatch, secret={"web_secret": _VALUE})
    request = await _wait(_UPDATE, _BY_NAME)
    assert request.proposed_effect["preview"]["id"] == _CLIENT_UUID

    result = await _approve_and_run(request)

    assert result.status == "ok", result.error
    assert result.result["id"] == _CLIENT_UUID
    assert json.loads(kc.update.calls.last.request.content)["secret"] == _VALUE
    assert kc.writes == 1


@pytest.mark.parametrize(
    ("change", "words"),
    [("gone", "does not exist any more"), ("renamed", "has another clientId now")],
)
@pytest.mark.parametrize("named_by", ["client_id", "id"])
async def test_the_approved_run_never_writes_to_another_client(
    named_by: str, change: str, words: str, kc: _Keycloak, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The name points to a new client after the approval: neither client is written."""
    vault = install_fake_client(monkeypatch, secret={"web_secret": _VALUE})
    params = _BY_NAME if named_by == "client_id" else _params(_UPDATE, client_secret_ref=_REF)
    request = await _wait(_UPDATE, params)
    kc.give_the_name_to_another_client()
    if change == "gone":
        kc.client.respond(404, json={"error": "Could not find client"})
    else:
        kc.client.respond(200, json={**_CLIENT_BEFORE, "clientId": "app-a-old"})

    result = await _approve_and_run(request)

    assert result.status == "error"
    assert words in result.extras["exception_message"]
    assert vault.auth.jwt.login_calls == []
    assert kc.writes == 0


async def test_a_card_that_shows_no_client_is_refused_at_the_run(
    kc: _Keycloak, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MEHO could not find the client for the card; the name exists when the run starts."""
    vault = install_fake_client(monkeypatch, secret={"web_secret": _VALUE})
    kc.by_name.respond(200, json=[])
    request = await _wait(_UPDATE, _BY_NAME)
    assert request.proposed_effect["preview"]["id"] is None
    kc.give_the_name_to_another_client()

    result = await _approve_and_run(request)

    assert result.status == "error"
    assert "does not show which client" in result.extras["exception_message"]
    assert vault.auth.jwt.login_calls == []
    assert kc.writes == 0


@pytest.mark.parametrize("card_id", [_OTHER_UUID, "", None, 7], ids=repr)
async def test_an_id_that_is_not_the_one_on_the_card_is_refused(
    card_id: Any, kc: _Keycloak, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = install_fake_client(monkeypatch, secret={"web_secret": _VALUE})
    with composite_resume_binding(
        subop_op_id=_UPDATE,
        subop_params_hash="h",
        resume_parent=None,
        proposed_effect={"preview": {"id": card_id}},
    ):
        result = await _dispatch(_UPDATE, _params(_UPDATE, client_secret_ref=_REF), approved=True)

    assert result.status == "error"
    assert "approval card" in result.extras["exception_message"]
    assert vault.auth.jwt.login_calls == []
    assert kc.writes == 0


async def test_a_name_that_is_not_the_client_on_a_card_without_a_name_is_refused(
    kc: _Keycloak, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_client(monkeypatch, secret={"web_secret": _VALUE})
    with composite_resume_binding(
        subop_op_id=_UPDATE,
        subop_params_hash="h",
        resume_parent=None,
        proposed_effect={"preview": {"id": _CLIENT_UUID, "client_id": None}},
    ):
        result = await _dispatch(_UPDATE, {**_BY_NAME, "client_id": "app-b"}, approved=True)

    assert result.status == "error"
    assert "has another clientId now" in result.extras["exception_message"]
    assert kc.writes == 0


# ---------------------------------------------------------------------------
# Refused calls
# ---------------------------------------------------------------------------

_BAD_CALLS: dict[str, dict[str, Any]] = {
    "blank": {"client_secret_ref": "   "},
    "no-field-name": {"client_secret_ref": f"vault:{_PATH}#"},
    "no-path": {"client_secret_ref": "vault:#web_secret"},
    "only-a-field": {"client_secret_ref": "#web_secret"},
    "two-fields": {"client_secret_ref": f"vault:{_PATH}#other#web_secret"},
}


@both_ops
@pytest.mark.parametrize("bad", list(_BAD_CALLS))
@pytest.mark.parametrize("approved", [False, True], ids=["before-approval", "when-it-runs"])
async def test_a_bad_reference_is_refused(
    op_id: str, bad: str, approved: bool, kc: _Keycloak, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = install_fake_client(monkeypatch, secret={"web_secret": _VALUE})
    result = await _dispatch(op_id, _params(op_id, **_BAD_CALLS[bad]), approved=approved)

    assert result.status == ("error" if approved else "denied"), result
    # MEHO wrote the text, so it stays readable at the run of an op that sends a secret.
    text = result.extras["exception_message"] if approved else result.error
    assert "client_secret_ref" in text
    assert vault.auth.jwt.login_calls == []
    assert kc.writes == 0
    assert await _rows(ApprovalRequest) == []


@both_ops
@pytest.mark.parametrize("key", ["secret", "Secret"])
@pytest.mark.parametrize("approved", [False, True], ids=["before-approval", "when-it-runs"])
async def test_a_reference_next_to_a_plain_secret_is_refused(
    op_id: str, key: str, approved: bool, kc: _Keycloak, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = install_fake_client(monkeypatch, secret={"web_secret": _VALUE})
    params = _params(op_id, client_secret_ref=_REF)
    params["representation"][key] = _VALUE
    result = await _dispatch(op_id, params, approved=approved)

    assert result.status == ("error" if approved else "denied"), result
    text = result.extras["exception_message"] if approved else result.error
    assert "without representation.secret" in text
    assert _VALUE not in result.model_dump_json()
    assert vault.auth.jwt.login_calls == []
    assert kc.writes == 0
    assert await _rows(ApprovalRequest) == []
    await _assert_stored_nowhere(_VALUE)


@both_ops
@pytest.mark.parametrize("value", ["", None, 7, ["a"], {"path": "a"}], ids=repr)
async def test_a_reference_of_the_wrong_type_is_invalid(
    op_id: str, value: Any, kc: _Keycloak
) -> None:
    result = await _dispatch(op_id, _params(op_id, client_secret_ref=value), approved=False)

    assert result.status == "error"
    assert result.extras["error_code"] == "invalid_params"
    assert kc.writes == 0
    assert await _rows(ApprovalRequest) == []


@both_ops
async def test_the_preview_refuses_a_bad_reference_the_same_way(op_id: str) -> None:
    caller = _operator()
    envelope = await preview_dispatch(
        operator=caller,
        connector_id=_CONNECTOR_ID,
        op_id=op_id,
        target=await _target(caller),
        params=_params(op_id, client_secret_ref=f"vault:{_PATH}#"),
    )
    assert envelope["extras"]["error_code"] == "refused_before_approval"


# ---------------------------------------------------------------------------
# The read fails
# ---------------------------------------------------------------------------


@both_ops
@pytest.mark.parametrize(
    "stored",
    [{}, {"other": _VALUE}, {"web_secret": "  \n"}, {"web_secret": None}, {"web_secret": 7}],
    ids=["empty", "other-field", "blank", "null", "number"],
)
async def test_a_stored_secret_without_usable_text_stops_the_write(
    op_id: str, stored: dict[str, Any], kc: _Keycloak, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_client(monkeypatch, secret=stored)
    result = await _dispatch(op_id, _params(op_id, client_secret_ref=_REF), approved=True)

    assert result.status == "error"
    assert "has no usable text in the field" in result.extras["exception_message"]
    assert kc.writes == 0
    assert _VALUE not in result.model_dump_json()


@both_ops
@pytest.mark.parametrize(
    "error", [hvac.exceptions.Forbidden("no"), hvac.exceptions.InvalidPath("no")], ids=repr
)
async def test_a_failed_vault_read_stops_the_write(
    op_id: str, error: Exception, kc: _Keycloak, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_client(monkeypatch, secret={"web_secret": _VALUE}, read_exc=error)
    result = await _dispatch(op_id, _params(op_id, client_secret_ref=_REF), approved=True)

    assert result.status == "error"
    assert result.extras["error_code"] == "vault_credentials_read_error"
    assert result.extras["param"] == "client_secret_ref"
    assert _PATH not in result.model_dump_json()
    assert kc.writes == 0


@both_ops
async def test_a_second_tenant_cannot_name_the_first_tenants_secret(
    op_id: str, kc: _Keycloak, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = install_fake_client(monkeypatch, secret={"web_secret": _VALUE})
    result = await _dispatch(
        op_id,
        _params(op_id, client_secret_ref=_REF),
        approved=True,
        operator=_operator(_TENANT_B),
    )

    assert result.status == "error"
    assert result.extras["cause_class"] == "SecretRefScopeError"
    assert vault.auth.jwt.login_calls == []
    assert kc.writes == 0


async def test_an_update_of_an_unknown_client_says_so_and_reads_no_vault(
    kc: _Keycloak, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = install_fake_client(monkeypatch, secret={"web_secret": _VALUE})
    for name, words in (({"client_id": "app-b"}, "has no client with"), ({}, "either 'id'")):
        params = {**name, "representation": {}, "client_secret_ref": _REF}
        result = await _dispatch(_UPDATE, params, approved=True)
        assert result.status == "error"
        assert words in result.extras["exception_message"]
    assert vault.auth.jwt.login_calls == []
    assert kc.writes == 0


@both_ops
async def test_an_error_text_that_repeats_the_secret_is_withheld(
    op_id: str,
    kc: _Keycloak,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    meho_logs: MehoLogs,
) -> None:
    caplog.set_level(logging.DEBUG)
    install_fake_client(monkeypatch, secret={"web_secret": _VALUE})
    kc.write(op_id).mock(
        return_value=httpx.Response(400, json={"errorMessage": f"{_VALUE} is not allowed"})
    )
    with capture_logs() as events:
        result = await _dispatch(op_id, _params(op_id, client_secret_ref=_REF), approved=True)

    assert result.status == "error"
    assert _VALUE not in result.model_dump_json()
    await _assert_stored_nowhere(_VALUE, _OLD_VALUE)
    _assert_not_logged(events, meho_logs)


# ---------------------------------------------------------------------------
# The contract and the helpers
# ---------------------------------------------------------------------------


@both_ops
async def test_the_call_contract_names_the_parameter(op_id: str) -> None:
    (row,) = [row for row in await _rows(EndpointDescriptor) if row.op_id == op_id]
    prop = row.parameter_schema["properties"]["client_secret_ref"]
    assert prop["x-meho-secret-ref"] is True
    assert "vault:<path>#<field>" in prop["description"]
    assert "client_secret_ref" in row.llm_instructions["parameter_hints"]


def test_the_helpers_read_odd_params_without_an_error() -> None:
    for params in ({}, {"representation": None}, {"representation": "text"}):
        assert client_secret_ref_problem(params) is None
        assert requested_with_secret_mark(params) == {}
        assert client_secret_card_fields(params) == {}
    assert client_secret_card_fields({"client_secret_ref": 7, "client_secret_mount": " "}) == {}
    # The mark is never equal to a stored secret, whatever its text is.
    mark = requested_with_secret_mark({"client_secret_ref": _REF})["secret"]
    assert mark != "<from client_secret_ref>"
