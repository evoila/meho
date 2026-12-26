# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Keycloak Admin REST API client — thin async wrapper for G11.2-T1 (#815).

This module provides :class:`KeycloakAdminClient`, an async context-manager
that authenticates against the Keycloak Admin REST API using the
``client_credentials`` flow and exposes the three operations the agent-
principal lifecycle service needs:

* :meth:`create_client` — POST a new Keycloak client with
  ``kind=agent`` in its attributes and return the Keycloak-assigned id.
* :meth:`disable_client` — GET-then-PUT the client's ``enabled=false``
  (kill switch): the full representation is round-tripped so the PUT
  does not wipe collection fields like ``attributes`` (see the method
  docstring; keycloak#24920). Tokens already issued remain valid until
  their ``exp``; ``enabled=false`` blocks *new* token grants immediately.
* :meth:`delete_client` — DELETE the client outright. Used to roll back
  a created client when the DB row that records it cannot be written, so
  register never leaves an orphaned, unrevocable token-issuing identity.
* :meth:`revoke_user_client_consent` — end one person's consent and
  offline login for one login client (the "Sign out this tool" button of
  the account page).
* :meth:`list_user_sessions` / :meth:`delete_user_session` — read one
  person's ordinary (online) logins and end one of them. The same button
  uses them for logins that are not offline.

Design decisions
----------------

* **No ``python-keycloak`` dependency** — that library pulls in an
  outdated ``requests`` (sync) stack and the backplane is async
  everywhere. A thin httpx wrapper over the Admin REST API is ~100 LOC
  and has no hidden coupling.
* **Per-call ``client_credentials`` token** — the admin client secret
  is sensitive. Keeping the token ephemeral (fetched at client-enter,
  discarded at client-exit) limits the blast radius of a logging
  regression. v0.2 dogfood load is low (register/revoke are rare ops);
  caching the admin token is a v0.3 optimisation if the endpoint shows up
  in profiling.
* **Fail-open with 503 when admin is not configured** — ``KEYCLOAK_ADMIN_URL``
  is optional. When it is not set, the service layer raises
  :class:`KeycloakAdminNotConfiguredError`. Routes translate that to 503
  ``keycloak_admin_not_configured``.
* **No retries** — each caller wraps the client in a ``try/except``
  and surfaces the error. Transient failures are visible in audit logs.
  Adding tenacity-backed retries is straightforward but deferred.

HTTP timeout
------------

Uses :data:`_ADMIN_HTTP_TIMEOUT_SECONDS`. Matches the JWKS-fetch timeout
in :mod:`meho_backplane.auth.jwt`; tight enough to fail-closed quickly
without starving the request slot.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any
from urllib.parse import quote

import httpx
import structlog

from meho_backplane.settings import Settings, get_settings

__all__ = [
    "KEYCLOAK_ADMIN_NOT_CONFIGURED_DETAIL",
    "KeycloakAdminClient",
    "KeycloakAdminError",
    "KeycloakAdminNotConfiguredError",
    "KeycloakClientConflictError",
    "KeycloakClientNotFoundError",
    "KeycloakConsentNotFoundError",
    "KeycloakForbiddenError",
    "encode_path_segment",
]

_ADMIN_HTTP_TIMEOUT_SECONDS: float = 10.0

#: Realm default-default client scopes an agent client must carry. Clients
#: created through the Admin REST ``POST /clients`` do **not** inherit the
#: realm's default scopes the way the Admin Console "Create" button does
#: (the request body must set ``defaultClientScopes`` explicitly), so the
#: ``basic`` scope — which carries the ``sub`` protocol mapper Keycloak 25+
#: moved out of the hardcoded token path — is absent unless named here. A
#: token without ``sub`` is rejected by ``verify_jwt_for_audience``
#: (``missing_sub``, RFC 9068 §2.2.1). ``roles``/``web-origins``/``acr`` are
#: the rest of the realm default set; they are cheap and keep the agent
#: client byte-identical to a console-created one.
_AGENT_DEFAULT_CLIENT_SCOPES: tuple[str, ...] = ("basic", "roles", "web-origins", "acr")

#: Gold-standard 503 detail surfaced by ``POST /api/v1/agent-principals``
#: (and any other admin-surfaced route that catches
#: :class:`KeycloakAdminNotConfiguredError`) when the Keycloak admin
#: client is unwired. Symmetric with the
#: :data:`~meho_backplane.ui.auth.flow.MISSING_CLIENT_SECRET_DETAIL`
#: shape (G0.14-T7 #1148 — three-clause: domain code + named env vars
#: + doc reference). Compliant with the convention codified in
#: ``docs/codebase/error-message-shape.md`` (G0.14-T11 #1141). The
#: constant lives here, not at the route, so any future admin-using
#: route catches the same exception and emits the same message
#: verbatim.
KEYCLOAK_ADMIN_NOT_CONFIGURED_DETAIL: str = (
    "keycloak_admin_not_configured: KEYCLOAK_ADMIN_URL / "
    "KEYCLOAK_ADMIN_CLIENT_ID / KEYCLOAK_ADMIN_CLIENT_SECRET are unset. "
    "Provision the confidential admin client per "
    "docs/cross-repo/keycloak-agent-client.md before defining agent "
    "principals."
)


class KeycloakAdminError(Exception):
    """Base class for Keycloak Admin API failures."""


class KeycloakAdminNotConfiguredError(KeycloakAdminError):
    """Raised when ``KEYCLOAK_ADMIN_URL`` / credentials are not set."""


class KeycloakClientConflictError(KeycloakAdminError):
    """Raised when a client with the given ``client_id`` already exists."""


class KeycloakClientNotFoundError(KeycloakAdminError):
    """Raised when the target client does not exist (404 from Keycloak)."""


class KeycloakConsentNotFoundError(KeycloakAdminError):
    """Raised when Keycloak has no consent or offline login of the person for the client (404)."""


class KeycloakForbiddenError(KeycloakAdminError):
    """Raised when Keycloak answers 403 to a call on a person's logins.

    The admin client lacks the realm role ``manage-users``.
    """


def _hardcoded_claim_mapper(name: str, claim_name: str, claim_value: str) -> dict[str, Any]:
    """Build an ``oidc-hardcoded-claim-mapper`` representation.

    The ``config`` keys are Keycloak's dotted protocol-mapper config names
    (not camelCase); they mirror the ``agent:test-bot`` rows in the
    live-Keycloak integration realm so the API-created client is
    byte-equivalent to the fixture that already authenticates end-to-end.
    The claim is stamped onto the **access** token only — the
    ``client_credentials`` grant issues no ID or userinfo token.
    """
    return {
        "name": name,
        "protocol": "openid-connect",
        "protocolMapper": "oidc-hardcoded-claim-mapper",
        "config": {
            "claim.name": claim_name,
            "claim.value": claim_value,
            "jsonType.label": "String",
            "access.token.claim": "true",
            "id.token.claim": "false",
            "userinfo.token.claim": "false",
        },
    }


def _agent_protocol_mappers(
    *,
    audience: str,
    tenant_id: str,
    tenant_role: str,
    principal_kind: str = "agent",
    extra_hardcoded_claims: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Return the protocol mappers a MEHO principal client needs to authenticate.

    Clones the mapper set the working ``meho-backplane`` client / the
    ``agent:test-bot`` integration-realm fixture carry (#1487):

    * an ``oidc-audience-mapper`` stamping *audience* into ``aud`` via the
      ``included.custom.audience`` config (the only way to land an
      arbitrary audience on a ``client_credentials`` token — the RFC 8707
      request param is ignored without a configured mapper);
    * hardcoded-claim mappers for ``tenant_id`` / ``tenant_role`` and
      ``principal_kind`` so the Operator chain resolves the principal's
      tenant scope and its :class:`~meho_backplane.auth.operator.PrincipalKind`
      discriminator.

    Parametrised for Initiative #2415 (#2502): *principal_kind* defaults to
    ``"agent"`` and *extra_hardcoded_claims* to ``None`` so the agent
    call site is **byte-for-byte unchanged**. The runner-principal register
    path passes ``principal_kind="runner"`` and
    ``extra_hardcoded_claims={"runner_id": "<uuid>"}`` — the ``runner_id``
    stamp is what the negative route cage and gateway guard bind on, and
    hardcoding it (not accepting it from the token request) is what makes
    the cage unforgeable. Each extra claim ``k`` becomes a hardcoded-claim
    mapper named ``<k-with-dashes>-claim``.
    """
    mappers: list[dict[str, Any]] = [
        {
            "name": "audience-mapper",
            "protocol": "openid-connect",
            "protocolMapper": "oidc-audience-mapper",
            "config": {
                "included.custom.audience": audience,
                "id.token.claim": "false",
                "access.token.claim": "true",
            },
        },
        _hardcoded_claim_mapper("tenant-id-claim", "tenant_id", tenant_id),
        _hardcoded_claim_mapper("tenant-role-claim", "tenant_role", tenant_role),
        _hardcoded_claim_mapper("principal-kind-claim", "principal_kind", principal_kind),
    ]
    for claim_name, claim_value in (extra_hardcoded_claims or {}).items():
        mapper_name = f"{claim_name.replace('_', '-')}-claim"
        mappers.append(_hardcoded_claim_mapper(mapper_name, claim_name, claim_value))
    return mappers


def encode_path_segment(value: str, *, what: str) -> str:
    """Validate and percent-encode one single URL path segment.

    Rejects empty values, dot-segments (``.`` / ``..``), path separators
    (``/`` and ``\\``), pre-encoded slash/dot escapes (case-insensitive
    ``%2f`` / ``%2e``), and ASCII control characters (``< 0x20`` or ``0x7f``),
    then percent-encodes the segment (including ``.`` -> ``%2E``).
    """
    lowered = value.lower()
    if (
        not value
        or value in (".", "..")
        or "/" in value
        or "\\" in value
        or "%2f" in lowered
        or "%2e" in lowered
        or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)
    ):
        raise KeycloakAdminError(f"Keycloak {what} is not a valid single path segment")
    return quote(value, safe="").replace(".", "%2E")


def _access_token_claim_enabled(config: dict[str, Any]) -> bool:
    """Return True when Keycloak's ``access.token.claim`` config is enabled."""
    raw = config.get("access.token.claim")
    if isinstance(raw, bool):
        return raw
    return isinstance(raw, str) and raw.strip().lower() == "true"


def _tenant_role_mapper(resp: httpx.Response) -> dict[str, Any]:
    """The one hardcoded ``tenant_role`` mapper in a client's list of protocol mappers.

    Every mapper that writes the ``tenant_role`` claim counts. None, more
    than one, one of another type, or one without ``access.token.claim``
    enabled raises :class:`KeycloakAdminError`, and so does an answer that is
    not a list of mappers.
    """
    try:
        mappers: Any = resp.json()
    except ValueError as exc:
        raise KeycloakAdminError("Keycloak protocol mapper list is not JSON") from exc
    if not isinstance(mappers, list) or not all(isinstance(entry, dict) for entry in mappers):
        raise KeycloakAdminError("Keycloak protocol mapper list has an unknown shape")
    found = [
        entry
        for entry in mappers
        if isinstance(entry.get("config"), dict)
        and entry["config"].get("claim.name") == "tenant_role"
    ]
    if len(found) != 1:
        raise KeycloakAdminError(
            f"Keycloak client has {len(found)} mappers for tenant_role; expected exactly one"
        )
    mapper: dict[str, Any] = found[0]
    if (
        mapper.get("protocolMapper") != "oidc-hardcoded-claim-mapper"
        or not isinstance(mapper.get("id"), str)
        or not mapper["id"]
        or not _access_token_claim_enabled(mapper["config"])
    ):
        raise KeycloakAdminError("Keycloak tenant_role mapper is not the one MEHO made")
    return mapper


def _client_create_representation(
    *,
    client_id: str,
    name: str,
    tenant_id: str,
    owner_sub: str,
    audience: str,
    tenant_role: str,
    principal_kind: str,
    kind_attribute: str,
    extra_hardcoded_claims: dict[str, str] | None,
) -> dict[str, Any]:
    """Build the Keycloak client representation :meth:`create_client` POSTs.

    A confidential service-account client (``serviceAccountsEnabled=true``,
    ``publicClient=false``, no browser flows) carrying the ``kind`` attribute,
    the audience + tenant/kind/extra hardcoded-claim mappers, and the realm
    default client scopes that carry ``sub``. Split out of
    :meth:`KeycloakAdminClient.create_client` so the representation shape is
    a testable unit distinct from the HTTP transport.
    """
    return {
        "clientId": client_id,
        "name": name,
        "enabled": True,
        "publicClient": False,
        "serviceAccountsEnabled": True,
        "standardFlowEnabled": False,
        "implicitFlowEnabled": False,
        "directAccessGrantsEnabled": False,
        "attributes": {
            "kind": kind_attribute,
            "tenant_id": tenant_id,
            "owner_sub": owner_sub,
        },
        "protocolMappers": _agent_protocol_mappers(
            audience=audience,
            tenant_id=tenant_id,
            tenant_role=tenant_role,
            principal_kind=principal_kind,
            extra_hardcoded_claims=extra_hardcoded_claims,
        ),
        "defaultClientScopes": list(_AGENT_DEFAULT_CLIENT_SCOPES),
    }


class KeycloakAdminClient:
    """Async context manager for Keycloak Admin REST API calls.

    The client authenticates via ``client_credentials`` on
    :func:`__aenter__` and discards the token on :func:`__aexit__`.
    All network errors are surfaced as :class:`KeycloakAdminError`
    subclasses so callers can map them to structured HTTP responses
    without importing httpx.

    Usage::

        async with KeycloakAdminClient.from_settings() as kc:
            internal_id = await kc.create_client(
                client_id="agent:my-bot",
                name="my-bot",
                tenant_id=str(tenant_id),
                owner_sub=operator.sub,
                audience=settings.keycloak_audience,
                tenant_role="operator",
            )
    """

    def __init__(
        self,
        *,
        admin_url: str,
        token_url: str,
        client_id: str,
        client_secret: str,
    ) -> None:
        self._admin_url = admin_url.rstrip("/")
        self._token_url = token_url
        self._client_id = client_id
        self._client_secret = client_secret
        self._token: str | None = None
        self._http: httpx.AsyncClient | None = None

    @classmethod
    def from_settings(cls, settings: Settings | None = None) -> KeycloakAdminClient:
        """Build from the process-wide :class:`Settings`.

        Raises :class:`KeycloakAdminNotConfiguredError` immediately when
        ``keycloak_admin_url`` or ``keycloak_admin_client_id`` is empty
        so the service layer can surface a 503 before making any HTTP
        call.
        """
        if settings is None:
            settings = get_settings()
        if not settings.keycloak_admin_url:
            raise KeycloakAdminNotConfiguredError(
                "KEYCLOAK_ADMIN_URL is not set; "
                "the agent-principal lifecycle surface is unavailable."
            )
        if not settings.keycloak_admin_client_id:
            raise KeycloakAdminNotConfiguredError(
                "KEYCLOAK_ADMIN_CLIENT_ID is not set; "
                "the agent-principal lifecycle surface is unavailable."
            )
        if not settings.keycloak_admin_client_secret.get_secret_value():
            raise KeycloakAdminNotConfiguredError(
                "KEYCLOAK_ADMIN_CLIENT_SECRET is not set; "
                "the agent-principal lifecycle surface is unavailable."
            )
        # The realm's standard OIDC token path, under KEYCLOAK_DISCOVERY_URL
        # when set (the in-cluster address), else under the issuer.
        token_url = f"{settings.keycloak_discovery_base}/protocol/openid-connect/token"
        return cls(
            admin_url=settings.keycloak_admin_url,
            token_url=token_url,
            client_id=settings.keycloak_admin_client_id,
            client_secret=settings.keycloak_admin_client_secret.get_secret_value(),
        )

    async def __aenter__(self) -> KeycloakAdminClient:
        self._http = httpx.AsyncClient(timeout=_ADMIN_HTTP_TIMEOUT_SECONDS)
        try:
            await self._authenticate()
        except BaseException:
            # __aexit__ never runs when __aenter__ raises, so close the
            # just-opened client here or every failed auth leaks a socket.
            await self._http.aclose()
            self._http = None
            self._token = None
            raise
        return self

    async def __aexit__(self, *_: object) -> None:
        if self._http is not None:
            await self._http.aclose()
        self._token = None
        self._http = None

    async def _authenticate(self) -> None:
        """Obtain an admin access token via client_credentials."""
        assert self._http is not None
        log = structlog.get_logger(__name__)
        try:
            resp = await self._http.post(
                self._token_url,
                data={
                    "grant_type": "client_credentials",
                    "client_id": self._client_id,
                    "client_secret": self._client_secret,
                },
            )
            resp.raise_for_status()
        except httpx.HTTPStatusError as exc:
            log.warning(
                "keycloak_admin_auth_failed",
                status=exc.response.status_code,
            )
            raise KeycloakAdminError(
                f"Keycloak admin auth failed: HTTP {exc.response.status_code}"
            ) from exc
        except httpx.HTTPError as exc:
            log.warning("keycloak_admin_auth_unreachable", error=type(exc).__name__)
            raise KeycloakAdminError(
                f"Keycloak admin auth unreachable: {type(exc).__name__}"
            ) from exc
        try:
            data: Any = resp.json()
        except ValueError as exc:
            raise KeycloakAdminError("Keycloak admin auth answered with no JSON body") from exc
        self._token = data.get("access_token", "") if isinstance(data, dict) else ""
        if not self._token:
            raise KeycloakAdminError("Keycloak admin auth returned no access_token")

    def _auth_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._token}"}

    async def create_client(
        self,
        *,
        client_id: str,
        name: str,
        tenant_id: str,
        owner_sub: str,
        audience: str,
        tenant_role: str,
        principal_kind: str = "agent",
        kind_attribute: str = "agent",
        extra_hardcoded_claims: dict[str, str] | None = None,
    ) -> str:
        """Register a new Keycloak client for a MEHO principal.

        Returns the Keycloak-assigned *internal* UUID (the ``id`` field in
        the representation, distinct from the OAuth ``clientId``). The
        caller stores this as ``keycloak_internal_id`` on the
        :class:`~meho_backplane.db.models.AgentPrincipal` row for later
        disable / delete calls.

        The created client is configured as a **confidential
        service-account** (``serviceAccountsEnabled=true``,
        ``publicClient=false``) with no redirect URIs — it authenticates
        via ``client_credentials`` and never involves a browser. Custom
        attributes ``kind=<kind_attribute>``, ``tenant_id``, ``owner_sub``
        are added so the realm admin console and IaC tooling can identify
        the client's kind.

        Parametrised for Initiative #2415 (#2502): *principal_kind*,
        *kind_attribute*, and *extra_hardcoded_claims* all default to the
        agent shape (``"agent"`` / ``"agent"`` / no extra claims), so the
        agent-principal register path is unchanged byte-for-byte. The
        runner-principal register path passes ``principal_kind="runner"``,
        ``kind_attribute="runner"``, ``tenant_role="read_only"``, and
        ``extra_hardcoded_claims={"runner_id": "<uuid>"}``.

        Token-claim provisioning (the fix for #1487): the representation is
        built by :func:`_client_create_representation` with the audience +
        tenant/kind/extra hardcoded-claim mappers
        (:func:`_agent_protocol_mappers`) and the realm default client scopes
        (:data:`_AGENT_DEFAULT_CLIENT_SCOPES`) that carry ``sub`` — the same
        set the working ``meho-backplane`` client carries — so the
        ``client_credentials`` token validates through
        :func:`~meho_backplane.auth.jwt.verify_jwt_for_audience` with no
        manual Keycloak surgery (without them the token would lack ``aud`` /
        ``sub`` / ``tenant_id`` / ``tenant_role`` and 401 at pre-dispatch
        verify).

        Raises :class:`KeycloakClientConflictError` when a client with the
        same ``clientId`` already exists (Keycloak 409).
        """
        assert self._http is not None
        assert self._token
        log = structlog.get_logger(__name__)
        payload = _client_create_representation(
            client_id=client_id,
            name=name,
            tenant_id=tenant_id,
            owner_sub=owner_sub,
            audience=audience,
            tenant_role=tenant_role,
            principal_kind=principal_kind,
            kind_attribute=kind_attribute,
            extra_hardcoded_claims=extra_hardcoded_claims,
        )
        try:
            resp = await self._http.post(
                f"{self._admin_url}/clients",
                content=json.dumps(payload),
                headers={**self._auth_headers(), "Content-Type": "application/json"},
            )
        except httpx.HTTPError as exc:
            raise KeycloakAdminError(
                f"Keycloak create_client network error: {type(exc).__name__}"
            ) from exc
        if resp.status_code == 409:
            raise KeycloakClientConflictError(f"Keycloak client {client_id!r} already exists")
        if resp.status_code not in (200, 201):
            log.warning(
                "keycloak_create_client_failed",
                client_id=client_id,
                status=resp.status_code,
            )
            raise KeycloakAdminError(f"Keycloak create_client failed: HTTP {resp.status_code}")
        # Keycloak 201 returns the new client UUID in the Location header:
        # ``/admin/realms/{realm}/clients/{uuid}``.
        location = resp.headers.get("location", "")
        internal_id = location.rstrip("/").rsplit("/", 1)[-1] if "/" in location else ""
        if not internal_id:
            raise KeycloakAdminError(
                "Keycloak create_client succeeded but returned no Location header"
            )
        return internal_id

    async def client_exists(self, client_id: str) -> bool:
        """Return ``True`` when the realm has a client with this ``clientId``.

        Calls ``GET /clients?clientId=<id>``. Without ``search=true`` Keycloak
        matches the id exactly and answers a list: one entry, or none. Any
        other answer raises :class:`KeycloakAdminError`, so a failed lookup
        never reads as "the client is missing".
        """
        assert self._http is not None
        assert self._token
        try:
            resp = await self._http.get(
                f"{self._admin_url}/clients",
                params={"clientId": client_id},
                headers=self._auth_headers(),
            )
        except httpx.HTTPError as exc:
            raise KeycloakAdminError(
                f"Keycloak client lookup network error: {type(exc).__name__}"
            ) from exc
        if resp.status_code != 200:
            raise KeycloakAdminError(f"Keycloak client lookup failed: HTTP {resp.status_code}")
        try:
            found: Any = resp.json()
        except ValueError as exc:
            raise KeycloakAdminError("Keycloak client lookup returned no JSON") from exc
        if not isinstance(found, list):
            raise KeycloakAdminError("Keycloak client lookup returned no list")
        matched = False
        for entry in found:
            if (
                not isinstance(entry, dict)
                or not isinstance(entry.get("clientId"), str)
                or not entry["clientId"]
            ):
                raise KeycloakAdminError("Keycloak client lookup returned a malformed client entry")
            if entry["clientId"] == client_id:
                matched = True
        return matched

    async def read(self, path: str, params: dict[str, str] | None = None) -> tuple[int, Any]:
        """GET *path* under the realm's admin URL: the status and the JSON body.

        The body is ``None`` when the answer is not JSON. Used by the
        approval sign-in check of ``/api/v1/health`` (#6280), which turns
        each status into a state of its own.
        """
        assert self._http is not None
        assert self._token
        try:
            resp = await self._http.get(
                f"{self._admin_url}{path}", params=params, headers=self._auth_headers()
            )
        except httpx.HTTPError as exc:
            raise KeycloakAdminError(f"Keycloak read network error: {type(exc).__name__}") from exc
        try:
            body: Any = resp.json()
        except ValueError:
            body = None
        return resp.status_code, body

    async def get_client_secret(self, keycloak_internal_id: str) -> str:
        """Return the ``client_credentials`` secret for an existing client.

        Calls ``GET /clients/{id}/client-secret`` (G0.19-T2 #1478). The
        Keycloak Admin REST API returns a ``CredentialRepresentation``
        ``{"type": "secret", "value": "<secret>"}``; this method extracts
        and returns the ``value``. Used by the agent-principal register
        path to capture the secret Keycloak generated for the new
        confidential client (``create_client`` only returns the internal
        UUID — the generated secret is never echoed there) so it can be
        persisted to Vault for the operator-less scheduler to read.

        The secret is **never** logged or surfaced in an error message —
        only its absence is.

        Raises
        ------
        KeycloakClientNotFoundError
            The internal id is unknown (Keycloak 404).
        KeycloakAdminError
            A non-404 failure, or a 200 whose body carries no usable
            ``value`` (a public client / a client without a secret).
        """
        assert self._http is not None
        assert self._token
        log = structlog.get_logger(__name__)
        url = f"{self._admin_url}/clients/{keycloak_internal_id}/client-secret"
        try:
            resp = await self._http.get(url, headers=self._auth_headers())
        except httpx.HTTPError as exc:
            raise KeycloakAdminError(
                f"Keycloak get_client_secret network error: {type(exc).__name__}"
            ) from exc
        if resp.status_code == 404:
            raise KeycloakClientNotFoundError(f"Keycloak client {keycloak_internal_id!r} not found")
        if resp.status_code != 200:
            log.warning(
                "keycloak_get_client_secret_failed",
                keycloak_internal_id=keycloak_internal_id,
                status=resp.status_code,
            )
            raise KeycloakAdminError(f"Keycloak get_client_secret failed: HTTP {resp.status_code}")
        representation: dict[str, Any] = resp.json()
        secret = str(representation.get("value", "")).strip()
        if not secret:
            # A confidential client always has a secret; an empty value
            # means the client is public (no secret) or the realm is
            # misconfigured. Surface it as an admin error rather than
            # persisting an empty credential the scheduler can't use.
            raise KeycloakAdminError(
                f"Keycloak get_client_secret returned no secret value for "
                f"client {keycloak_internal_id!r} (public client or "
                "misconfigured realm?)"
            )
        return secret

    async def get_service_account_user_id(self, keycloak_internal_id: str) -> str:
        """Return the Keycloak service-account user id for a confidential client.

        Calls ``GET /clients/{id}/service-account-user`` (#3027). A
        confidential ``serviceAccountsEnabled`` client owns a hidden
        service-account **user**; the OIDC ``sub`` its ``client_credentials``
        tokens carry is that user's id, not the client's ``clientId`` or
        internal id. The add-on pairing path persists this as
        ``AddonPairing.service_account_sub`` so a produced row
        (``approval_request.principal_sub`` / ``agent_run.identity_sub``)
        and a subscription request (``operator.sub``) both join back to the
        pairing.

        Raises
        ------
        KeycloakClientNotFoundError
            The internal id is unknown (Keycloak 404).
        KeycloakAdminError
            A non-404 failure, or a 200 whose body carries no ``id`` (a
            client without service accounts enabled) or an ``id`` that is
            not a text.
        """
        assert self._http is not None
        assert self._token
        log = structlog.get_logger(__name__)
        url = f"{self._admin_url}/clients/{keycloak_internal_id}/service-account-user"
        try:
            resp = await self._http.get(url, headers=self._auth_headers())
        except httpx.HTTPError as exc:
            raise KeycloakAdminError(
                f"Keycloak get_service_account_user_id network error: {type(exc).__name__}"
            ) from exc
        if resp.status_code == 404:
            raise KeycloakClientNotFoundError(f"Keycloak client {keycloak_internal_id!r} not found")
        if resp.status_code != 200:
            log.warning(
                "keycloak_get_service_account_user_failed",
                keycloak_internal_id=keycloak_internal_id,
                status=resp.status_code,
            )
            raise KeycloakAdminError(
                f"Keycloak get_service_account_user_id failed: HTTP {resp.status_code}"
            )
        representation = resp.json()
        raw_id = representation.get("id") if isinstance(representation, dict) else None
        # Never str(raw_id): "None" or "123" would be the id of nobody.
        if not isinstance(raw_id, str) or not raw_id.strip():
            raise KeycloakAdminError(
                f"Keycloak get_service_account_user_id returned no user id for "
                f"client {keycloak_internal_id!r} (service accounts not enabled?)"
            )
        return raw_id.strip()

    async def disable_client(self, keycloak_internal_id: str) -> None:
        """Disable the Keycloak client identified by *keycloak_internal_id*.

        Sets ``enabled=false`` on the client representation — this is the
        kill switch: Keycloak stops issuing new tokens for the client
        immediately, while in-flight tokens remain valid until their ``exp``.
        The MEHO service layer also marks the :class:`~meho_backplane.db.models.AgentPrincipal`
        row as ``revoked=true`` in the same transaction.

        The Keycloak Admin REST API ``PUT /clients/{id}`` **replaces** the
        entire client representation — a partial payload (only
        ``{"enabled": false}``) would wipe all other attributes, including the
        ``kind=agent`` custom attribute that the principal-kind discriminator
        relies on. This method therefore GETs the current representation first,
        sets ``enabled=False``, and PUTs the full representation back.

        Raises :class:`KeycloakClientNotFoundError` when the internal id
        is unknown (Keycloak 404). This is expected when a client was
        already cleaned up out-of-band.
        """
        assert self._http is not None
        assert self._token
        log = structlog.get_logger(__name__)
        url = f"{self._admin_url}/clients/{keycloak_internal_id}"
        try:
            get_resp = await self._http.get(url, headers=self._auth_headers())
        except httpx.HTTPError as exc:
            raise KeycloakAdminError(
                f"Keycloak disable_client GET network error: {type(exc).__name__}"
            ) from exc
        if get_resp.status_code == 404:
            raise KeycloakClientNotFoundError(f"Keycloak client {keycloak_internal_id!r} not found")
        if get_resp.status_code != 200:
            raise KeycloakAdminError(
                f"Keycloak disable_client GET failed: HTTP {get_resp.status_code}"
            )
        representation: dict[str, Any] = get_resp.json()
        representation["enabled"] = False
        try:
            put_resp = await self._http.put(
                url,
                content=json.dumps(representation),
                headers={**self._auth_headers(), "Content-Type": "application/json"},
            )
        except httpx.HTTPError as exc:
            raise KeycloakAdminError(
                f"Keycloak disable_client PUT network error: {type(exc).__name__}"
            ) from exc
        if put_resp.status_code == 404:
            raise KeycloakClientNotFoundError(f"Keycloak client {keycloak_internal_id!r} not found")
        if put_resp.status_code not in (200, 204):
            log.warning(
                "keycloak_disable_client_failed",
                keycloak_internal_id=keycloak_internal_id,
                status=put_resp.status_code,
            )
            raise KeycloakAdminError(
                f"Keycloak disable_client PUT failed: HTTP {put_resp.status_code}"
            )

    async def set_client_signed_jwt_key(
        self, keycloak_internal_id: str, *, jwks: dict[str, Any], signing_alg: str
    ) -> None:
        """Make the client log in with a signed JWT checked against *jwks*.

        Sets ``clientAuthenticatorType=client-jwt`` and puts the public key set
        in the client's ``jwks.string`` attribute, so the client's own private
        key signs its login. Every other part of the client stays as it is:
        this reads the client first and writes it back.

        The write leaves out ``enabled``, and Keycloak keeps the current value
        of a field that the ``PUT`` leaves out. So this write never turns a
        client on again, also when Keycloak applies it after a revoke that
        turned the client off.

        Raises :class:`KeycloakClientNotFoundError` on an unknown id.
        """

        def _apply(representation: dict[str, Any]) -> None:
            representation.pop("enabled", None)
            representation["clientAuthenticatorType"] = "client-jwt"
            attributes = dict(representation.get("attributes") or {})
            attributes["use.jwks.url"] = "false"
            attributes["use.jwks.string"] = "true"
            attributes["jwks.string"] = json.dumps(jwks)
            attributes["token.endpoint.auth.signing.alg"] = signing_alg
            representation["attributes"] = attributes

        await self._update_client(keycloak_internal_id, _apply, "set_client_signed_jwt_key")

    async def _update_client(
        self,
        keycloak_internal_id: str,
        apply: Callable[[dict[str, Any]], None],
        what: str,
    ) -> None:
        """Read the client representation, change it with *apply*, write it back."""
        assert self._http is not None
        assert self._token
        url = f"{self._admin_url}/clients/{keycloak_internal_id}"
        try:
            get_resp = await self._http.get(url, headers=self._auth_headers())
        except httpx.HTTPError as exc:
            raise KeycloakAdminError(
                f"Keycloak {what} GET network error: {type(exc).__name__}"
            ) from exc
        if get_resp.status_code == 404:
            raise KeycloakClientNotFoundError(f"Keycloak client {keycloak_internal_id!r} not found")
        if get_resp.status_code != 200:
            raise KeycloakAdminError(f"Keycloak {what} GET failed: HTTP {get_resp.status_code}")
        representation: dict[str, Any] = get_resp.json()
        apply(representation)
        try:
            put_resp = await self._http.put(
                url,
                content=json.dumps(representation),
                headers={**self._auth_headers(), "Content-Type": "application/json"},
            )
        except httpx.HTTPError as exc:
            raise KeycloakAdminError(
                f"Keycloak {what} PUT network error: {type(exc).__name__}"
            ) from exc
        if put_resp.status_code == 404:
            raise KeycloakClientNotFoundError(f"Keycloak client {keycloak_internal_id!r} not found")
        if put_resp.status_code not in (200, 204):
            raise KeycloakAdminError(f"Keycloak {what} PUT failed: HTTP {put_resp.status_code}")

    async def set_client_tenant_role(self, keycloak_internal_id: str, tenant_role: str) -> None:
        """Set the ``tenant_role`` claim that new tokens of the client carry.

        Reads the client's protocol mappers, changes the value of the one
        hardcoded-claim mapper :meth:`create_client` made for ``tenant_role``,
        and writes that mapper back. Nothing else of the client changes: the
        login, its secret and its other mappers stay. A token issued before
        the change keeps the old role until it ends.

        Raises
        ------
        KeycloakClientNotFoundError
            The client, or the mapper between the read and the write, is gone.
        KeycloakAdminError
            Any other failure, and a client that does not have exactly one
            hardcoded mapper for ``tenant_role``: then MEHO cannot tell which
            role the tokens carry, so it writes nothing.
        """
        assert self._http is not None
        assert self._token
        encoded_client_id = encode_path_segment(keycloak_internal_id, what="client id")
        url = f"{self._admin_url}/clients/{encoded_client_id}/protocol-mappers/models"
        try:
            resp = await self._http.get(url, headers=self._auth_headers())
        except httpx.HTTPError as exc:
            raise KeycloakAdminError(
                f"Keycloak set_client_tenant_role GET network error: {type(exc).__name__}"
            ) from exc
        if resp.status_code == 404:
            raise KeycloakClientNotFoundError(f"Keycloak client {keycloak_internal_id!r} not found")
        if resp.status_code != 200:
            raise KeycloakAdminError(
                f"Keycloak set_client_tenant_role GET failed: HTTP {resp.status_code}"
            )
        mapper = _tenant_role_mapper(resp)
        encoded_mapper_id = encode_path_segment(mapper["id"], what="mapper id")
        mapper["config"] = {**mapper["config"], "claim.value": tenant_role}
        try:
            put_resp = await self._http.put(
                f"{url}/{encoded_mapper_id}",
                content=json.dumps(mapper),
                headers={**self._auth_headers(), "Content-Type": "application/json"},
            )
        except httpx.HTTPError as exc:
            raise KeycloakAdminError(
                f"Keycloak set_client_tenant_role PUT network error: {type(exc).__name__}"
            ) from exc
        if put_resp.status_code == 404:
            raise KeycloakClientNotFoundError(f"Keycloak client {keycloak_internal_id!r} not found")
        if put_resp.status_code not in (200, 204):
            raise KeycloakAdminError(
                f"Keycloak set_client_tenant_role PUT failed: HTTP {put_resp.status_code}"
            )

    async def delete_client(self, keycloak_internal_id: str) -> None:
        """Delete the Keycloak client identified by *keycloak_internal_id*.

        Used to roll back a half-completed :meth:`create_client` when the
        agent-principal DB row cannot be written: a created client that is
        never recorded in MEHO is an orphaned, token-issuing identity with
        no kill switch, so register deletes it before surfacing the error.
        Unlike :meth:`disable_client`, this fully removes the client so a
        subsequent register with the same name is not permanently blocked
        by a Keycloak 409.

        Raises :class:`KeycloakClientNotFoundError` when the internal id
        is unknown (Keycloak 404) — already gone is success for cleanup.
        """
        assert self._http is not None
        assert self._token
        log = structlog.get_logger(__name__)
        try:
            resp = await self._http.delete(
                f"{self._admin_url}/clients/{keycloak_internal_id}",
                headers=self._auth_headers(),
            )
        except httpx.HTTPError as exc:
            raise KeycloakAdminError(
                f"Keycloak delete_client network error: {type(exc).__name__}"
            ) from exc
        if resp.status_code == 404:
            raise KeycloakClientNotFoundError(f"Keycloak client {keycloak_internal_id!r} not found")
        if resp.status_code not in (200, 204):
            log.warning(
                "keycloak_delete_client_failed",
                keycloak_internal_id=keycloak_internal_id,
                status=resp.status_code,
            )
            raise KeycloakAdminError(f"Keycloak delete_client failed: HTTP {resp.status_code}")

    async def revoke_user_client_consent(self, user_id: str, client_id: str) -> None:
        """End the consent and offline login of user *user_id* for *client_id*.

        Calls ``DELETE /users/{user id}/consents/{client id}``. *client_id*
        is the OAuth ``clientId`` (for example ``meho-mcp-desktop``), not the
        internal UUID. Keycloak removes the person's consent and offline
        login for that one client; the person's logins in other clients keep
        working. An ordinary (online) login of a client that asks for no
        consent stays: end it with :meth:`delete_user_session`. The admin
        client needs the realm role ``manage-users``.

        Raises
        ------
        KeycloakConsentNotFoundError
            Keycloak answered 404: no consent or offline login of this
            person for this client, or no such client or person.
        KeycloakForbiddenError
            Keycloak answered 403: the admin client lacks ``manage-users``.
        KeycloakAdminError
            Any other failure (a network error, 5xx).
        """
        assert self._http is not None
        assert self._token
        log = structlog.get_logger(__name__)
        url = (
            f"{self._admin_url}/users/{quote(user_id, safe='')}"
            f"/consents/{quote(client_id, safe='')}"
        )
        try:
            resp = await self._http.delete(url, headers=self._auth_headers())
        except httpx.HTTPError as exc:
            raise KeycloakAdminError(
                f"Keycloak revoke_user_client_consent network error: {type(exc).__name__}"
            ) from exc
        if resp.status_code == 404:
            raise KeycloakConsentNotFoundError(
                f"Keycloak has no consent or offline login of this person for client {client_id!r}"
            )
        if resp.status_code == 403:
            raise KeycloakForbiddenError(
                "Keycloak revoke_user_client_consent refused: HTTP 403 (needs manage-users)"
            )
        if resp.status_code not in (200, 204):
            log.warning(
                "keycloak_revoke_user_client_consent_failed",
                client_id=client_id,
                status=resp.status_code,
            )
            raise KeycloakAdminError(
                f"Keycloak revoke_user_client_consent failed: HTTP {resp.status_code}"
            )

    async def list_user_sessions(self, user_id: str) -> list[dict[str, Any]]:
        """Return the ordinary (online) logins of user *user_id*.

        Calls ``GET /users/{user id}/sessions``. Each item is a Keycloak
        ``UserSessionRepresentation``: ``id`` is the login, and ``clients``
        maps the internal id of each login client in it to its
        ``clientId``. One login can hold several clients when they signed
        in through the same browser login.

        Raises
        ------
        KeycloakForbiddenError
            Keycloak answered 403: the admin client lacks ``manage-users``.
        KeycloakAdminError
            Any other failure (a network error, 404, 5xx) or an answer that
            is not a JSON list.
        """
        assert self._http is not None
        assert self._token
        url = f"{self._admin_url}/users/{quote(user_id, safe='')}/sessions"
        try:
            resp = await self._http.get(url, headers=self._auth_headers())
        except httpx.HTTPError as exc:
            raise KeycloakAdminError(
                f"Keycloak list_user_sessions network error: {type(exc).__name__}"
            ) from exc
        if resp.status_code == 403:
            raise KeycloakForbiddenError(
                "Keycloak list_user_sessions refused: HTTP 403 (needs manage-users)"
            )
        if resp.status_code != 200:
            structlog.get_logger(__name__).warning(
                "keycloak_list_user_sessions_failed", status=resp.status_code
            )
            raise KeycloakAdminError(f"Keycloak list_user_sessions failed: HTTP {resp.status_code}")
        try:
            sessions: Any = resp.json()
        except ValueError as exc:
            raise KeycloakAdminError("Keycloak list_user_sessions returned no JSON") from exc
        if not isinstance(sessions, list):
            raise KeycloakAdminError("Keycloak list_user_sessions returned no list")
        return [s for s in sessions if isinstance(s, dict)]

    async def delete_user_session(self, session_id: str) -> bool:
        """End one ordinary (online) login, with every client in it.

        Calls ``DELETE /sessions/{session id}``. Returns ``False`` when
        Keycloak answers 404 (the login already ended), else ``True``.

        Raises
        ------
        KeycloakForbiddenError
            Keycloak answered 403: the admin client lacks ``manage-users``.
        KeycloakAdminError
            Any other failure (a network error, 5xx).
        """
        assert self._http is not None
        assert self._token
        url = f"{self._admin_url}/sessions/{quote(session_id, safe='')}"
        try:
            resp = await self._http.delete(url, headers=self._auth_headers())
        except httpx.HTTPError as exc:
            raise KeycloakAdminError(
                f"Keycloak delete_user_session network error: {type(exc).__name__}"
            ) from exc
        if resp.status_code == 404:
            return False
        if resp.status_code == 403:
            raise KeycloakForbiddenError(
                "Keycloak delete_user_session refused: HTTP 403 (needs manage-users)"
            )
        if resp.status_code not in (200, 204):
            structlog.get_logger(__name__).warning(
                "keycloak_delete_user_session_failed", status=resp.status_code
            )
            raise KeycloakAdminError(
                f"Keycloak delete_user_session failed: HTTP {resp.status_code}"
            )
        return True
