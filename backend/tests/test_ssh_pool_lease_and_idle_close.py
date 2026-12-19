# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The SSH pool closes idle connections of every caller, never a held one.

Before, a connection idle past ``_POOL_TTL_S`` closed only when the same
caller came back, which may be never, and a connect lock stayed for every
caller ever seen. Now each new login closes the idle connections of every
caller, and a connect lock lives only while a call holds it or waits for
it.

A command holds its connection for as long as it runs
(``_lease_connection``): ``_run_command`` and the sudo runners. A held
connection is never idle, so a long command (an upgrade, a snapshot) is
not cut off by another caller's login, and the same caller's next command
reuses it.

Runs the real :class:`LinuxSshConnector`. The SSH login, the Vault read
and the adapter's clock are replaced, so no test waits.
"""

from __future__ import annotations

import asyncio
import types
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any
from unittest.mock import patch

import pytest

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.auth.vault import VaultRoleDeniedError
from meho_backplane.connectors.adapters import ssh as ssh_adapter
from meho_backplane.connectors.linux._sudo import run_remote_bash_with_sudo
from meho_backplane.connectors.linux.connector import LinuxSshConnector
from tests._ssh_fakes import FakeSshProcess

_TENANT_A = uuid.UUID("aaaaaaaa-1111-1111-1111-111111111111")
_TENANT_B = uuid.UUID("bbbbbbbb-1111-1111-1111-111111111111")
_TARGET_ID = uuid.UUID("22222222-2222-2222-2222-222222222222")
_T0 = datetime(2026, 1, 1, tzinfo=UTC)
_T1 = datetime(2026, 1, 2, tzinfo=UTC)
_SECRET = {"username": "svc", "password": "-".join(("made", "up")), "known_hosts_insecure": True}
_LATER = ssh_adapter._POOL_TTL_S + 1


@dataclass(frozen=True)
class _Target:
    name: str = "linux-host"
    host: str = "host.example.invalid"
    port: int | None = 22
    secret_ref: str | None = "tenants/test/linux-host"
    auth_model: str | None = "shared_service_account"
    extras: dict[str, Any] = field(default_factory=dict)
    id: uuid.UUID = _TARGET_ID
    tenant_id: uuid.UUID = _TENANT_A
    connection_changed_at: datetime = _T0


def _person(sub: str, tenant_id: uuid.UUID = _TENANT_A) -> Operator:
    return Operator(
        sub=sub,
        name=None,
        email=None,
        raw_jwt=f"{sub}.test.jwt",
        tenant_id=tenant_id,
        tenant_role=TenantRole.OPERATOR,
    )


class _HeldStream:
    """Standard output that gives nothing until the test lets the command end."""

    def __init__(self, done: asyncio.Event) -> None:
        self._done = done
        self._sent = False

    async def read(self, n: int = -1) -> bytes:
        await self._done.wait()
        if self._sent:
            return b""
        self._sent = True
        return b"ok\n"


class _Login:
    """Stands in for one open ``asyncssh.SSHClientConnection``.

    While ``hold`` is set, each command runs until the event is set.
    """

    def __init__(self, sub: str) -> None:
        self.sub = sub
        self.closed = False
        self.hold: asyncio.Event | None = None
        self.commands = 0

    def is_closed(self) -> bool:
        return self.closed

    def close(self) -> None:
        self.closed = True

    async def wait_closed(self) -> None:
        return None

    def create_process(self, cmd: str, **_kwargs: Any) -> FakeSshProcess:
        self.commands += 1
        process = FakeSshProcess(command=cmd, stdout="ok\n")
        if self.hold is not None:
            process.stdout = _HeldStream(self.hold)  # type: ignore[assignment]
        return process


class _Harness:
    def __init__(self) -> None:
        self.refused: set[str] = set()
        self.logins: list[_Login] = []
        self.now = 1000.0

    async def read_secret(self, target: Any, operator: Operator, **_kwargs: Any) -> dict[str, Any]:
        if operator.sub in self.refused:
            raise VaultRoleDeniedError(f"read refused for {operator.sub}")
        return dict(_SECRET)

    async def connect(self, *_args: Any, **kwargs: Any) -> _Login:
        login = _Login(kwargs["username"])
        self.logins.append(login)
        return login


@pytest.fixture
def harness(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Harness]:
    h = _Harness()
    monkeypatch.setattr(ssh_adapter, "time", types.SimpleNamespace(monotonic=lambda: h.now))
    with (
        patch("meho_backplane.connectors.adapters.ssh.load_vault_secret_data", h.read_secret),
        patch("asyncssh.connect", h.connect),
    ):
        yield h


async def _run(conn: LinuxSshConnector, target: _Target, operator: Operator) -> Any:
    return await conn._run_command(target, "true", operator=operator)  # type: ignore[arg-type]


async def _started(task: asyncio.Task[Any], login: _Login, commands: int) -> None:
    """Wait until *login* runs its *commands*-th command."""
    for _ in range(100):
        if login.commands >= commands:
            return
        assert not task.done()
        await asyncio.sleep(0)
    raise AssertionError("the command did not start")


@pytest.mark.asyncio
async def test_idle_connection_of_another_caller_closes_at_the_next_login(
    harness: _Harness,
) -> None:
    conn = LinuxSshConnector()
    await _run(conn, _Target(), _person("alice"))
    alice_login = harness.logins[0]

    harness.now += _LATER
    await _run(conn, _Target(), _person("bob"))

    assert alice_login.closed
    assert [key[4] for key in conn._connections] == ["bob"]
    assert conn._read_as.keys() == conn._connections.keys()


@pytest.mark.asyncio
async def test_connection_used_within_the_idle_time_stays_open(harness: _Harness) -> None:
    conn = LinuxSshConnector()
    await _run(conn, _Target(), _person("alice"))
    harness.now += _LATER - 2
    await _run(conn, _Target(), _person("bob"))

    assert not harness.logins[0].closed
    assert len(conn._connections) == 2


@pytest.mark.asyncio
async def test_long_command_is_not_closed_by_another_callers_login(harness: _Harness) -> None:
    conn = LinuxSshConnector()
    await _run(conn, _Target(), _person("alice"))
    alice_login = harness.logins[0]
    alice_login.hold = asyncio.Event()
    command = asyncio.create_task(_run(conn, _Target(), _person("alice")))
    await _started(command, alice_login, 2)

    harness.now += 10 * _LATER
    await _run(conn, _Target(), _person("bob"))
    assert not alice_login.closed

    alice_login.hold.set()
    assert (await command).exit_status == 0
    assert conn._in_use == {}
    # The idle time starts again when the command ends.
    await _run(conn, _Target(), _person("carol"))
    assert not alice_login.closed
    harness.now += _LATER
    await _run(conn, _Target(), _person("dave"))
    assert alice_login.closed


@pytest.mark.asyncio
async def test_same_caller_reuses_a_connection_its_long_command_holds(harness: _Harness) -> None:
    conn = LinuxSshConnector()
    await _run(conn, _Target(), _person("alice"))
    alice_login = harness.logins[0]
    alice_login.hold = asyncio.Event()
    first = asyncio.create_task(_run(conn, _Target(), _person("alice")))
    await _started(first, alice_login, 2)

    harness.now += 10 * _LATER
    second = asyncio.create_task(_run(conn, _Target(), _person("alice")))
    await _started(second, alice_login, 3)
    assert len(harness.logins) == 1
    assert not alice_login.closed
    assert conn._in_use == {alice_login: 2}

    alice_login.hold.set()
    await asyncio.gather(first, second)
    assert conn._in_use == {}
    assert not alice_login.closed


@pytest.mark.asyncio
async def test_sudo_command_holds_its_connection(harness: _Harness) -> None:
    conn = LinuxSshConnector()
    await _run(conn, _Target(), _person("alice"))
    alice_login = harness.logins[0]
    alice_login.hold = asyncio.Event()
    upgrade = asyncio.create_task(
        run_remote_bash_with_sudo(
            conn,
            _Target(),
            "apt-get -y upgrade\n",
            operator=_person("alice"),
            sudo_password="-".join(("made", "up", "sudo")),
        )
    )
    await _started(upgrade, alice_login, 2)

    harness.now += 10 * _LATER
    await _run(conn, _Target(), _person("bob"))
    assert not alice_login.closed

    alice_login.hold.set()
    assert (await upgrade).exit_status == 0
    assert conn._in_use == {}


@pytest.mark.asyncio
async def test_stopped_command_lets_go_of_its_connection(harness: _Harness) -> None:
    conn = LinuxSshConnector()
    await _run(conn, _Target(), _person("alice"))
    alice_login = harness.logins[0]
    alice_login.hold = asyncio.Event()
    command = asyncio.create_task(_run(conn, _Target(), _person("alice")))
    await _started(command, alice_login, 2)

    command.cancel()
    with pytest.raises(asyncio.CancelledError):
        await command
    assert conn._in_use == {}
    harness.now += _LATER
    await _run(conn, _Target(), _person("bob"))
    assert alice_login.closed


@pytest.mark.asyncio
async def test_target_change_closes_a_held_old_connection_when_its_command_ends(
    harness: _Harness,
) -> None:
    conn = LinuxSshConnector()
    old_target = _Target()
    await _run(conn, old_target, _person("alice"))
    old_login = harness.logins[0]
    old_login.hold = asyncio.Event()
    command = asyncio.create_task(_run(conn, old_target, _person("alice")))
    await _started(command, old_login, 2)

    await _run(conn, replace(old_target, connection_changed_at=_T1), _person("bob"))
    assert not old_login.closed
    assert conn._close_when_free == {old_login}

    old_login.hold.set()
    await command
    assert old_login.closed
    assert conn._close_when_free == set()


@pytest.mark.asyncio
async def test_target_change_closes_an_unheld_old_connection_at_once(harness: _Harness) -> None:
    conn = LinuxSshConnector()
    await _run(conn, _Target(), _person("alice"))
    await _run(conn, _Target(connection_changed_at=_T1), _person("bob"))
    assert harness.logins[0].closed
    assert conn._close_when_free == set()


@pytest.mark.asyncio
async def test_connect_locks_do_not_grow_with_callers(harness: _Harness) -> None:
    conn = LinuxSshConnector()
    for n in range(20):
        await _run(conn, _Target(), _person(f"caller-{n}"))
    assert conn._connect_locks == {}
    assert conn._lock_users == {}


@pytest.mark.asyncio
async def test_two_first_calls_of_one_caller_log_in_once(harness: _Harness) -> None:
    conn = LinuxSshConnector()
    await asyncio.gather(*(_run(conn, _Target(), _person("alice")) for _ in range(3)))
    assert len(harness.logins) == 1
    assert conn._connect_locks == {}
    assert conn._lock_users == {}
    assert conn._in_use == {}


@pytest.mark.asyncio
async def test_refused_login_drops_its_connect_lock(harness: _Harness) -> None:
    conn = LinuxSshConnector()
    harness.refused.add("mallory")
    with pytest.raises(VaultRoleDeniedError):
        await _run(conn, _Target(), _person("mallory"))
    assert conn._connect_locks == {}
    assert conn._lock_users == {}
    assert conn._connections == {}
    assert harness.logins == []


@pytest.mark.asyncio
async def test_login_in_a_second_tenant_closes_only_idle_connections(harness: _Harness) -> None:
    """A login in tenant B closes tenant A's idle login, keeps its held one, and uses neither."""
    conn = LinuxSshConnector()
    other_target = _Target(id=uuid.UUID("33333333-3333-3333-3333-333333333333"))
    await _run(conn, _Target(), _person("alice"))
    await _run(conn, other_target, _person("alice"))
    idle_login, held_login = harness.logins
    held_login.hold = asyncio.Event()
    command = asyncio.create_task(_run(conn, other_target, _person("alice")))
    await _started(command, held_login, 2)

    harness.now += _LATER
    # Same target id and caller name, other tenant.
    await _run(conn, _Target(tenant_id=_TENANT_B), _person("alice", _TENANT_B))

    assert idle_login.closed
    assert not held_login.closed
    tenant_b_login = harness.logins[2]
    assert tenant_b_login not in (idle_login, held_login)
    assert {key[0] for key in conn._connections} == {str(_TENANT_A), str(_TENANT_B)}
    held_login.hold.set()
    await command


@pytest.mark.asyncio
async def test_aclose_closes_held_old_connections_too(harness: _Harness) -> None:
    conn = LinuxSshConnector()
    await _run(conn, _Target(), _person("alice"))
    old_login = harness.logins[0]
    old_login.hold = asyncio.Event()
    command = asyncio.create_task(_run(conn, _Target(), _person("alice")))
    await _started(command, old_login, 2)
    await _run(conn, _Target(connection_changed_at=_T1), _person("bob"))

    await conn.aclose()

    assert all(login.closed for login in harness.logins)
    assert conn._connections == {}
    assert conn._close_when_free == set()
    old_login.hold.set()
    await command
