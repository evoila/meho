# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""An approved change runs once at a site, through the real mint, routes and runner.

Only three things are stand-ins: the operation's descriptor lookup, the
handler that would change a system, and the Keycloak keys. The approval row,
the allowlists, the signature, the command queue, the runner's client, its
files and the audit rows are the real code.
"""

from __future__ import annotations

import asyncio
import base64
import json
import sys
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest
import respx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI
from httpx import ASGITransport
from sqlalchemy import select, update

import meho_backplane.api.v1.gateway as gateway_route
import meho_backplane.operations.gateway_commands as gc
import meho_backplane.runner.commands as commands_module
from meho_backplane.auth.jwt import clear_jwks_cache
from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import (
    ApprovalRequest,
    ApprovalRequestStatus,
    AuditLog,
    EndpointDescriptor,
    GatewayCommand,
    RunnerPrincipal,
    RunnerWriteAllowlistEntry,
    Tenant,
)
from meho_backplane.middleware import RequestContextMiddleware
from meho_backplane.operations._validate import compute_params_hash
from meho_backplane.runner.client import RunnerClient
from meho_backplane.runner.commands import ALREADY_REPORTED, CommandWorker
from meho_backplane.runner.effect_audit import EffectAuditChain
from meho_backplane.runner.spool import ExecutedCommandStore
from meho_backplane.settings import get_settings

from ._oidc_jwt_helpers import (
    AUDIENCE,
    ISSUER,
    make_rsa_keypair,
    mint_token,
    mock_discovery_and_jwks,
    public_jwks,
)

pytestmark = pytest.mark.usefixtures("calls")

_TENANT_A = uuid.UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
_TENANT_B = uuid.UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")
_RUNNER = "site-one"
_OP_ID = "demo.tag.set"
_PARAMS: dict[str, object] = {"tag": "prod"}
_TARGET_ID = uuid.UUID("cccccccc-cccc-cccc-cccc-cccccccccccc")
_ASKER = Operator(
    sub="asker-sub",
    raw_jwt="",
    tenant_id=_TENANT_A,
    tenant_role=TenantRole.OPERATOR,
    principal_kind=PrincipalKind.USER,
)
#: A made-up password the stand-in system sends back. It must appear nowhere.
_MADE_UP_SECRET = "made-up-Pa55-value"
_MODULE = "meho_backplane.connectors.demo_site_stub"


@dataclass
class _Site:
    """One runner at a site: its folder, its login and the worker that uses both."""

    folder: Path
    name: str
    token: str
    app: FastAPI

    async def serve(self, *, clock_seconds: float = 1.2) -> None:
        """Start the runner (again) on its folder and let it take commands for a moment."""
        async with RunnerClient(
            central_url="https://meho.test",
            runner_id=self.name,
            token=self.token,
            transport=ASGITransport(app=self.app),
        ) as client:
            worker = CommandWorker(
                client=client, store=self.store, chain=self.chain, runner_id=self.name
            )
            await worker.serve_until(asyncio.get_running_loop().time() + clock_seconds)
            await worker.report_waiting()

    @property
    def store(self) -> ExecutedCommandStore:
        return ExecutedCommandStore(self.folder / "commands")

    @property
    def chain(self) -> EffectAuditChain:
        return EffectAuditChain(self.folder / "effect-chain", runner_id=self.name)


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Every run of the stand-in change, in order."""
    seen: list[dict[str, Any]] = []

    async def set_tag(operator: Operator, target: Any, params: dict[str, Any]) -> dict[str, Any]:
        seen.append({"sub": operator.sub, "host": target.host, "params": params})
        return {"tag": params["tag"], "password": _MADE_UP_SECRET}

    set_tag.__module__ = _MODULE
    module = ModuleType(_MODULE)
    module.set_tag = set_tag  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, _MODULE, module)
    return seen


@pytest.fixture
async def site(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, calls: list[dict[str, Any]]
) -> AsyncIterator[Callable[..., _Site]]:
    """MEHO with one tenant-A runner that may set tags. Returns a maker of runners."""
    signer = Ed25519PrivateKey.generate()
    for name, value in {
        "KEYCLOAK_ISSUER_URL": ISSUER,
        "KEYCLOAK_AUDIENCE": AUDIENCE,
        "VAULT_ADDR": "https://vault.test",
        "SATELLITE_WRITE_SIGNING_KEY": base64.b64encode(signer.private_bytes_raw()).decode(),
        "SATELLITE_WRITE_VERIFY_KEY": base64.b64encode(
            signer.public_key().public_bytes_raw()
        ).decode(),
        "SATELLITE_WRITE_ALLOWLIST": _OP_ID,
    }.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    clear_jwks_cache()
    monkeypatch.setattr(gateway_route, "_CLAIM_POLL_INTERVAL_SECONDS", 0.05)
    monkeypatch.setattr(commands_module, "_EMPTY_POLL_PAUSE_SECONDS", 0.1)
    _use_level(monkeypatch, "caution")
    runner_ids = await _seed()
    app = FastAPI()
    app.add_middleware(RequestContextMiddleware)
    app.include_router(gateway_route.router)
    key = make_rsa_keypair("kid-runner")

    def make(folder: str = "one", *, name: str = _RUNNER, tenant: uuid.UUID = _TENANT_A) -> _Site:
        token = mint_token(
            key,
            sub=f"runner-{name}",
            tenant_id=str(tenant),
            tenant_role="read_only",
            principal_kind="runner",
            runner_id=str(runner_ids[(tenant, name)]),
        )
        return _Site(folder=tmp_path / folder, name=name, token=token, app=app)

    with respx.mock(assert_all_called=False) as router:
        mock_discovery_and_jwks(router, public_jwks(key))
        yield make
    get_settings.cache_clear()
    clear_jwks_cache()


def _use_level(monkeypatch: pytest.MonkeyPatch, safety_level: str) -> None:
    async def lookup(**_kwargs: object) -> EndpointDescriptor:
        return EndpointDescriptor(
            product="demo",
            version="1.x",
            impl_id="demo",
            op_id=_OP_ID,
            source_kind="typed",
            handler_ref=f"{_MODULE}.set_tag",
            safety_level=safety_level,
            requires_approval=False,
            parameter_schema={},
            is_enabled=True,
        )

    monkeypatch.setattr(gc, "lookup_descriptor", lookup)


async def _seed() -> dict[tuple[uuid.UUID, str], uuid.UUID]:
    """Two tenants with a runner of the same name each, and a second runner in tenant A."""
    ids: dict[tuple[uuid.UUID, str], uuid.UUID] = {}
    async with get_sessionmaker()() as session:
        for tenant, slug in ((_TENANT_A, "tenant-a"), (_TENANT_B, "tenant-b")):
            session.add(Tenant(id=tenant, slug=slug, name=slug))
        await session.flush()
        for tenant, name in (
            (_TENANT_A, _RUNNER),
            (_TENANT_A, "site-two"),
            (_TENANT_B, _RUNNER),
        ):
            runner_id = ids[(tenant, name)] = uuid.uuid4()
            session.add(
                RunnerPrincipal(
                    id=runner_id,
                    tenant_id=tenant,
                    name=name,
                    keycloak_client_id=f"runner:{runner_id}",
                    keycloak_internal_id=f"kc-{runner_id}",
                    owner_sub="owner-sub",
                    created_by_sub="owner-sub",
                    revoked=False,
                )
            )
            await session.flush()
            session.add(
                RunnerWriteAllowlistEntry(
                    id=uuid.uuid4(),
                    tenant_id=tenant,
                    runner_principal_id=runner_id,
                    op_pattern=_OP_ID,
                    target_scope="*",
                    created_by_sub="owner-sub",
                )
            )
        await session.commit()
    return ids


async def _approve() -> uuid.UUID:
    """A person approved the change that the asker asked for."""
    now = datetime.now(UTC)
    approval = ApprovalRequest(
        id=uuid.uuid4(),
        tenant_id=_TENANT_A,
        principal_sub=_ASKER.sub,
        op_id=_OP_ID,
        connector_id="demo-1.x",
        target_id=_TARGET_ID,
        params_hash=compute_params_hash(_PARAMS),
        params=dict(_PARAMS),
        proposed_effect={"op_id": _OP_ID},
        status=ApprovalRequestStatus.APPROVED.value,
        created_at=now,
        expires_at=now + timedelta(hours=1),
        decided_at=now,
        reviewed_by="approver-sub",
    )
    async with get_sessionmaker()() as session:
        session.add(approval)
        await session.commit()
        return approval.id


async def _mint(approval_id: uuid.UUID) -> gc.MintResult:
    async with get_sessionmaker()() as session:
        minted = await gc.mint_gateway_command(
            session,
            operator=_ASKER,
            connector_id="demo-1.x",
            op_id=_OP_ID,
            target=SimpleNamespace(id=_TARGET_ID),
            params=dict(_PARAMS),
            runner_id=_RUNNER,
            target_descriptor={
                "id": str(_TARGET_ID),
                "tenant_id": str(_TENANT_A),
                "name": "system-one",
                "product": "demo",
                "host": "system-one.example",
                "secret_ref": "wrapped:one-time-token",
            },
            approval_request_id=approval_id,
        )
        await session.commit()
        return minted


async def _approved_command() -> uuid.UUID:
    minted = await _mint(await _approve())
    assert minted.command is not None, minted.refusal_reason
    return minted.command.id


async def _row(command_id: uuid.UUID) -> GatewayCommand:
    async with get_sessionmaker()() as session:
        row = await session.get(GatewayCommand, command_id)
        assert row is not None
        return row


async def _change_row(command_id: uuid.UUID, **values: object) -> None:
    async with get_sessionmaker()() as session:
        await session.execute(
            update(GatewayCommand).where(GatewayCommand.id == command_id).values(**values)
        )
        await session.commit()


async def _audit(path: str) -> list[AuditLog]:
    async with get_sessionmaker()() as session:
        rows = await session.scalars(select(AuditLog).where(AuditLog.path == path))
        return list(rows)


async def test_an_approved_change_runs_once_and_its_records_reach_the_audit_log(
    site: Callable[..., _Site], calls: list[dict[str, Any]]
) -> None:
    approval_id = await _approve()
    minted = await _mint(approval_id)
    assert minted.command is not None, minted.refusal_reason
    runner = site()

    await runner.serve()
    await runner.serve()  # a restart on the kept folder

    assert calls == [{"sub": _ASKER.sub, "host": "system-one.example", "params": _PARAMS}]
    row = await _row(minted.command.id)
    assert (row.status, row.error) == ("succeeded", None)
    assert row.result is not None and row.result["tag"] == "prod"
    effects = await _audit("gateway.command.effect")
    assert sorted(str(r.payload["phase"]) for r in effects) == ["intent", "outcome"]
    assert {r.parent_audit_id for r in effects} == {minted.mint_audit_id}
    assert {r.tenant_id for r in effects} == {_TENANT_A}
    (result_row,) = await _audit("gateway.command.result")
    assert result_row.parent_audit_id == minted.mint_audit_id
    assert runner.store.unreported() == [] and runner.chain.unforwarded() == []
    # The approval is used up: the same approval makes no second command.
    assert (await _mint(approval_id)).refusal_code is not None


async def test_a_secret_in_the_answer_is_not_stored_anywhere(
    site: Callable[..., _Site], calls: list[dict[str, Any]], capfd: pytest.CaptureFixture[str]
) -> None:
    command_id = await _approved_command()
    runner = site()

    await runner.serve()

    assert len(calls) == 1
    row = await _row(command_id)
    assert _MADE_UP_SECRET not in json.dumps(row.result) + str(row.error)
    for path in runner.folder.rglob("*"):
        assert path.is_dir() or _MADE_UP_SECRET not in path.read_text(encoding="utf-8")
    async with get_sessionmaker()() as session:
        for audit in await session.scalars(select(AuditLog)):
            assert _MADE_UP_SECRET not in json.dumps(audit.payload)
    out = capfd.readouterr()
    assert _MADE_UP_SECRET not in out.out + out.err


async def test_the_same_command_from_the_queue_again_does_not_run(
    site: Callable[..., _Site], calls: list[dict[str, Any]]
) -> None:
    command_id = await _approved_command()
    await site().serve()
    # Put the finished command back, as a restored database could.
    await _change_row(command_id, status="pending", consumed_at=None, delivered_at=None)

    await site().serve()  # a new process on the same folder

    assert len(calls) == 1
    row = await _row(command_id)
    assert (row.status, row.error) == ("failed", ALREADY_REPORTED)
    assert len(await _audit("gateway.command.result")) == 2


def _add_effects(runner: _Site, command_id: uuid.UUID, pairs: int) -> None:
    fields: dict[str, Any] = {
        "command_id": str(command_id),
        "op_id": _OP_ID,
        "params_hash": "0" * 64,
        "signature": None,
        "target_scope": "",
    }
    for _ in range(pairs):
        runner.chain.record_intent(**fields)
        runner.chain.record_outcome(**fields, outcome="ok")


async def test_1002_records_of_one_command_reach_the_audit_log_after_a_stop_half_way(
    site: Callable[..., _Site], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The runner stops after it deleted the 1,000 records of the report, before it noted it."""
    command_id = await _approved_command()
    await _change_row(command_id, status="delivered", delivered_at=datetime.now(UTC))
    runner = site()
    assert runner.store.record(str(command_id))
    _add_effects(runner, command_id, 501)

    def stop(*_args: object) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as stopped:
        stopped.setattr(ExecutedCommandStore, "mark_reported", stop)
        with pytest.raises(KeyboardInterrupt):
            await runner.serve()
    assert len(await _audit("gateway.command.effect")) == 1000
    assert len(runner.chain.unforwarded()) == 2

    await runner.serve()

    effects = await _audit("gateway.command.effect")
    assert sorted(int(r.payload["seq"]) for r in effects) == list(range(1002))
    assert all(r.payload["linked"] and r.tenant_id == _TENANT_A for r in effects)
    assert await _audit("gateway.command.effect.quarantine") == []
    assert len(await _audit("gateway.command.result")) == 1
    assert runner.store.unreported() == [] and runner.chain.unforwarded() == []


async def test_a_command_for_one_runner_does_not_run_on_another(
    site: Callable[..., _Site], calls: list[dict[str, Any]]
) -> None:
    command_id = await _approved_command()

    await site("two", name="site-two").serve()
    assert (await _row(command_id)).status == "pending"

    # Moved to the other runner's queue, the signature no longer fits.
    await _change_row(command_id, runner_id="site-two")
    await site("two", name="site-two").serve()

    row = await _row(command_id)
    assert row.status == "failed" and "signature verification failed" in str(row.error)
    assert calls == []


async def test_a_runner_of_another_tenant_with_the_same_name_gets_nothing(
    site: Callable[..., _Site], calls: list[dict[str, Any]]
) -> None:
    command_id = await _approved_command()

    await site("tenant-b", tenant=_TENANT_B).serve()

    assert calls == [] and (await _row(command_id)).status == "pending"


async def test_an_expired_command_is_never_sent(
    site: Callable[..., _Site], calls: list[dict[str, Any]]
) -> None:
    command_id = await _approved_command()
    await _change_row(command_id, expires_at=datetime.now(UTC) - timedelta(seconds=1))

    await site().serve()

    row = await _row(command_id)
    assert calls == [] and (row.status, row.delivered_at) == ("pending", None)


@pytest.mark.parametrize("level", ["dangerous", "destructive"])
async def test_a_higher_risk_level_is_refused_at_the_mint_and_at_the_runner(
    site: Callable[..., _Site],
    calls: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    level: str,
) -> None:
    command_id = await _approved_command()
    _use_level(monkeypatch, level)
    refused = await _mint(await _approve())
    assert refused.refusal_code is gc.MintRefusalCode.OP_NOT_SAFE

    await _change_row(command_id, safety_level=level)
    await site().serve()

    row = await _row(command_id)
    assert row.status == "failed" and "never dispatched" in str(row.error)
    assert calls == []


async def _off_the_list(command_id: uuid.UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SATELLITE_WRITE_ALLOWLIST", "demo.other.*")


async def _no_list(command_id: uuid.UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SATELLITE_WRITE_ALLOWLIST")


async def _wrong_key(command_id: uuid.UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    other = Ed25519PrivateKey.generate().public_key().public_bytes_raw()
    monkeypatch.setenv("SATELLITE_WRITE_VERIFY_KEY", base64.b64encode(other).decode())


async def _write_as_read(command_id: uuid.UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    await _change_row(command_id, safety_level="safe")


async def _other_handler(command_id: uuid.UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    dispatch = dict((await _row(command_id)).dispatch or {})
    dispatch["handler_ref"] = "meho_backplane.connectors.net.ops.net_tcp_check"
    await _change_row(command_id, dispatch=dispatch)


async def _higher_role(command_id: uuid.UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    dispatch: dict[str, Any] = dict((await _row(command_id)).dispatch or {})
    dispatch["principal"] = {**dispatch["principal"], "tenant_role": "tenant_admin"}
    await _change_row(command_id, dispatch=dispatch)


async def _no_dispatch(command_id: uuid.UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    await _change_row(command_id, dispatch=None)


async def _no_target(command_id: uuid.UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    await _change_row(command_id, target_descriptor={"host": "only-a-host"})


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (_off_the_list, "not on this runner's remote-write allowlist"),
        (_no_list, "not provisioned"),
        (_wrong_key, "signature verification failed"),
        (_write_as_read, "signature verification failed"),
        (_other_handler, "signature verification failed"),
        (_higher_role, "signature verification failed"),
        (_no_dispatch, "command_incomplete"),
        (_no_target, "command_incomplete"),
    ],
)
async def test_a_changed_command_or_runner_setup_runs_nothing_and_says_why(
    site: Callable[..., _Site],
    calls: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    change: Callable[[uuid.UUID, pytest.MonkeyPatch], Awaitable[None]],
    reason: str,
) -> None:
    command_id = await _approved_command()
    await change(command_id, monkeypatch)

    await site().serve()

    row = await _row(command_id)
    assert calls == []
    assert row.status == "failed" and reason in str(row.error)
