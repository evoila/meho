# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The hourly topology refresh with a target's background login (#7447).

Each test runs the real scheduler step, the real refresh and the real Vault
credential reader, on a fake Vault client and a fake connector:

* the refresh reads only the background path, with the check runner's token
  and Vault role, and its audit row says so;
* there is no fallback to ``secret_ref``: a missing setting, a missing token
  or an equal path skips the target with one plain warning;
* a kept login is never shared with a person's refresh, in both directions;
* a second tenant's path is refused before Vault is asked.
"""

from __future__ import annotations

import secrets
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any, ClassVar
from unittest.mock import AsyncMock, Mock, patch

import pytest
from prometheus_client import REGISTRY
from sqlalchemy import select

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.connectors._shared.vault_creds import load_vault_secret_data
from meho_backplane.connectors.base import Connector
from meho_backplane.connectors.registry import clear_registry, register_connector_v2
from meho_backplane.connectors.schemas import NodeHint, TopologyHints
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AuditLog, GraphNode, Target, Tenant
from meho_backplane.operations._handler_resolve import reset_connector_instance_cache
from meho_backplane.settings import get_settings
from meho_backplane.topology.refresh import refresh_target_topology
from meho_backplane.topology.scheduler import _refresh_one_target, _SchedulerState

from ._vault_fakes import install_fake_client

_LOG = "meho_backplane.topology.scheduler._log"
_MINT = "meho_backplane.topology.scheduler.check_runner_jwt"
_RUNNER_TOKEN = f"runner-{secrets.token_hex(8)}"
_SECRET_VALUE = f"made-up-{secrets.token_hex(8)}"


@pytest.fixture(autouse=True)
def _environment(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name, value in {
        "KEYCLOAK_ISSUER_URL": "https://keycloak.test/realms/meho",
        "KEYCLOAK_AUDIENCE": "meho-backplane",
        "VAULT_ADDR": "https://vault.test",
        "VAULT_OIDC_ROLE": "meho-mcp",
        "VAULT_CHECK_RUNNER_ROLE": "meho-check-runner",
        "CHECK_RUNNER_CLIENT_ID": "check-runner",
        "CHECK_RUNNER_CLIENT_SECRET": secrets.token_hex(8),
    }.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    clear_registry()
    reset_connector_instance_cache()
    _KeepsLogin.used = []
    _KeepsLogin.closed = 0
    _KeepsLogin.close_error = None
    register_connector_v2(product="faketopo", version="", impl_id="", cls=_KeepsLogin)
    yield
    clear_registry()
    reset_connector_instance_cache()
    get_settings.cache_clear()


class _KeepsLogin(Connector):
    """Keeps its login per target only, as some connector packages do."""

    product = "faketopo"
    #: ``(login used, target's field map)`` of each discovery.
    used: ClassVar[list[tuple[str, Any]]] = []
    closed: ClassVar[int] = 0
    close_error: ClassVar[Exception | None] = None

    def __init__(self) -> None:
        self._logins: dict[uuid.UUID, str] = {}

    async def fingerprint(self, target: Any) -> Any:
        raise NotImplementedError

    async def probe(self, target: Any) -> Any:
        raise NotImplementedError

    async def execute(self, target: Any, op_id: str, params: dict[str, Any]) -> Any:
        raise NotImplementedError

    async def discover_topology(self, target: Any, *, operator: Operator) -> TopologyHints:
        if target.id not in self._logins:
            await load_vault_secret_data(target, operator)
            self._logins[target.id] = target.secret_ref
        type(self).used.append((self._logins[target.id], target.secret_field_map))
        return TopologyHints(
            discovered_at=datetime.now(UTC), nodes=(NodeHint(kind="vm", name="vm-a"),)
        )

    async def aclose(self) -> None:
        type(self).closed += 1
        if self.close_error is not None:
            raise self.close_error


async def _seed(slug: str = "tenant-a", **changes: Any) -> Target:
    tenant_id = uuid.uuid4()
    values: dict[str, Any] = {
        "id": uuid.uuid4(),
        "tenant_id": tenant_id,
        "name": "vc-01",
        "aliases": [],
        "product": "faketopo",
        "host": "vc-01.example.test",
        "secret_ref": f"tenants/{tenant_id}/main",
        "secret_field_map": {"username": "login"},
        "background_secret_ref": f"tenants/{tenant_id}/background",
        **changes,
    }
    target = Target(**values)
    async with get_sessionmaker()() as session:
        session.add(Tenant(id=tenant_id, slug=slug, name=slug))
        session.add(target)
        await session.commit()
        await session.refresh(target)
    return target


def _vault(monkeypatch: pytest.MonkeyPatch, **options: Any) -> Any:
    return install_fake_client(monkeypatch, secret={"password": _SECRET_VALUE}, **options)


def _paths_read(vault: Any) -> list[str]:
    return [call["path"] for call in vault.secrets.kv.v2.read_calls]


def _person(tenant_id: uuid.UUID) -> Operator:
    return Operator(
        sub="person-1",
        name=None,
        email=None,
        raw_jwt="person-token",
        tenant_id=tenant_id,
        tenant_role=TenantRole.OPERATOR,
    )


async def _run_timer(target: Target, *, token: str = _RUNNER_TOKEN) -> Mock:
    """Run the scheduler step for *target* once; return its log."""
    with patch(_MINT, new=AsyncMock(return_value=token)), patch(_LOG) as log:
        await _refresh_one_target(target, _SchedulerState())
    return log


async def _audit_rows() -> list[AuditLog]:
    async with get_sessionmaker()() as session:
        return list(await session.scalars(select(AuditLog).order_by(AuditLog.occurred_at)))


def _count(outcome: str) -> float:
    return REGISTRY.get_sample_value("topology_refresh_total", {"outcome": outcome}) or 0.0


async def test_the_timer_uses_only_the_background_login(monkeypatch: pytest.MonkeyPatch) -> None:
    vault = _vault(monkeypatch)
    target = await _seed()
    before = _count("ok")

    log = await _run_timer(target)

    log.warning.assert_not_called()
    log.exception.assert_not_called()
    assert _count("ok") == before + 1
    assert _paths_read(vault) == [target.background_secret_ref]
    [login] = vault.auth.jwt.login_calls
    assert (login["role"], login["jwt"]) == ("meho-check-runner", _RUNNER_TOKEN)
    assert _KeepsLogin.used == [(target.background_secret_ref, None)]

    [row] = await _audit_rows()
    assert (row.operator_sub, row.tenant_id, row.target_id) == (
        "system:topology-scheduler",
        target.tenant_id,
        target.id,
    )
    assert row.payload["login"] == "background"
    stored_text = f"{row.payload} {row.raw_payload}"
    for hidden in (_SECRET_VALUE, _RUNNER_TOKEN, target.background_secret_ref):
        assert str(hidden) not in stored_text

    async with get_sessionmaker()() as session:
        stored = await session.get_one(Target, target.id)
        assert stored.secret_ref == target.secret_ref
        assert stored.secret_field_map == {"username": "login"}
        [node] = await session.scalars(select(GraphNode))
        assert (node.tenant_id, node.name) == (target.tenant_id, "vm-a")


async def test_no_background_login_is_skipped_as_before(monkeypatch: pytest.MonkeyPatch) -> None:
    vault = _vault(monkeypatch)
    target = await _seed(background_secret_ref=None)

    log = await _run_timer(target)

    assert _paths_read(vault) == []
    log.warning.assert_called_once()
    assert "'meho topology refresh <target>'" in log.warning.call_args.kwargs["reason"]


@pytest.mark.parametrize(
    ("change", "token", "named"),
    [
        ({"CHECK_RUNNER_CLIENT_ID": ""}, _RUNNER_TOKEN, "CHECK_RUNNER_CLIENT_ID"),
        ({"CHECK_RUNNER_CLIENT_SECRET": ""}, _RUNNER_TOKEN, "CHECK_RUNNER_CLIENT_SECRET"),
        ({"VAULT_CHECK_RUNNER_ROLE": ""}, _RUNNER_TOKEN, "VAULT_CHECK_RUNNER_ROLE"),
        ({"VAULT_CHECK_RUNNER_ROLE": "meho-mcp"}, _RUNNER_TOKEN, "VAULT_CHECK_RUNNER_ROLE"),
        ({}, "", "check_runner_token_failed"),
    ],
    ids=["no-client-id", "no-client-secret", "no-own-role", "shared-role", "no-token"],
)
async def test_a_missing_service_login_skips_without_fallback(
    monkeypatch: pytest.MonkeyPatch, change: dict[str, str], token: str, named: str
) -> None:
    for name, value in change.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    vault = _vault(monkeypatch)
    target = await _seed()
    before = _count("skipped_no_credentials")

    log = await _run_timer(target, token=token)

    assert (vault.auth.jwt.login_calls, _paths_read(vault)) == ([], [])
    assert (_KeepsLogin.used, await _audit_rows()) == ([], [])
    log.exception.assert_not_called()
    log.warning.assert_called_once()
    assert named in log.warning.call_args.kwargs["detail"]
    assert _count("skipped_no_credentials") == before + 1


async def test_an_equal_path_in_the_row_is_skipped(monkeypatch: pytest.MonkeyPatch) -> None:
    """A row changed outside MEHO: the main login is still never read."""
    vault = _vault(monkeypatch)
    target = await _seed()
    target.background_secret_ref = f"vault:{target.secret_ref}"

    log = await _run_timer(target)

    assert _paths_read(vault) == []
    log.warning.assert_called_once()
    assert "same stored secret" in log.warning.call_args.kwargs["detail"]


async def test_a_path_of_another_tenant_is_never_read(monkeypatch: pytest.MonkeyPatch) -> None:
    vault = _vault(monkeypatch)
    other = await _seed("tenant-b")
    target = await _seed(background_secret_ref=other.background_secret_ref)

    log = await _run_timer(target)

    assert _paths_read(vault) == []
    assert (_KeepsLogin.used, await _audit_rows()) == ([], [])
    log.exception.assert_called_once()


async def test_a_refused_read_is_an_error_and_not_a_missing_person(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The run has a token, so a store fault must not read as "log in and refresh"."""
    vault = _vault(monkeypatch, read_exc=RuntimeError("store down"))
    target = await _seed()
    before = _count("error")

    log = await _run_timer(target)

    assert _paths_read(vault) == [target.background_secret_ref]
    log.warning.assert_not_called()
    log.exception.assert_called_once()
    assert _count("error") == before + 1
    assert await _audit_rows() == []


async def test_a_kept_login_is_never_shared(monkeypatch: pytest.MonkeyPatch) -> None:
    """The connector keeps its login per target only, so sharing its instance would mix them."""
    _vault(monkeypatch)
    target = await _seed()
    person = _person(target.tenant_id)

    await _run_timer(target)
    await refresh_target_topology(target, person)
    await _run_timer(target)
    await refresh_target_topology(target, person)

    main, background = target.secret_ref, target.background_secret_ref
    assert [login for login, _map in _KeepsLogin.used] == [background, main, background, main]
    assert _KeepsLogin.closed == 2  # Only the two instances of the timer.
    logins = [row.payload["login"] for row in await _audit_rows()]
    assert logins == ["background", "caller", "background", "caller"]


@pytest.mark.parametrize("read_fails", [False, True])
async def test_the_own_connector_is_always_closed(
    monkeypatch: pytest.MonkeyPatch, read_fails: bool
) -> None:
    _vault(monkeypatch, read_exc=RuntimeError("store down") if read_fails else None)
    _KeepsLogin.close_error = RuntimeError("close failed")
    target = await _seed()

    log = await _run_timer(target)

    assert _KeepsLogin.closed == 1
    assert log.exception.called is read_fails
    assert len(await _audit_rows()) == (0 if read_fails else 1)
