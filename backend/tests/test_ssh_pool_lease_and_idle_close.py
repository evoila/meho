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
from unittest.mock import MagicMock, patch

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
_T2 = datetime(2026, 1, 3, tzinfo=UTC)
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

    While ``hold`` is set, each command runs until the event is set. While
    ``close_wait`` is set, closing waits until the event is set.
    ``close_error`` makes ``close`` or ``wait_closed`` (per ``fail_in``) raise.
    """

    def __init__(self, sub: str) -> None:
        self.sub = sub
        self.closed = False
        self.hold: asyncio.Event | None = None
        self.close_wait: asyncio.Event | None = None
        self.close_error: Exception | None = None
        self.fail_in = "wait_closed"
        self.commands = 0

    def is_closed(self) -> bool:
        return self.closed

    def close(self) -> None:
        if self.close_error is not None and self.fail_in == "close":
            raise self.close_error
        self.closed = True

    async def wait_closed(self) -> None:
        if self.close_wait is not None:
            await self.close_wait.wait()
        if self.close_error is not None and self.fail_in == "wait_closed":
            raise self.close_error

    def create_process(self, cmd: str, **_kwargs: Any) -> FakeSshProcess:
        assert not self.closed, "a command ran on a closed connection"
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


_CLOSE_SECRET = "-".join(("made", "up", "close", "secret"))


def _break_close(login: _Login, fail_in: str) -> None:
    login.close_error = OSError(f"close failed for {_CLOSE_SECRET}")
    login.fail_in = fail_in


def _close_warnings(log: MagicMock) -> list[Any]:
    return [c for c in log.warning.call_args_list if c.args == ("ssh_connection_close_failed",)]


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_in", ["close", "wait_closed"])
async def test_failed_close_in_the_idle_sweep_does_not_stop_the_others(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, fail_in: str
) -> None:
    log = MagicMock()
    monkeypatch.setattr(ssh_adapter, "logger", log)
    conn = LinuxSshConnector()
    await _run(conn, _Target(), _person("alice"))
    await _run(conn, _Target(), _person("bob"))
    broken, other = harness.logins
    _break_close(broken, fail_in)

    harness.now += _LATER
    # A second tenant's login runs the sweep and still logs in.
    result = await _run(conn, _Target(tenant_id=_TENANT_B), _person("carol", _TENANT_B))

    assert result.exit_status == 0
    assert other.closed
    assert [key[0] for key in conn._connections] == [str(_TENANT_B)]
    warnings = _close_warnings(log)
    assert [c.kwargs for c in warnings] == [{"error": "OSError"}]
    assert _CLOSE_SECRET not in repr(log.mock_calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_in", ["close", "wait_closed"])
async def test_failed_close_in_aclose_does_not_stop_the_others(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, fail_in: str
) -> None:
    log = MagicMock()
    monkeypatch.setattr(ssh_adapter, "logger", log)
    conn = LinuxSshConnector()
    await _run(conn, _Target(), _person("alice"))
    await _run(conn, _Target(tenant_id=_TENANT_B), _person("alice", _TENANT_B))
    broken, other = harness.logins
    _break_close(broken, fail_in)

    await conn.aclose()

    assert other.closed
    assert conn._connections == {}
    assert [c.kwargs for c in _close_warnings(log)] == [{"error": "OSError"}]
    assert _CLOSE_SECRET not in repr(log.mock_calls)
    # The pool still works afterwards.
    result = await _run(conn, _Target(tenant_id=_TENANT_B), _person("bob", _TENANT_B))
    assert result.exit_status == 0


@pytest.mark.asyncio
async def test_failed_close_in_a_target_drop_does_not_stop_the_others(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ssh_adapter, "logger", MagicMock())
    conn = LinuxSshConnector()
    await _run(conn, _Target(), _person("alice"))
    await _run(conn, _Target(), _person("bob"))
    broken, other = harness.logins
    _break_close(broken, "wait_closed")

    await conn.invalidate_credentials(_Target())  # type: ignore[arg-type]

    assert other.closed
    assert conn._connections == {}


@pytest.mark.asyncio
async def test_login_is_never_handed_out_closed_when_the_target_changes_during_its_login(
    harness: _Harness,
) -> None:
    """A newer target update while a login closes the older ones wins; that login is dropped.

    Before, the login went into the pool before the older connections
    closed. The newer call's own sweep then closed it, and the first call
    ran its command on a closed connection.
    """
    conn = LinuxSshConnector()
    await _run(conn, _Target(), _person("alice"))
    oldest = harness.logins[0]
    oldest.close_wait = asyncio.Event()

    # Bob logs in with newer values; closing alice's login waits.
    bob_call = asyncio.create_task(_run(conn, _Target(connection_changed_at=_T1), _person("bob")))

    # The login checks the address in a worker thread, so wait for the state.
    async def _closing_oldest() -> None:
        while not oldest.closed:
            await asyncio.sleep(0.001)

    await asyncio.wait_for(_closing_oldest(), timeout=5)
    bob_login = harness.logins[1]

    # Meanwhile the target changes again and carol runs a long command.
    carol_target = _Target(connection_changed_at=_T2)
    await _run(conn, carol_target, _person("carol"))
    carol_login = harness.logins[2]
    carol_login.hold = asyncio.Event()
    carol_call = asyncio.create_task(_run(conn, carol_target, _person("carol")))
    await _started(carol_call, carol_login, 2)

    oldest.close_wait.set()
    with pytest.raises(ssh_adapter.SshTargetChangedError):
        await bob_call

    assert bob_login.closed
    assert bob_login.commands == 0
    assert not carol_login.closed
    assert conn._in_use == {carol_login: 1}
    assert [key[4] for key in conn._connections] == ["carol"]
    carol_login.hold.set()
    assert (await carol_call).exit_status == 0
    assert not carol_login.closed


@pytest.mark.asyncio
async def test_target_drop_keeps_a_held_connection_open_until_its_command_ends(
    harness: _Harness,
) -> None:
    """A drop closes an idle login at once and a held one when its command ends.

    Before, the drop closed every connection of the target at once and cut
    off a command that was still running.
    """
    conn = LinuxSshConnector()
    await _run(conn, _Target(), _person("alice"))
    await _run(conn, _Target(), _person("bob"))
    # Same target id and caller name, other tenant: not dropped.
    await _run(conn, _Target(tenant_id=_TENANT_B), _person("alice", _TENANT_B))
    held_login, idle_login, tenant_b_login = harness.logins
    held_login.hold = asyncio.Event()
    command = asyncio.create_task(_run(conn, _Target(), _person("alice")))
    await _started(command, held_login, 2)

    await conn.invalidate_credentials(_Target())  # type: ignore[arg-type]

    assert idle_login.closed
    assert not held_login.closed
    assert conn._close_when_free == {held_login}
    assert [key[0] for key in conn._connections] == [str(_TENANT_B)]
    assert not tenant_b_login.closed

    held_login.hold.set()
    assert (await command).exit_status == 0
    assert held_login.closed
    assert conn._close_when_free == set()
    assert conn._closing == set()
    assert conn._in_use == {}


async def _closing_first(login: _Login) -> None:
    """Wait until closing *login* has started; it then waits for ``close_wait``."""
    for _ in range(1000):
        if login.closed:
            return
        await asyncio.sleep(0.001)
    raise AssertionError("closing did not start")


@pytest.mark.asyncio
async def test_stopped_idle_sweep_leaves_the_rest_for_aclose(harness: _Harness) -> None:
    """A login stopped while its sweep closes the first idle login leaks none of the others."""
    conn = LinuxSshConnector()
    for sub in ("alice", "bob", "carol"):
        await _run(conn, _Target(), _person(sub))
    first, second, third = harness.logins
    first.close_wait = asyncio.Event()

    harness.now += _LATER
    sweep = asyncio.create_task(
        _run(conn, _Target(tenant_id=_TENANT_B), _person("dave", _TENANT_B))
    )
    await _closing_first(first)
    sweep.cancel()
    with pytest.raises(asyncio.CancelledError):
        await sweep

    assert conn._connections == {}
    assert not second.closed and not third.closed
    assert conn._closing == {second, third}

    await conn.aclose()

    assert second.closed and third.closed
    assert conn._closing == set()


@pytest.mark.asyncio
async def test_stopped_target_drop_leaves_the_rest_for_aclose(harness: _Harness) -> None:
    conn = LinuxSshConnector()
    for sub in ("alice", "bob", "carol"):
        await _run(conn, _Target(), _person(sub))
    first, second, third = harness.logins
    first.close_wait = asyncio.Event()

    drop = asyncio.create_task(conn.invalidate_credentials(_Target()))  # type: ignore[arg-type]
    await _closing_first(first)
    drop.cancel()
    with pytest.raises(asyncio.CancelledError):
        await drop

    assert conn._closing == {second, third}
    await conn.aclose()
    assert all(login.closed for login in harness.logins)
    assert conn._closing == set()


@pytest.mark.asyncio
async def test_finished_sweep_leaves_nothing_to_close(harness: _Harness) -> None:
    conn = LinuxSshConnector()
    await _run(conn, _Target(), _person("alice"))
    harness.now += _LATER
    await _run(conn, _Target(), _person("bob"))
    assert harness.logins[0].closed
    assert conn._closing == set()
