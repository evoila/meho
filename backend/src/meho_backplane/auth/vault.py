# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Vault OIDC forward-auth — hvac client + per-request ``jwt_login``.

This module is the **federation chain's middle link**. After
:mod:`meho_backplane.auth.jwt` validates a Keycloak-issued JWT and
yields an :class:`~meho_backplane.auth.operator.Operator`, callers use
:func:`vault_client_for_operator` to forward that *same validated* JWT
to Vault's JWT/OIDC auth method. Vault verifies the JWT against its own
configured trust of Keycloak (bound to the ``meho-mcp`` role per Goal
#11) and issues a Vault token bound to the operator's identity. Every
secret read the backplane performs on behalf of an operator therefore
appears in Vault's audit log tagged with that operator's ``sub`` —
completing the audit trail the requirement letter mandates.

Per-request login is deliberate for v0.1: each authenticated request
that needs a Vault read does (1) JWT validate, (2) Vault OIDC login,
(3) read secret, (4) revoke the Vault token. v0.2 may cache per-operator
across requests with token-TTL respect; the simpler shape is acceptable
under dogfood load.

Library choice (per ADR 0004 — see Initiative #21 / Task #13): hvac.
hvac is **synchronous** (built on ``requests``); FastAPI does *not*
auto-offload blocking I/O inside ``async def`` callables, so every hvac
call from this module is wrapped in ``asyncio.to_thread`` to keep the
event loop responsive. The wrapper helpers
(:func:`_to_thread_jwt_login`, :func:`_to_thread_revoke_self`,
:func:`_to_thread_read_health`) are the only seam tests need to mock.

Error mapping:

* Every error here has a message MEHO wrote. The store's own text, its
  address and its request path never reach the message or a log line. The
  server log event ``vault_login_failed`` holds the error class, the store's
  status, its request id and a listed reason
  (:func:`~meho_backplane.auth.store_errors.store_reason_for_log`). The
  request path stays in the ``request_path`` field of the error. The client's
  exception is not chained, so a traceback of these errors does not show it.
* Vault returns 403 when the JWT is valid but the role denies access
  (or when the role is missing). hvac's adapter raises
  :class:`hvac.exceptions.Forbidden` — surfaced here as
  :class:`VaultRoleDeniedError`.
* The TCP / TLS layer fails (DNS, connection refused, TLS handshake,
  read timeout) before any Vault status code lands. ``requests``
  raises one of :class:`requests.exceptions.ConnectionError` /
  :class:`requests.exceptions.Timeout` — surfaced as
  :class:`VaultUnreachableError`.
* The Vault client follows no redirect. A 3xx answer ends the call with
  :class:`VaultRedirectError`, and no request goes to the address of the
  redirect. The server log (event ``vault_redirect_not_followed``) names
  the status and the host of the redirect.
* Anything else hvac raises (:class:`hvac.exceptions.VaultError`
  subclasses for 400/404/429/500/501/502/503) is wrapped in the
  generic :class:`VaultClientError` so callers don't have to import
  hvac to catch them.

Token revocation on context exit is best-effort. A failed
``revoke_self`` is logged in the future (G2.4 audit middleware) but
does **not** propagate — the request has already returned its body to
the caller, and the Vault token will time out on its own TTL anyway.
The revoke is a defence-in-depth measure that limits the blast radius
if a token leaks via a future log-instrumentation regression.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from typing import Any, Final
from urllib.parse import urljoin, urlsplit
from uuid import UUID

import hvac
import hvac.exceptions
import requests
import requests.exceptions
import structlog

from meho_backplane.auth.operator import Operator, PrincipalKind
from meho_backplane.auth.principal_block_run import cleanup_without_block_check
from meho_backplane.auth.send_check import checked_requests_adapter, to_thread_checked
from meho_backplane.auth.store_errors import (
    STORE_REDIRECT_TEXT,
    store_reason_for_log,
    store_request_id,
    store_status,
)
from meho_backplane.connectors._shared.log_host import UNPARSEABLE_ADDRESS, host_for_log
from meho_backplane.health import ProbeResult
from meho_backplane.own_message import ConnectorOwnMessage
from meho_backplane.settings import Settings, get_settings

_log = structlog.get_logger(__name__)

__all__ = [
    "VAULT_CALL_TIMEOUT_SECONDS",
    "VaultClientError",
    "VaultNotConfiguredError",
    "VaultRedirectError",
    "VaultRoleDeniedError",
    "VaultUnreachableError",
    "plain_login_mount",
    "stop_at_redirect",
    "vault_client_for_operator",
    "vault_readiness_probe",
]

#: Longest time one HTTP call to Vault may take (login, secret read, health
#: check). Every request logs in to Vault, so a Vault that hangs must fail
#: soon and not hold the request.
VAULT_CALL_TIMEOUT_SECONDS: Final[float] = 10.0


class VaultClientError(Exception):
    """Base class for backplane-side Vault failures.

    Raised by :func:`vault_client_for_operator` when the JWT forward to
    Vault fails for any reason. Subclasses carry more specific intent;
    callers can catch the base class to surface a single error response
    shape (G2.2-T3 wires this into the ``/api/v1/health`` route).

    The message is always a sentence MEHO wrote. The request path stays in
    ``request_path``. ``store_logged`` says that ``vault_login_failed``
    already logged the store error behind this one.
    """

    def __init__(
        self,
        message: str,
        *,
        kind: str | None = None,
        store_status: int | None = None,
        request_path: str | None = None,
        store_logged: bool = False,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.store_status = store_status
        self.request_path = request_path
        self.store_logged = store_logged


class VaultUnreachableError(VaultClientError):
    """Vault is not reachable — DNS, TCP, TLS, or read-timeout failure.

    Distinguishes infrastructure failure from auth failure. Operators
    chasing a 5xx in production should see this when the Vault pod is
    down; the readiness probe registered via :func:`vault_readiness_probe`
    will be flapping in lock-step.
    """


class VaultRoleDeniedError(VaultClientError):
    """Vault rejected the JWT for the configured role.

    Either the role does not exist on the configured mount path, the
    role's bound claims (``bound_audiences``, ``bound_subject``,
    ``role_type``, ``user_claim``) do not match the incoming JWT, or
    Vault's own trust of the Keycloak issuer is misconfigured. Surfaces
    as a 401/403 to the caller in G2.2-T3 — never a 5xx.
    """


class VaultRedirectError(ConnectorOwnMessage, VaultClientError):
    """Vault answered with a redirect, and MEHO did not follow it.

    The message is the fixed sentence :data:`STORE_REDIRECT_TEXT`. It names
    no address, so the answer shows it also for an operation that sends a
    secret (:class:`~meho_backplane.own_message.ConnectorOwnMessage`).
    The status is in ``store_status``.
    """

    message_in_summary = True


def _end_at_redirect(response: requests.Response, *args: Any, **kwargs: Any) -> None:
    """End the call at a 3xx answer: log the status and host, then raise.

    It runs as a response hook of the client's session, before ``requests``
    would build the next request, so no request goes to the redirect address.
    """
    status = response.status_code
    if not 300 <= status < 400:
        return
    _log.warning(
        "vault_redirect_not_followed",
        store_status=status,
        redirect_host=_redirect_host(response.url, response.headers.get("Location")),
    )
    response.close()
    raise VaultRedirectError(STORE_REDIRECT_TEXT, kind="redirect", store_status=status)


def _redirect_host(request_url: str, location: str | None) -> str | None:
    """Return the host of the redirect address for the log, or a fixed mark.

    ``None`` when the answer has no ``Location``. A ``Location`` that cannot
    be read gives :data:`UNPARSEABLE_ADDRESS`.
    """
    if not location:
        return None
    try:
        address = urljoin(request_url, location)
    except ValueError:
        return UNPARSEABLE_ADDRESS
    return host_for_log(address)


def stop_at_redirect(session: requests.Session) -> None:
    """Make a 3xx answer on *session* raise :class:`VaultRedirectError`.

    Use it on the session that :class:`hvac.Client` makes itself, with
    ``allow_redirects=False``. So the client keeps every transport setting
    of hvac: the CA file (``VAULT_CACERT``), the client certificate, the
    proxies and the timeout.
    """
    session.hooks["response"].append(_end_at_redirect)


class VaultNotConfiguredError(VaultClientError):
    """``VAULT_ADDR`` is unset but a Vault operation was attempted.

    Since Initiative #2227 a GCP-native install boots Vault-free
    (``CREDENTIAL_BACKEND=gsm``, no ``VAULT_ADDR``). If such an install
    is *mis*configured — ``CREDENTIAL_BACKEND=vault`` but no
    ``VAULT_ADDR`` — the backplane still boots, and the failure lands
    here at the **first** Vault use with an operator-actionable message
    naming both env vars, instead of a bare ``KeyError`` at startup or a
    bogus ``str(None)`` URL. As a :class:`VaultClientError` subclass it
    flows through the dispatcher's ``connector_error`` arm — a handled
    4xx-class result to the caller, never a 5xx.
    """


def _build_client(settings: Settings, *, token: str | None = None) -> hvac.Client:
    """Construct an unauthenticated :class:`hvac.Client` from settings.

    Centralises the ``vault_addr`` / ``vault_namespace`` mapping
    and :data:`VAULT_CALL_TIMEOUT_SECONDS` so the readiness probe and the
    per-operator login share one construction path. ``token`` is
    threaded through so tests can build a client bound to a fixture
    token without round-tripping through ``jwt_login``.

    Raises :class:`VaultNotConfiguredError` when ``vault_addr`` is
    ``None`` (a Vault-free ``gsm`` install with ``CREDENTIAL_BACKEND``
    still pointed at ``vault``), rather than constructing a client
    against the string ``"None"``.
    """
    if settings.vault_addr is None:
        raise VaultNotConfiguredError(
            "VAULT_ADDR is not set but a Vault operation was attempted; "
            "set VAULT_ADDR, or use CREDENTIAL_BACKEND=gsm for a "
            "Vault-free install."
        )
    client = hvac.Client(
        url=str(settings.vault_addr).rstrip("/"),
        namespace=settings.vault_namespace,
        timeout=VAULT_CALL_TIMEOUT_SECONDS,
        token=token,
        allow_redirects=False,
    )
    stop_at_redirect(client.session)
    # Each request of the client passes the block check of the running call
    # (:mod:`meho_backplane.auth.send_check`).
    for prefix in ("http://", "https://"):
        client.session.mount(prefix, checked_requests_adapter())
    return client


def _store_request_path(exc: BaseException) -> str | None:
    """Return the path (never the address) hvac names in *exc*, or ``None``."""
    url = getattr(exc, "url", None)
    if not isinstance(url, str) or not url:
        return None
    return urlsplit(url).path or None


def _login_error(
    error_class: type[VaultClientError],
    message: str,
    exc: BaseException,
    *,
    kind: str,
    role: str,
) -> VaultClientError:
    """Build a login error with a MEHO sentence, and log the store's detail.

    The log event holds the error class, the role, the store's status, its
    request id and a listed reason, never the store's text or the login
    mount. The returned error carries the detail in fields, never in its
    message.
    """
    status = store_status(exc)
    _log.warning(
        "vault_login_failed",
        error_class=type(exc).__name__,
        kind=kind,
        role=role,
        store_status=status,
        store_request_id=store_request_id(exc),
        store_reason=store_reason_for_log(exc),
    )
    return error_class(
        message,
        kind=kind,
        store_status=status,
        request_path=_store_request_path(exc),
        store_logged=True,
    )


def _do_jwt_login(client: hvac.Client, *, role: str, jwt: str, mount_path: str) -> None:
    """Synchronously perform ``client.auth.jwt.jwt_login`` and bind the token.

    hvac's ``jwt_login`` returns the raw JSON response from Vault; with
    ``use_token=True`` (the default) it also assigns the issued token
    onto ``client.token`` so subsequent calls authenticate. This helper
    re-asserts that contract and raises :class:`VaultRoleDeniedError`
    when Vault returns a 403 — the most operator-actionable failure
    mode and the one Task #25 will exercise comprehensively.

    The ``Forbidden`` catch is intentionally narrow. Any other
    :class:`hvac.exceptions.VaultError` (bad mount path → 404, server
    error → 500, sealed Vault → 503) propagates as
    :class:`VaultClientError` from the calling context manager so the
    caller can choose its 401 / 5xx mapping without inspecting hvac
    internals.
    """
    try:
        client.auth.jwt.jwt_login(role=role, jwt=jwt, path=mount_path)
    except hvac.exceptions.Forbidden as exc:
        raise _login_error(
            VaultRoleDeniedError,
            "The secret store refused the login.",
            exc,
            kind="role_denied",
            role=role,
        ) from None


def _do_revoke_self(client: hvac.Client) -> None:
    """Best-effort revoke of the per-request Vault token.

    Swallows every exception class hvac and requests can raise, and a
    :class:`VaultClientError` such as :class:`VaultRedirectError` (a
    redirect is logged and not followed). The
    request has already returned to the operator; a failed revoke does
    not invalidate the secret read or write that succeeded a moment
    earlier, and the Vault token will expire on its own TTL.
    Defence-in-depth measure — its failure is not actionable.
    """
    with suppress(
        hvac.exceptions.VaultError, requests.exceptions.RequestException, VaultClientError
    ):
        client.auth.token.revoke_self()


def plain_login_mount(mount_path: str) -> str:
    """Return *mount_path* as the login sends it; raise when it is not a plain mount path.

    A login mount is one or more plain parts split by ``/``, the mount rule
    of :mod:`~meho_backplane.connectors.vault.path_params`. The answer has
    no spaces and no ``/`` at the start or the end. Another value raises
    :class:`VaultClientError` (``kind="login_mount_invalid"``), so no login
    request is sent. The message names where the value is set, never the
    value.
    """
    from meho_backplane.connectors.vault.path_params import MOUNT, path_part_problem

    problem = path_part_problem(mount_path, MOUNT)
    if problem is not None:
        raise VaultClientError(
            "The Vault login mount must be a plain mount path such as 'jwt' or "
            "'team-a/jwt': no empty, '.' or '..' part, no '?', '#', '%', '\\' or "
            f"control character; {problem}. MEHO sent no login. Correct "
            "extras.vault_mount on the Vault target, or the install setting "
            "VAULT_OIDC_MOUNT_PATH.",
            kind="login_mount_invalid",
        )
    return mount_path.strip().strip("/")


async def _to_thread_jwt_login(
    client: hvac.Client, *, role: str, jwt: str, mount_path: str
) -> None:
    """Check the login mount, then run :func:`_do_jwt_login` off the event loop.

    Every Vault login goes through here, so :func:`plain_login_mount`
    refuses a login mount that is not a plain mount path before anything is
    sent.
    """
    mount_path = plain_login_mount(mount_path)
    await to_thread_checked(_do_jwt_login, client, role=role, jwt=jwt, mount_path=mount_path)


async def _to_thread_revoke_self(client: hvac.Client) -> None:
    """Run :func:`_do_revoke_self` off the event loop, as a clean-up with no block check."""
    with cleanup_without_block_check():
        await to_thread_checked(_do_revoke_self, client)


def _do_read_health(client: hvac.Client) -> Any:
    """Synchronously call ``client.sys.read_health_status(method="GET")``.

    Factored out of :func:`vault_readiness_probe` so the blocking call
    can be offloaded to a worker thread via :func:`_to_thread_read_health`
    without inlining ``asyncio.to_thread(...)`` boilerplate at the probe
    call site. The seam is also what tests substitute when validating
    the probe's exception-mapping branches.

    ``method="GET"`` returns the JSON body when status is 200 and a
    :class:`requests.Response` (with a readable status code) when Vault
    is sealed / uninitialised / standby. The HEAD default returns no
    body — fine for a load balancer but loses the ``sealed`` flag we
    surface in :attr:`ProbeResult.detail`.
    """
    return client.sys.read_health_status(method="GET")


async def _to_thread_read_health(client: hvac.Client) -> Any:
    """Run :func:`_do_read_health` off the event loop."""
    return await to_thread_checked(_do_read_health, client)


def _resolve_role_for_tenant(overrides_csv: str, tenant_id: UUID) -> str | None:
    """Resolve a per-tenant Vault JWT role from ``VAULT_OIDC_ROLE_BY_TENANT``.

    *overrides_csv* is a comma-separated list of ``<tenant-uuid>=<role>``
    pairs (case-insensitive UUID, whitespace ignored), the string analogue of
    :func:`~meho_backplane.operations.dispatch_limits.resolve_int_override`.
    Returns the role of the first entry whose UUID matches *tenant_id*, or
    ``None`` when the map is empty or names no matching tenant (the caller
    then falls back to the deployment-global ``vault_oidc_role``).

    The setting is validated at construction
    (:meth:`Settings._vault_oidc_role_by_tenant_must_be_uuid_role_csv`), so a
    malformed entry cannot normally reach here; if one does it is skipped with
    a warning rather than raising, so a single typo cannot break every login.
    """
    if not overrides_csv:
        return None
    for raw in overrides_csv.split(","):
        entry = raw.strip()
        if not entry:
            continue
        key, sep, role = entry.partition("=")
        if not sep or not role.strip():
            _log.warning("vault_oidc_role_by_tenant_malformed", entry=entry, reason="no '='")
            continue
        try:
            entry_tenant = UUID(key.strip())
        except ValueError:
            _log.warning("vault_oidc_role_by_tenant_malformed", entry=entry, reason="bad uuid")
            continue
        if entry_tenant == tenant_id:
            return role.strip()
    return None


def _tenant_in_csv(tenants_csv: str, tenant_id: UUID) -> bool:
    """Say whether *tenant_id* is in a comma-separated list of tenant UUIDs."""
    for raw in tenants_csv.split(","):
        entry = raw.strip()
        if not entry:
            continue
        try:
            if UUID(entry) == tenant_id:
                return True
        except ValueError:
            continue
    return False


def _resolve_login_role(operator: Operator, settings: Settings, override: str | None) -> str:
    """Select the Vault JWT role for a login. Precedence (highest first):

    1. an explicit *override* — the per-target role the vault connector
       resolved off the dispatch ``Target``'s ``extras["vault_role"]``
       (#3274), so a governed teardown's ``vault.kv.delete`` logs in under a
       dedicated narrow role instead of the shared ``meho-mcp`` identity;
    2. the check-runner's dedicated ``vault_check_runner_role`` (#2757),
       selected only for the synthetic operators that present the runner's
       token (background Sensor dispatch and the inbound event intake).
       When it is empty, the runner logs in with ``vault_oidc_role``, and
       the ``vault_oidc_role_tenants`` check of tier 4 applies to it too;
    3. a per-tenant role from ``vault_oidc_role_by_tenant`` (#3852), keyed on
       ``operator.tenant_id`` — so an operator of a sandbox tenant logs into
       a role whose ``bound_claims`` + policy it satisfies instead of the
       shared identity, and one fixed role stops spanning tenants on a shared
       instance. Empty map ⇒ this tier is inert;
    4. the deployment-global ``vault_oidc_role``. When
       ``vault_oidc_role_tenants`` is set, only a tenant in that list gets
       it; any other tenant gets :class:`VaultRoleDeniedError` before a
       Vault call. Empty list ⇒ every tenant gets it.

    The per-tenant tier sits *below* the check-runner tier deliberately: the
    synthetic check-runner operator carries a ``tenant_id`` too, but its
    dedicated role (#2757) must keep winning for background dispatch.

    No fallback on denial: the caller surfaces :class:`VaultRoleDeniedError`
    rather than silently widening back to ``vault_oidc_role`` (the #2757 rule,
    extended to the per-target role).
    """
    if override is not None:
        return override
    if operator.check_runner_dispatch:
        if settings.vault_check_runner_role:
            return settings.vault_check_runner_role
        if _resolve_role_for_tenant(settings.vault_oidc_role_by_tenant, operator.tenant_id) is None:
            _check_shared_role_list(settings, operator.tenant_id)
        return settings.vault_oidc_role
    tenant_role = _resolve_role_for_tenant(settings.vault_oidc_role_by_tenant, operator.tenant_id)
    if tenant_role is not None:
        return tenant_role
    _check_shared_role_list(settings, operator.tenant_id)
    return settings.vault_oidc_role


def _check_shared_role_list(settings: Settings, tenant_id: UUID) -> None:
    """Refuse a tenant that is not in a non-empty ``vault_oidc_role_tenants``."""
    if settings.vault_oidc_role_tenants and not _tenant_in_csv(
        settings.vault_oidc_role_tenants, tenant_id
    ):
        raise VaultRoleDeniedError(
            f"This tenant has no Vault login role (tenant {tenant_id}). "
            "Ask the admin to add it to VAULT_OIDC_ROLE_BY_TENANT."
        )


async def _login_or_raise(
    client: hvac.Client,
    operator: Operator,
    *,
    role: str,
    mount_path: str,
) -> None:
    """Log *client* in with the operator's JWT, or raise a ``VaultClientError``."""
    try:
        await _to_thread_jwt_login(
            client,
            role=role,
            jwt=operator.raw_jwt,
            mount_path=mount_path,
        )
    except VaultClientError:
        # Already a backplane error — propagate verbatim. (Caught by the
        # subclass check before the base ``VaultError`` branch below.)
        raise
    except (
        requests.exceptions.ConnectionError,
        requests.exceptions.Timeout,
    ) as exc:
        raise VaultUnreachableError(f"vault unreachable: {type(exc).__name__}") from None
    except hvac.exceptions.VaultError as exc:
        raise _login_error(
            VaultClientError,
            "The secret store failed the login.",
            exc,
            kind="login_failed",
            role=role,
        ) from None


@asynccontextmanager
async def vault_client_for_operator(
    operator: Operator,
    *,
    role: str | None = None,
    mount_path: str | None = None,
) -> AsyncIterator[hvac.Client]:
    """Yield an authenticated :class:`hvac.Client` bound to *operator*.

    Performs the JWT/OIDC login on every entry — v0.1 has no per-operator
    token cache. The caller drives any Vault operations the role allows
    (typically a KV v2 read) and the context manager revokes the issued
    token on exit, capping the token's lifetime at one request even
    when Vault's role TTL is generous.

    Parameters
    ----------
    role:
        Explicit Vault JWT role override. When ``None`` (the default) the
        role is resolved from settings — the ``vault_check_runner_role``
        dedicated role for the check-runner's synthetic dispatch operator
        (#2757); a per-tenant role from ``vault_oidc_role_by_tenant`` keyed
        on ``operator.tenant_id`` (#3852); the deployment-global
        ``vault_oidc_role`` otherwise. When a caller passes a non-``None``
        value it wins over all three — this is the per-target role the
        vault connector resolves off the dispatch ``Target``'s
        ``extras["vault_role"]`` (#3274), so a governed teardown's
        ``vault.kv.delete`` logs in under a dedicated narrow role instead
        of the shared ``meho-mcp`` identity. This module is
        connector-agnostic: it only *applies* the role, it does not read
        the ``Target`` (:mod:`meho_backplane.connectors.vault.target_auth`
        owns that).
    mount_path:
        Explicit JWT auth-method mount-path override. ``None`` (the
        default) keeps the deployment-global ``vault_oidc_mount_path``; a
        non-``None`` value (the target's ``extras["vault_mount"]``, #3274)
        logs in against a non-default auth mount. The Vault *address*
        stays global — there is one Vault — so only the role + auth mount
        are ever per-target.

    Raises
    ------
    VaultUnreachableError:
        TCP / TLS / timeout failure reaching Vault. The caller should
        translate this into a 503 from any HTTP route that needed Vault.
    VaultRoleDeniedError:
        Vault returned 403 — JWT valid but role bindings did not match
        or the role is missing. A denied *override* role fails closed here
        with no fallback to ``vault_oidc_role`` (#3274, mirroring the
        #2757 no-silent-widen rule).
        MEHO raises it too, before any login, for a token that gives
        Admin rights where MEHO acts with the operator role
        (``operator.agent_role_capped``): an agent's own token that says
        ``tenant_admin``, or the token of a person who started a hosted
        agent run and is Admin in some tenant or a platform admin.
    VaultClientError:
        Any other Vault-side failure (4xx / 5xx that isn't 403, sealed
        Vault, malformed response, etc.).
    """
    if operator.agent_role_capped:
        # Vault takes the role from the token, not from the Operator. This
        # token gives Admin rights, but the agent acts as an ``operator``
        # (:func:`meho_backplane.auth.jwt._cap_agent_role`, or
        # :func:`meho_backplane.auth.delegation.delegated_operator` for a
        # hosted run a person started).
        if operator.principal_kind is not PrincipalKind.AGENT:
            raise VaultRoleDeniedError(
                "MEHO does not send the token that started this hosted agent run "
                "to Vault: the token gives Admin rights (tenant_admin in some tenant, "
                "or platform admin), and the run acts with the operator role. A hosted "
                "run that such a login starts cannot use Vault. Start the run with a "
                "login that has no Admin rights in any tenant."
            )
        raise VaultRoleDeniedError(
            "MEHO does not send this agent's token to Vault: the token says "
            "tenant_role=tenant_admin, and an agent acts with the operator role. "
            "Revoke the agent and register it again, so its token says operator."
        )
    settings = get_settings()
    client = _build_client(settings)

    resolved_role = _resolve_login_role(operator, settings, role)
    # The JWT auth-method mount path is likewise per-target overridable
    # (``extras["vault_mount"]``, #3274) for a role that lives on a non-default
    # auth mount; absent, the deployment-global ``vault_oidc_mount_path``
    # stands. The Vault *address* stays global — there is one Vault.
    resolved_mount_path = mount_path if mount_path is not None else settings.vault_oidc_mount_path

    await _login_or_raise(
        client,
        operator,
        role=resolved_role,
        mount_path=resolved_mount_path,
    )

    try:
        yield client
    finally:
        await _to_thread_revoke_self(client)


def _classify_health_response(payload: Any) -> tuple[bool, str]:
    """Translate hvac's ``read_health_status`` return into (ok, detail).

    hvac's ``JSONAdapter`` returns a plain dict for HTTP 200 responses
    and a :class:`requests.Response` for any non-200 (because non-200
    bodies are not guaranteed to be JSON). For ``/sys/health`` Vault
    happens to always return JSON regardless of status code, but the
    adapter only auto-decodes 200s. We coerce both shapes here.

    Vault's ``/sys/health`` HTTP contract:

    ===== =========================================================
    200   initialized + unsealed + active
    429   initialized + unsealed + standby
    472   DR secondary
    473   performance standby
    501   not initialized
    503   sealed
    ===== =========================================================

    For readiness purposes we treat 200/429 as **ok** (Vault is serving
    requests); 472/473 are also "ok" for OSS dogfood (we don't run a
    DR / performance-standby topology in v0.1, but a future operator
    could). 501 and 503 are **not ok** — Vault cannot honour an OIDC
    login while sealed or uninitialized.
    """
    if isinstance(payload, dict):
        sealed = bool(payload.get("sealed", False))
        initialized = bool(payload.get("initialized", True))
        if sealed:
            return False, "sealed"
        if not initialized:
            return False, "uninitialized"
        return True, f"sealed={sealed}"

    # Non-200 path — payload is a ``requests.Response`` instance. We
    # cannot import its concrete type for an isinstance check without
    # tightening the test contract; the duck-typed ``status_code``
    # attribute is sufficient and matches what hvac itself does.
    status_code = getattr(payload, "status_code", None)
    if status_code in (429, 472, 473):
        # Vault is reachable and serving — just not the active leader.
        return True, f"http_{status_code}"
    if status_code == 501:
        return False, "uninitialized"
    if status_code == 503:
        return False, "sealed"
    return False, f"unexpected_status: {status_code}"


async def vault_readiness_probe() -> ProbeResult:
    """Readiness probe — confirm Vault's ``/sys/health`` is reachable.

    Registered with :mod:`meho_backplane.health` at app startup. Delegates
    to :class:`~meho_backplane.connectors.vault.VaultConnector` so the
    health-check and the connector surface share one implementation path.
    The lazy import avoids the circular import that would arise from
    ``connectors.vault.connector`` importing from ``auth.vault`` at module
    load time.

    An unconfigured Vault (``vault_addr is None`` — the Vault-free
    ``gsm`` install) is **skipped**, not failed: the probe returns
    ``ok=True`` with ``detail="not_configured"`` so a GSM-only deploy's
    ``/api/v1/health`` readiness stays green.

    Otherwise the probe distinguishes three failure shapes in ``detail``:

    * ``unreachable: <ExceptionClassName>`` — TCP/TLS/DNS/timeout.
    * ``sealed`` / ``uninitialized`` — Vault answered, but is not serving.
    * ``unexpected_status: <code>`` — the contract changed.

    Detail strings never echo Vault's URL or the operator's namespace.
    """
    try:
        settings = get_settings()  # fail-fast before importing the connector
    except Exception as exc:
        return ProbeResult(
            name="vault",
            ok=False,
            detail=f"settings_unavailable: {type(exc).__name__}",
        )

    # Vault-free (`gsm`) install: no VAULT_ADDR configured. Vault is an
    # optional credential backend here, so an unconfigured Vault is
    # skipped — never failed — keeping /api/v1/health readiness green
    # for a GSM-only deploy. Mirrors the docs-backends probe's
    # "unconfigured optional backend is skipped" contract (#1606).
    if settings.vault_addr is None:
        return ProbeResult(name="vault", ok=True, detail="not_configured")

    # Lazy import: connectors.vault.connector imports auth.vault at module
    # level, so a top-level import here would create a cycle.
    from meho_backplane.connectors.vault.connector import VaultConnector

    # probe() reads Vault connection params from settings, not the
    # target — the readiness probe has no target row, so pass None.
    connector_probe = await VaultConnector().probe(None)
    return ProbeResult(
        name="vault",
        ok=connector_probe.ok,
        detail=connector_probe.reason,
    )
