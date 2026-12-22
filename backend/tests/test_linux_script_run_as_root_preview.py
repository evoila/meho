# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The preview of ``linux.script.run_as_root`` never copies the script (#3551).

``linux.script.run_as_root`` is ``destructive``, so ``preview_operation``
always previews it, with the ``PREVIEW_TYPED_WRITES`` switch off (the
default) too. It is a credential write with its own preview builder, so the
preview comes from that builder only: the params are never copied into
``redacted_body``, a secret in the script never shows, and a caller the
policy refuses gets no preview at all. These tests check that with the
switch off and on.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock

import pytest

import meho_backplane.connectors.linux.ops_write as linux_write
from meho_backplane.auth.operator import PrincipalKind
from meho_backplane.connectors.registry import clear_registry, register_connector_v2
from meho_backplane.operations import register_typed_operation, reset_dispatcher_caches
from meho_backplane.operations._preview import _PREVIEW_BUILDERS, has_preview_builder
from meho_backplane.operations._request_preview import preview_dispatch
from meho_backplane.redaction import clear_overrides
from meho_backplane.settings import get_settings
from tests.test_operations_request_preview import (
    _FakeTarget,
    _handler_returning_ok,
    _make_operator,
    _RecordingHttpConnector,
)

_ROOT = "linux.script.run_as_root"
_TARGET_ID = uuid.UUID("35510000-0000-0000-0000-0000000000c1")
# Built at run time, so no secret-shaped literal is in the source.
_SECRET = "made-up-" + "root-run-" + uuid.UUID(int=3551).hex[-8:]


@pytest.fixture(autouse=True)
def _env_and_state(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    reset_dispatcher_caches()
    clear_registry()
    clear_overrides()
    snapshot = dict(_PREVIEW_BUILDERS)
    if not has_preview_builder(_ROOT):
        linux_write.register_linux_write_previews()
    yield
    _PREVIEW_BUILDERS.clear()
    _PREVIEW_BUILDERS.update(snapshot)
    reset_dispatcher_caches()
    clear_registry()
    clear_overrides()
    get_settings.cache_clear()


@pytest.fixture(params=["false", "true"], ids=["switch_off", "switch_on"])
def _switch(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PREVIEW_TYPED_WRITES", request.param)
    get_settings.cache_clear()


@pytest.fixture
def stub_embedding_service() -> AsyncMock:
    service = AsyncMock()
    service.encode_one.return_value = [0.1] * 384
    service.encode.return_value = [[0.1] * 384]
    service.dimension = 384
    return service


async def _register(service: AsyncMock) -> None:
    """Store the root run with its real schema and level, on a stand-in connector."""
    op = next(op for op in linux_write.WRITE_OPS if op.op_id == _ROOT)
    register_connector_v2(product="demo", version="", impl_id="", cls=_RecordingHttpConnector)
    await register_typed_operation(
        product="demo",
        version="1.x",
        impl_id="demo",
        op_id=_ROOT,
        handler=_handler_returning_ok,
        summary=op.summary,
        description=op.description,
        parameter_schema=op.parameter_schema,
        safety_level=op.safety_level,
        requires_approval=op.requires_approval,
        when_to_use=None,
        embedding_service=service,
    )


async def _preview(params: dict[str, Any], **operator: Any) -> dict[str, Any]:
    target = _FakeTarget(product="demo", version="1.x", name="linux-root-test")
    target.id = _TARGET_ID
    return await preview_dispatch(
        operator=_make_operator(**operator),
        connector_id="demo-1.x",
        op_id=_ROOT,
        target=target,
        params=params,
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("_switch")
async def test_the_preview_never_copies_the_script_or_a_secret_in_it(
    stub_embedding_service: AsyncMock,
) -> None:
    await _register(stub_embedding_service)
    script = f"mysql -p{_SECRET} -e 'select 1'\ncurl -u ops:{_SECRET} https://example.invalid/\n"

    envelope = await _preview({"script": script})

    assert envelope["status"] == "ok", envelope
    assert envelope["redacted_body"] is None
    assert envelope["preview_hash"]
    assert envelope["proposed_effect"]["preview"]["blast_radius"]["irreversibility"] == (
        "permanent"
    )
    assert _SECRET not in str(envelope)


@pytest.mark.asyncio
@pytest.mark.usefixtures("_switch")
async def test_the_preview_hash_follows_the_script(stub_embedding_service: AsyncMock) -> None:
    await _register(stub_embedding_service)

    one = await _preview({"script": "id -u\n"})
    two = await _preview({"script": "id -g\n"})

    assert one["preview_hash"] != two["preview_hash"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("_switch")
async def test_a_caller_the_policy_refuses_gets_no_preview(
    stub_embedding_service: AsyncMock,
) -> None:
    """An agent with no grant is refused before the builder reads the script."""
    await _register(stub_embedding_service)

    envelope = await _preview(
        {"script": f"echo {_SECRET}\n"},
        sub="svc-root-run",
        principal_kind=PrincipalKind.AGENT,
        client_id="agent:root-run-test",
    )

    assert envelope["status"] == "error", envelope
    assert "proposed_effect" not in envelope
    assert "redacted_body" not in envelope
    assert _SECRET not in str(envelope)


@pytest.mark.asyncio
@pytest.mark.usefixtures("_switch")
@pytest.mark.parametrize("script", [None, 7, ["echo"]])
async def test_a_bad_script_gets_no_preview(stub_embedding_service: AsyncMock, script: Any) -> None:
    await _register(stub_embedding_service)

    envelope = await _preview({"script": script})

    assert envelope["status"] != "ok" or envelope["plan_shown"] is False, envelope
    assert envelope.get("redacted_body") is None
