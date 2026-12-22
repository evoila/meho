# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests for ``freeipa.host.create``: a new host with a one-time join password kept in Vault.

What is covered:

* the operation's record: ``dangerous``, waits for approval, op class
  ``credential_mint`` (credential kind ``mint``), "changes rights", and the
  six facts;
* the approval preview: the host, ``force``, the Vault path and the note,
  with no FreeIPA call before the approval;
* after approval: ``host_add`` with ``random``, the password goes to Vault at
  the tenant path, and it is in neither the result, the captured logs, the
  audit row nor the stored trace. Also when the Vault write fails
  (``created: true``, ``otp_ref: null``);
* a FreeIPA error on ``host_add`` fails the call and writes nothing to Vault;
* ``otp_ref`` is a reference that ``secret_env`` of ``linux.script.run``
  accepts;
* the join script: its SHA-256 is the one on the onboarding page, it uses the
  password in three places only, and it never prints it.

Fixture values are made up; no real host, user, password or id appears here.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import httpx
import hvac.exceptions
import pytest
import respx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

from meho_backplane.broadcast.events import resolve_op_class
from meho_backplane.connectors._shared.vault_creds import check_param_secret_ref
from meho_backplane.connectors.freeipa import (
    FREEIPA_CONNECTOR_ID,
    FREEIPA_IMPL_ID,
    FREEIPA_PRODUCT,
    FREEIPA_TYPED_OPS,
    FreeipaConnector,
)
from meho_backplane.connectors.freeipa.host_create import (
    PREVIEW_NOTE,
    host_create_preview,
    otp_vault_path,
    trace_body_without_password,
)
from meho_backplane.connectors.freeipa.rpc import API_VERSION
from meho_backplane.connectors.linux.ops_write import (
    _linux_script_run_as_root_preview,
    _refuse_before_wait,
    _validate_env,
    _validate_secret_env,
)
from meho_backplane.connectors.registry import clear_registry, register_connector_v2
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import (
    ApprovalRequest,
    AuditLog,
    DispatchTrace,
    DispatchTraceSpan,
    EndpointDescriptor,
    Tenant,
)
from meho_backplane.flight_recorder.config import reset_flight_recorder_config_cache_for_testing
from meho_backplane.operations import dispatch, reset_dispatcher_caches
from meho_backplane.operations._handler_resolve import reset_handler_cache
from meho_backplane.operations._preview import PreviewContext
from meho_backplane.operations.attribute_rules import facts_of
from meho_backplane.operations.service_grants import never_covered_reason
from meho_backplane.settings import get_settings
from tests._freeipa_fixtures import (
    BASE_URL,
    FREEIPA_VERSION,
    JSON,
    LOGIN,
    Target,
    error_answer,
    fake_ipa,
    login_response,
    make_operator,
    register,
)
from tests._vault_fakes import install_fake_client

OP_ID = "freeipa.host.create"
HOST = "web01.example.test"
#: A made-up one-time password with characters that a pattern or a shell
#: could read as special.
OTP = "made-up-otp*?[x]&$y"

_REPO = Path(__file__).resolve().parents[2]
_SCRIPT_REF = "backend/src/meho_backplane/connectors/freeipa/scripts/join-client.sh"
_SCRIPT = _REPO / _SCRIPT_REF
_ONBOARDING = _REPO / "docs/cross-repo/freeipa-onboarding.md"


@pytest.fixture(autouse=True)
def _settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()
    # A test here turns trace capture on for a tenant id that other files use.
    reset_flight_recorder_config_cache_for_testing()


@pytest.fixture(autouse=True)
def _reset_module_state() -> Iterator[None]:
    reset_dispatcher_caches()
    reset_handler_cache()
    clear_registry()
    register_connector_v2(
        product=FREEIPA_PRODUCT,
        version=FREEIPA_VERSION,
        impl_id=FREEIPA_IMPL_ID,
        cls=FreeipaConnector,
    )
    yield
    reset_dispatcher_caches()
    reset_handler_cache()
    clear_registry()


@pytest.fixture
def _stub_embedding(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    service = AsyncMock()
    service.encode_one.return_value = [0.1] * 384
    service.encode.return_value = [[0.1] * 384]
    service.dimension = 384
    monkeypatch.setattr(
        "meho_backplane.operations.typed_register.encode_endpoint_text",
        AsyncMock(return_value=[0.1] * 384),
    )
    monkeypatch.setattr(
        "meho_backplane.operations._search.get_embedding_service",
        lambda: service,
    )
    return service


@pytest.fixture
async def session() -> AsyncIterator[AsyncSession]:
    async with get_sessionmaker()() as s:
        yield s


def _added(password: Any = OTP) -> dict[str, Any]:
    """A made-up ``host_add`` answer with ``random``: the password is in the entry."""
    entry: dict[str, Any] = {
        "fqdn": [HOST],
        "has_keytab": False,
        "has_password": True,
        "randompassword": password,
    }
    return {"result": entry, "value": HOST, "summary": f'Added host "{HOST}"'}


def _vault_path(target: Target) -> str:
    return f"tenants/{make_operator().tenant_id}/freeipa/{target.id}/join/{HOST}"


async def _dispatch(
    target: Target, params: dict[str, Any], answers: dict[str, Any], *, approved: bool
) -> tuple[Any, list[dict[str, Any]], respx.Route]:
    """Dispatch the op against the fake IPA server; return the result, the calls and the login."""
    calls: list[dict[str, Any]] = []
    async with respx.mock(base_url=BASE_URL, assert_all_called=False) as mock:
        login = mock.post(LOGIN).mock(return_value=login_response())
        mock.post(JSON).mock(side_effect=fake_ipa(answers, calls))
        result = await dispatch(
            operator=make_operator(),
            connector_id=FREEIPA_CONNECTOR_ID,
            op_id=OP_ID,
            target=target,
            params=params,
            _approved=approved,
        )
    return result, calls, login


async def _enable_trace_capture(session: AsyncSession) -> None:
    tenant_id = make_operator().tenant_id
    if await session.get(Tenant, tenant_id) is None:
        session.add(
            Tenant(
                id=tenant_id,
                slug="freeipa-host-create",
                name="freeipa-host-create",
                flight_recorder_enabled=True,
            )
        )
        await session.commit()
    reset_flight_recorder_config_cache_for_testing()


async def _audit_row(audit_id: UUID) -> str:
    async with get_sessionmaker()() as s:
        row = await s.get(AuditLog, audit_id)
    assert row is not None
    return json.dumps([row.payload, row.raw_payload, row.redaction_manifest], default=str)


async def _vendor_call_spans(audit_id: UUID) -> list[DispatchTraceSpan]:
    async with get_sessionmaker()() as s:
        trace = (
            await s.execute(select(DispatchTrace).where(DispatchTrace.audit_id == audit_id))
        ).scalar_one()
        spans = (
            await s.execute(
                select(DispatchTraceSpan)
                .where(DispatchTraceSpan.trace_id == trace.id)
                .order_by(DispatchTraceSpan.seq.asc())
            )
        ).scalars()
        return [span for span in spans if span.span_kind == "vendor_call"]


async def _everything_stored(result: Any, logs: list[Any], caplog: pytest.LogCaptureFixture) -> str:
    """The result, the captured logs, the audit row and the stored trace, as one text."""
    assert result.audit_id is not None
    spans = await _vendor_call_spans(result.audit_id)
    assert [span.name for span in spans], "the trace recorded no vendor call"
    return "\n".join(
        [
            json.dumps(result.result, default=str),
            json.dumps(result.extras, default=str),
            result.error or "",
            repr(logs),
            caplog.text,
            await _audit_row(result.audit_id),
            json.dumps([f"{span.name}|{span.attributes}" for span in spans], default=str),
        ]
    )


# ---------------------------------------------------------------------------
# The record
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_record_is_dangerous_waits_and_mints_a_credential(
    _stub_embedding: AsyncMock, session: AsyncSession
) -> None:
    await register()
    row = (
        await session.execute(select(EndpointDescriptor).where(EndpointDescriptor.op_id == OP_ID))
    ).scalar_one()

    assert (row.safety_level, row.requires_approval) == ("dangerous", True)
    assert resolve_op_class(row.op_id, row.op_class) == "credential_mint"
    facts = facts_of(row)
    assert facts.credential == "mint"
    assert facts.changes_rights is True
    assert (
        facts.effect,
        facts.deletes,
        facts.cannot_be_undone,
        facts.runs_caller_code,
        facts.turns_off_safeguard,
        facts.interrupts_service,
    ) == ("change", False, False, False, False, False)
    assert row.hard_to_undo is None
    never = never_covered_reason(row)
    assert never is not None
    assert never[0] == "credential"
    assert "write" in row.tags
    assert OP_ID in {op.op_id for op in FREEIPA_TYPED_OPS}


# ---------------------------------------------------------------------------
# Approval
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_call_waits_for_approval_and_the_card_shows_host_force_and_vault_path(
    _stub_embedding: AsyncMock, session: AsyncSession
) -> None:
    await register()
    target = Target()
    params = {"host": "Web01.Example.Test", "force": True}
    result, calls, login = await _dispatch(target, params, {}, approved=False)

    assert result.status == "awaiting_approval", result.error
    assert calls == []
    assert login.call_count == 0
    async with get_sessionmaker()() as s:
        approval = await s.get(ApprovalRequest, UUID(result.extras["approval_request_id"]))
    assert approval is not None
    effect = approval.proposed_effect
    assert effect["safety_level"] == "dangerous"
    assert effect["preview"] == {
        "host": HOST,
        "force": True,
        "vault_mount": "secret",
        "vault_path": _vault_path(target),
        "note": PREVIEW_NOTE,
    }
    assert PREVIEW_NOTE == "The password goes to Vault. The answer holds only its path."


@pytest.mark.asyncio
async def test_preview_needs_no_live_connector_and_declines_without_a_target() -> None:
    target = Target()
    params = {"host": HOST, "description": "Web server"}

    def ctx(target: Target | None) -> PreviewContext:
        return PreviewContext(
            descriptor=EndpointDescriptor(op_id=OP_ID),
            connector_instance=None,
            operator=make_operator(),
            target=target,
            params=params,
        )

    assert await host_create_preview(ctx(target)) == {
        "host": HOST,
        "force": False,
        "vault_mount": "secret",
        "vault_path": _vault_path(target),
        "note": PREVIEW_NOTE,
        "description": "Web server",
    }
    assert await host_create_preview(ctx(None)) is None


# ---------------------------------------------------------------------------
# After approval: the password goes to Vault and nowhere else
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("password", [OTP, [OTP]], ids=["text", "list-of-one"])
async def test_password_goes_to_vault_at_the_tenant_path_and_nowhere_else(
    _stub_embedding: AsyncMock,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    password: Any,
) -> None:
    await register()
    await _enable_trace_capture(session)
    vault = install_fake_client(monkeypatch, kv_version=7)
    target = Target()
    params = {"host": HOST, "description": "Web server"}
    with capture_logs() as logs:
        result, calls, _ = await _dispatch(
            target, params, {"host_add": _added(password)}, approved=True
        )

    assert result.status == "ok", result.error
    assert [call["body"] for call in calls] == [
        {
            "method": "host_add",
            "params": [
                [HOST],
                {
                    "random": True,
                    "force": False,
                    "description": "Web server",
                    "version": API_VERSION,
                },
            ],
            "id": 0,
        }
    ]
    assert vault.secrets.kv.v2.put_calls == [
        {"path": _vault_path(target), "secret": {"otp": OTP}, "cas": None, "mount_point": "secret"}
    ]
    assert result.result == {
        "host": HOST,
        "created": True,
        "otp_ref": f"{_vault_path(target)}#otp",
        "vault_version": 8,
    }
    assert OTP not in await _everything_stored(result, logs, caplog)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("vault_kwargs", "vault_error"),
    [
        ({"put_exc": hvac.exceptions.Forbidden(f"permission denied, value {OTP}")}, "Forbidden"),
        ({"login_exc": hvac.exceptions.Forbidden("login refused")}, None),
    ],
    ids=["write-refused", "login-refused"],
)
async def test_failed_vault_write_says_so_and_never_returns_the_password(
    _stub_embedding: AsyncMock,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    vault_kwargs: dict[str, Any],
    vault_error: str | None,
) -> None:
    await register()
    await _enable_trace_capture(session)
    install_fake_client(monkeypatch, **vault_kwargs)
    with capture_logs() as logs:
        result, calls, _ = await _dispatch(
            Target(), {"host": HOST}, {"host_add": _added()}, approved=True
        )

    assert result.status == "ok", result.error
    assert [call["body"]["method"] for call in calls] == ["host_add"]
    answer = result.result
    assert (answer["host"], answer["created"], answer["otp_ref"], answer["vault_version"]) == (
        HOST,
        True,
        None,
        None,
    )
    assert isinstance(answer["vault_error"], str)
    assert answer["vault_error"]
    if vault_error is not None:
        assert answer["vault_error"] == vault_error
    assert "freeipa.host.delete" in answer["next_step"]
    assert OTP not in await _everything_stored(result, logs, caplog)


@pytest.mark.asyncio
async def test_failed_write_over_an_older_version_names_no_version_and_no_ready_password(
    _stub_embedding: AsyncMock,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An older version at the join path never stands in for a write that failed."""
    older_otp = "made-up-older-otp"
    older_version = 7321
    await register()
    await _enable_trace_capture(session)
    vault = install_fake_client(
        monkeypatch,
        kv_version=older_version,
        secret={"otp": older_otp},
        versions_meta={
            str(older_version): {
                "created_time": "2026-01-01T00:00:00Z",
                "deletion_time": "",
                "destroyed": False,
            }
        },
        put_exc=hvac.exceptions.Forbidden("permission denied"),
    )
    target = Target()
    with capture_logs() as logs:
        result, _, _ = await _dispatch(
            target, {"host": HOST}, {"host_add": _added()}, approved=True
        )

    assert result.status == "ok", result.error
    assert [call["path"] for call in vault.secrets.kv.v2.put_calls] == [_vault_path(target)]
    answer = result.result
    assert answer == {
        "host": HOST,
        "created": True,
        "otp_ref": None,
        "vault_version": None,
        "vault_error": "Forbidden",
        "next_step": (
            "The host exists, but nobody knows its one-time password. Delete the host with "
            "freeipa.host.delete, then run freeipa.host.create again."
        ),
    }
    texts = [value.lower() for value in answer.values() if isinstance(value, str)]
    assert not [text for text in texts if "ready" in text or "is stored" in text]
    answer_text = json.dumps(answer)
    assert _vault_path(target) not in answer_text
    assert str(older_version) not in answer_text
    assert older_otp not in await _everything_stored(result, logs, caplog)
    assert OTP not in await _everything_stored(result, logs, caplog)


@pytest.mark.asyncio
async def test_freeipa_error_on_host_add_fails_the_call_and_writes_nothing_to_vault(
    _stub_embedding: AsyncMock, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    await register()
    vault = install_fake_client(monkeypatch)
    exists = error_answer("DuplicateEntry", 4002, f'host with name "{HOST}" already exists')
    result, calls, _ = await _dispatch(
        Target(), {"host": HOST}, {"host_add": exists}, approved=True
    )

    assert result.status == "error"
    assert [call["body"]["method"] for call in calls] == ["host_add"]
    assert "DuplicateEntry" in (result.error or "") + json.dumps(result.extras, default=str)
    assert vault.secrets.kv.v2.put_calls == []
    assert vault.auth.jwt.login_calls == []


@pytest.mark.asyncio
async def test_an_answer_without_a_password_fails_and_writes_nothing_to_vault(
    _stub_embedding: AsyncMock, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    await register()
    vault = install_fake_client(monkeypatch)
    result, _, _ = await _dispatch(
        Target(), {"host": HOST}, {"host_add": _added(password=None)}, approved=True
    )

    assert result.status == "error"
    rendered = (result.error or "") + json.dumps(result.extras, default=str)
    assert "NoPassword" in rendered
    assert vault.secrets.kv.v2.put_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "params",
    [
        {},
        {"host": "web01"},
        {"host": "web01.example.test/../other"},
        {"host": "web01..example.test"},
        {"host": "web01.example.test\n"},
        {"host": "-web01.example.test"},
        {"host": HOST, "password": "made-up"},
        {"host": HOST, "random": False},
    ],
)
async def test_invalid_params_are_refused_before_any_call(
    _stub_embedding: AsyncMock,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    params: dict[str, Any],
) -> None:
    await register()
    vault = install_fake_client(monkeypatch)
    result, calls, login = await _dispatch(Target(), params, {}, approved=False)

    assert result.status == "error"
    assert calls == []
    assert login.call_count == 0
    assert vault.secrets.kv.v2.put_calls == []


# ---------------------------------------------------------------------------
# The Vault path and the reference
# ---------------------------------------------------------------------------


def test_vault_path_names_the_target_by_its_id_and_the_host_in_lower_case() -> None:
    target = Target()
    path = otp_vault_path(make_operator(), target, "Web01.Example.Test")
    assert path == f"tenants/{make_operator().tenant_id}/freeipa/{target.id}/join/{HOST}"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("first_name", "second_name"), [("team-a", "-team-a-"), ("ipa#01", "ipa%01")]
)
async def test_two_targets_with_alike_names_never_share_a_password(
    _stub_embedding: AsyncMock,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    first_name: str,
    second_name: str,
) -> None:
    await register()
    vault = install_fake_client(monkeypatch)
    first, second = Target(), Target()
    first.name, second.name = first_name, second_name
    for target in (first, second):
        result, _, _ = await _dispatch(
            target, {"host": HOST}, {"host_add": _added()}, approved=True
        )
        assert result.status == "ok", result.error

    paths = [call["path"] for call in vault.secrets.kv.v2.put_calls]
    assert paths == [_vault_path(first), _vault_path(second)]
    assert paths[0] != paths[1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "settings",
    [
        {"VAULT_KV_TENANT_SCOPE_PREFIX": "secret/teams/{tenant_id}/"},
        {"CREDENTIAL_BACKEND": "gsm"},
        # The first part of the path, "tenants", is an allowed GSM project here,
        # so the tenant check alone lets the path pass; secret_env would read it
        # from GSM, not Vault.
        {"CREDENTIAL_BACKEND": "gsm", "GSM_PARAM_ALLOWED_PROJECTS": "tenants"},
    ],
    ids=["other-tenant-prefix", "gsm-default", "gsm-default-tenants-allowed"],
)
async def test_a_reference_secret_env_would_refuse_stops_the_call_before_any_change(
    _stub_embedding: AsyncMock,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    settings: dict[str, str],
) -> None:
    await register()
    vault = install_fake_client(monkeypatch)
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    result, calls, _ = await _dispatch(
        Target(), {"host": HOST}, {"host_add": _added()}, approved=True
    )

    assert result.status == "error"
    assert calls == []
    assert vault.secrets.kv.v2.put_calls == []
    assert vault.auth.jwt.login_calls == []
    assert result.extras["error_code"] == "vault_credentials_read_error"
    assert result.extras["param"] == "otp_ref"


def test_otp_ref_is_a_reference_that_secret_env_takes() -> None:
    operator = make_operator()
    path = otp_vault_path(operator, Target(), HOST)

    assert _validate_secret_env({"IPA_OTP": f"{path}#otp"}, env_names=set()) == {
        "IPA_OTP": (path, "otp")
    }
    check_param_secret_ref(operator, path, param="secret_env")


# ---------------------------------------------------------------------------
# The trace mask
# ---------------------------------------------------------------------------


def test_trace_mask_hides_the_password_fields_and_leaves_other_answers_as_they_are() -> None:
    added = httpx.Response(200, json={"result": _added() | {"result": {"userpassword": OTP}}})
    masked = trace_body_without_password(added)
    assert OTP not in json.dumps(masked)
    assert masked["result"]["result"] == {"userpassword": "***REDACTED***"}

    added_entry = httpx.Response(200, json={"result": _added()})
    assert trace_body_without_password(added_entry)["result"]["result"]["randompassword"] == (
        "***REDACTED***"
    )

    assert trace_body_without_password(httpx.Response(200, json={"result": {"cn": ["x"]}})) is None
    assert trace_body_without_password(httpx.Response(200, text="<html>error</html>")) is None
    assert trace_body_without_password(httpx.Response(200, text="")) is None


def test_connector_uses_the_trace_mask() -> None:
    added = httpx.Response(200, json={"result": _added()})
    assert OTP not in json.dumps(FreeipaConnector().trace_response_body(added))


# ---------------------------------------------------------------------------
# The join script
# ---------------------------------------------------------------------------


def _code_lines() -> list[str]:
    return _SCRIPT.read_text(encoding="utf-8").splitlines()


_JOIN_ENV = {
    "IPA_SERVER": "ipa.example.test",
    "IPA_DOMAIN": "example.test",
    "IPA_REALM": "EXAMPLE.TEST",
    "IPA_HOSTNAME": HOST,
}


def _documented_env() -> dict[str, str]:
    """The ``env`` object of the join call on the onboarding page."""
    match = re.search(r'"env": (\{[^}]*\})', _ONBOARDING.read_text(encoding="utf-8"))
    assert match is not None, "the onboarding page shows no env object"
    env: dict[str, str] = json.loads(match.group(1))
    return env


def test_script_hash_and_path_are_the_ones_on_the_onboarding_page() -> None:
    page = _ONBOARDING.read_text(encoding="utf-8")
    hashes = set(re.findall(r'"expected_sha256": "([0-9a-f]{64})"', page))
    assert hashes == {hashlib.sha256(_SCRIPT.read_bytes()).hexdigest()}
    assert f'"script_ref": "{_SCRIPT_REF}"' in page


def test_script_uses_the_password_in_three_places_only() -> None:
    lines = [line.strip() for line in _code_lines() if "IPA_OTP" in line]
    assert lines == [
        'if [ -z "${IPA_OTP:-}" ]; then',
        'out=$(ipa-client-install --unattended --server "$IPA_SERVER" --domain "$IPA_DOMAIN" '
        '--realm "$IPA_REALM" --hostname "$IPA_HOSTNAME" --password "$IPA_OTP" </dev/null '
        "2>&1) || rc=$?",
        'out=${out//"$IPA_OTP"/<hidden>}',
    ]


def test_script_has_no_echo_printf_or_trace_that_could_print_the_password() -> None:
    lines = _code_lines()
    assert lines[0] == "#!/usr/bin/env bash"
    for line in lines:
        assert not re.search(r"\b(echo|printf)\b.*IPA_OTP", line), line
        assert not re.search(r"\bset\s+[-+]\w*[xv]|xtrace|verbose|BASH_XTRACEFD", line), line
    prints = [line.strip() for line in lines if re.search(r"\b(echo|printf)\b", line)]
    assert prints == [
        'echo "Give IPA_SERVER, IPA_DOMAIN, IPA_REALM and IPA_HOSTNAME in env, as the FreeIPA '
        'onboarding page shows." >&2',
        'echo "The one-time password is empty. Give it with secret_env, as the FreeIPA '
        'onboarding page shows." >&2',
        "printf '%s\\n' \"$out\"",
    ]
    stripped = [line.strip() for line in lines]
    assert stripped.index('out=${out//"$IPA_OTP"/<hidden>}') < stripped.index(
        "printf '%s\\n' \"$out\""
    )


@pytest.mark.asyncio
async def test_documented_join_call_passes_the_linux_checks_and_the_card_shows_the_server() -> None:
    env = _documented_env()
    assert set(env) == set(_JOIN_ENV)
    params = {
        "script": _SCRIPT.read_text(encoding="utf-8"),
        "script_ref": _SCRIPT_REF,
        "expected_sha256": hashlib.sha256(_SCRIPT.read_bytes()).hexdigest(),
        "env": env,
        "secret_env": {"IPA_OTP": f"{otp_vault_path(make_operator(), Target(), HOST)}#otp"},
    }
    ctx = PreviewContext(
        descriptor=EndpointDescriptor(op_id="linux.script.run_as_root"),
        connector_instance=None,
        operator=make_operator(),
        target=Target(),
        params=params,
    )

    assert await _refuse_before_wait(ctx) is None
    _validate_secret_env(params["secret_env"], env_names=set(_validate_env(env)))
    card = await _linux_script_run_as_root_preview(ctx)
    assert card is not None
    assert card["use_sudo"] is True
    assert card["env"] == env
    assert card["secret_env"] == params["secret_env"]
    assert card["script_check"] == "matches"


def _fake_installer(tmp_path: Path, body: str) -> dict[str, str]:
    installer = tmp_path / "ipa-client-install"
    installer.write_text(f"#!/bin/sh\n{body}", encoding="utf-8")
    installer.chmod(0o755)
    return {"PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}"}


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash is not installed")
def test_script_hides_the_password_in_the_installer_output_and_keeps_its_exit_code(
    tmp_path: Path,
) -> None:
    path = _fake_installer(
        tmp_path,
        "printf 'args: %s\\n' \"$*\"\n"
        'printf \'again: %s%s\\n\' "$IPA_OTP" "$IPA_OTP" >&2\n'
        "if read -r line; then printf 'read stdin: %s\\n' \"$line\"; fi\n"
        "exit 3\n",
    )

    done = subprocess.run(
        ["bash", str(_SCRIPT)],
        input="text on stdin\n",
        env={**path, **_JOIN_ENV, "IPA_OTP": OTP},
        capture_output=True,
        text=True,
        check=False,
    )

    assert done.returncode == 3
    assert OTP not in done.stdout + done.stderr
    assert done.stdout.splitlines() == [
        "args: --unattended --server ipa.example.test --domain example.test --realm "
        f"EXAMPLE.TEST --hostname {HOST} --password <hidden>",
        "again: <hidden><hidden>",
    ]


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash is not installed")
@pytest.mark.parametrize("empty", [*_JOIN_ENV, "IPA_OTP"])
def test_script_stops_before_the_installer_when_a_value_is_empty(
    tmp_path: Path, empty: str
) -> None:
    marker = tmp_path / "installer-ran"
    path = _fake_installer(tmp_path, f"touch {marker}\n")

    done = subprocess.run(
        ["bash", str(_SCRIPT)],
        env={**path, **_JOIN_ENV, "IPA_OTP": OTP, empty: ""},
        capture_output=True,
        text=True,
        check=False,
    )

    assert done.returncode == 2
    assert not marker.exists()
    assert OTP not in done.stdout + done.stderr
