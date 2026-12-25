# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The kit's reader for a secret that an operation input names.

Vault is the in-process fake; no network. The secret values are made up, and
the tests check that none of them reaches an error, a log line, an answer or
an audit row.
"""

from __future__ import annotations

import traceback
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import hvac.exceptions
import meho_connector_kit as kit
import pytest
import requests
from sqlalchemy import select
from structlog.testing import capture_logs

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.connectors._shared import credential_backend, vault_creds
from meho_backplane.connectors._shared.gsm_creds import GcpSecretManagerBackend
from meho_backplane.connectors._shared.param_secret import SecretRefFieldError
from meho_backplane.connectors._shared.vault_creds import SecretRefReadError, SecretRefScopeError
from meho_backplane.connectors.registry import clear_registry
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AuditLog
from meho_backplane.operations import dispatch, reset_dispatcher_caches
from meho_backplane.settings import get_settings

from ._vault_fakes import install_fake_client

_TENANT_A = UUID("0000aaaa-0000-0000-0000-000000000262")
_TENANT_B = UUID("0000bbbb-0000-0000-0000-000000000262")
_OWN = f"tenants/{_TENANT_A}/db"
_OTHER = f"tenants/{_TENANT_B}/db"
_MADE_UP_SECRET = "made-up-262-kY7pQ"
_PARAM = "password_ref"


@pytest.fixture(autouse=True)
def _settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    monkeypatch.setenv("VAULT_OIDC_ROLE", "meho-mcp")
    monkeypatch.setenv("VAULT_OIDC_MOUNT_PATH", "jwt")
    for name in (
        "VAULT_NAMESPACE",
        "VAULT_KV_TENANT_SCOPE_PREFIX",
        "CREDENTIAL_BACKEND",
        "GSM_PARAM_ALLOWED_PROJECTS",
        "GSM_IMPERSONATE_SA",
    ):
        monkeypatch.delenv(name, raising=False)
    get_settings.cache_clear()
    reset_dispatcher_caches()
    clear_registry()
    yield
    clear_registry()
    reset_dispatcher_caches()
    get_settings.cache_clear()


def _operator(tenant: UUID = _TENANT_A) -> Operator:
    return Operator(
        sub="param-secret-test",
        name=None,
        email=None,
        raw_jwt="op.jwt",
        tenant_id=tenant,
        tenant_role=TenantRole.OPERATOR,
    )


@dataclass
class _Target:
    """A target with a login of its own, which no call here may read."""

    name: str = "param-secret-target"
    host: str = "param-secret.test.invalid"
    secret_ref: str | None = f"tenants/{_TENANT_A}/own-login"
    extras: dict[str, Any] = field(default_factory=dict)
    auth_model: str = "shared_service_account"
    verify_tls: bool = True
    product: str = "secretkit"
    id: UUID = field(default_factory=uuid4)


# ---------------------------------------------------------------------------
# split_secret_ref
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("targets/db#password", ("targets/db", "password")),
        ("  targets/db#password\n", ("targets/db", "password")),
        ("vault:targets/db#password", ("vault:targets/db", "password")),
        ("gsm:proj/db#password", ("gsm:proj/db", "password")),
    ],
)
def test_a_reference_is_split_into_path_and_field(value: str, expected: tuple[str, str]) -> None:
    assert kit.split_secret_ref(value, param=_PARAM) == expected


@pytest.mark.parametrize(
    "value",
    [
        None,
        "",
        "   ",
        "#",
        7,
        True,
        ["targets/db#password"],
        {"path": "targets/db"},
        b"targets/db#password",
        _MADE_UP_SECRET,
        f"{_MADE_UP_SECRET}#",
        f"#{_MADE_UP_SECRET}",
        f"targets/db#{_MADE_UP_SECRET}#more",
        f"targets/my db#{_MADE_UP_SECRET}",
        f"targets/db # {_MADE_UP_SECRET}",
        f"targets/db#{_MADE_UP_SECRET}\x00",
        f"targets/db\n#{_MADE_UP_SECRET}",
    ],
)
def test_any_other_shape_is_refused_and_never_repeated(value: object) -> None:
    with pytest.raises(kit.ConnectorInvalidParamsError) as refused:
        kit.split_secret_ref(value, param=_PARAM)
    assert refused.value.param == _PARAM
    assert _PARAM in str(refused.value)
    assert _MADE_UP_SECRET not in "".join(traceback.format_exception(refused.value))


# ---------------------------------------------------------------------------
# read_param_secret
# ---------------------------------------------------------------------------


async def test_every_field_comes_from_one_read_of_the_named_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = install_fake_client(
        monkeypatch,
        secret={"username": "svc", "password": f" {_MADE_UP_SECRET}\n", "note": "not asked"},
    )
    found = await kit.read_param_secret(
        _Target(),
        _operator(),
        f" {_OWN} ",
        param=_PARAM,
        fields=("username", "password"),
        optional=("domain",),
    )
    assert found == {"username": "svc", "password": _MADE_UP_SECRET}
    assert fake.secrets.kv.v2.read_calls == [{"path": _OWN, "mount_point": "secret"}]


async def test_an_optional_field_that_is_set_is_in_the_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_fake_client(monkeypatch, secret={"key": "k", "passphrase": _MADE_UP_SECRET})
    found = await kit.read_param_secret(
        _Target(), _operator(), _OWN, param=_PARAM, fields=("key",), optional=("passphrase",)
    )
    assert found == {"key": "k", "passphrase": _MADE_UP_SECRET}


@pytest.mark.parametrize("mount", [None, "", "  "])
async def test_no_mount_means_the_default_mount(
    monkeypatch: pytest.MonkeyPatch, mount: str | None
) -> None:
    fake = install_fake_client(monkeypatch, secret={"password": "x"})
    await kit.read_param_secret(
        _Target(), _operator(), _OWN, param=_PARAM, fields=("password",), mount=mount
    )
    assert fake.secrets.kv.v2.read_calls[-1]["mount_point"] == "secret"


async def test_a_given_mount_is_the_mount_of_the_check_and_of_the_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("VAULT_KV_TENANT_SCOPE_PREFIX", "team-kv/tenants/{tenant_id}/")
    get_settings.cache_clear()
    fake = install_fake_client(monkeypatch, secret={"password": "x"})

    async def read(tenant: UUID, mount: str | None) -> dict[str, str]:
        return await kit.read_param_secret(
            _Target(), _operator(tenant), _OWN, param=_PARAM, fields=("password",), mount=mount
        )

    assert await read(_TENANT_A, " team-kv ") == {"password": "x"}
    for tenant, mount in ((_TENANT_B, "team-kv"), (_TENANT_A, "secret"), (_TENANT_A, None)):
        with pytest.raises(SecretRefScopeError):
            await read(tenant, mount)
    assert fake.secrets.kv.v2.read_calls == [{"path": _OWN, "mount_point": "team-kv"}]


@pytest.mark.parametrize("mount", [False, True, 0, 123, [], ["kv"], {}, b"", b"kv"])
async def test_a_mount_that_is_not_text_is_refused_before_any_read(
    monkeypatch: pytest.MonkeyPatch, mount: Any
) -> None:
    fake = install_fake_client(monkeypatch, secret={"password": _MADE_UP_SECRET})
    with pytest.raises(kit.ConnectorInvalidParamsError, match="mount") as refused:
        await kit.read_param_secret(
            _Target(), _operator(), _OWN, param=_PARAM, fields=("password",), mount=mount
        )
    assert refused.value.param == _PARAM
    assert fake.auth.jwt.login_calls == []
    assert fake.secrets.kv.v2.read_calls == []


@pytest.mark.parametrize(
    "stored",
    [
        {},
        {"password": None},
        {"password": ""},
        {"password": " \n"},
        {"password": 262262},
        {"password": True},
        {"password": [_MADE_UP_SECRET]},
        {"password": {"value": _MADE_UP_SECRET}},
        {"Password": _MADE_UP_SECRET},
    ],
)
async def test_a_field_with_no_text_is_refused(
    monkeypatch: pytest.MonkeyPatch, stored: dict[str, Any]
) -> None:
    install_fake_client(monkeypatch, secret=stored)
    with capture_logs() as logs, pytest.raises(SecretRefFieldError) as refused:
        await kit.read_param_secret(
            _Target(), _operator(), _OWN, param=_PARAM, fields=("password",)
        )
    # A package catches it by a kit name.
    assert isinstance(refused.value, kit.VaultCredentialsReadError)
    assert _PARAM in str(refused.value) and "'password'" in str(refused.value)
    for text in ("".join(traceback.format_exception(refused.value)), repr(logs)):
        assert _MADE_UP_SECRET not in text and "262262" not in text


async def test_an_optional_field_of_the_wrong_type_is_refused_not_left_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_fake_client(monkeypatch, secret={"key": "k", "passphrase": 262262})
    with pytest.raises(SecretRefFieldError, match="passphrase"):
        await kit.read_param_secret(
            _Target(), _operator(), _OWN, param=_PARAM, fields=("key",), optional=("passphrase",)
        )


@pytest.mark.parametrize("empty", ["", "   ", None, 7])
async def test_an_empty_reference_never_falls_back_to_the_targets_own_login(
    monkeypatch: pytest.MonkeyPatch, empty: Any
) -> None:
    fake = install_fake_client(monkeypatch, secret={"password": _MADE_UP_SECRET})
    with pytest.raises(kit.ConnectorInvalidParamsError) as refused:
        await kit.read_param_secret(
            _Target(), _operator(), empty, param=_PARAM, fields=("password",)
        )
    assert refused.value.param == _PARAM
    assert fake.auth.jwt.login_calls == []
    assert fake.secrets.kv.v2.read_calls == []


@pytest.mark.parametrize(
    ("tenant", "ref"),
    [
        (_TENANT_A, _OTHER),
        (_TENANT_B, _OWN),
        (_TENANT_A, f"tenants/{_TENANT_A}/../{_TENANT_B}/db"),
    ],
)
async def test_a_secret_of_another_tenant_is_refused_before_any_read(
    monkeypatch: pytest.MonkeyPatch, tenant: UUID, ref: str
) -> None:
    fake = install_fake_client(monkeypatch, secret={"password": _MADE_UP_SECRET})
    with pytest.raises(SecretRefScopeError) as refused:
        await kit.read_param_secret(
            _Target(), _operator(tenant), ref, param=_PARAM, fields=("password",)
        )
    assert ref not in str(refused.value)
    assert fake.auth.jwt.login_calls == []
    assert fake.secrets.kv.v2.read_calls == []


@pytest.mark.parametrize(
    "failure",
    [
        hvac.exceptions.Forbidden("permission denied"),
        hvac.exceptions.InvalidPath("no such path"),
        hvac.exceptions.VaultDown("sealed"),
        requests.exceptions.Timeout(f"https://vault.test/v1/secret/data/{_OWN}"),
    ],
)
async def test_a_failed_read_raises_and_hides_the_path(
    monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    monkeypatch.setattr(vault_creds, "load_vault_secret_data", AsyncMock(side_effect=failure))
    with pytest.raises(SecretRefReadError) as refused:
        await kit.read_param_secret(
            _Target(), _operator(), _OWN, param=_PARAM, fields=("password",)
        )
    assert refused.value.param == _PARAM
    assert refused.value.cause_class == type(failure).__name__
    assert _OWN not in str(refused.value)


@pytest.mark.parametrize("inner", [None, [], _MADE_UP_SECRET])
async def test_a_deleted_or_broken_secret_is_an_error_of_the_input(
    monkeypatch: pytest.MonkeyPatch, inner: Any
) -> None:
    # Vault answers a read of a deleted version with ``data.data`` = null.
    fake = install_fake_client(monkeypatch)
    fake.secrets.kv.v2.secret = inner
    with pytest.raises(SecretRefReadError) as refused:
        await kit.read_param_secret(
            _Target(), _operator(), _OWN, param=_PARAM, fields=("password",)
        )
    assert refused.value.param == _PARAM
    assert refused.value.cause_class == "VaultCredentialsReadError"
    assert _OWN not in str(refused.value)
    assert _MADE_UP_SECRET not in "".join(traceback.format_exception(refused.value))


async def test_a_path_in_the_api_form_is_an_error_of_the_input(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("VAULT_KV_TENANT_SCOPE_PREFIX", "")
    get_settings.cache_clear()
    fake = install_fake_client(monkeypatch, secret={"password": _MADE_UP_SECRET})
    with pytest.raises(SecretRefReadError) as refused:
        await kit.read_param_secret(
            _Target(), _operator(), "secret/data/team/db", param=_PARAM, fields=("password",)
        )
    assert refused.value.param == _PARAM
    assert "team/db" not in str(refused.value)
    assert fake.secrets.kv.v2.read_calls == []


@pytest.mark.parametrize("payload", [_MADE_UP_SECRET.encode(), b'["made-up-262-kY7pQ"]', b""])
async def test_a_broken_google_secret_is_an_error_of_the_input(
    monkeypatch: pytest.MonkeyPatch, payload: bytes
) -> None:
    monkeypatch.setenv("GSM_PARAM_ALLOWED_PROJECTS", "proj-a")
    get_settings.cache_clear()
    client = MagicMock()
    client.access_secret_version.return_value.payload.data = payload
    backend = GcpSecretManagerBackend(
        adc_loader=lambda **_: (object(), "proj-a"),
        client_factory=lambda **_: client,
        impersonate_sa="",
    )
    monkeypatch.setitem(credential_backend.CREDENTIAL_BACKEND_REGISTRY, "gsm", backend)
    with pytest.raises(SecretRefReadError) as refused:
        await kit.read_param_secret(
            _Target(), _operator(), "gsm:proj-a/db", param=_PARAM, fields=("password",)
        )
    client.access_secret_version.assert_called_once()
    assert refused.value.param == _PARAM
    assert refused.value.cause_class == "GcpSecretManagerReadError"
    assert "proj-a/db" not in str(refused.value)
    assert _MADE_UP_SECRET not in "".join(traceback.format_exception(refused.value))


async def test_a_call_with_no_sign_in_keeps_its_own_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The scheduler catches this class, so the reader must not change it.
    fake = install_fake_client(monkeypatch, secret={"password": _MADE_UP_SECRET})
    nobody = _operator().model_copy(update={"raw_jwt": ""})
    with pytest.raises(kit.OperatorTokenRequiredError):
        await kit.read_param_secret(_Target(), nobody, _OWN, param=_PARAM, fields=("password",))
    assert fake.auth.jwt.login_calls == []


@pytest.mark.parametrize(
    ("names", "error"),
    [
        ({"fields": "password"}, TypeError),
        ({"fields": b"password"}, TypeError),
        ({"fields": bytearray(b"password")}, TypeError),
        ({"fields": ("password",), "optional": b"domain"}, TypeError),
        ({"fields": ("password",), "optional": "domain"}, TypeError),
        ({"fields": ()}, ValueError),
    ],
)
async def test_a_wrong_list_of_fields_is_refused_before_any_read(
    monkeypatch: pytest.MonkeyPatch, names: dict[str, Any], error: type[Exception]
) -> None:
    fake = install_fake_client(monkeypatch, secret={"password": _MADE_UP_SECRET})
    with pytest.raises(error):
        await kit.read_param_secret(_Target(), _operator(), _OWN, param=_PARAM, **names)
    assert fake.secrets.kv.v2.read_calls == []


# ---------------------------------------------------------------------------
# Through the dispatcher: the answer and the audit row
# ---------------------------------------------------------------------------

_OP_ID = "secretkit.password.set"


class _SecretKitConnector(kit.Connector):
    product = "secretkit"
    version = "1.x"
    impl_id = "secretkit"

    async def fingerprint(self, target: kit.Target) -> kit.FingerprintResult:  # type: ignore[override]
        raise NotImplementedError

    async def probe(self, target: kit.Target) -> kit.ProbeResult:  # type: ignore[override]
        raise NotImplementedError


async def _set_password(
    operator: kit.Operator, target: kit.Target, params: dict[str, Any]
) -> dict[str, Any]:
    path, name = kit.split_secret_ref(params[_PARAM], param=_PARAM)
    secret = await kit.read_param_secret(target, operator, path, param=_PARAM, fields=(name,))
    return {"changed": bool(secret[name])}


async def _dispatch(ref: str, tenant: UUID = _TENANT_A) -> kit.OperationResult:
    embedding = AsyncMock()
    embedding.encode_one.return_value = [0.1] * 384
    kit.register_connector_v2(
        product="secretkit", version="1.x", impl_id="secretkit", cls=_SecretKitConnector
    )
    schema: dict[str, Any] = {"type": "object", "properties": {_PARAM: {"type": "string"}}}
    await kit.register_typed_operation(
        product="secretkit",
        version="1.x",
        impl_id="secretkit",
        op_id=_OP_ID,
        handler=_set_password,
        summary="Set a password.",
        description="Test.",
        parameter_schema=schema,
        when_to_use=None,
        embedding_service=embedding,
    )
    return await dispatch(
        operator=_operator(tenant),
        connector_id="secretkit-1.x",
        op_id=_OP_ID,
        target=_Target(),
        params={_PARAM: ref},
    )


async def _audit_rows(tenant: UUID) -> list[AuditLog]:
    async with get_sessionmaker()() as session:
        query = select(AuditLog).where(AuditLog.path == _OP_ID, AuditLog.tenant_id == tenant)
        return list((await session.execute(query)).scalars().all())


@pytest.mark.parametrize(
    ("ref", "code"),
    [
        (f"{_OWN}#password", None),
        (f"{_OWN}#missing", "vault_credentials_read_error"),
        (f"{_OTHER}#password", "vault_credentials_read_error"),
        (_OWN, "invalid_params"),
    ],
)
async def test_the_caller_and_the_audit_row_get_the_reason_and_no_secret(
    monkeypatch: pytest.MonkeyPatch, ref: str, code: str | None
) -> None:
    install_fake_client(monkeypatch, secret={"password": _MADE_UP_SECRET})
    result = await _dispatch(ref)

    assert result.status == ("ok" if code is None else "error"), result.error
    assert result.extras.get("error_code") == code
    assert _MADE_UP_SECRET not in repr(result.model_dump())
    rows = await _audit_rows(_TENANT_A)
    assert len(rows) == 1
    assert _MADE_UP_SECRET not in repr(rows[0].payload)
    assert await _audit_rows(_TENANT_B) == []


async def test_a_deleted_secret_is_not_reported_as_the_targets_own_login(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = install_fake_client(monkeypatch)
    fake.secrets.kv.v2.secret = None  # type: ignore[assignment]
    result = await _dispatch(f"{_OWN}#password")

    assert result.status == "error"
    assert result.extras["error_code"] == "vault_credentials_read_error"
    assert result.extras["param"] == _PARAM
    assert _OWN not in repr(result.model_dump())
    assert len(await _audit_rows(_TENANT_A)) == 1
    assert await _audit_rows(_TENANT_B) == []
