# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A read-only MCP profile refuses an operation that declares a change.

A call counts as a change when its operation declares an ``effect`` other
than ``read``, or when the stored fields say so (an HTTP method other than
``GET`` or ``HEAD``, or a typed operation that is not ``safe``). A declared
read never lowers that answer.

Each test signs a real person token and sends ``call_operation`` and
``preview_operation`` through the real MCP door of a session with a
read-only profile. The call is refused with the profile's words; the
request preview keeps its envelope, and its ``policy_verdict`` and
``policy_reason`` are the call's answer.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock

import pytest
import respx
from fastapi.testclient import TestClient

from meho_backplane.auth.jwt import clear_jwks_cache
from meho_backplane.connectors.base import Connector
from meho_backplane.connectors.registry import register_connector_v2
from meho_backplane.connectors.schemas import FingerprintResult, OperationResult, ProbeResult
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import EndpointDescriptor, Tenant
from meho_backplane.db.models import Target as TargetORM
from meho_backplane.main import app as main_app
from meho_backplane.operations import register_typed_operation
from meho_backplane.settings import get_settings

from ._oidc_jwt_helpers import (
    AUDIENCE,
    DEFAULT_TENANT_ID,
    ISSUER,
    make_rsa_keypair,
    mint_token,
    public_jwks,
)
from ._oidc_jwt_helpers import mock_discovery_and_jwks as _mock_jwks

_BACKPLANE_URL = "https://meho.test"
_CONNECTOR = "roprofile-1.x"
_TARGET = "roprofile-target"
_PROFILE_REFUSAL = "your 'watch' profile is read-only; this operation changes something"

#: The operations a typed handler ran.
_RAN: list[str] = []

#: The made-up signing key of every token of this file.
_KEY = make_rsa_keypair("kid-read-only-profile")


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", ISSUER)
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", AUDIENCE)
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    monkeypatch.setenv("BACKPLANE_URL", _BACKPLANE_URL)
    monkeypatch.setenv("MCP_RESOURCE_URI", "")
    monkeypatch.setenv("MCP_PROFILE_CONNECTOR_LISTS", "true")
    # A configured profile is read-only unless it says otherwise.
    profiles = {"watch": {"tools": "operate", "connectors": ["roprofile"]}}
    monkeypatch.setenv("MCP_CONNECTOR_PROFILES", json.dumps(profiles))
    get_settings.cache_clear()
    clear_jwks_cache()
    _RAN.clear()
    yield
    clear_jwks_cache()
    get_settings.cache_clear()


class _RoProfileConnector(Connector):
    product = "roprofile"
    version = "1.x"
    impl_id = "roprofile"
    accepts_ingested_operations = True

    async def fingerprint(self, target: Any, operator: Any = None) -> FingerprintResult:
        raise NotImplementedError

    async def probe(self, target: Any) -> ProbeResult:
        raise NotImplementedError

    async def execute(self, target: Any, op_id: str, params: dict[str, Any]) -> OperationResult:
        raise NotImplementedError


async def _record(target: Any, params: dict[str, Any]) -> dict[str, Any]:
    _RAN.append(str(params.get("op")))
    return {"done": True}


def _facts(effect: str | None) -> dict[str, Any]:
    """The nine declared facts with *effect*; ``None`` declares none of them."""
    if effect is None:
        return {}
    return {
        "effect": effect,
        "credential": "none",
        "caller_address": False,
        "deletes": False,
        "cannot_be_undone": False,
        "runs_caller_code": False,
        "turns_off_safeguard": False,
        "interrupts_service": False,
        "changes_rights": False,
    }


async def _store_typed(op_id: str, *, effect: str, level: str) -> None:
    embedding = AsyncMock()
    embedding.encode_one.return_value = [0.1] * 384
    embedding.encode.return_value = [[0.1] * 384]
    embedding.dimension = 384
    await register_typed_operation(
        product="roprofile",
        version="1.x",
        impl_id="roprofile",
        op_id=op_id,
        handler=_record,
        summary="Made-up operation.",
        description="Made-up operation.",
        parameter_schema={"type": "object"},
        safety_level=level,
        requires_approval=False,
        when_to_use=None,
        embedding_service=embedding,
        **_facts(effect),
    )


async def _store_imported(op_id: str, *, method: str, effect: str | None) -> None:
    now = datetime.now(UTC)
    async with get_sessionmaker()() as session:
        session.add(
            EndpointDescriptor(
                id=uuid.uuid4(),
                tenant_id=None,
                product="roprofile",
                version="1.x",
                impl_id="roprofile",
                op_id=op_id,
                source_kind="ingested",
                method=method,
                path="/made-up",
                handler_ref=None,
                summary=f"{op_id} summary.",
                description=f"{op_id} description.",
                tags=[],
                parameter_schema={"type": "object"},
                response_schema=None,
                llm_instructions=None,
                is_enabled=True,
                embedding=[0.1] * 384,
                custom_description=None,
                custom_notes=None,
                safety_level="safe",
                requires_approval=False,
                created_at=now,
                updated_at=now,
                **_facts(effect),
            )
        )
        await session.commit()


async def _store_tenant_and_target() -> None:
    tenant_id = uuid.UUID(DEFAULT_TENANT_ID)
    async with get_sessionmaker()() as session:
        if await session.get(Tenant, tenant_id) is None:
            session.add(
                Tenant(
                    id=tenant_id, slug="ro-profile", name="ro-profile", created_at=datetime.now(UTC)
                )
            )
        session.add(
            TargetORM(
                id=uuid.uuid4(),
                tenant_id=tenant_id,
                name=_TARGET,
                product="roprofile",
                host="roprofile.invalid",
                port=443,
                aliases=[],
                extras={},
            )
        )
        await session.commit()


def _tool(tool: str, op_id: str, *, target: str | None) -> dict[str, Any]:
    """Send *tool* for *op_id* through the MCP door of a ``watch`` session; return its answer."""
    signed_login = mint_token(_KEY, sub="person-watch", audience=f"{_BACKPLANE_URL}/mcp")
    arguments = {"connector_id": _CONNECTOR, "op_id": op_id, "params": {"op": op_id}}
    if target is not None:
        arguments["target"] = target
    with respx.mock(assert_all_called=False) as router:
        _mock_jwks(router, public_jwks(_KEY))
        response = TestClient(main_app).post(
            "/mcp?profile=watch",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": tool, "arguments": arguments},
            },
            headers={"Authorization": f"Bearer {signed_login}"},
        )
    assert response.status_code == 200, response.text
    answer: dict[str, Any] = json.loads(response.json()["result"]["content"][0]["text"])
    return answer


def _refused_by_the_profile(answer: dict[str, Any]) -> bool:
    """The call's answer: refused with the profile's words."""
    return _PROFILE_REFUSAL in str(answer.get("error") or "")


def _preview_says_refused_by_the_profile(answer: dict[str, Any]) -> bool:
    """The preview's verdict: ``deny``, with the profile's words as its reason."""
    return answer.get("policy_verdict") == "deny" and _PROFILE_REFUSAL in str(
        answer.get("policy_reason") or ""
    )


@pytest.fixture
async def stored() -> None:
    register_connector_v2(
        product="roprofile", version="1.x", impl_id="roprofile", cls=_RoProfileConnector
    )
    await _store_tenant_and_target()
    await _store_typed("roprofile.thing.change", effect="change", level="safe")
    await _store_typed("roprofile.thing.read", effect="read", level="safe")
    await _store_typed("roprofile.thing.read_caution", effect="read", level="caution")
    await _store_imported("roprofile.thing.get_change", method="GET", effect="change")
    await _store_imported("roprofile.thing.post", method="POST", effect=None)
    await _store_imported("roprofile.thing.get", method="GET", effect=None)


#: Each case: the operation, whether it names the target, and whether the profile refuses it.
_CASES = [
    ("roprofile.thing.change", False, True),
    ("roprofile.thing.get_change", True, True),
    ("roprofile.thing.read", False, False),
    ("roprofile.thing.post", True, True),
    ("roprofile.thing.get", True, False),
    ("roprofile.thing.read_caution", False, True),
]


@pytest.mark.usefixtures("stored")
@pytest.mark.parametrize(("op_id", "names_target", "refused"), _CASES)
async def test_the_call_and_its_preview_give_the_same_answer(
    op_id: str, names_target: bool, refused: bool
) -> None:
    target = _TARGET if names_target else None

    preview = _tool("preview_operation", op_id, target=target)
    call = _tool("call_operation", op_id, target=target)

    assert _refused_by_the_profile(call) is refused, call
    assert _preview_says_refused_by_the_profile(preview) is refused, preview
    if refused:
        assert call["status"] == "denied", call
        assert op_id not in _RAN


@pytest.mark.usefixtures("stored")
async def test_a_declared_change_at_safe_runs_nothing_in_a_read_only_profile() -> None:
    call = _tool("call_operation", "roprofile.thing.change", target=None)

    assert call["status"] == "denied", call
    assert _RAN == []


@pytest.mark.usefixtures("stored")
async def test_a_declared_read_at_safe_runs_in_a_read_only_profile() -> None:
    call = _tool("call_operation", "roprofile.thing.read", target=None)

    assert call["status"] == "ok", call
    assert _RAN == ["roprofile.thing.read"]
