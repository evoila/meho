# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Only a platform admin rejects a waiting import of the install's policy.

A platform admin asks for an install import with a token. A reject by a
tenant admin who is not a platform admin, by an Operator or by a Reader is
refused, in the web console and over REST: the request still waits, and no
decision row is written. A platform admin's reject then decides it. The
sender may still withdraw the own request.
"""

from __future__ import annotations

import uuid
from typing import Any
from unittest.mock import AsyncMock

import pytest
import respx
from fastapi.testclient import TestClient

from meho_backplane.auth.operator import TenantRole
from meho_backplane.connectors.policy.apply import INSTALL_APPROVE_NEEDS_PLATFORM_ADMIN

from . import _install_limits_helpers as h
from ._install_limits_helpers import (
    client_fixture,  # noqa: F401
    embedding_fixture,  # noqa: F401
    switch_on_fixture,  # noqa: F401
)
from ._oidc_jwt_helpers import make_rsa_keypair, mint_token, mock_discovery_and_jwks, public_jwks
from ._targets_helpers import (
    _empty_connector_registry,  # noqa: F401
    _isolated_jwks_cache,  # noqa: F401
    _settings_env,  # noqa: F401
)

_OTHER_TENANT = "00000000-0000-4000-8000-000000001911"


async def _ask(client: TestClient, key: Any) -> uuid.UUID:
    """A platform admin asks for an install import with a token; the request waits."""
    asked = h.post(client, "import", h.token(key, sub="platform-a"), h.FILE_L, scope="install")
    assert asked.status_code == 202, asked.text
    return uuid.UUID(asked.json()["approval_request_id"])


async def _still_waits(request_id: uuid.UUID) -> None:
    (pending,) = await h.pending_requests()
    assert (pending.id, pending.reviewed_by, pending.decided_at) == (request_id, None, None)
    assert await h.audit_rows("APPROVAL", "approval.decision") == []


def _rest_reject(client: TestClient, request_id: uuid.UUID, bearer: str) -> Any:
    return client.post(
        f"/api/v1/approvals/{request_id}/reject",
        json={"reason": "not now"},
        headers={"Authorization": f"Bearer {bearer}"},
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("switch_on")
async def test_only_a_platform_admin_click_rejects_a_waiting_install_import(
    client: TestClient, embedding: AsyncMock
) -> None:
    await h.setup_ops(embedding)
    key = make_rsa_keypair("kid-install-reject-console")
    with respx.mock as r:
        mock_discovery_and_jwks(r, public_jwks(key))
        request_id = await _ask(client, key)
        path = f"/ui/approvals/{request_id}/reject"

        tenant_admin = await h.console_approve(
            client, key, request_id, sub="tenant-b", platform_admin=False, action="reject"
        )
        assert INSTALL_APPROVE_NEEDS_PLATFORM_ADMIN.replace("'", "&#39;") in tenant_admin.text
        await h.assert_refused_click(path, "tenant-b", "RightsChangeApprovalError")
        operator = await h.console_approve(
            client,
            key,
            request_id,
            sub="operator-c",
            platform_admin=False,
            action="reject",
            tenant_role=TenantRole.OPERATOR,
        )
        assert operator.status_code == 200, operator.text
        await h.assert_refused_click(path, "operator-c", "RightsChangeApprovalError")
        # A Reader decides nothing: the console refuses the click with 403.
        reader = await h.console_approve(
            client,
            key,
            request_id,
            sub="reader-d",
            platform_admin=False,
            action="reject",
            tenant_role=TenantRole.READ_ONLY,
        )
        assert reader.status_code == 403, reader.text
        (row,) = [row for row in await h.audit_rows("POST", path) if row.operator_sub == "reader-d"]
        assert row.status_code == 403
        await _still_waits(request_id)

        rejected = await h.console_approve(
            client, key, request_id, sub="platform-b", action="reject"
        )
    assert rejected.status_code == 200, rejected.text
    assert await h.pending_requests() == []
    (decision,) = await h.audit_rows("APPROVAL", "approval.decision")
    assert decision.operator_sub == "platform-b"
    assert decision.payload["decision"] == "rejected"
    assert await h.audit_rows("DISPATCH", "policy.apply") == []
    assert await h.stored_install() is None


@pytest.mark.asyncio
@pytest.mark.usefixtures("switch_on")
async def test_a_rest_reject_by_anyone_else_is_refused_and_the_sender_still_withdraws(
    client: TestClient, embedding: AsyncMock
) -> None:
    await h.setup_ops(embedding)
    key = make_rsa_keypair("kid-install-reject-rest")
    with respx.mock as r:
        mock_discovery_and_jwks(r, public_jwks(key))
        request_id = await _ask(client, key)

        for sub, role in (
            ("tenant-b", TenantRole.TENANT_ADMIN),
            ("operator-c", TenantRole.OPERATOR),
            ("reader-d", TenantRole.READ_ONLY),
        ):
            bearer = h.token(key, sub=sub, platform_admin=False, tenant_role=role.value)
            refused = _rest_reject(client, request_id, bearer)
            assert refused.status_code == 403, (sub, refused.text)
        other_tenant = mint_token(
            key,
            sub="admin-of-another-tenant",
            tenant_id=_OTHER_TENANT,
            tenant_role=TenantRole.TENANT_ADMIN.value,
        )
        assert _rest_reject(client, request_id, other_tenant).status_code == 404
        await _still_waits(request_id)

        withdrawn = client.post(
            f"/api/v1/approvals/{request_id}/withdraw",
            json={"reason": "asked by mistake"},
            headers={"Authorization": f"Bearer {h.token(key, sub='platform-a')}"},
        )
    assert withdrawn.status_code == 200, withdrawn.text
    assert withdrawn.json()["status"] == "withdrawn"
    assert await h.pending_requests() == []
    assert await h.stored_install() is None
