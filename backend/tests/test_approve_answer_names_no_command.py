# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The approve answer of a secret reveal names no command of the command line.

The command line has no command that writes a secret value. So the next
step after the approve of a request with ``reveal_secret``, and the refusal
of ``run_approved_request`` on such a request, name only ways that MEHO has.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any, cast

import pytest

from meho_backplane.operations.approved_reveal import (
    _is_a_reveal_text,
    result_waiting_for_requester,
)
from meho_backplane.settings import get_settings


@pytest.fixture(autouse=True)
def _settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _reveal_request(op_id: str) -> Any:
    return cast(Any, SimpleNamespace(id=uuid.uuid4(), op_id=op_id, reveal_secret=True))


@pytest.mark.parametrize("op_id", ["vault.kv.read", "secret.handoff.export"])
@pytest.mark.parametrize("mcp_fetch", [False, True])
def test_texts_of_an_approved_reveal_name_no_command(
    monkeypatch: pytest.MonkeyPatch, op_id: str, mcp_fetch: bool
) -> None:
    monkeypatch.setenv("MCP_REVEAL_FETCH", "true" if mcp_fetch else "false")
    get_settings.cache_clear()
    request = _reveal_request(op_id)

    step = result_waiting_for_requester(request).extras["next_step"]
    refusal = _is_a_reveal_text(request)

    for text in (step, refusal):
        assert "meho secret" not in text
        assert "meho " not in text
        assert f"`POST /api/v1/approvals/{request.id}/reveal`" in text
        assert ("the 'Show value' button in the console" in text) == (op_id == "vault.kv.read")
        assert (f"`approval_request_id: {request.id}` on MCP" in text) == mcp_fetch
