# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The settings file preview runs the platform admin check for the Vault login role.

A new Vault target whose ``extras`` set ``vault_role`` needs a platform admin,
on ``POST /api/v1/targets`` and in the apply of a settings file. The preview
runs the same check: for an admin who is not a platform admin it names the
mistake with the sentence the apply uses, and the apply writes nothing.

The apply runs as a person in the web console, the only caller for whom a
file that adds or changes targets applies.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any

import pytest
import respx
from fastapi.testclient import TestClient
from sqlalchemy import select

from meho_backplane.auth.operator import TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import Target
from meho_backplane.main import app

from ._oidc_jwt_helpers import (
    DEFAULT_TENANT_ID,
    make_rsa_keypair,
    mint_token,
    mock_discovery_and_jwks,
    public_jwks,
)
from ._rest_write_helpers import settings_import_at_once
from ._targets_helpers import (
    _empty_connector_registry,  # noqa: F401
    _isolated_jwks_cache,  # noqa: F401
    _settings_env,  # noqa: F401
)
from ._vault_fakes import install_fake_vault

_TENANT = uuid.UUID(DEFAULT_TENANT_ID)

_FILE = f"""
apiVersion: meho.evoila.com/v1
kind: Settings
spec:
  tenants:
    - id: {_TENANT}
      targets:
        - name: vault-good
          product: vault
          host: vault-good.test.invalid
        - name: vault-role
          product: vault
          host: vault-role.test.invalid
          extras: {{vault_role: meho-team-a}}
"""


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    install_fake_vault(monkeypatch)
    yield TestClient(app)


def _preview_and_apply(client: TestClient, *, platform_admin: bool) -> tuple[Any, Any]:
    key = make_rsa_keypair("kid-vault-role-settings")
    token = mint_token(
        key,
        sub="admin-person",
        tenant_role=TenantRole.TENANT_ADMIN.value,
        tenant_id=str(_TENANT),
        platform_admin=platform_admin,
    )
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/yaml"}
    with respx.mock(assert_all_called=False) as mock:
        mock_discovery_and_jwks(mock, public_jwks(key))
        url = "/api/v1/settings/import"
        preview = client.post(url, params={"preview": "true"}, content=_FILE, headers=headers)
        with settings_import_at_once(app):
            applied = client.post(url, content=_FILE, headers=headers)
    return preview, applied


async def _target_names() -> set[str]:
    async with get_sessionmaker()() as session:
        return set((await session.execute(select(Target.name))).scalars())


async def test_the_preview_refuses_a_vault_login_role_from_a_tenant_admin(
    client: TestClient,
) -> None:
    preview, applied = _preview_and_apply(client, platform_admin=False)
    assert preview.status_code == 200, preview.text
    assert preview.json()["ok"] is False
    assert preview.json()["mistakes"] == [
        "`spec.tenants[0].targets[1]`: vault_login_role_requires_platform_admin."
    ]
    assert applied.status_code == 422, applied.text
    assert applied.json()["mistakes"] == preview.json()["mistakes"]
    assert await _target_names() == set()


async def test_a_platform_admin_may_set_the_vault_login_role(client: TestClient) -> None:
    preview, applied = _preview_and_apply(client, platform_admin=True)
    assert preview.status_code == 200, preview.text
    assert preview.json()["ok"] is True, preview.text
    assert applied.status_code == 200, applied.text
    assert await _target_names() == {"vault-good", "vault-role"}
