# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Behavioural tests for the Vault OIDC forward-auth primitive.

Coverage matrix (per Task #23 acceptance criteria):

* Happy path: ``vault_client_for_operator(operator)`` performs
  ``jwt_login`` against the configured role + mount path, yields a
  client that can read a secret, and revokes the issued token on exit.
* Token revocation: the same suite asserts ``revoke_self`` runs on
  context exit even when the body raises.
* Per-request login: each entry into the context manager performs an
  independent ``jwt_login`` (no caching across calls).
* Vault readiness probe: passes when ``/sys/health`` returns 200 with
  ``sealed: false``; reports ``sealed`` / ``uninitialized`` /
  ``http_429`` (standby) / ``unreachable`` distinctly in ``detail``.

Failure-mode coverage beyond these basics is the responsibility of
Task #25 (G2.2-T4); this file ships a happy-path-plus-sanity-check
suite so #23 can land in isolation. The Vault-unreachable and
role-denied paths are exercised here as sanity checks because they're
the two failure modes most likely to regress on hvac upgrades.

Test isolation strategy: the production code constructs the hvac
client through one private helper (``_build_client``). Tests
monkey-patch that helper with a fake whose methods record calls and
return whatever the test scenario demands — no real HTTP, no
``requests``-level mocking, no Vault container. This keeps the suite
fast (entire run is sub-second) and decouples it from the wire-level
``requests`` library that hvac depends on.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

import hvac.exceptions
import pytest
import requests.exceptions

from meho_backplane.auth import vault as vault_module
from meho_backplane.auth.delegation import delegated_operator
from meho_backplane.auth.operator import (
    Operator,
    PrincipalKind,
    RoleGroup,
    TenantMembership,
    TenantRole,
)
from meho_backplane.auth.vault import (
    VaultClientError,
    VaultNotConfiguredError,
    VaultRoleDeniedError,
    VaultUnreachableError,
    vault_client_for_operator,
    vault_readiness_probe,
)
from meho_backplane.settings import get_settings

from ._vault_fakes import _FakeAuth, _FakeJWTAuth, _FakeSysBackend, _FakeTokenAuth

# ---------------------------------------------------------------------------
# Test fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Pin every env var the Settings model reads.

    Settings are cached per-process via ``functools.lru_cache``; without
    a per-test reset, an env-var change wouldn't propagate.
    """
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    monkeypatch.setenv("VAULT_OIDC_ROLE", "meho-mcp")
    monkeypatch.setenv("VAULT_OIDC_MOUNT_PATH", "jwt")
    monkeypatch.setenv("VAULT_TIMEOUT_SECONDS", "5.0")
    monkeypatch.delenv("VAULT_NAMESPACE", raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@dataclass
class _FakeSecretsKVv2:
    """Stand-in for ``client.secrets.kv.v2`` covering one secret read."""

    fixture_secret: dict[str, Any] = field(default_factory=dict)
    last_token_seen: str | None = None
    parent: _FakeClient | None = None

    def read_secret_version(self, path: str, **_kwargs: Any) -> dict[str, Any]:
        # Capture whichever token the client carries when the read fires —
        # the happy-path test asserts the post-login token is in effect.
        if self.parent is not None:
            self.last_token_seen = self.parent.token
        return {"data": {"data": self.fixture_secret, "metadata": {"path": path}}}


@dataclass
class _FakeSecretsKV:
    v2: _FakeSecretsKVv2


@dataclass
class _FakeSecrets:
    kv: _FakeSecretsKV


@dataclass
class _FakeClient:
    """In-memory stand-in for :class:`hvac.Client`.

    Carries the public attributes the production code touches —
    ``token``, ``auth``, ``sys``, ``secrets`` — and nothing more.
    Constructed through :func:`_install_fake_client` so the
    ``vault_module._build_client`` seam returns it on every call.
    """

    url: str
    timeout: float
    namespace: str | None
    token: str | None
    auth: _FakeAuth
    sys: _FakeSysBackend
    secrets: _FakeSecrets


def _install_fake_client(
    monkeypatch: pytest.MonkeyPatch,
    *,
    health_payload: Any = None,
    health_exc: Exception | None = None,
    login_exc: Exception | None = None,
    revoke_exc: Exception | None = None,
    secret_data: dict[str, Any] | None = None,
) -> _FakeClient:
    """Patch ``vault_module._build_client`` to return a controllable fake.

    Returns the fake so individual tests can read ``login_calls`` /
    ``revoke_calls`` / ``read_calls`` after exercising the production
    code path.
    """
    jwt_auth = _FakeJWTAuth(raise_on_login=login_exc)
    token_auth = _FakeTokenAuth(raise_on_revoke=revoke_exc)
    sys_backend = _FakeSysBackend(
        payload=health_payload,
        raise_on_read=health_exc,
    )
    kv_v2 = _FakeSecretsKVv2(fixture_secret=secret_data or {})
    fake = _FakeClient(
        url="https://vault.test",
        timeout=5.0,
        namespace=None,
        token=None,
        auth=_FakeAuth(jwt=jwt_auth, token=token_auth),
        sys=sys_backend,
        secrets=_FakeSecrets(kv=_FakeSecretsKV(v2=kv_v2)),
    )
    # Cross-link so the fake jwt_login can mutate ``fake.token`` and the
    # secret read can capture the active token at call time — both
    # behaviours that the real hvac client exhibits.
    jwt_auth.parent = fake
    kv_v2.parent = fake

    def _fake_build_client(_settings: Any, *, token: str | None = None) -> _FakeClient:
        fake.token = token
        return fake

    monkeypatch.setattr(vault_module, "_build_client", _fake_build_client)
    return fake


_DEFAULT_TEST_TENANT = "00000000-0000-0000-0000-00000000a0a0"


def _make_operator(
    jwt: str = "fake.jwt.value",
    *,
    check_runner_dispatch: bool = False,
    tenant_id: str = _DEFAULT_TEST_TENANT,
    agent_role_capped: bool = False,
) -> Operator:
    """Build a minimal :class:`Operator` for the forward-auth tests.

    ``check_runner_dispatch`` models the in-process check-runner's synthetic
    dispatch operator (#2757) — the only operator whose Vault JWT login
    resolves ``vault_check_runner_role`` instead of ``vault_oidc_role``.
    ``tenant_id`` lets the #3852 per-tenant-role tests place the operator in
    a specific tenant.
    """
    return Operator(
        sub="op-1",
        name="Alice",
        email="alice@example.com",
        raw_jwt=jwt,
        tenant_id=tenant_id,
        tenant_role="operator",
        check_runner_dispatch=check_runner_dispatch,
        agent_role_capped=agent_role_capped,
    )


# ---------------------------------------------------------------------------
# Settings smoke-test
# ---------------------------------------------------------------------------


def test_settings_carry_vault_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    """Vault settings load from env with the documented defaults."""
    monkeypatch.delenv("VAULT_OIDC_ROLE", raising=False)
    monkeypatch.delenv("VAULT_OIDC_MOUNT_PATH", raising=False)
    monkeypatch.delenv("VAULT_TIMEOUT_SECONDS", raising=False)
    monkeypatch.delenv("VAULT_NAMESPACE", raising=False)
    get_settings.cache_clear()
    settings = get_settings()
    assert str(settings.vault_addr).startswith("https://vault.test")
    assert settings.vault_oidc_role == "meho-mcp"
    assert settings.vault_oidc_mount_path == "jwt"
    assert settings.vault_namespace is None
    assert settings.vault_timeout_seconds == 10.0


def test_settings_vault_namespace_empty_string_normalises_to_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Operator misconfiguration (``VAULT_NAMESPACE=``) is treated as OSS.

    Vault's own CLI silently drops empty ``-namespace`` values; we
    follow that convention so a misset env var doesn't poison every
    request with an empty ``X-Vault-Namespace`` header.
    """
    monkeypatch.setenv("VAULT_NAMESPACE", "")
    get_settings.cache_clear()
    settings = get_settings()
    assert settings.vault_namespace is None


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------


async def test_vault_client_for_operator_logs_in_and_yields_authenticated_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``jwt_login`` runs once, the client carries the issued token, the
    body can read a secret, and ``revoke_self`` runs on exit.
    """
    fake = _install_fake_client(
        monkeypatch,
        secret_data={"username": "demo", "password": "s3cret"},
    )
    operator = _make_operator(jwt="op-jwt")

    async with vault_client_for_operator(operator) as client:
        # Cast: the fake quacks like hvac.Client for the surface the
        # caller exercises, even though it isn't a subclass.
        secret = client.secrets.kv.v2.read_secret_version(  # type: ignore[attr-defined]
            path="meho/test/federation",
        )
        assert secret["data"]["data"] == {"username": "demo", "password": "s3cret"}
        # The fake captured the token in effect at call time — the
        # post-login one, not the pre-login None.
        assert fake.secrets.kv.v2.last_token_seen == fake.auth.jwt.issued_token

    # Login was called with the configured role + mount path + raw jwt.
    assert fake.auth.jwt.login_calls == [
        {"role": "meho-mcp", "jwt": "op-jwt", "path": "jwt"},
    ]
    # Token was revoked on context exit.
    assert fake.auth.token.revoke_calls == 1


async def test_agent_token_that_says_tenant_admin_gets_no_vault_login(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Vault reads the role from the token, so MEHO does not send a capped agent token."""
    fake = _install_fake_client(monkeypatch)
    operator = _make_operator(jwt="old-agent-jwt", agent_role_capped=True).model_copy(
        update={"principal_kind": PrincipalKind.AGENT}
    )

    with pytest.raises(VaultRoleDeniedError, match="register it again"):
        async with vault_client_for_operator(operator):
            pass  # pragma: no cover - the login is refused first

    assert fake.auth.jwt.login_calls == []
    assert fake.auth.token.revoke_calls == 0


_OTHER_TEST_TENANT = "00000000-0000-0000-0000-00000000b0b0"
#: A made-up token value; no answer, error or log line may hold it.
_MADE_UP_TOKEN = "made-up-admin-token-7f3a9c"


def _person(role: TenantRole, *, tenant_id: str = _DEFAULT_TEST_TENANT) -> Operator:
    return Operator(
        sub="person-1",
        raw_jwt=_MADE_UP_TOKEN,
        tenant_id=UUID(tenant_id),
        tenant_role=role,
        principal_kind=PrincipalKind.USER,
    )


async def test_hosted_run_an_admin_starts_gets_no_vault_login(
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    """The run acts as an Operator, but the token says Admin: MEHO does not send it."""
    fake = _install_fake_client(monkeypatch)
    run_identity = delegated_operator(_person(TenantRole.TENANT_ADMIN))

    with pytest.raises(VaultRoleDeniedError, match="hosted agent run") as refused:
        async with vault_client_for_operator(run_identity):
            pass  # pragma: no cover - the login is refused first

    assert fake.auth.jwt.login_calls == []
    assert fake.auth.token.revoke_calls == 0
    # The refusal names what to do, and never holds the token.
    assert "no Admin rights in any tenant" in str(refused.value)
    assert _MADE_UP_TOKEN not in str(refused.value)
    assert _MADE_UP_TOKEN not in repr(refused.value)
    captured = capfd.readouterr()
    assert _MADE_UP_TOKEN not in captured.out + captured.err


async def test_credential_read_of_a_hosted_run_an_admin_starts_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A connector's credential read in such a run stops before any Vault call."""
    from meho_backplane.connectors._shared.vault_creds import VaultCredentialBackend

    fake = _install_fake_client(monkeypatch, secret_data={"password": "s3cret"})
    run_identity = delegated_operator(_person(TenantRole.TENANT_ADMIN))

    with pytest.raises(VaultRoleDeniedError):
        await VaultCredentialBackend().load_secret_data(
            "targets/one", run_identity, target_name="one"
        )

    assert fake.auth.jwt.login_calls == []
    assert fake.secrets.kv.v2.last_token_seen is None


@pytest.mark.parametrize("role", [TenantRole.OPERATOR, TenantRole.READ_ONLY])
async def test_hosted_run_a_lower_role_starts_logs_in_as_before(
    monkeypatch: pytest.MonkeyPatch, role: TenantRole
) -> None:
    """The token says the same role the run acts with, so the login goes ahead."""
    fake = _install_fake_client(monkeypatch)

    async with vault_client_for_operator(delegated_operator(_person(role))):
        pass

    assert fake.auth.jwt.login_calls == [{"role": "meho-mcp", "jwt": _MADE_UP_TOKEN, "path": "jwt"}]


async def test_admin_outside_a_hosted_run_still_logs_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only the run's identity is refused, not the Admin's own requests."""
    fake = _install_fake_client(monkeypatch)

    async with vault_client_for_operator(_person(TenantRole.TENANT_ADMIN)):
        pass

    assert len(fake.auth.jwt.login_calls) == 1


async def test_hosted_run_in_a_lower_tenant_of_an_admin_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One login, Admin in tenant A and Operator in tenant B: the run in B is refused too.

    Vault sees the whole token, not the tenant the run works in. A second
    person who is only an Operator in tenant B still logs in.
    """
    fake = _install_fake_client(monkeypatch)
    memberships = (
        TenantMembership(
            tenant_id=UUID(_DEFAULT_TEST_TENANT), name="tenant-a", group=RoleGroup.ADMINS
        ),
        TenantMembership(
            tenant_id=UUID(_OTHER_TEST_TENANT), name="tenant-b", group=RoleGroup.OPERATORS
        ),
    )
    admin_in_a = _person(TenantRole.OPERATOR, tenant_id=_OTHER_TEST_TENANT).model_copy(
        update={"tenants": memberships}
    )
    operator_only = _person(TenantRole.OPERATOR, tenant_id=_OTHER_TEST_TENANT).model_copy(
        update={
            "sub": "person-2",
            "tenants": (
                TenantMembership(
                    tenant_id=UUID(_OTHER_TEST_TENANT), name="tenant-b", group=RoleGroup.OPERATORS
                ),
            ),
        }
    )

    with pytest.raises(VaultRoleDeniedError, match="hosted agent run") as refused:
        async with vault_client_for_operator(delegated_operator(admin_in_a)):
            pass  # pragma: no cover - the login is refused first
    assert fake.auth.jwt.login_calls == []
    assert _MADE_UP_TOKEN not in str(refused.value)

    async with vault_client_for_operator(delegated_operator(operator_only)):
        pass
    assert len(fake.auth.jwt.login_calls) == 1


@pytest.mark.parametrize("role", [TenantRole.OPERATOR, TenantRole.READ_ONLY])
async def test_hosted_run_of_a_platform_admin_with_a_lower_role_is_refused(
    monkeypatch: pytest.MonkeyPatch, role: TenantRole
) -> None:
    """The token names the platform admin group, so Vault would give admin rights."""
    fake = _install_fake_client(monkeypatch)
    person = _person(role).model_copy(update={"platform_admin": True})

    with pytest.raises(VaultRoleDeniedError, match="platform admin"):
        async with vault_client_for_operator(delegated_operator(person)):
            pass  # pragma: no cover - the login is refused first

    assert fake.auth.jwt.login_calls == []
    # The platform admin's own requests outside a run still log in.
    async with vault_client_for_operator(person):
        pass
    assert len(fake.auth.jwt.login_calls) == 1


async def test_vault_client_for_operator_revokes_token_even_when_body_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The ``finally`` branch guarantees revoke runs on the unhappy path too."""
    fake = _install_fake_client(monkeypatch)
    operator = _make_operator()

    class _BoomError(Exception):
        pass

    with pytest.raises(_BoomError):
        async with vault_client_for_operator(operator):
            raise _BoomError("user code blew up")

    assert fake.auth.token.revoke_calls == 1


async def test_vault_client_for_operator_per_request_login(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each entry performs an independent login; v0.1 has no token cache."""
    fake = _install_fake_client(monkeypatch)
    operator = _make_operator()

    async with vault_client_for_operator(operator):
        pass
    async with vault_client_for_operator(operator):
        pass

    assert len(fake.auth.jwt.login_calls) == 2
    assert fake.auth.token.revoke_calls == 2


async def test_vault_client_revoke_failure_does_not_propagate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed revoke is best-effort — it must not surface as an error.

    The body has already returned its result. A failed revoke means
    the token will time out on its own TTL; it does not invalidate
    the secret read that succeeded a moment earlier.
    """
    fake = _install_fake_client(
        monkeypatch,
        revoke_exc=hvac.exceptions.InvalidRequest("token already revoked"),
    )
    operator = _make_operator()

    async with vault_client_for_operator(operator):
        pass

    assert fake.auth.token.revoke_calls == 1


# ---------------------------------------------------------------------------
# Sanity-check failure modes (full coverage in Task #25)
# ---------------------------------------------------------------------------


async def test_vault_unreachable_wraps_to_unreachable_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Connection failure during login surfaces as ``VaultUnreachableError``."""
    _install_fake_client(
        monkeypatch,
        login_exc=requests.exceptions.ConnectionError("no route to host"),
    )

    with pytest.raises(VaultUnreachableError) as exc_info:
        async with vault_client_for_operator(_make_operator()):
            pytest.fail("body should not run when login raises")
    assert "ConnectionError" in str(exc_info.value)


async def test_vault_timeout_wraps_to_unreachable_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A read timeout maps to ``VaultUnreachableError`` (same operator action)."""
    _install_fake_client(
        monkeypatch,
        login_exc=requests.exceptions.Timeout("read timed out"),
    )

    with pytest.raises(VaultUnreachableError):
        async with vault_client_for_operator(_make_operator()):
            pytest.fail("body should not run when login raises")


async def test_vault_role_denied_wraps_to_role_denied_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 403 from Vault surfaces as ``VaultRoleDeniedError``."""
    _install_fake_client(
        monkeypatch,
        login_exc=hvac.exceptions.Forbidden("permission denied"),
    )

    with pytest.raises(VaultRoleDeniedError):
        async with vault_client_for_operator(_make_operator()):
            pytest.fail("body should not run when login raises")


async def test_vault_other_error_wraps_to_client_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-403 hvac errors collapse to the base ``VaultClientError``."""
    _install_fake_client(
        monkeypatch,
        login_exc=hvac.exceptions.InvalidRequest("bad mount path"),
    )

    with pytest.raises(VaultClientError) as exc_info:
        async with vault_client_for_operator(_make_operator()):
            pytest.fail("body should not run when login raises")
    # Must NOT be a subclass — it's the generic catchall.
    assert not isinstance(exc_info.value, VaultUnreachableError | VaultRoleDeniedError)


# ---------------------------------------------------------------------------
# Readiness probe
# ---------------------------------------------------------------------------


async def test_readiness_probe_passes_on_unsealed_active_vault(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _install_fake_client(
        monkeypatch,
        health_payload={
            "initialized": True,
            "sealed": False,
            "standby": False,
            "version": "1.18.0",
        },
    )
    result = await vault_readiness_probe()

    assert result.name == "vault"
    assert result.ok is True
    assert result.detail == "sealed=False"
    assert fake.sys.read_calls == [{"method": "GET"}]


async def test_readiness_probe_fails_on_sealed_vault(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sealed Vault answers ``/sys/health`` but cannot honour OIDC logins."""
    _install_fake_client(
        monkeypatch,
        health_payload={"initialized": True, "sealed": True},
    )
    result = await vault_readiness_probe()

    assert result.ok is False
    assert result.detail == "sealed"


async def test_readiness_probe_fails_on_uninitialized_vault(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_fake_client(
        monkeypatch,
        health_payload={"initialized": False, "sealed": False},
    )
    result = await vault_readiness_probe()

    assert result.ok is False
    assert result.detail == "uninitialized"


async def test_readiness_probe_passes_on_standby_node(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Standby Vault returns 429; hvac returns the raw Response.

    For v0.1 we accept standby as "Vault reachable" — the probe is
    binary, and a standby node is still serving at the API surface.
    """

    class _FakeResponse:
        status_code = 429

    _install_fake_client(monkeypatch, health_payload=_FakeResponse())
    result = await vault_readiness_probe()

    assert result.ok is True
    assert result.detail == "http_429"


async def test_readiness_probe_reports_unexpected_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A status code outside the documented matrix surfaces verbatim."""

    class _FakeResponse:
        status_code = 418

    _install_fake_client(monkeypatch, health_payload=_FakeResponse())
    result = await vault_readiness_probe()

    assert result.ok is False
    assert result.detail is not None
    assert "418" in result.detail


async def test_readiness_probe_fails_when_vault_unreachable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_fake_client(
        monkeypatch,
        health_exc=requests.exceptions.ConnectionError("dns failure"),
    )
    result = await vault_readiness_probe()

    assert result.ok is False
    assert result.detail is not None
    assert result.detail.startswith("unreachable: ConnectionError")


async def test_readiness_probe_handles_settings_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missing required env var on probe call yields ``settings_unavailable``.

    Probes run on every ``/ready`` hit; if an operator deletes a
    still-required env var mid-flight (or the cache is cleared and the
    env is incomplete), the probe must report rather than raise —
    uncaught probe exceptions surface as 500 from ``/ready`` (Task #19's
    deliberate fail-loud contract for probe-implementation bugs), and
    a settings-resolution failure is a configuration drift, not a
    probe bug.

    ``VAULT_ADDR`` is no longer required (#2277), so this exercises the
    branch with ``KEYCLOAK_ISSUER_URL`` — one of the env vars
    ``get_settings`` still reads via ``os.environ[...]``.
    """
    monkeypatch.delenv("KEYCLOAK_ISSUER_URL", raising=False)
    get_settings.cache_clear()

    result = await vault_readiness_probe()

    assert result.ok is False
    assert result.detail is not None
    assert result.detail.startswith("settings_unavailable:")


# ---------------------------------------------------------------------------
# Fail-closed on actual use when VAULT_ADDR is unset (#2277)
# ---------------------------------------------------------------------------


def test_not_configured_error_is_vault_client_error_subclass() -> None:
    """The new error rides the handled ``VaultClientError`` family.

    The dispatcher maps every ``VaultClientError`` to a handled
    ``connector_error`` (4xx-class) result — never a 5xx — so a caller
    catching the base class handles a misconfigured Vault uniformly with
    every other Vault-side failure.
    """
    assert issubclass(VaultNotConfiguredError, VaultClientError)


async def test_vault_client_for_operator_raises_not_configured_when_vault_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``CREDENTIAL_BACKEND=vault`` with no ``VAULT_ADDR`` fails at first use.

    The app still boots (``get_settings()`` constructs cleanly with
    ``vault_addr is None``), but the first Vault operation raises the
    actionable ``VaultNotConfiguredError`` — proven here — rather than a
    bare ``KeyError`` at startup or a bogus ``str(None)`` URL. The real
    ``_build_client`` runs (no fake seam installed) so the guard is
    exercised end to end. The message names both env vars so an operator
    can self-serve the fix.
    """
    monkeypatch.delenv("VAULT_ADDR", raising=False)
    get_settings.cache_clear()

    with pytest.raises(VaultNotConfiguredError) as exc_info:
        async with vault_client_for_operator(_make_operator()):
            pass  # pragma: no cover - client construction raises first

    message = str(exc_info.value)
    assert "VAULT_ADDR" in message
    assert "CREDENTIAL_BACKEND" in message
    # Handled family — never surfaces as a 5xx.
    assert isinstance(exc_info.value, VaultClientError)


async def test_readiness_probe_skips_when_vault_unconfigured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No ``VAULT_ADDR`` (a Vault-free ``gsm`` install) → skipped, not failed.

    Vault is an optional credential backend since #2227. When it is not
    configured the probe returns ``ok=True`` with ``detail="not_configured"``
    so a GSM-only deploy's ``/api/v1/health`` readiness stays green,
    mirroring the docs-backends probe's skip-unconfigured contract
    (#1606). The connector is never constructed on this path — if it
    were, it would fail against the string ``"None"`` URL.
    """
    monkeypatch.delenv("VAULT_ADDR", raising=False)
    get_settings.cache_clear()

    result = await vault_readiness_probe()

    assert result.name == "vault"
    assert result.ok is True
    assert result.detail == "not_configured"


# ---------------------------------------------------------------------------
# #2757 — per-principal role selection for the check-runner's dispatch
# ---------------------------------------------------------------------------


async def test_check_runner_dispatch_operator_uses_dedicated_role(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A ``check_runner_dispatch`` operator logs in under ``vault_check_runner_role`` (AC2).

    With ``VAULT_CHECK_RUNNER_ROLE`` set, background Sensor dispatch — the
    only path that carries the marker — resolves the dedicated bounded role,
    so an operator can scope it to just the secrets Sensors read.
    """
    monkeypatch.setenv("VAULT_CHECK_RUNNER_ROLE", "meho-check-runner")
    get_settings.cache_clear()
    fake = _install_fake_client(monkeypatch)
    operator = _make_operator(jwt="runner-jwt", check_runner_dispatch=True)

    async with vault_client_for_operator(operator):
        pass

    assert fake.auth.jwt.login_calls == [
        {"role": "meho-check-runner", "jwt": "runner-jwt", "path": "jwt"},
    ]


async def test_interactive_operator_keeps_oidc_role_when_dedicated_role_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An ordinary operator keeps ``vault_oidc_role`` even when the dedicated
    role is configured (AC2).

    The dedicated role is opt-in *for the runner only*; the interactive /
    operator credential-read path must stay on the wide role or every human
    Vault read (and the ``/api/v1/health`` federation proof) would break.
    """
    monkeypatch.setenv("VAULT_CHECK_RUNNER_ROLE", "meho-check-runner")
    get_settings.cache_clear()
    fake = _install_fake_client(monkeypatch)
    operator = _make_operator(jwt="op-jwt", check_runner_dispatch=False)

    async with vault_client_for_operator(operator):
        pass

    assert fake.auth.jwt.login_calls == [
        {"role": "meho-mcp", "jwt": "op-jwt", "path": "jwt"},
    ]


async def test_check_runner_dispatch_falls_back_to_oidc_role_when_setting_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With ``VAULT_CHECK_RUNNER_ROLE`` unset, even a runner-dispatch operator
    keeps ``vault_oidc_role`` — today's behaviour byte-for-byte (AC2).
    """
    monkeypatch.delenv("VAULT_CHECK_RUNNER_ROLE", raising=False)
    get_settings.cache_clear()
    fake = _install_fake_client(monkeypatch)
    operator = _make_operator(jwt="runner-jwt", check_runner_dispatch=True)

    async with vault_client_for_operator(operator):
        pass

    assert fake.auth.jwt.login_calls == [
        {"role": "meho-mcp", "jwt": "runner-jwt", "path": "jwt"},
    ]


async def test_check_runner_role_denial_fails_closed_without_falling_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A denial on the dedicated role surfaces ``VaultRoleDeniedError`` and
    never retries under the wide role (AC4 — fail-closed).

    This is the security core of #2757: a mis-scoped dedicated role must make
    the Sensor evaluate ``unknown`` (the caller maps ``VaultRoleDeniedError``
    to a structured error), *not* silently widen background dispatch back to
    ``vault_oidc_role``. The single login call, pinned to the dedicated role,
    is the proof there is no fallback.
    """
    monkeypatch.setenv("VAULT_CHECK_RUNNER_ROLE", "meho-check-runner")
    get_settings.cache_clear()
    fake = _install_fake_client(
        monkeypatch,
        login_exc=hvac.exceptions.Forbidden("role denied"),
    )
    operator = _make_operator(jwt="runner-jwt", check_runner_dispatch=True)

    with pytest.raises(VaultRoleDeniedError):
        async with vault_client_for_operator(operator):
            pass

    # Exactly one login attempt, against the dedicated role — no retry under
    # ``meho-mcp``.
    assert fake.auth.jwt.login_calls == [
        {"role": "meho-check-runner", "jwt": "runner-jwt", "path": "jwt"},
    ]


# ---------------------------------------------------------------------------
# #3852 — per-tenant Vault JWT role selection (VAULT_OIDC_ROLE_BY_TENANT)
# ---------------------------------------------------------------------------

_TENANT_A = "aaaaaaaa-0000-4000-8000-00000000aaaa"
_TENANT_B = "bbbbbbbb-0000-4000-8000-00000000bbbb"


def test_resolve_role_for_tenant_matches_maps_and_skips_malformed() -> None:
    """The CSV resolver matches by tenant UUID and tolerates junk entries.

    Empty map ⇒ ``None`` (caller falls back to the global role). A matching
    entry returns its role; an unmatched tenant returns ``None``. Malformed
    chunks (no ``=``, bad UUID, blank) are skipped, never raised — a single
    typo cannot break every login (the startup validator is the loud gate).
    """
    resolve = vault_module._resolve_role_for_tenant
    from uuid import UUID

    assert resolve("", UUID(_TENANT_A)) is None
    assert resolve(f"{_TENANT_A}=meho-mcp-sandbox", UUID(_TENANT_A)) == "meho-mcp-sandbox"
    assert resolve(f"{_TENANT_A}=meho-mcp-sandbox", UUID(_TENANT_B)) is None
    # Whitespace + a leading malformed chunk are tolerated; the good one wins.
    assert (
        resolve(f" not-a-pair , {_TENANT_A} = meho-mcp-sandbox ", UUID(_TENANT_A))
        == "meho-mcp-sandbox"
    )


async def test_operator_tenant_maps_to_dedicated_role_when_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An operator whose tenant is in the map logs into that role (#3852).

    This is the core: a sandbox-tenant operator's target-less ``vault.kv.*``
    and ``secret_ref`` reads run under a role whose ``bound_claims`` + policy
    it satisfies, so one fixed role stops spanning tenants.
    """
    monkeypatch.setenv("VAULT_OIDC_ROLE_BY_TENANT", f"{_TENANT_A}=meho-mcp-sandbox")
    get_settings.cache_clear()
    fake = _install_fake_client(monkeypatch)
    operator = _make_operator(jwt="op-jwt", tenant_id=_TENANT_A)

    async with vault_client_for_operator(operator):
        pass

    assert fake.auth.jwt.login_calls == [
        {"role": "meho-mcp-sandbox", "jwt": "op-jwt", "path": "jwt"},
    ]


async def test_unmapped_tenant_keeps_oidc_role(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A tenant absent from the map keeps ``vault_oidc_role`` (#3852)."""
    monkeypatch.setenv("VAULT_OIDC_ROLE_BY_TENANT", f"{_TENANT_A}=meho-mcp-sandbox")
    get_settings.cache_clear()
    fake = _install_fake_client(monkeypatch)
    operator = _make_operator(jwt="op-jwt", tenant_id=_TENANT_B)

    async with vault_client_for_operator(operator):
        pass

    assert fake.auth.jwt.login_calls == [
        {"role": "meho-mcp", "jwt": "op-jwt", "path": "jwt"},
    ]


async def test_empty_tenant_map_keeps_oidc_role_byte_for_byte(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unset ``VAULT_OIDC_ROLE_BY_TENANT`` ⇒ today's single-role behaviour."""
    monkeypatch.delenv("VAULT_OIDC_ROLE_BY_TENANT", raising=False)
    get_settings.cache_clear()
    fake = _install_fake_client(monkeypatch)
    operator = _make_operator(jwt="op-jwt", tenant_id=_TENANT_A)

    async with vault_client_for_operator(operator):
        pass

    assert fake.auth.jwt.login_calls == [
        {"role": "meho-mcp", "jwt": "op-jwt", "path": "jwt"},
    ]


async def test_per_target_override_wins_over_tenant_map(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An explicit per-target ``role`` (#3274) beats the tenant map (#3852)."""
    monkeypatch.setenv("VAULT_OIDC_ROLE_BY_TENANT", f"{_TENANT_A}=meho-mcp-sandbox")
    get_settings.cache_clear()
    fake = _install_fake_client(monkeypatch)
    operator = _make_operator(jwt="op-jwt", tenant_id=_TENANT_A)

    async with vault_client_for_operator(operator, role="meho-teardown"):
        pass

    assert fake.auth.jwt.login_calls == [
        {"role": "meho-teardown", "jwt": "op-jwt", "path": "jwt"},
    ]


async def test_check_runner_role_wins_over_tenant_map(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The check-runner role (#2757) outranks the tenant map (#3852).

    The synthetic check-runner operator carries a ``tenant_id`` too, but its
    dedicated background-dispatch role must keep winning even when that tenant
    appears in ``VAULT_OIDC_ROLE_BY_TENANT``.
    """
    monkeypatch.setenv("VAULT_CHECK_RUNNER_ROLE", "meho-check-runner")
    monkeypatch.setenv("VAULT_OIDC_ROLE_BY_TENANT", f"{_TENANT_A}=meho-mcp-sandbox")
    get_settings.cache_clear()
    fake = _install_fake_client(monkeypatch)
    operator = _make_operator(jwt="runner-jwt", check_runner_dispatch=True, tenant_id=_TENANT_A)

    async with vault_client_for_operator(operator):
        pass

    assert fake.auth.jwt.login_calls == [
        {"role": "meho-check-runner", "jwt": "runner-jwt", "path": "jwt"},
    ]


# ---------------------------------------------------------------------------
# #3274 — per-target role / auth-mount override
# ---------------------------------------------------------------------------


async def test_explicit_role_override_wins_over_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An explicit ``role`` logs in under that role, not ``vault_oidc_role``.

    This is the per-target selector (#3274): the vault connector resolves a
    target's ``extras["vault_role"]`` and passes it here so a governed
    teardown's ``vault.kv.delete`` runs under the dedicated ``meho-teardown``
    role instead of the shared ``meho-mcp`` identity. The auth-mount defaults
    to ``vault_oidc_mount_path`` when no mount override is given.
    """
    get_settings.cache_clear()
    fake = _install_fake_client(monkeypatch)
    operator = _make_operator(jwt="op-jwt")

    async with vault_client_for_operator(operator, role="meho-teardown"):
        pass

    assert fake.auth.jwt.login_calls == [
        {"role": "meho-teardown", "jwt": "op-jwt", "path": "jwt"},
    ]


async def test_explicit_mount_path_override_wins_over_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An explicit ``mount_path`` logs in against that JWT auth mount.

    The ``vault-teardown`` target's role lives on the ``jwt-meho`` auth
    mount (``extras["vault_mount"]``); absent, the settings-global mount
    stands. The role is untouched when only the mount is overridden.
    """
    get_settings.cache_clear()
    fake = _install_fake_client(monkeypatch)
    operator = _make_operator(jwt="op-jwt")

    async with vault_client_for_operator(operator, mount_path="jwt-meho"):
        pass

    assert fake.auth.jwt.login_calls == [
        {"role": "meho-mcp", "jwt": "op-jwt", "path": "jwt-meho"},
    ]


async def test_no_overrides_keep_settings_role_and_mount(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``role=None, mount_path=None`` is today's behaviour byte-for-byte.

    A target that names no role/mount (or a non-vault caller) leaves both
    ``None`` so the login resolves the settings-global role + mount exactly
    as before #3274 — the backward-compatibility guarantee for every existing
    deployment.
    """
    get_settings.cache_clear()
    fake = _install_fake_client(monkeypatch)
    operator = _make_operator(jwt="op-jwt")

    async with vault_client_for_operator(operator):
        pass

    assert fake.auth.jwt.login_calls == [
        {"role": "meho-mcp", "jwt": "op-jwt", "path": "jwt"},
    ]


async def test_explicit_role_override_wins_over_check_runner_role(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An explicit ``role`` outranks the check-runner's dedicated role (#2757).

    Precedence is: per-target override → ``vault_check_runner_role`` → wide
    role. So even a synthetic check-runner dispatch that also names a target
    role logs in under the target role — the most specific signal wins.
    """
    monkeypatch.setenv("VAULT_CHECK_RUNNER_ROLE", "meho-check-runner")
    get_settings.cache_clear()
    fake = _install_fake_client(monkeypatch)
    operator = _make_operator(jwt="runner-jwt", check_runner_dispatch=True)

    async with vault_client_for_operator(operator, role="meho-teardown"):
        pass

    assert fake.auth.jwt.login_calls == [
        {"role": "meho-teardown", "jwt": "runner-jwt", "path": "jwt"},
    ]


async def test_explicit_role_denial_fails_closed_without_falling_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A denied per-target role surfaces ``VaultRoleDeniedError``, no fallback.

    The security core of #3274 (mirroring the #2757 rule): a mis-scoped target
    role must fail closed rather than silently widening the dispatch back to
    ``vault_oidc_role``. The single login call, pinned to the override role,
    is the proof there is no retry under the wide role.
    """
    get_settings.cache_clear()
    fake = _install_fake_client(
        monkeypatch,
        login_exc=hvac.exceptions.Forbidden("role denied"),
    )
    operator = _make_operator(jwt="op-jwt")

    with pytest.raises(VaultRoleDeniedError):
        async with vault_client_for_operator(operator, role="meho-teardown"):
            pass

    assert fake.auth.jwt.login_calls == [
        {"role": "meho-teardown", "jwt": "op-jwt", "path": "jwt"},
    ]


_TENANT_C = "cccccccc-0000-4000-8000-00000000cccc"


async def test_listed_tenant_gets_shared_role(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VAULT_OIDC_ROLE_TENANTS", _TENANT_A)
    get_settings.cache_clear()
    fake = _install_fake_client(monkeypatch)

    async with vault_client_for_operator(_make_operator(jwt="op-jwt", tenant_id=_TENANT_A)):
        pass

    assert fake.auth.jwt.login_calls == [{"role": "meho-mcp", "jwt": "op-jwt", "path": "jwt"}]


async def test_unlisted_tenant_without_role_is_refused_before_login(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("VAULT_OIDC_ROLE_TENANTS", _TENANT_A)
    get_settings.cache_clear()
    fake = _install_fake_client(monkeypatch)

    with pytest.raises(VaultRoleDeniedError) as exc_info:
        async with vault_client_for_operator(_make_operator(jwt="op-jwt", tenant_id=_TENANT_B)):
            pass

    assert _TENANT_B in str(exc_info.value)
    assert "VAULT_OIDC_ROLE_BY_TENANT" in str(exc_info.value)
    assert "op-jwt" not in str(exc_info.value)
    assert fake.auth.jwt.login_calls == []


async def test_unlisted_tenant_with_map_entry_gets_its_own_role(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("VAULT_OIDC_ROLE_TENANTS", _TENANT_A)
    monkeypatch.setenv("VAULT_OIDC_ROLE_BY_TENANT", f"{_TENANT_C}=meho-mcp-c")
    get_settings.cache_clear()
    fake = _install_fake_client(monkeypatch)

    async with vault_client_for_operator(_make_operator(jwt="op-jwt", tenant_id=_TENANT_C)):
        pass

    assert fake.auth.jwt.login_calls == [{"role": "meho-mcp-c", "jwt": "op-jwt", "path": "jwt"}]


async def test_check_runner_operator_of_unlisted_tenant_keeps_runner_role(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("VAULT_OIDC_ROLE_TENANTS", _TENANT_A)
    monkeypatch.setenv("VAULT_CHECK_RUNNER_ROLE", "meho-check-runner")
    get_settings.cache_clear()
    fake = _install_fake_client(monkeypatch)
    operator = _make_operator(jwt="runner-jwt", tenant_id=_TENANT_B, check_runner_dispatch=True)

    async with vault_client_for_operator(operator):
        pass

    assert fake.auth.jwt.login_calls == [
        {"role": "meho-check-runner", "jwt": "runner-jwt", "path": "jwt"}
    ]


async def test_check_runner_of_unlisted_tenant_without_runner_role_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("VAULT_OIDC_ROLE_TENANTS", _TENANT_A)
    monkeypatch.delenv("VAULT_CHECK_RUNNER_ROLE", raising=False)
    get_settings.cache_clear()
    fake = _install_fake_client(monkeypatch)
    operator = _make_operator(jwt="runner-jwt", tenant_id=_TENANT_B, check_runner_dispatch=True)

    with pytest.raises(VaultRoleDeniedError) as exc_info:
        async with vault_client_for_operator(operator):
            pass

    assert _TENANT_B in str(exc_info.value)
    assert fake.auth.jwt.login_calls == []


@pytest.mark.parametrize(
    ("tenant", "by_tenant"),
    [(_TENANT_A, ""), (_TENANT_C, f"{_TENANT_C}=meho-mcp-c")],
)
async def test_check_runner_of_allowed_tenant_without_runner_role_gets_shared_role(
    monkeypatch: pytest.MonkeyPatch, tenant: str, by_tenant: str
) -> None:
    monkeypatch.setenv("VAULT_OIDC_ROLE_TENANTS", _TENANT_A)
    monkeypatch.setenv("VAULT_OIDC_ROLE_BY_TENANT", by_tenant)
    monkeypatch.delenv("VAULT_CHECK_RUNNER_ROLE", raising=False)
    get_settings.cache_clear()
    fake = _install_fake_client(monkeypatch)
    operator = _make_operator(jwt="runner-jwt", tenant_id=tenant, check_runner_dispatch=True)

    async with vault_client_for_operator(operator):
        pass

    assert fake.auth.jwt.login_calls == [{"role": "meho-mcp", "jwt": "runner-jwt", "path": "jwt"}]


async def test_empty_tenant_list_gives_shared_role_to_unmapped_tenant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("VAULT_OIDC_ROLE_TENANTS", raising=False)
    get_settings.cache_clear()
    fake = _install_fake_client(monkeypatch)

    async with vault_client_for_operator(_make_operator(jwt="op-jwt", tenant_id=_TENANT_B)):
        pass

    assert fake.auth.jwt.login_calls == [{"role": "meho-mcp", "jwt": "op-jwt", "path": "jwt"}]
