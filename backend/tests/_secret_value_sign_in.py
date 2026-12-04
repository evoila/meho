# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Test steps: the console's second sign-in, kept on a console session.

The web console shows a secret value only when the person's second
sign-in (the console's approval client) is at most 300 seconds old
(:mod:`meho_backplane.ui.routes.secret_values.sign_in`). These steps put
such a sign-in on a session row, as the sign-in callback does.
"""

from __future__ import annotations

import asyncio
import time
import types
import uuid
from typing import Any

import pytest

from meho_backplane.auth import fresh_sign_in
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.ui.auth.approval_token_store import store_approval_token
from tests._oidc_jwt_helpers import mint_token

#: The console's approval client (the default of ``UI_KEYCLOAK_APPROVE_CLIENT_ID``).
CONSOLE_APPROVAL_CLIENT = "meho-web-approve"


def second_sign_in_token(
    keypair: Any, *, sub: str, tenant_id: uuid.UUID, tenant_role: str, age_seconds: int = 0
) -> str:
    """A token of the console's second sign-in, made *age_seconds* ago."""
    return mint_token(
        keypair,
        sub=sub,
        tenant_id=str(tenant_id),
        tenant_role=tenant_role,
        extra_claims={
            "auth_time": int(time.time()) - age_seconds,
            "azp": CONSOLE_APPROVAL_CLIENT,
            "acr": "1",
            "sid": str(uuid.uuid4()),
        },
    )


def keep_second_sign_in(session_id: uuid.UUID, token: str) -> None:
    """Keep *token* on the console session *session_id*, as the sign-in callback does."""

    async def _do() -> None:
        async with get_sessionmaker()() as session, session.begin():
            assert await store_approval_token(session, session_id, token)

    asyncio.run(_do())


def time_passes_during(
    monkeypatch: pytest.MonkeyPatch, owner: Any, name: str, seconds: float
) -> dict[str, float]:
    """While ``owner.name`` runs, *seconds* pass for the sign-in check.

    Returns the shift; set ``["seconds"]`` back to ``0`` to stop it.
    """
    passed = {"seconds": 0.0}
    monkeypatch.setattr(
        fresh_sign_in,
        "time",
        types.SimpleNamespace(time=lambda: time.time() + passed["seconds"]),
    )
    run = getattr(owner, name)

    async def _slow(*args: Any, **kwargs: Any) -> Any:
        answer = await run(*args, **kwargs)
        passed["seconds"] = seconds
        return answer

    monkeypatch.setattr(owner, name, _slow)
    return passed
