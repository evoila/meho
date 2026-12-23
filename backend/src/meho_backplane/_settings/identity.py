# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Sign-in settings: Keycloak, the console login and its sessions, and the metrics token.

Part of :class:`meho_backplane.settings.Settings`.
"""

import os
from typing import Any

from pydantic import BaseModel, Field, HttpUrl, SecretStr

from meho_backplane._settings._env import (
    env_kwargs,
    parse_bool_env,
)

#: The five MEHO login groups (``docs/decisions/login-role-groups.md``).
#: A person must be in exactly one of them. Override with
#: ``JWT_ROLE_GROUPS`` (comma-separated).
_DEFAULT_JWT_ROLE_GROUPS: tuple[str, ...] = (
    "MEHO-Readers",
    "MEHO-Operators",
    "MEHO-SA-Operators",
    "MEHO-Admins",
    "MEHO-Approvers",
)


def _parse_jwt_role_groups(raw: str) -> tuple[str, ...]:
    """Parse the comma-separated override, falling back to the five default groups.

    An empty / whitespace-only value keeps the built-in default groups so
    the one-group check never silently disappears on a blank env var.
    """
    parts = tuple(chunk.strip() for chunk in raw.split(",") if chunk.strip())
    return parts or _DEFAULT_JWT_ROLE_GROUPS


class IdentitySettings(BaseModel):
    """Sign-in settings.

    Attributes
    ----------
    keycloak_issuer_url:
        The OIDC issuer URL — for Keycloak typically
        ``https://<host>/realms/<realm>``, for authentik
        ``https://<host>/application/o/<slug>/``. The ``iss`` claim of
        every accepted JWT must equal this value, with or without a
        trailing slash; any other issuer is rejected. Use the form the
        login server publishes in its discovery document: the metadata
        routes (``/.well-known/oauth-protected-resource`` and
        ``/api/v1/auth-config``) return the value unchanged, and strict
        clients compare it byte-for-byte (RFC 8414 §3.3). Required (no
        default); the backplane refuses to start without it.
    keycloak_audience:
        The OIDC ``aud`` claim every accepted JWT must carry. The
        backplane is registered as a Keycloak client (e.g.
        ``meho-backplane``); only tokens whose ``aud`` matches that
        client id are honoured. Required.
    keycloak_cli_client_id:
        The OAuth ``client_id`` of the **public** device-code client
        that ``meho login`` uses to initiate the RFC 8628 device flow
        (suggested name ``meho-cli``). Surfaced through
        ``GET /api/v1/auth-config`` so the CLI can discover it without
        the operator hand-passing ``--client-id``. Must be a public
        client (no client secret) with the device-grant flow enabled
        and an audience mapper that injects ``keycloak_audience`` into
        the issued access token's ``aud`` claim — see
        ``deploy/values-examples/README.md`` for the realm-side recipe.
        Default ``""`` (unset) keeps backwards compatibility with the
        v0.3.1 endpoint shape: the field still appears on the response
        but the CLI surfaces an actionable error rather than silently
        misusing ``audience`` (which is the confidential resource-
        server identifier, not a public client).
    keycloak_cli_approve_client_id:
        The OAuth ``client_id`` of the **public** client that ``meho
        approvals approve`` uses for the browser sign-in of an
        approval (#5515). Default ``meho-cli-approve``. Surfaced through
        ``GET /api/v1/auth-config`` as ``cli_approve_client_id``. An
        approve on the command line or REST counts only when the token's
        ``azp`` claim is this client: a stored ``meho login`` token or an
        MCP token never approves. Empty means no token can approve; only
        the web interface can. Set via ``KEYCLOAK_CLI_APPROVE_CLIENT_ID``.
    keycloak_discovery_url:
        Realm base URL the backplane uses for its own calls to Keycloak:
        the discovery document and the token endpoint. For example the
        in-cluster Service address
        ``http://<release>-keycloak:8080/auth/realms/meho``. The issuer
        check keeps ``keycloak_issuer_url``, because tokens carry the
        public address. Empty (the default) means the issuer URL, as
        before (#4591).
    keycloak_jwks_cache_ttl_seconds:
        Maximum age of a cached JWKS document before it must be
        refetched. The cache also refreshes on a kid-miss (key
        rotation), so this TTL is a *safety net* against silent rotation
        of the same kid — a low-probability but high-impact attack
        surface — rather than the primary refresh trigger. Default 300
        (5 minutes) follows the OIDC ecosystem norm.
    keycloak_jwt_leeway_seconds:
        Clock-skew tolerance applied to ``exp`` and ``nbf`` claim
        validation. Real-world deployments routinely drift a few seconds
        between Keycloak and backplane hosts; default 30s absorbs that
        without giving meaningful runway to a stolen-token replay.
    jwt_role_groups:
        Names of the login groups that give a person their tenant and
        role (``docs/decisions/login-role-groups.md``). Default: the
        five groups ``MEHO-Readers``, ``MEHO-Operators``,
        ``MEHO-SA-Operators``, ``MEHO-Admins`` and ``MEHO-Approvers``.
        MEHO reads the old group ``MEHO-SA-Operators`` as Operators and
        ``MEHO-Approvers`` as Readers.
        A person must be in exactly one of them: in two, Keycloak copies
        ``tenant_role`` from whichever group it finds first, so the role
        is unpredictable. ``verify_jwt`` reads the token's ``groups``
        claim and refuses a token that names two or more of these
        groups with ``401 multiple_role_groups`` (#4594). A token with
        no ``groups`` claim (service accounts, agents, check runners) is
        not checked, and neither is a token with a ``meho_tenants`` list:
        that token gets the one-group-per-tenant check instead (#5239).
        A name with and without a leading ``/`` is the
        same group, because the group-membership mapper can send full
        group paths. Upper and lower case do not count either:
        ``meho-operators`` is the same group as ``MEHO-Operators``.
        Override with ``JWT_ROLE_GROUPS`` (comma-separated) when a site
        renames the groups; a blank value keeps the default. A renamed
        group must end with its kind (``Corp-Operators``).
    jwt_platform_admin_role_name:
        Optional **alternative** source for the cross-tenant
        ``platform_admin`` flag: the name of a Keycloak **realm role**
        that grants it. Default ``None`` (unset) — behaviour is then
        exactly the ``platform_admin`` claim alone. When set (via
        ``JWT_PLATFORM_ADMIN_ROLE_NAME``), ``platform_admin`` resolves
        to ``True`` if **either** the ``platform_admin`` claim says true
        **or** this exact role name appears in the token's
        ``realm_access.roles`` list (the default Keycloak roles-scope
        shape) — accommodating realms that express platform authority
        as a realm role rather than a dedicated boolean mapper. The
        match is **exact string equality** (no prefix / substring), and
        the source stays **fail-closed**: a malformed ``realm_access``
        shape or an absent role resolves to ``False``.
    keycloak_admin_url:
        Base URL of the Keycloak Admin REST API for the realm managing
        MEHO principals, e.g.
        ``https://keycloak.example.test/admin/realms/meho``. Used by the
        agent-principal lifecycle service (G11.2-T1) to register /
        list / revoke agent Keycloak clients. Default ``""`` (unset)
        leaves the admin surface inoperative (register/revoke return
        503) but does not prevent the backplane from starting.
    keycloak_admin_client_id:
        ``client_id`` of the confidential Keycloak client that the
        backplane authenticates against the Admin REST API. Must hold
        the ``manage-clients`` service-account role on the realm.
        Default ``""`` (unset). See
        ``docs/cross-repo/keycloak-agent-client.md`` §Admin-client setup.
    keycloak_admin_client_secret:
        Client secret for :attr:`keycloak_admin_client_id`. Default
        ``""`` (unset). Never logged; never surfaced in API responses.
    backplane_url:
        Canonical externally-visible URL of this backplane, e.g.
        ``https://meho.example.test``. The URI of the MCP server is
        always this address + ``/mcp``, and a token at ``/mcp`` must
        carry that URI as its audience. Also used for the absolute URL the RFC 9728
        ``WWW-Authenticate: resource_metadata=...`` header points at.
        Default ``""`` stops the start, because no token can match an
        empty audience.
    ui_keycloak_client_id:
        OAuth ``client_id`` of the **confidential** Keycloak client the
        operator-console BFF login flow authenticates against. Initiative
        #337 (G10.0 Frontend chassis), Task #865. Distinct from
        :attr:`keycloak_cli_client_id` (the public device-code client
        ``meho login`` uses) and from :attr:`keycloak_audience` (the
        resource-server identifier the backplane validates JWT ``aud``
        claims against): the BFF needs a *confidential* client with a
        secret because the authorization-code flow runs server-side at
        ``/ui/auth/callback`` and the token-endpoint exchange carries
        ``client_id`` + ``client_secret`` in the request body. Suggested
        name ``meho-web``. Configured per the recipe in
        ``docs/cross-repo/keycloak-web-client.md``. Default ``""``
        (unset) keeps the chassis-only deploys booting; any ``/ui/auth/*``
        request with the default surfaces an actionable error rather than
        silently misusing one of the other client ids.
    ui_keycloak_approve_client_id:
        OAuth ``client_id`` of the console's approval sign-in client
        (#6282). Default ``meho-web-approve``. A confidential client with
        the same secret as :attr:`ui_keycloak_client_id`, bound to the
        approval sign-in flow ``meho approval sign-in level``. The console
        uses it only for its second sign-in, the fresh sign-in before it
        shows a secret value; the normal console login keeps
        :attr:`ui_keycloak_client_id`. An approve in the console does not
        use it. Empty means the console has no second sign-in. Env var
        ``UI_KEYCLOAK_APPROVE_CLIENT_ID``.
    ui_keycloak_client_secret:
        Client secret of the confidential ``meho-web`` Keycloak client.
        Initiative #337, Task #865. Sourced from Vault in production
        (same render-into-env chain that lands ``DATABASE_URL`` /
        ``UI_SESSION_ENCRYPTION_KEY``): the deploy renders the value
        into the pod's ``UI_KEYCLOAK_CLIENT_SECRET`` env var; this field
        reads it once at startup via :func:`get_settings`. The value
        leaves the pod environment only as the body of the POST to
        Keycloak's token endpoint in :mod:`meho_backplane.ui.auth.flow`
        — never logged, never surfaced in error bodies, never copied
        into structlog context. The field is a :class:`~pydantic.SecretStr`,
        so ``repr``, ``str``, the JSON dump and a log line show
        ``**********``; only ``.get_secret_value()`` gives the value, and
        only the login flow and the feature check call it. Default ``""`` (unset) is fail-fast: the
        BFF login flow rejects token-exchange attempts without an
        explicit secret rather than silently falling back to an empty
        body (which Keycloak would reject as ``invalid_client``, but the
        explicit precheck names the missing knob so operator remediation
        is unambiguous).
    ui_session_sliding_extension_seconds:
        Sliding-session window, in seconds. Initiative #338
        (G10.1 Activity broadcast UI), Task #869 (the broadcast
        wall-monitor's long-display requirement). The BFF session row's
        ``expires_at`` is set at login to roughly the access-token TTL,
        so a wall-monitor display left running for hours would otherwise
        cross ``expires_at`` mid-display; the next SSE reconnect to
        ``/ui/broadcast/stream`` would then be 302-redirected to login,
        and the browser ``EventSource`` permanently fails on a non-200
        response -- the feed dies silently. On every active ``/ui/*``
        request,
        :func:`meho_backplane.ui.auth.session_store.load_session`
        extends ``expires_at`` to ``now + this window`` when the row is
        within the window of expiry, so an in-use session never lapses
        mid-display. ``0`` disables the sliding extension (the session
        expires strictly at its login-time ``expires_at``). Default
        3600 (one hour) -- a value large enough that a wall display
        refreshing the page or reconnecting the stream within the hour
        keeps the session alive, small enough that an abandoned tab
        lapses within the hour. Always bounded by
        ``ui_session_absolute_lifetime_seconds`` so the extension is not
        unbounded.
    ui_session_absolute_lifetime_seconds:
        Hard ceiling, in seconds, on how long a BFF session may live
        from ``created_at`` regardless of sliding extension. Task #869.
        The sliding extension (above) keeps an actively-viewed session
        alive, but without an absolute cap a permanently-displayed wall
        monitor would create an immortal session -- a standard
        idle-vs-absolute session-timeout pairing (OWASP ASVS v4 §3.3).
        :func:`load_session` never extends ``expires_at`` past
        ``created_at + this cap``; once the cap is reached the session
        lapses on its next load and the operator re-authenticates.
        Default 36000 (10 hours) -- the same as the shipped realm's
        ``ssoSessionMaxLifespan``, so the console session ends with the
        login server's session and not after it (#5518). Must exceed
        ``ui_session_sliding_extension_seconds`` for the sliding window
        to have any effect.
    ui_session_read_revalidation_seconds:
        Drift threshold, in seconds, for the BFF read path's
        access-token revalidation
        (:func:`meho_backplane.ui.auth.revalidation.revalidate_read_session`).
        The ``/ui/*`` read surfaces authenticate off the decrypted
        ``web_session`` row; without revalidation a token revoked at
        Keycloak (or a demoted role) keeps authorizing reads until the
        row hits ``ui_session_absolute_lifetime_seconds``. The session
        middleware therefore re-presents the stored token to the
        JWKS-cached JWT chain whenever the session has not been
        revalidated within this window -- an in-memory signature check
        on a cache hit, escalating to one refresh-grant round-trip only
        when the token is past ``exp`` (the point where IdP-side
        revocation surfaces as ``invalid_grant`` and the operator is
        bounced to login). Worst-case read-path revocation lag is
        roughly ``access-token TTL + this window``. Default 300 (five
        minutes; comparable to the typical Keycloak access-token TTL,
        bounding total lag to ~10 minutes). ``0`` revalidates on every
        read request -- the strictest setting; the added cost stays an
        in-memory check per request between token expiries.
    per_action_sign_in_max_age_seconds:
        How old a sign-in may be for an action that needs a fresh sign-in
        each time (#5515): turning approval off or lowering a risk level
        for an operation (#4711), removing a block on the person's own
        login, and approving the person's own change of rights. The check
        reads the token's ``auth_time`` claim, so renewing the token does
        not make the sign-in newer; see
        :mod:`meho_backplane.auth.fresh_sign_in`. Default ``300`` (five
        minutes). Set via ``PER_ACTION_SIGN_IN_MAX_AGE_SECONDS``.
    """

    keycloak_issuer_url: HttpUrl
    keycloak_audience: str = Field(min_length=1)
    keycloak_cli_client_id: str = ""
    keycloak_cli_approve_client_id: str = "meho-cli-approve"
    keycloak_discovery_url: HttpUrl | None = None
    keycloak_jwks_cache_ttl_seconds: int = Field(default=300, gt=0)
    keycloak_jwt_leeway_seconds: int = Field(default=30, ge=0)
    jwt_role_groups: tuple[str, ...] = _DEFAULT_JWT_ROLE_GROUPS
    jwt_platform_admin_role_name: str | None = None
    keycloak_admin_url: str = ""
    keycloak_admin_client_id: str = ""
    keycloak_admin_client_secret: SecretStr = SecretStr("")
    backplane_url: str = ""
    #: A PEM file with the CA of the console certificate, which the
    #: first-start list trusts in addition to the system trust bundle when
    #: it connects to ``backplane_url`` (#6698). Form 2 sets
    #: ``CONSOLE_CA_FILE`` to the ConfigMap that ``meho-host certificate``
    #: writes (``values-single-node.yaml``). Empty (the default): only the
    #: system trust bundle.
    console_ca_file: str = ""
    # #5515 -- how old a sign-in may be for an action that needs a fresh
    # sign-in each time: turning approval off (#4711), removing your own
    # block, and approving your own change of rights.
    per_action_sign_in_max_age_seconds: int = Field(default=300, ge=30, le=3600)
    ui_keycloak_client_id: str = ""
    ui_keycloak_approve_client_id: str = "meho-web-approve"
    ui_keycloak_client_secret: SecretStr = SecretStr("")
    # G10.1-T3 #869 — BFF sliding-session knobs for the broadcast
    # wall-monitor's long-display requirement. The sliding extension
    # keeps an actively-viewed session alive past its login-time
    # ``expires_at`` (so a wall display never logs out mid-stream);
    # the absolute cap bounds that extension so a permanent display
    # cannot create an immortal session. ``sliding=0`` disables the
    # extension. See the field docstrings above for the full rationale.
    ui_session_sliding_extension_seconds: int = Field(default=3600, ge=0)
    ui_session_absolute_lifetime_seconds: int = Field(default=36000, gt=0)
    # BFF read-path revalidation drift threshold. The session
    # middleware re-presents the stored access token to the JWT chain
    # when a session has not been revalidated within this window, so a
    # revoked / demoted IdP grant stops authorizing ``/ui/*`` reads
    # within ~(access-token TTL + this window) instead of the absolute
    # session lifetime. ``0`` = revalidate on every read request.
    # See the field docstring above for the full rationale.
    ui_session_read_revalidation_seconds: int = Field(default=300, ge=0)
    # #2642 (G0.37) — the in-process check-runner's own service-principal
    # identity for background dispatch. Both empty (the default) keeps
    # today's behaviour bit-for-bit: the runner's synthetic operator carries
    # ``raw_jwt=""`` and a target whose credentials need an operator-context
    # read fails closed. Set both and the runner mints a Keycloak
    # ``client_credentials`` token for this confidential client and presents
    # it as the synthetic operator's bearer token, so a per-operator-WIF GSM
    # deploy has a real subject token to exchange at ``sts.googleapis.com``
    # (and a Vault deploy has a JWT its ``meho-mcp`` role can bind, once the
    # principal is granted one). Distinct from the #2415 *satellite*-runner
    # principals, which authenticate an external runner **to** MEHO; this one
    # authenticates MEHO's own background dispatch **outward**.
    check_runner_client_id: str = Field(default="")
    check_runner_client_secret: SecretStr = SecretStr("")
    # #3499 — opt-in bearer-token guard for the operational exposition
    # endpoints ``GET /metrics`` (:mod:`meho_backplane.main`) and
    # ``GET /ready`` (:mod:`meho_backplane.health`). Both are served on the
    # shared ingress and, unauthenticated, leak operational metrics and the
    # effective four-eyes / feature-gate posture to anyone who can reach it.
    # Empty ("", the default) closes both: ``/metrics`` answers 401 and
    # ``/ready`` leaves out ``features`` for every caller, unless
    # ``metrics_allow_unauthenticated`` is on. Set it to a shared secret to
    # require
    # ``Authorization: Bearer <token>`` on ``/metrics`` (constant-time
    # compared in :mod:`meho_backplane.metrics_access`); a deployment that
    # turns it on must then hand the same token to the scraper (Prometheus
    # ``bearer_token`` / ServiceMonitor ``bearerTokenSecret``). ``/ready``
    # never answers 401 (#3594): without the bearer it still returns the
    # readiness verdict but leaves out the ``features`` block, so the
    # kubelet readiness probe needs no header.
    # ``/healthz`` (pure liveness, no posture) is deliberately never guarded,
    # so a bearer-less liveness path always exists. A **source-CIDR** allow
    # was considered and rejected: behind the shared ingress the app sees the
    # proxy's IP, not the real client's, so a peer-IP CIDR check cannot
    # distinguish a booth visitor from the scraper without trusting a
    # spoofable ``X-Forwarded-For``. A ``SecretStr``: it prints as
    # ``**********`` in reprs, dumps and logs.
    metrics_auth_token: SecretStr = SecretStr("")
    # With no ``metrics_auth_token``, open ``/metrics`` and the ``features``
    # block of ``/ready`` to every caller. Off by default. The chart sets it
    # only for ``metricsAuth.enabled: false``. Ignored when a token is set.
    metrics_allow_unauthenticated: bool = Field(default=False)

    @property
    def keycloak_discovery_base(self) -> str:
        """Realm base URL for discovery and token calls, without a trailing slash.

        ``KEYCLOAK_DISCOVERY_URL`` when set, else the issuer URL.
        """
        return str(self.keycloak_discovery_url or self.keycloak_issuer_url).rstrip("/")


def identity_env() -> dict[str, Any]:
    """Read the fields of :class:`IdentitySettings` from the environment."""
    return env_kwargs(
        keycloak_issuer_url=os.environ["KEYCLOAK_ISSUER_URL"],
        keycloak_audience=os.environ["KEYCLOAK_AUDIENCE"],
        keycloak_cli_client_id=os.environ.get("KEYCLOAK_CLI_CLIENT_ID", ""),
        keycloak_cli_approve_client_id=os.environ.get(
            "KEYCLOAK_CLI_APPROVE_CLIENT_ID", "meho-cli-approve"
        ),
        keycloak_discovery_url=os.environ.get("KEYCLOAK_DISCOVERY_URL") or None,
        keycloak_jwks_cache_ttl_seconds=int(
            os.environ.get("KEYCLOAK_JWKS_CACHE_TTL_SECONDS", "300"),
        ),
        keycloak_jwt_leeway_seconds=int(
            os.environ.get("KEYCLOAK_JWT_LEEWAY_SECONDS", "30"),
        ),
        jwt_role_groups=_parse_jwt_role_groups(os.environ.get("JWT_ROLE_GROUPS", "")),
        jwt_platform_admin_role_name=(
            os.environ.get("JWT_PLATFORM_ADMIN_ROLE_NAME", "").strip() or None
        ),
        keycloak_admin_url=os.environ.get("KEYCLOAK_ADMIN_URL", "").strip(),
        keycloak_admin_client_id=os.environ.get("KEYCLOAK_ADMIN_CLIENT_ID", "").strip(),
        keycloak_admin_client_secret=SecretStr(
            os.environ.get("KEYCLOAK_ADMIN_CLIENT_SECRET", "").strip()
        ),
        backplane_url=os.environ.get("BACKPLANE_URL", "").strip(),
        console_ca_file=os.environ.get("CONSOLE_CA_FILE", "").strip(),
        # #5515 -- the limit for an action that needs a fresh sign-in each time.
        per_action_sign_in_max_age_seconds=int(
            os.environ.get("PER_ACTION_SIGN_IN_MAX_AGE_SECONDS", "300"),
        ),
        ui_keycloak_client_id=os.environ.get("UI_KEYCLOAK_CLIENT_ID", "").strip(),
        ui_keycloak_approve_client_id=os.environ.get(
            "UI_KEYCLOAK_APPROVE_CLIENT_ID", "meho-web-approve"
        ).strip(),
        ui_keycloak_client_secret=SecretStr(
            os.environ.get("UI_KEYCLOAK_CLIENT_SECRET", "").strip()
        ),
        ui_session_sliding_extension_seconds=int(
            os.environ.get("UI_SESSION_SLIDING_EXTENSION_SECONDS", "3600"),
        ),
        ui_session_absolute_lifetime_seconds=int(
            os.environ.get("UI_SESSION_ABSOLUTE_LIFETIME_SECONDS", "36000"),
        ),
        ui_session_read_revalidation_seconds=int(
            os.environ.get("UI_SESSION_READ_REVALIDATION_SECONDS", "300"),
        ),
        check_runner_client_id=os.environ.get("CHECK_RUNNER_CLIENT_ID", "").strip(),
        check_runner_client_secret=SecretStr(
            os.environ.get("CHECK_RUNNER_CLIENT_SECRET", "").strip()
        ),
        metrics_auth_token=SecretStr(os.environ.get("METRICS_AUTH_TOKEN", "").strip()),
        metrics_allow_unauthenticated=parse_bool_env(
            os.environ.get("METRICS_ALLOW_UNAUTHENTICATED", "false"),
        ),
    )
