# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The reason in the record of a failed read of a target's secret.

The reason has one order: no path, then a path in a wrong form, then a
refusal by MEHO's own check before any call to the store, then an error of
the store. These tests read the record that ``watch_secret_reads`` collects
around the shared loader, with no store reached.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import pytest

from meho_backplane.auth import vault as vault_module
from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.auth.vault import VaultRoleDeniedError
from meho_backplane.connectors._shared import credential_backend as cb
from meho_backplane.connectors._shared.credential_backend import (
    SecretReadFailure,
    watch_secret_reads,
)
from meho_backplane.connectors._shared.gsm_creds import GcpSecretManagerBackend
from meho_backplane.connectors._shared.vault_creds import load_vault_secret_data
from meho_backplane.settings import get_settings

_TENANT = UUID(int=7)


@pytest.fixture(autouse=True)
def _settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    monkeypatch.setenv("VAULT_OIDC_ROLE", "meho-mcp")
    monkeypatch.setenv("GSM_PARAM_ALLOWED_PROJECTS", "my-project")
    monkeypatch.delenv("VAULT_OIDC_ROLE_BY_TENANT", raising=False)
    monkeypatch.delenv("VAULT_KV_TENANT_SCOPE_PREFIX", raising=False)
    monkeypatch.delenv("GSM_WIF_AUDIENCE", raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@dataclass
class _Target:
    secret_ref: str | None
    name: str = "reason-target"
    host: str = "reason-target.example.test"


class _NoStoreCall:
    """A store backend that fails the test when MEHO calls it."""

    async def load_secret_data(self, secret_ref: str, operator: Any, **_: Any) -> dict[str, object]:
        raise AssertionError("the store was called")


class _FailingStore:
    """A store backend whose read fails as an error of the store."""

    async def load_secret_data(self, secret_ref: str, operator: Any, **_: Any) -> dict[str, object]:
        raise ConnectionError("made-up store failure")


def _operator(jwt: str = "op.jwt.value") -> Operator:
    return Operator(
        sub="reason-operator",
        name=None,
        email=None,
        raw_jwt=jwt,
        tenant_id=_TENANT,
        tenant_role=TenantRole.OPERATOR,
    )


async def _failed_read(secret_ref: str | None, operator: Operator) -> SecretReadFailure:
    with watch_secret_reads() as failures, pytest.raises(Exception):  # noqa: B017
        await load_vault_secret_data(_Target(secret_ref), operator)
    assert len(failures) == 1
    return failures[0]


async def test_no_path_is_missing() -> None:
    assert (await _failed_read(None, _operator())).fault == "missing"


@pytest.mark.parametrize("jwt", ["op.jwt.value", ""], ids=["token", "no_token"])
async def test_a_vault_path_in_the_api_form_is_a_wrong_form_also_with_no_token(jwt: str) -> None:
    """The form is judged before the token check, which raises first."""
    failure = await _failed_read("secret/data/tenants/x/t", _operator(jwt))
    assert failure.fault == "wrong_form"


async def test_a_vault_read_with_no_token_is_refused() -> None:
    failure = await _failed_read("tenants/x/t", _operator(""))
    assert failure.fault == "refused"


async def test_a_vault_path_outside_the_tenant_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A tenant with its own Vault role reads only inside its folder: MEHO refuses the rest."""
    monkeypatch.setenv("VAULT_OIDC_ROLE_BY_TENANT", f"{_TENANT}=own-role")
    get_settings.cache_clear()
    failure = await _failed_read("tenants/other/t", _operator())
    assert failure.fault == "refused"
    assert failure.kind == "vault"


async def test_a_vault_error_of_the_store_stays_a_store_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(cb.CREDENTIAL_BACKEND_REGISTRY, "vault", _FailingStore())
    failure = await _failed_read("tenants/x/t", _operator())
    assert failure.fault == "store_error"


@pytest.mark.parametrize("secret_ref", ["gsm:/login", "gsm:/login#password"])
async def test_a_google_path_with_no_project_is_a_wrong_form(
    monkeypatch: pytest.MonkeyPatch, secret_ref: str
) -> None:
    """No change of the allowed list can fix an empty project: the form decides."""
    monkeypatch.setitem(cb.CREDENTIAL_BACKEND_REGISTRY, "gsm", _NoStoreCall())
    failure = await _failed_read(secret_ref, _operator())
    assert failure.fault == "wrong_form"


async def test_a_valid_google_path_in_a_project_not_allowed_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(cb.CREDENTIAL_BACKEND_REGISTRY, "gsm", _NoStoreCall())
    failure = await _failed_read("gsm:other-project/login", _operator())
    assert failure.fault == "refused"
    assert failure.place == ("other-project", "login", "latest")


async def test_a_google_sign_in_setting_that_does_not_match_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MEHO's own check of its Google sign-in settings refuses before any Google call."""
    monkeypatch.setenv(
        "GSM_WIF_AUDIENCE",
        "//iam.googleapis.com/projects/1/locations/global/"
        "workloadIdentityPools/other-pool/providers/keycloak",
    )
    monkeypatch.setenv("GSM_WIF_POOL_ID", "meho-pool")
    get_settings.cache_clear()

    def _no_client(**_: Any) -> Any:
        raise AssertionError("the store was called")

    backend = GcpSecretManagerBackend(client_factory=_no_client)
    monkeypatch.setitem(cb.CREDENTIAL_BACKEND_REGISTRY, "gsm", backend)
    failure = await _failed_read("gsm:my-project/login", _operator())
    assert failure.fault == "refused"


async def test_a_google_error_of_the_store_stays_a_store_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(cb.CREDENTIAL_BACKEND_REGISTRY, "gsm", _FailingStore())
    failure = await _failed_read("gsm:my-project/login", _operator())
    assert failure.fault == "store_error"


@pytest.mark.parametrize(
    ("secret_ref", "place"),
    [
        ("tenants/x/t", ("secret", "tenants/x/t")),
        ("vault:tenants/x/t", ("secret", "tenants/x/t")),
        ("gsm:my-project/login#password", ("my-project", "login", "latest")),
        ("gsm:my-project/login/versions/3", ("my-project", "login", "3")),
        ("made-up:folder/login", ("folder/login",)),
        ("wrapped:hvs.made-up-wrapping-token", ()),
    ],
    ids=["vault", "vault_scheme", "gsm_field", "gsm_version", "other_kind", "wrapped"],
)
async def test_the_place_of_a_failed_read_is_a_name_or_a_path_never_a_value(
    monkeypatch: pytest.MonkeyPatch, secret_ref: str, place: tuple[str, ...]
) -> None:
    """A wrapped credential's ref is a single-use token, so its record has no place."""
    for kind in ("vault", "gsm", "made-up", cb.WRAPPED_CREDENTIAL_SCHEME):
        monkeypatch.setitem(cb.CREDENTIAL_BACKEND_REGISTRY, kind, _FailingStore())
    failure = await _failed_read(secret_ref, _operator())
    assert failure.place == place
    assert "made-up-wrapping-token" not in repr(failure.place)
    assert "password" not in repr(failure.place)


async def test_a_tenant_meho_gives_no_vault_role_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MEHO itself denies the shared login role to a tenant not on its list: no Vault login."""
    monkeypatch.setenv("VAULT_OIDC_ROLE_TENANTS", str(UUID(int=8)))
    get_settings.cache_clear()

    async def _no_login(*_: Any, **__: Any) -> None:
        raise AssertionError("MEHO tried a Vault login")

    monkeypatch.setattr(vault_module, "_to_thread_jwt_login", _no_login)
    failure = await _failed_read("tenants/x/t", _operator())
    assert isinstance(failure.error, VaultRoleDeniedError)
    assert failure.fault == "refused"


async def test_a_role_denial_that_vault_returns_stays_a_store_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _vault_denies(*_: Any, **__: Any) -> None:
        raise VaultRoleDeniedError("made-up denial of the store")

    monkeypatch.setattr(vault_module, "_to_thread_jwt_login", _vault_denies)
    failure = await _failed_read("tenants/x/t", _operator())
    assert isinstance(failure.error, VaultRoleDeniedError)
    assert failure.fault == "store_error"


class _UnwrapsOnlyTokenB:
    """A wrapped-credential store whose unwrap of token A fails and of token B works."""

    async def load_secret_data(self, secret_ref: str, operator: Any, **_: Any) -> dict[str, object]:
        if secret_ref != "token-b":
            raise ConnectionError("made-up failed unwrap")
        return {"username": "u", "password": "p"}


async def test_a_good_unwrap_of_one_token_keeps_the_failed_unwrap_of_another(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each wrapped token is read once, so its good read repairs no other failed read."""
    monkeypatch.setitem(
        cb.CREDENTIAL_BACKEND_REGISTRY, cb.WRAPPED_CREDENTIAL_SCHEME, _UnwrapsOnlyTokenB()
    )
    with watch_secret_reads() as failures:
        with pytest.raises(ConnectionError):
            await load_vault_secret_data(_Target("wrapped:token-a"), _operator())
        await load_vault_secret_data(_Target("wrapped:token-b"), _operator())
    assert [f.kind for f in failures] == [cb.WRAPPED_CREDENTIAL_SCHEME]
    assert "token-a" not in repr(failures[0].place)
