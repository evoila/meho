# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The login mount of a Vault target must be a plain mount path when it is saved.

``POST`` and ``PATCH /api/v1/targets`` refuse a Vault target whose
``extras["vault_mount"]`` breaks the mount rule of
:mod:`meho_backplane.connectors.vault.path_params`, with a 422, and store
nothing. See
:func:`~meho_backplane.connectors.vault.target_auth.check_target_login_mount`.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
import respx
from fastapi.testclient import TestClient

from meho_backplane.auth.operator import TenantRole
from meho_backplane.connectors.vault.target_auth import check_target_login_mount

from ._oidc_jwt_helpers import (
    DEFAULT_TENANT_ID,
    make_rsa_keypair,
    mint_token,
    mock_discovery_and_jwks,
    public_jwks,
)
from ._targets_helpers import (
    _build_app,
    _empty_connector_registry,  # noqa: F401
    _insert_target,
    _isolated_jwks_cache,  # noqa: F401
    _settings_env,  # noqa: F401
)

#: Login mounts that break the mount rule.
BAD_MOUNTS = [
    "../../sys/policy",
    "jwt/../../sys",
    "team-a/./jwt",
    "a//b",
    "jwt?x=1",
    "jwt#x",
    "jwt%2F..",
    "jwt\\..",
    "jwt\x00",
    ".",
]
BAD_MOUNT_IDS = [
    "dot-dot",
    "inner-dot-dot",
    "dot-part",
    "empty-part",
    "question-mark",
    "hash",
    "percent",
    "backslash",
    "control-char",
    "only-dot",
]


@pytest.fixture
def client() -> Iterator[TestClient]:
    yield TestClient(_build_app())


def _platform_admin_headers(key: Any) -> dict[str, str]:
    token = mint_token(
        key,
        sub="padmin-1",
        tenant_role=TenantRole.TENANT_ADMIN.value,
        tenant_id=DEFAULT_TENANT_ID,
        platform_admin=True,
    )
    return {"Authorization": f"Bearer {token}"}


# ---------------------------------------------------------------------------
# The check on its own
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mount", BAD_MOUNTS, ids=BAD_MOUNT_IDS)
def test_check_refuses_mount_that_is_not_plain(mount: str) -> None:
    with pytest.raises(ValueError, match=r"extras\.vault_mount must be a plain"):
        check_target_login_mount("vault", {"vault_mount": mount})


@pytest.mark.parametrize(
    ("product", "extras"),
    [
        ("vault", {"vault_mount": "jwt"}),
        ("vault", {"vault_mount": "team-a/jwt"}),
        ("vault", {"vault_mount": " jwt-meho "}),
        ("vault", {"vault_mount": ""}),
        ("vault", {"vault_mount": None}),
        ("vault", {"vault_mount": "   "}),
        ("vault", {"vault_role": "r"}),
        ("vault", None),
        ("ssh", {"vault_mount": "../../sys"}),
    ],
    ids=[
        "plain",
        "nested",
        "spaces",
        "blank",
        "null",
        "whitespace",
        "no-mount",
        "no-extras",
        "not-vault",
    ],
)
def test_check_passes_plain_or_unused_mount(product: str, extras: Any) -> None:
    check_target_login_mount(product, extras)


def test_check_message_names_the_key_not_the_value() -> None:
    with pytest.raises(ValueError) as exc:
        check_target_login_mount("vault", {"vault_mount": "secret-like/../x"})
    assert "secret-like" not in str(exc.value)


# ---------------------------------------------------------------------------
# POST /api/v1/targets
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mount", BAD_MOUNTS, ids=BAD_MOUNT_IDS)
def test_create_refuses_mount_that_is_not_plain(client: TestClient, mount: str) -> None:
    key = make_rsa_keypair("kid-A")
    headers = _platform_admin_headers(key)
    with respx.mock as mock_router:
        mock_discovery_and_jwks(mock_router, public_jwks(key))
        response = client.post(
            "/api/v1/targets",
            json={
                "name": "vault-a",
                "product": "vault",
                "host": "vault.example",
                "extras": {"vault_role": "narrow-role", "vault_mount": mount},
            },
            headers=headers,
        )
        assert response.status_code == 422, response.text
        assert "extras.vault_mount must be a plain" in response.json()["detail"]
        listed = client.get("/api/v1/targets", headers=headers)
    assert listed.json()["items"] == []


def test_create_refuses_mount_that_is_not_text(client: TestClient) -> None:
    key = make_rsa_keypair("kid-A")
    headers = _platform_admin_headers(key)
    with respx.mock as mock_router:
        mock_discovery_and_jwks(mock_router, public_jwks(key))
        response = client.post(
            "/api/v1/targets",
            json={
                "name": "vault-a",
                "product": "vault",
                "host": "vault.example",
                "extras": {"vault_role": "narrow-role", "vault_mount": ["jwt"]},
            },
            headers=headers,
        )
        assert response.status_code == 422, response.text
        assert "extras.vault_mount must be a plain" in response.json()["detail"]
        listed = client.get("/api/v1/targets", headers=headers)
    assert listed.json()["items"] == []


@pytest.mark.parametrize("mount", ["jwt", "team-a/jwt"], ids=["plain", "nested"])
def test_create_stores_plain_mount(client: TestClient, mount: str) -> None:
    key = make_rsa_keypair("kid-A")
    extras = {"vault_role": "narrow-role", "vault_mount": mount}
    with respx.mock as mock_router:
        mock_discovery_and_jwks(mock_router, public_jwks(key))
        response = client.post(
            "/api/v1/targets",
            json={"name": "vault-b", "product": "vault", "host": "vault.example", "extras": extras},
            headers=_platform_admin_headers(key),
        )
    assert response.status_code == 201, response.text
    assert response.json()["extras"] == extras


# ---------------------------------------------------------------------------
# PATCH /api/v1/targets/{name}
# ---------------------------------------------------------------------------

_STORED = {"vault_role": "narrow-role", "vault_mount": "jwt-other"}


@pytest.mark.asyncio
@pytest.mark.parametrize("mount", BAD_MOUNTS, ids=BAD_MOUNT_IDS)
async def test_update_refuses_mount_that_is_not_plain(client: TestClient, mount: str) -> None:
    await _insert_target(name="vault-x", product="vault", host="vault.example", extras=_STORED)
    key = make_rsa_keypair("kid-A")
    headers = _platform_admin_headers(key)
    with respx.mock as mock_router:
        mock_discovery_and_jwks(mock_router, public_jwks(key))
        response = client.patch(
            "/api/v1/targets/vault-x",
            json={"extras": {**_STORED, "vault_mount": mount}},
            headers=headers,
        )
        assert response.status_code == 422, response.text
        assert "extras.vault_mount must be a plain" in response.json()["detail"]
        after = client.get("/api/v1/targets/vault-x", headers=headers)
    assert after.json()["extras"] == _STORED


@pytest.mark.asyncio
async def test_update_refuses_mount_that_is_not_text(client: TestClient) -> None:
    await _insert_target(name="vault-x", product="vault", host="vault.example", extras=_STORED)
    key = make_rsa_keypair("kid-A")
    headers = _platform_admin_headers(key)
    with respx.mock as mock_router:
        mock_discovery_and_jwks(mock_router, public_jwks(key))
        response = client.patch(
            "/api/v1/targets/vault-x",
            json={"extras": {**_STORED, "vault_mount": 7}},
            headers=headers,
        )
        assert response.status_code == 422, response.text
        assert "extras.vault_mount must be a plain" in response.json()["detail"]
        after = client.get("/api/v1/targets/vault-x", headers=headers)
    assert after.json()["extras"] == _STORED


@pytest.mark.asyncio
async def test_update_refuses_product_change_to_vault_with_bad_mount(client: TestClient) -> None:
    extras = {"vault_mount": "../../sys"}
    await _insert_target(name="other-x", product="ssh", host="vault.example", extras=extras)
    key = make_rsa_keypair("kid-A")
    headers = _platform_admin_headers(key)
    with respx.mock as mock_router:
        mock_discovery_and_jwks(mock_router, public_jwks(key))
        response = client.patch(
            "/api/v1/targets/other-x", json={"product": "vault"}, headers=headers
        )
        assert response.status_code == 422, response.text
        assert "extras.vault_mount must be a plain" in response.json()["detail"]
        after = client.get("/api/v1/targets/other-x", headers=headers)
    assert after.json()["product"] == "ssh"


@pytest.mark.asyncio
async def test_update_stores_nested_mount(client: TestClient) -> None:
    await _insert_target(name="vault-y", product="vault", host="vault.example", extras=_STORED)
    key = make_rsa_keypair("kid-A")
    with respx.mock as mock_router:
        mock_discovery_and_jwks(mock_router, public_jwks(key))
        response = client.patch(
            "/api/v1/targets/vault-y",
            json={"extras": {**_STORED, "vault_mount": "team-a/jwt"}},
            headers=_platform_admin_headers(key),
        )
    assert response.status_code == 200, response.text
    assert response.json()["extras"]["vault_mount"] == "team-a/jwt"
