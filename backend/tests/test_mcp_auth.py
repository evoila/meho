# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests for the OAuth 2.1 resource-server chain on ``/mcp`` (G0.5-T2, #247).

Covers the auth-side acceptance criteria on issue #247:

* Missing ``Authorization`` header → 401 + RFC 9728 §5.1 ``WWW-Authenticate``
  header pointing at ``/.well-known/oauth-protected-resource``.
* JWT with the chassis audience (``KEYCLOAK_AUDIENCE``, not the MCP
  resource URI) → 401: audience binding per RFC 8707 §2 is enforced
  distinct from the HTTP API.
* JWT with the MCP resource URI in ``aud`` → 200 + a valid JSON-RPC
  response (``ping`` round-trips).
* Malformed ``Authorization`` shape (``Basic …`` instead of
  ``Bearer …``) → 401 + WWW-Authenticate.
* The ``WWW-Authenticate`` value uses the exact RFC 9728 shape:
  ``Bearer resource_metadata="<absolute-url>"``.

Test strategy mirrors :mod:`tests.test_api_v1_health` — RSA keypair
fixture, JWKS document, ``respx`` mocks of the OIDC discovery + JWKS
endpoints. The bearer tokens are signed locally with the fixture key
and the JWKS document is served from the same key, so the chassis
verify chain accepts them as if they came from a real Keycloak realm.
"""

from __future__ import annotations

import time
import warnings
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

with warnings.catch_warnings():
    warnings.simplefilter("ignore")
    from authlib.jose import JsonWebToken

from meho_backplane.auth.jwt import clear_jwks_cache
from meho_backplane.main import app
from meho_backplane.mcp.auth import mcp_resource_uri, www_authenticate_header
from meho_backplane.mcp.schemas import PROTOCOL_VERSION
from meho_backplane.settings import get_settings

from ._oidc_jwt_helpers import DEFAULT_TENANT_ID, DEFAULT_TENANT_ROLE
from ._oidc_jwt_helpers import ISSUER as _CHASSIS_ISSUER
from ._oidc_jwt_helpers import JWKS_URL as _JWKS_URL
from ._oidc_jwt_helpers import make_rsa_keypair as _make_rsa_keypair
from ._oidc_jwt_helpers import mock_discovery_and_jwks as _mock_discovery_and_jwks
from ._oidc_jwt_helpers import public_jwks as _public_jwks

_BACKPLANE_URL: str = "https://meho.test"
_MCP_RESOURCE_URI: str = f"{_BACKPLANE_URL}/mcp"
_CHASSIS_AUDIENCE: str = "meho-backplane"


def _mint_mcp_token(
    private_key: Any,
    *,
    audience: str = _MCP_RESOURCE_URI,
    sub: str = "mcp-op-42",
    tenant_id: str = DEFAULT_TENANT_ID,
    tenant_role: str = DEFAULT_TENANT_ROLE,
    principal_kind: str | None = None,
    runner_id: str | None = None,
    extra_claims: dict[str, Any] | None = None,
) -> str:
    """Mint a JWT signed by *private_key* with the given audience.

    Local-only helper because the shared :func:`mint_token` in
    :mod:`_oidc_jwt_helpers` hard-codes the chassis audience. Adding an
    ``audience`` knob there would land in :mod:`test_api_v1_health`'s
    helper module; keeping a local mint helper here keeps the change
    contained to the MCP test suite.
    """
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        jwt = JsonWebToken(["RS256"])
        now = int(time.time())
        payload: dict[str, Any] = {
            "sub": sub,
            "iss": _CHASSIS_ISSUER,
            "aud": audience,
            "iat": now,
            "exp": now + 3600,
            "nbf": now,
            "tenant_id": tenant_id,
            "tenant_role": tenant_role,
            "name": "MCP Test",
            "email": "mcp-test@example.com",
        }
        if principal_kind is not None:
            payload["principal_kind"] = principal_kind
        if runner_id is not None:
            payload["runner_id"] = runner_id
        if extra_claims:
            payload.update(extra_claims)
        header = {"alg": "RS256", "kid": private_key.as_dict()["kid"], "typ": "JWT"}
        token: bytes | str = jwt.encode(header, payload, private_key)
        return token.decode("ascii") if isinstance(token, bytes) else token


@pytest.fixture(autouse=True)
def _mcp_settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Pin the MCP-relevant env vars around every test in this module."""
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", _CHASSIS_ISSUER)
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", _CHASSIS_AUDIENCE)
    monkeypatch.setenv("KEYCLOAK_JWKS_CACHE_TTL_SECONDS", "300")
    monkeypatch.setenv("KEYCLOAK_JWT_LEEWAY_SECONDS", "30")
    monkeypatch.setenv("BACKPLANE_URL", _BACKPLANE_URL)
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture(autouse=True)
def _isolated_jwks_cache() -> Iterator[None]:
    """Empty the module-level JWKS cache around every test.

    Without this guard a token from one test could be accepted by
    another via stale-cache hits, which would mask the audience-
    rejection assertions.
    """
    clear_jwks_cache()
    yield
    clear_jwks_cache()


@pytest.fixture
def keypair() -> Any:
    """RSA-2048 keypair used to sign every token in this module."""
    return _make_rsa_keypair(kid="mcp-auth-test-kid")


@pytest.fixture
def jwks(keypair: Any) -> dict[str, Any]:
    """JWKS document containing the public half of :func:`keypair`."""
    return _public_jwks(keypair)


@pytest.fixture
def client() -> TestClient:
    """Plain :class:`TestClient` — no dependency overrides in this module.

    The full auth chain runs end-to-end against the respx-mocked
    Keycloak. That is the whole point of this test file.
    """
    return TestClient(app)


# ---------------------------------------------------------------------------
# 401 contract: missing or malformed Bearer credential
# ---------------------------------------------------------------------------


def test_missing_authorization_returns_401_with_www_authenticate(
    client: TestClient,
) -> None:
    """No ``Authorization`` header → 401 + RFC 9728 §5.1 header.

    The ``resource_metadata`` parameter MUST be the absolute URL of the
    backplane's RFC 9728 metadata document so the client can fetch it
    and learn the authorisation server.
    """
    response = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
    )

    assert response.status_code == 401
    www_auth = response.headers.get("www-authenticate", "")
    assert www_auth.startswith("Bearer")
    assert f'resource_metadata="{_BACKPLANE_URL}/.well-known/oauth-protected-resource"' in www_auth


def test_basic_auth_scheme_returns_401_with_www_authenticate(
    client: TestClient,
) -> None:
    """An ``Authorization: Basic …`` shape is rejected as missing-Bearer."""
    response = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 2, "method": "ping"},
        headers={"Authorization": "Basic dXNlcjpwYXNz"},
    )

    assert response.status_code == 401
    assert "Bearer" in response.headers.get("www-authenticate", "")


# ---------------------------------------------------------------------------
# Audience binding (RFC 8707 §2)
# ---------------------------------------------------------------------------


def test_token_for_chassis_audience_is_rejected_at_mcp(
    client: TestClient,
    keypair: Any,
    jwks: dict[str, Any],
) -> None:
    """A JWT issued for ``KEYCLOAK_AUDIENCE`` does not grant ``/mcp`` access.

    The chassis HTTP API and the MCP route have distinct audiences per
    RFC 8707 §2; replaying a chassis token at ``/mcp`` is the canonical
    confused-deputy attack the binding rule defends against.
    """
    with respx.mock as router:
        _mock_discovery_and_jwks(router, jwks)
        chassis_token = _mint_mcp_token(keypair, audience=_CHASSIS_AUDIENCE)
        response = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 3, "method": "ping"},
            headers={"Authorization": f"Bearer {chassis_token}"},
        )

    assert response.status_code == 401
    assert "Bearer" in response.headers.get("www-authenticate", "")


def test_token_for_arbitrary_audience_is_rejected_at_mcp(
    client: TestClient,
    keypair: Any,
    jwks: dict[str, Any],
) -> None:
    """*Any* non-matching ``aud`` claim 401s — not just the chassis audience.

    Pins the contract that the audience check is value-based: a token
    minted for an arbitrary third party (e.g. another internal service
    that happens to share the same Keycloak realm) cannot reach
    ``/mcp`` no matter what its `aud` is. authlib's check is exact-
    string match, so this test would catch a regression that loosens
    audience handling to "any value not in a denylist" or similar.
    """
    with respx.mock as router:
        _mock_discovery_and_jwks(router, jwks)
        foreign_token = _mint_mcp_token(
            keypair,
            audience="https://some-other-service.example.test/api",
        )
        response = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 11, "method": "ping"},
            headers={"Authorization": f"Bearer {foreign_token}"},
        )

    assert response.status_code == 401
    assert "Bearer" in response.headers.get("www-authenticate", "")


def _open_mcp_session(client: TestClient, token: str) -> str:
    init = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 0,
            "method": "initialize",
            "params": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "auth-test", "version": "0.0.1"},
            },
        },
        headers={"Authorization": f"Bearer {token}"},
    )
    assert init.status_code == 200, init.text
    session_id = init.headers.get("mcp-session-id")
    assert session_id
    return session_id


def test_token_with_mcp_audience_is_accepted(
    client: TestClient,
    keypair: Any,
    jwks: dict[str, Any],
) -> None:
    """A JWT with ``aud == BACKPLANE_URL + /mcp`` traverses the chain to the dispatcher.

    End-to-end happy path: token validated, ``ping`` dispatched, JSON-RPC
    response returned with the correct id and an empty ``result`` body.
    """
    with respx.mock as router:
        _mock_discovery_and_jwks(router, jwks)
        token = _mint_mcp_token(keypair)
        session_id = _open_mcp_session(client, token)
        response = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 4, "method": "ping"},
            headers={"Authorization": f"Bearer {token}", "Mcp-Session-Id": session_id},
        )

    assert response.status_code == 200
    body = response.json()
    assert body["id"] == 4
    assert body["result"] == {}


@pytest.mark.parametrize("azp", ["meho-mcp", "meho-mcp-code", "meho-mcp-desktop"])
def test_token_of_each_mcp_login_client_is_accepted(
    client: TestClient,
    keypair: Any,
    jwks: dict[str, Any],
    azp: str,
) -> None:
    """A token of the shared client or of a tool's own client works on ``/mcp``.

    Claude Code and Claude Desktop sign in with their own login client.
    ``/mcp`` checks the audience, not the client, so their tokens work the
    same as a ``meho-mcp`` token.
    """
    with respx.mock as router:
        _mock_discovery_and_jwks(router, jwks)
        token = _mint_mcp_token(keypair, extra_claims={"azp": azp})
        session_id = _open_mcp_session(client, token)
        response = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 5, "method": "ping"},
            headers={
                "Authorization": f"Bearer {token}",
                "Mcp-Session-Id": session_id,
                "Meho-Tool": "claude-desktop",
            },
        )

    assert response.status_code == 200
    assert response.json() == {"jsonrpc": "2.0", "id": 5, "result": {}}


def test_person_token_call_operation_is_never_a_web_session(
    client: TestClient,
    keypair: Any,
    jwks: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#3980: ``call_operation`` over MCP with a person's token never counts as the web interface.

    The token carries a ``web_session`` claim and the request a matching
    header; neither reaches the Operator, so the call follows the token
    rule (only ``safe`` operations run at once).
    """
    from meho_backplane.auth.operator import Operator
    from meho_backplane.mcp.tools import operations as operation_tools

    seen: list[Operator] = []

    async def _fake_call(operator: Operator, _arguments: dict[str, Any]) -> dict[str, Any]:
        seen.append(operator)
        return {"status": "ok", "op_id": "stub.op", "duration_ms": 1.0, "result": {}}

    monkeypatch.setattr(operation_tools, "call_operation", _fake_call)
    with respx.mock as router:
        _mock_discovery_and_jwks(router, jwks)
        token = _mint_mcp_token(keypair, extra_claims={"web_session": True})
        session_id = _open_mcp_session(client, token)
        response = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {
                    "name": "call_operation",
                    "arguments": {"connector_id": "stub-1.x", "op_id": "stub.op"},
                },
            },
            headers={
                "Authorization": f"Bearer {token}",
                "Mcp-Session-Id": session_id,
                "Web-Session": "true",
            },
        )

    assert response.status_code == 200, response.text
    assert len(seen) == 1
    assert seen[0].principal_kind.value == "user"
    assert seen[0].web_session is False


def test_runner_kind_token_is_rejected_at_mcp(
    client: TestClient,
    keypair: Any,
    jwks: dict[str, Any],
) -> None:
    """A ``principal_kind=runner`` token with the MCP audience is 403'd (Initiative #2415, #2502).

    The MCP chain bypasses the REST negative cage
    (:func:`~meho_backplane.middleware.verify_jwt_and_bind`), so
    :func:`~meho_backplane.mcp.auth.verify_mcp_jwt_and_bind` rejects runner
    principals outright — no MCP surface is in a runner's read-only
    credential scope. Even a token that clears the MCP audience binding is
    refused with the shared ``runner_scope_violation`` detail code.
    """
    with respx.mock as router:
        _mock_discovery_and_jwks(router, jwks)
        runner_token = _mint_mcp_token(
            keypair,
            principal_kind="runner",
            runner_id="33333333-3333-3333-3333-333333333333",
        )
        response = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 12, "method": "ping"},
            headers={"Authorization": f"Bearer {runner_token}"},
        )

    assert response.status_code == 403
    assert response.json() == {"detail": "runner_scope_violation"}


# ---------------------------------------------------------------------------
# WWW-Authenticate header shape (RFC 9728 §5.1)
# ---------------------------------------------------------------------------


def test_www_authenticate_header_has_rfc9728_shape(client: TestClient) -> None:
    """Header value is exactly ``Bearer resource_metadata="<url>", scope="<scopes>"``.

    The MCP client parses this header to discover the metadata URL; a
    syntactically different shape (missing quotes, wrong parameter
    name) breaks the spec-conforming discovery flow.
    """
    response = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 5, "method": "ping"},
    )

    www_auth = response.headers["www-authenticate"]
    # Format: `Bearer resource_metadata="<url>", scope="<scopes>"`. Quote
    # the URL so clients tolerate parameters with `/` and `:` (RFC 9728 §5.1
    # example). The scope carries offline_access, so a client that follows
    # MCP 2025-11-25 "Scope Selection Strategy" asks for a login that renews
    # itself.
    expected = (
        f'Bearer resource_metadata="{_BACKPLANE_URL}/.well-known/oauth-protected-resource", '
        'scope="mcp:read mcp:execute offline_access"'
    )
    assert www_auth == expected


# ---------------------------------------------------------------------------
# Expiry handling — token validation chain end-to-end
# ---------------------------------------------------------------------------


def test_expired_token_returns_401(
    client: TestClient,
    keypair: Any,
    jwks: dict[str, Any],
) -> None:
    """Expired ``exp`` claim → 401, regardless of audience correctness.

    Mints a token with ``exp`` 10 seconds in the past (well outside the
    configured 30-second leeway). The chassis chain raises
    :class:`authlib.jose.errors.ExpiredTokenError`, which maps to
    ``invalid_token`` and 401 — and the MCP wrapper adds the
    ``WWW-Authenticate`` header.
    """
    with respx.mock as router:
        _mock_discovery_and_jwks(router, jwks)
        # Hand-mint an expired token (the helper assumes 1h validity).
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            jwt = JsonWebToken(["RS256"])
            now = int(time.time())
            payload: dict[str, Any] = {
                "sub": "expired-op",
                "iss": _CHASSIS_ISSUER,
                "aud": _MCP_RESOURCE_URI,
                "iat": now - 7200,
                "exp": now - 60,  # expired
                "nbf": now - 7200,
                "tenant_id": DEFAULT_TENANT_ID,
                "tenant_role": DEFAULT_TENANT_ROLE,
            }
            header = {
                "alg": "RS256",
                "kid": keypair.as_dict()["kid"],
                "typ": "JWT",
            }
            token_b: bytes | str = jwt.encode(header, payload, keypair)
            token = token_b.decode("ascii") if isinstance(token_b, bytes) else token_b

        response = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 6, "method": "ping"},
            headers={"Authorization": f"Bearer {token}"},
        )

    assert response.status_code == 401
    assert "Bearer" in response.headers.get("www-authenticate", "")


# ---------------------------------------------------------------------------
# JWKS unreachable — 401 (degrades gracefully, not 5xx)
# ---------------------------------------------------------------------------


def test_jwks_unreachable_returns_401(
    client: TestClient,
    keypair: Any,
) -> None:
    """A Keycloak JWKS endpoint that times out / 5xxs surfaces as 401.

    The chassis chain maps ``httpx.HTTPError`` from the JWKS fetch to
    ``_http_401("jwks_unavailable")``. The MCP wrapper then adds the
    WWW-Authenticate header — a client retrying after rediscovery is
    the correct UX even when the failure mode is server-side.
    """
    with respx.mock as router:
        # Mount the discovery endpoint but fail the JWKS hit.
        router.get(f"{_CHASSIS_ISSUER}/.well-known/openid-configuration").mock(
            return_value=httpx.Response(
                200,
                json={"issuer": _CHASSIS_ISSUER, "jwks_uri": _JWKS_URL},
            ),
        )
        router.get(_JWKS_URL).mock(return_value=httpx.Response(503))
        token = _mint_mcp_token(keypair)
        response = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 7, "method": "ping"},
            headers={"Authorization": f"Bearer {token}"},
        )

    assert response.status_code == 401
    assert "Bearer" in response.headers.get("www-authenticate", "")


# ---------------------------------------------------------------------------
# Defence in depth: empty audience setting fail-closes locally to the verifier
# ---------------------------------------------------------------------------


def test_empty_audience_setting_returns_401(
    keypair: Any,
    jwks: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``BACKPLANE_URL=""`` → every request 401s.

    Without this guard the fail-closed property would rely on the
    issuer never minting a token with an empty ``aud`` claim. The
    verifier now refuses upfront with ``audience_not_configured`` so
    the failure mode is local to the verifier rather than depending on
    an honest-issuer invariant.
    """
    monkeypatch.setenv("BACKPLANE_URL", "")
    get_settings.cache_clear()
    try:
        client = TestClient(app)
        with respx.mock as router:
            _mock_discovery_and_jwks(router, jwks)
            # Even a token whose `aud` matches the empty derived audience
            # (i.e. `aud=""`) is rejected because the verifier refuses
            # to run at all on an empty expected_audience.
            token = _mint_mcp_token(keypair, audience="")
            response = client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 100, "method": "ping"},
                headers={"Authorization": f"Bearer {token}"},
            )
        assert response.status_code == 401
    finally:
        get_settings.cache_clear()


def test_audience_not_configured_401_detail_is_actionable(
    keypair: Any,
    jwks: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The ``audience_not_configured`` 401 body names the fix + links the doc.

    G0.8-T4 (#633): the bare ``audience_not_configured`` token told an
    operator *that* the MCP audience was unset but not *what to do* —
    the consumer dogfood signal was an operator staring at a context-
    free 401 with the ``/mcp`` surface dark. The 401 ``detail`` must
    now name ``BACKPLANE_URL`` + the Keycloak
    audience-mapper step and link the operator runbook, while still
    starting with the original ``audience_not_configured`` token so
    callers matching the prefix keep working.
    """
    monkeypatch.setenv("BACKPLANE_URL", "")
    get_settings.cache_clear()
    try:
        client = TestClient(app)
        with respx.mock as router:
            _mock_discovery_and_jwks(router, jwks)
            token = _mint_mcp_token(keypair, audience="")
            response = client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 101, "method": "ping"},
                headers={"Authorization": f"Bearer {token}"},
            )
        assert response.status_code == 401
        detail = response.json()["detail"]
        assert detail.startswith("audience_not_configured")
        assert "MCP_RESOURCE_URI" not in detail
        assert "BACKPLANE_URL" in detail
        assert "oidc-audience-mapper" in detail
        assert "docs/cross-repo/mcp-client-setup.md" in detail
    finally:
        get_settings.cache_clear()


# ---------------------------------------------------------------------------
# The audience is always BACKPLANE_URL + /mcp
# ---------------------------------------------------------------------------


def _ping(client: TestClient, token: str) -> int:
    response = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 8, "method": "ping"},
        headers={"Authorization": f"Bearer {token}"},
    )
    return response.status_code


def test_the_audience_is_backplane_url_plus_mcp_whatever_the_old_variable_says(
    keypair: Any,
    jwks: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``MCP_RESOURCE_URI`` changes nothing: only ``BACKPLANE_URL`` + ``/mcp`` passes."""
    old_value = "https://other.test/api/mcp"
    monkeypatch.setenv("MCP_RESOURCE_URI", old_value)
    get_settings.cache_clear()
    client = TestClient(app)
    with respx.mock as router:
        _mock_discovery_and_jwks(router, jwks)
        assert _ping(client, _mint_mcp_token(keypair, audience=old_value)) == 401
        clear_jwks_cache()
        token = _mint_mcp_token(keypair, audience=_MCP_RESOURCE_URI)
        assert _open_mcp_session(client, token)


@pytest.mark.parametrize(
    ("backplane_url", "expected"),
    [
        ("https://meho.test", "https://meho.test/mcp"),
        ("https://meho.test/", "https://meho.test/mcp"),
        (" https://meho.test/ \n", "https://meho.test/mcp"),
        ("", ""),
        ("  ", ""),
        ("/", ""),
    ],
)
def test_the_mcp_uri_comes_from_backplane_url(
    monkeypatch: pytest.MonkeyPatch, backplane_url: str, expected: str
) -> None:
    """A blank address gives an empty URI, never ``/mcp`` alone."""
    monkeypatch.setenv("BACKPLANE_URL", backplane_url)
    get_settings.cache_clear()
    assert mcp_resource_uri() == expected


def test_www_authenticate_header_strips_whitespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Leading/trailing whitespace on ``BACKPLANE_URL`` matches ``mcp_resource_uri``."""
    monkeypatch.setenv("BACKPLANE_URL", "  ")
    get_settings.cache_clear()
    assert www_authenticate_header() == "Bearer"

    monkeypatch.setenv("BACKPLANE_URL", " https://meho.test/ \n")
    get_settings.cache_clear()
    header = www_authenticate_header()
    assert 'resource_metadata="https://meho.test/.well-known/oauth-protected-resource"' in header
