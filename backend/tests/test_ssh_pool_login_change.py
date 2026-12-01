# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""After a target's connection settings change, every SSH call signs in with the new values.

Runs the real SSH pool and the real dispatcher against stand-in SSH servers
in this process. Each server listens on its own loopback address or port and
has a label. It accepts made-up logins and tells each command the login and
the label of the server its connection signed in to, so every test reads
the login and the host from the server's side. Each server also records when
a connection closes. Only the secret store read is replaced: it returns the
made-up secret of a secret reference, applies the target's secret field map,
and records who read which reference.

A call can hold the target as it was before a change: the dispatcher read
the row, then the change ran, then the call opens its SSH connection. The
tests hold such a call at a gate inside the operation, run the change the
way the target update route does (:func:`forget_target_in_connectors`), and
then let the held call go on.

Each test runs once per kind of change: the secret reference, the host, the
port and the secret field map. A kind of change is a list of three states of
the target's values, and the server answer each state gives.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

import asyncssh
import pytest
from sqlalchemy import select

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.auth.secret_read_as import record_caller_secret_read
from meho_backplane.connectors._shared import dial_guard as dial_guard_module
from meho_backplane.connectors.adapters.ssh import _POOL_TTL_S, SshConnector, SshTargetChangedError
from meho_backplane.connectors.registry import register_connector_v2
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AuditLog
from meho_backplane.operations import dispatch, register_typed_operation, reset_dispatcher_caches
from meho_backplane.operations import dispatcher as dispatcher_module
from meho_backplane.operations._handler_resolve import (
    forget_target_in_connectors,
    get_or_create_connector_instance,
)

from ._oidc_jwt_helpers import DEFAULT_TENANT_ID
from ._targets_helpers import _empty_connector_registry, _settings_env  # noqa: F401

_TENANT = uuid.UUID(DEFAULT_TENANT_ID)
_T0 = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)
_REF_A = f"tenants/{DEFAULT_TENANT_ID}/ssh-login-a"
_REF_B = f"tenants/{DEFAULT_TENANT_ID}/ssh-login-b"
_REF_C = f"tenants/{DEFAULT_TENANT_ID}/ssh-login-c"
#: Made-up logins the stand-in servers accept: user -> password.
_PASSWORDS = {"login-a": "made-up-a", "login-b": "made-up-b", "login-c": "made-up-c"}
#: Made-up secrets by secret reference. The secret of reference A holds two
#: more logins under other field names, for the field map change.
_SECRETS: dict[str, dict[str, str]] = {
    _REF_A: {
        "username": "login-a",
        "password": "made-up-a",
        "second_user": "login-b",
        "second_password": "made-up-b",
        "third_user": "login-c",
        "third_password": "made-up-c",
    },
    _REF_B: {"username": "login-b", "password": "made-up-b"},
    _REF_C: {"username": "login-c", "password": "made-up-c"},
}
_SECOND_LOGIN_MAP = {"username": "second_user", "password": "second_password"}
_THIRD_LOGIN_MAP = {"username": "third_user", "password": "third_password"}
_PRODUCT = "sshloginchange"
_OP_ID = "sshloginchange.whoami"
_SERVER_KEY = asyncssh.generate_private_key("ssh-ed25519")
#: Label -> loopback address of each stand-in server. ``port2`` and ``port3``
#: listen on the address of ``one`` with other ports; ``host2`` and ``host3``
#: listen on other addresses with the port of ``one``.
_SERVER_HOSTS = {
    "one": "127.0.0.1",
    "port2": "127.0.0.1",
    "port3": "127.0.0.1",
    "host2": "127.0.0.2",
    "host3": "127.0.0.3",
}


@dataclass(frozen=True)
class _Target:
    secret_ref: str
    host: str
    port: int
    connection_changed_at: datetime = _T0
    updated_at: datetime = _T0
    secret_field_map: dict[str, str] = field(default_factory=dict)
    name: str = "ssh-login-change"
    auth_model: str | None = "shared_service_account"
    product: str = _PRODUCT
    version: str | None = None
    fingerprint: Any = None
    preferred_impl_id: str | None = None
    extras: dict[str, Any] = field(default_factory=dict)
    id: uuid.UUID = field(default_factory=uuid.uuid4)
    tenant_id: uuid.UUID = _TENANT


def _person(sub: str) -> Operator:
    return Operator(
        sub=sub,
        name=None,
        email=None,
        raw_jwt=f"{sub}.test.jwt",
        tenant_id=_TENANT,
        tenant_role=TenantRole.OPERATOR,
    )


@dataclass
class _Harness:
    #: Label -> port of each stand-in server.
    ports: dict[str, int]
    #: ``login@label`` for each sign-in a server accepted, in order.
    signins: list[str]
    #: ``login@label`` for each connection a server saw close, in order.
    closes: list[str]
    #: ``(caller sub, secret reference)`` for each secret read.
    reads: list[tuple[str, str]]
    #: Gates the operation waits at, by name (``params["gate"]``).
    gates: dict[str, asyncio.Event] = field(default_factory=dict)
    #: Set when a call has reached its gate, by name.
    at_gate: dict[str, asyncio.Event] = field(default_factory=dict)
    #: When set, the secret read waits for it (the change while logging in).
    read_gate: asyncio.Event | None = None
    read_started: asyncio.Event = field(default_factory=asyncio.Event)

    def target(self) -> _Target:
        return _Target(secret_ref=_REF_A, host=_SERVER_HOSTS["one"], port=self.ports["one"])

    def gate(self, name: str) -> None:
        self.gates[name] = asyncio.Event()
        self.at_gate[name] = asyncio.Event()


@dataclass(frozen=True)
class _Change:
    """One kind of change: three states of the target and the answer of each."""

    name: str
    #: Returns the target in state 0, 1 or 2 (the values only, not the time).
    state: Callable[[_Harness, _Target, int], _Target]
    #: The ``login@label`` the server answers in state 0, 1 and 2.
    answers: tuple[str, str, str]


def _secret_ref_state(h: _Harness, t: _Target, i: int) -> _Target:
    del h
    return replace(t, secret_ref=(_REF_A, _REF_B, _REF_C)[i])


def _host_state(h: _Harness, t: _Target, i: int) -> _Target:
    del h
    return replace(t, host=_SERVER_HOSTS[("one", "host2", "host3")[i]])


def _port_state(h: _Harness, t: _Target, i: int) -> _Target:
    return replace(t, port=h.ports[("one", "port2", "port3")[i]])


def _field_map_state(h: _Harness, t: _Target, i: int) -> _Target:
    del h
    return replace(t, secret_field_map=({}, _SECOND_LOGIN_MAP, _THIRD_LOGIN_MAP)[i])


_CHANGES = [
    _Change("secret_ref", _secret_ref_state, ("login-a@one", "login-b@one", "login-c@one")),
    _Change("host", _host_state, ("login-a@one", "login-a@host2", "login-a@host3")),
    _Change("port", _port_state, ("login-a@one", "login-a@port2", "login-a@port3")),
    _Change("field_map", _field_map_state, ("login-a@one", "login-b@one", "login-c@one")),
]


@pytest.fixture(params=_CHANGES, ids=[c.name for c in _CHANGES])
def change(request: pytest.FixtureRequest) -> _Change:
    result: _Change = request.param
    return result


def _changed(h: _Harness, change: _Change, target: _Target, state: int, minutes: int) -> _Target:
    """*target* after a person set the values of *state* on it, *minutes* after the start."""
    at = _T0 + timedelta(minutes=minutes)
    return replace(change.state(h, target, state), connection_changed_at=at, updated_at=at)


class _Server(asyncssh.SSHServer):
    """Accepts the made-up logins, records each sign-in and each close."""

    def __init__(self, label: str, h: _Harness) -> None:
        self.label = label
        self.h = h
        self.user: str | None = None

    def begin_auth(self, username: str) -> bool:
        return True

    def password_auth_supported(self) -> bool:
        return True

    def validate_password(self, username: str, password: str) -> bool:
        ok = _PASSWORDS.get(username) == password
        if ok:
            self.user = username
            self.h.signins.append(f"{username}@{self.label}")
        return ok

    def connection_lost(self, exc: Exception | None) -> None:
        if self.user is not None:
            self.h.closes.append(f"{self.user}@{self.label}")


class _LoginChangeSsh(SshConnector):
    product = _PRODUCT
    version = "1.x"
    impl_id = _PRODUCT
    fingerprint = probe = execute = None  # type: ignore[assignment]


#: The running harness; the operation handler must be a module-level function.
_HARNESS: list[_Harness] = []


async def _whoami_handler(
    operator: Operator, target: Any, params: dict[str, Any]
) -> dict[str, Any]:
    h = _HARNESS[0]
    name = params.get("gate")
    if name:
        h.at_gate[name].set()
        await h.gates[name].wait()
    done = await _connector()._run_command(target, "whoami", operator=operator)
    return {"login": done.stdout}


def _connector() -> _LoginChangeSsh:
    connector = get_or_create_connector_instance(_LoginChangeSsh)
    assert isinstance(connector, _LoginChangeSsh)
    return connector


@pytest.fixture(autouse=True)
def _clean_caches() -> Iterator[None]:
    reset_dispatcher_caches()
    yield
    reset_dispatcher_caches()


async def _start_servers(h: _Harness) -> list[asyncssh.SSHAcceptor]:
    servers: list[asyncssh.SSHAcceptor] = []
    # ``one`` takes a free port first; ``host2`` and ``host3`` use the same port.
    for label in ("one", "port2", "port3", "host2", "host3"):

        def _factory(label: str = label) -> _Server:
            return _Server(label, h)

        def _whoami(process: Any, label: str = label) -> None:
            process.stdout.write(f"{process.get_extra_info('username')}@{label}")
            process.exit(0)

        port = h.ports["one"] if label.startswith("host") else 0
        server = await asyncssh.create_server(
            _factory,
            _SERVER_HOSTS[label],
            port,
            server_host_keys=[_SERVER_KEY],
            process_factory=_whoami,
        )
        h.ports[label] = server.sockets[0].getsockname()[1]
        servers.append(server)
    return servers


@pytest.fixture
async def harness() -> AsyncIterator[_Harness]:
    h = _Harness(ports={}, signins=[], closes=[], reads=[])
    servers = await _start_servers(h)

    async def _resolve(self: SshConnector, target: Any, operator: Any = None) -> dict[str, Any]:
        del self
        h.read_started.set()
        if h.read_gate is not None:
            await h.read_gate.wait()
        h.reads.append((operator.sub, target.secret_ref))
        data = dict(_SECRETS[target.secret_ref])
        for wanted, source in target.secret_field_map.items():
            data[wanted] = data[source]
        record_caller_secret_read(operator)
        return {**data, "known_hosts_insecure": True}

    embedding = AsyncMock()
    embedding.encode_one.return_value = [0.1] * 384
    embedding.encode.return_value = [[0.1] * 384]
    embedding.dimension = 384
    register_connector_v2(product=_PRODUCT, version="", impl_id="", cls=_LoginChangeSsh)
    await register_typed_operation(
        product=_PRODUCT,
        version="1.x",
        impl_id=_PRODUCT,
        op_id=_OP_ID,
        handler=_whoami_handler,
        summary="Say which login the SSH connection uses.",
        description="Test op that runs one command over the pooled SSH connection.",
        parameter_schema={"type": "object"},
        when_to_use=None,
        embedding_service=embedding,
        safety_level="safe",
    )
    _HARNESS.append(h)
    with patch.object(SshConnector, "_resolve_secret", _resolve):
        yield h
    _HARNESS.clear()
    await _connector().aclose()
    for server in servers:
        server.close()
        await server.wait_closed()


async def _call(target: _Target, operator: Operator, gate: str | None = None) -> Any:
    return await dispatch(
        operator=operator,
        connector_id=f"{_PRODUCT}-1.x",
        op_id=_OP_ID,
        target=target,
        params={"gate": gate} if gate else {},
    )


async def _login(target: _Target, operator: Operator) -> str:
    result = await _call(target, operator)
    assert result.status == "ok", result
    return str(result.result["login"])


async def _held_call(
    h: _Harness, target: _Target, operator: Operator, name: str
) -> asyncio.Task[Any]:
    """Start a call that has read *target* and waits at gate *name*."""
    h.gate(name)
    task = asyncio.create_task(_call(target, operator, gate=name))
    await asyncio.wait_for(h.at_gate[name].wait(), timeout=5)
    return task


async def _audit_row(result: Any) -> AuditLog:
    async with get_sessionmaker()() as session:
        row: AuditLog = (
            await session.execute(select(AuditLog).where(AuditLog.id == result.audit_id))
        ).scalar_one()
    return row


def _pool_keys_of(target: _Target, operator: Operator) -> list[Any]:
    """The pool keys of *target* and *operator*, whatever change time they hold."""
    prefix = (str(target.tenant_id), str(target.id))
    return [
        key
        for key in _connector()._connections
        if key[:2] == prefix and key[3:5] == ("operator", operator.sub)
    ]


async def _wait_for_close(h: _Harness, answer: str) -> None:
    async def _seen() -> None:
        while answer not in h.closes:
            await asyncio.sleep(0.01)

    await asyncio.wait_for(_seen(), timeout=5)


# T1
@pytest.mark.asyncio
async def test_held_call_of_one_caller_does_not_give_the_old_values_to_later_calls(
    harness: _Harness, change: _Change
) -> None:
    alice = _person("alice")
    old = harness.target()
    old_answer, new_answer, _ = change.answers
    held = await _held_call(harness, old, alice, "held")

    new = _changed(harness, change, old, 1, minutes=5)
    await forget_target_in_connectors(new)
    harness.gates["held"].set()
    held_result = await held
    assert held_result.status == "ok", held_result
    assert held_result.result["login"] == old_answer

    assert await _login(new, alice) == new_answer
    assert await _login(new, alice) == new_answer
    assert harness.signins == [old_answer, new_answer]


# T2
@pytest.mark.asyncio
async def test_held_calls_of_two_callers_do_not_give_the_old_values_to_later_calls(
    harness: _Harness, change: _Change
) -> None:
    alice, bob = _person("alice"), _person("bob")
    old = harness.target()
    old_answer, new_answer, _ = change.answers
    held_alice = await _held_call(harness, old, alice, "alice")
    held_bob = await _held_call(harness, old, bob, "bob")

    new = _changed(harness, change, old, 1, minutes=5)
    await forget_target_in_connectors(new)
    harness.gates["alice"].set()
    harness.gates["bob"].set()
    results = await asyncio.gather(held_alice, held_bob)
    assert [r.result["login"] for r in results] == [old_answer, old_answer]

    later = await asyncio.gather(_call(new, alice), _call(new, bob))
    assert [r.result["login"] for r in later] == [new_answer, new_answer]
    assert sorted(harness.signins) == sorted([old_answer] * 2 + [new_answer] * 2)


# T3
@pytest.mark.asyncio
async def test_with_no_change_the_same_caller_reuses_the_connection(
    harness: _Harness, change: _Change
) -> None:
    alice = _person("alice")
    target = change.state(harness, harness.target(), 1)
    answer = change.answers[1]

    assert await _login(target, alice) == answer
    assert await _login(target, alice) == answer

    assert harness.signins == [answer]
    assert harness.reads == [("alice", target.secret_ref)]


# T4
@pytest.mark.asyncio
async def test_a_change_back_to_the_first_values_reuses_no_connection_from_before(
    harness: _Harness, change: _Change
) -> None:
    alice = _person("alice")
    first = harness.target()
    first_answer, second_answer, _ = change.answers
    assert await _login(first, alice) == first_answer
    held = await _held_call(harness, first, alice, "held")

    second = _changed(harness, change, first, 1, minutes=5)
    await forget_target_in_connectors(second)
    harness.gates["held"].set()
    assert (await held).result["login"] == first_answer
    assert await _login(second, alice) == second_answer

    back = _changed(harness, change, first, 0, minutes=10)
    await forget_target_in_connectors(back)
    assert await _login(back, alice) == first_answer

    # The first login, the held call, the second values, and a new login after the change back.
    assert harness.signins == [first_answer, first_answer, second_answer, first_answer]


# T5
@pytest.mark.asyncio
async def test_a_change_while_the_connection_opens_keeps_no_connection(
    harness: _Harness, change: _Change
) -> None:
    alice = _person("alice")
    old = harness.target()
    old_answer, new_answer, _ = change.answers
    harness.read_gate = asyncio.Event()
    opening = asyncio.create_task(_call(old, alice))
    await asyncio.wait_for(harness.read_started.wait(), timeout=5)

    new = _changed(harness, change, old, 1, minutes=5)
    await forget_target_in_connectors(new)
    harness.read_gate.set()
    result = await opening
    assert result.status == "error"
    assert result.error == "connector_error: SshTargetChangedError"

    harness.read_gate = None
    assert await _login(new, alice) == new_answer
    assert harness.signins[-1] == new_answer
    assert old_answer not in harness.signins[1:]


# T5
@pytest.mark.asyncio
async def test_two_changes_in_a_row_leave_only_the_last_values(
    harness: _Harness, change: _Change
) -> None:
    alice = _person("alice")
    old = harness.target()
    old_answer, _, last_answer = change.answers
    held = await _held_call(harness, old, alice, "held")

    second = _changed(harness, change, old, 1, minutes=5)
    await forget_target_in_connectors(second)
    last = _changed(harness, change, old, 2, minutes=10)
    await forget_target_in_connectors(last)
    harness.gates["held"].set()
    assert (await held).result["login"] == old_answer

    assert await _login(last, alice) == last_answer
    assert await _login(last, alice) == last_answer
    assert harness.signins == [old_answer, last_answer]


# T5
@pytest.mark.asyncio
async def test_a_target_deleted_while_a_call_runs_gives_its_connection_to_no_new_target(
    harness: _Harness, change: _Change
) -> None:
    alice = _person("alice")
    old = harness.target()
    old_answer, new_answer, _ = change.answers
    held = await _held_call(harness, old, alice, "held")

    await forget_target_in_connectors(old)
    harness.gates["held"].set()
    assert (await held).result["login"] == old_answer

    # A new target with the same name is a new row with another id.
    recreated = replace(change.state(harness, harness.target(), 1), name=old.name)
    assert await _login(recreated, alice) == new_answer
    assert harness.signins == [old_answer, new_answer]


# T6
@pytest.mark.asyncio
async def test_each_audit_row_names_the_login_that_read_the_secret_of_the_used_connection(
    harness: _Harness, change: _Change
) -> None:
    alice, bob = _person("alice"), _person("bob")
    old = harness.target()
    held_alice = await _held_call(harness, old, alice, "alice")
    held_bob = await _held_call(harness, old, bob, "bob")

    new = _changed(harness, change, old, 1, minutes=5)
    await forget_target_in_connectors(new)
    harness.gates["alice"].set()
    harness.gates["bob"].set()
    held = await asyncio.gather(held_alice, held_bob)
    # The first later call of each caller opens a connection; the second reuses it.
    later = [await _call(new, alice), await _call(new, bob)]
    reused = [await _call(new, alice), await _call(new, bob)]

    rows = [await _audit_row(r) for r in (*held, *later, *reused)]
    assert [row.secret_read_as for row in rows] == ["alice", "bob"] * 3
    assert [row.operator_sub for row in rows] == ["alice", "bob"] * 3
    # Each caller read the secret twice: once with the earlier values, once with the new ones.
    assert sorted(sub for sub, _ref in harness.reads) == ["alice", "alice", "bob", "bob"]


# T8
@pytest.mark.asyncio
async def test_a_kept_connection_with_new_values_closes_the_one_with_earlier_values(
    harness: _Harness, change: _Change
) -> None:
    alice = _person("alice")
    old = harness.target()
    old_answer, new_answer, _ = change.answers
    held = await _held_call(harness, old, alice, "held")

    new = _changed(harness, change, old, 1, minutes=5)
    await forget_target_in_connectors(new)
    harness.gates["held"].set()
    assert (await held).result["login"] == old_answer
    assert len(_pool_keys_of(new, alice)) == 1

    assert await _login(new, alice) == new_answer
    await _wait_for_close(harness, old_answer)
    assert harness.closes == [old_answer]
    assert len(_pool_keys_of(new, alice)) == 1


# T9
@pytest.mark.asyncio
async def test_a_held_call_with_earlier_values_does_not_log_in_after_a_newer_connection_is_kept(
    harness: _Harness, change: _Change
) -> None:
    alice = _person("alice")
    old = harness.target()
    old_answer, new_answer, _ = change.answers
    held = await _held_call(harness, old, alice, "held")

    new = _changed(harness, change, old, 1, minutes=5)
    await forget_target_in_connectors(new)
    assert await _login(new, alice) == new_answer

    harness.gates["held"].set()
    result = await held
    assert result.status == "error"
    assert result.error == "connector_error: SshTargetChangedError"
    assert harness.signins == [new_answer]
    assert old_answer not in harness.signins


# T9
@pytest.mark.asyncio
async def test_a_call_held_before_the_dispatcher_check_does_not_log_in_with_earlier_values(
    harness: _Harness, change: _Change
) -> None:
    alice = _person("alice")
    old = harness.target()
    old_answer, new_answer, _ = change.answers
    new = _changed(harness, change, old, 1, minutes=5)
    forget = dispatcher_module.forget_target_if_changed
    before_check = asyncio.Event()
    go_on = asyncio.Event()

    async def _held_forget(target: Any) -> bool:
        if target is old:
            before_check.set()
            await go_on.wait()
        return await forget(target)

    with patch.object(dispatcher_module, "forget_target_if_changed", _held_forget):
        held = asyncio.create_task(_call(old, alice))
        await asyncio.wait_for(before_check.wait(), timeout=5)
        # The change ran on another server: this process sees only the new row.
        assert await _login(new, alice) == new_answer
        go_on.set()
        result = await held

    assert result.status == "error"
    assert result.error == "connector_error: SshTargetChangedError"
    assert harness.signins == [new_answer]
    assert old_answer not in harness.signins


# T9
@pytest.mark.asyncio
async def test_a_call_held_in_the_secret_read_does_not_log_in_with_earlier_values(
    harness: _Harness, change: _Change
) -> None:
    alice = _person("alice")
    old = harness.target()
    old_answer, new_answer, _ = change.answers
    new = _changed(harness, change, old, 1, minutes=5)
    read_gate = asyncio.Event()
    harness.read_gate = read_gate
    held = asyncio.create_task(_call(old, alice))
    await asyncio.wait_for(harness.read_started.wait(), timeout=5)

    harness.read_gate = None
    assert await _login(new, alice) == new_answer
    read_gate.set()
    result = await held

    assert result.status == "error"
    assert result.error == "connector_error: SshTargetChangedError"
    assert harness.signins == [new_answer]
    assert old_answer not in harness.signins


# T8
@pytest.mark.asyncio
async def test_a_kept_connection_with_new_values_closes_the_earlier_one_of_another_caller(
    harness: _Harness, change: _Change
) -> None:
    alice, bob = _person("alice"), _person("bob")
    old = harness.target()
    old_answer, new_answer, _ = change.answers
    held = await _held_call(harness, old, bob, "held")

    new = _changed(harness, change, old, 1, minutes=5)
    await forget_target_in_connectors(new)
    harness.gates["held"].set()
    assert (await held).result["login"] == old_answer
    assert len(_pool_keys_of(new, bob)) == 1

    assert await _login(new, alice) == new_answer
    await _wait_for_close(harness, old_answer)
    assert harness.closes == [old_answer]
    assert _pool_keys_of(new, bob) == []
    assert len(_pool_keys_of(new, alice)) == 1


# T8
@pytest.mark.asyncio
async def test_a_kept_connection_with_a_change_time_closes_one_with_no_change_time(
    harness: _Harness, change: _Change
) -> None:
    alice = _person("alice")
    old_answer, new_answer, _ = change.answers
    no_time = replace(harness.target(), connection_changed_at=None, updated_at=None)
    connector = _connector()
    done = await connector._run_command(no_time, "whoami", operator=alice)
    assert done.stdout == old_answer

    new = _changed(harness, change, no_time, 1, minutes=5)
    done = await connector._run_command(new, "whoami", operator=alice)
    assert done.stdout == new_answer
    await _wait_for_close(harness, old_answer)
    assert harness.closes == [old_answer]
    assert [key[5] for key in _pool_keys_of(new, alice)] != [""]
    assert len(_pool_keys_of(new, alice)) == 1


# T9
@pytest.mark.asyncio
async def test_a_call_that_evicts_its_idle_connection_while_a_newer_one_is_kept_is_refused(
    harness: _Harness, change: _Change
) -> None:
    alice, bob = _person("alice"), _person("bob")
    old = harness.target()
    old_answer, new_answer, _ = change.answers
    connector = _connector()
    assert (await connector._run_command(old, "whoami", operator=alice)).stdout == old_answer
    [key] = _pool_keys_of(old, alice)
    idle_conn, _ = connector._connections[key]
    connector._connections[key] = (idle_conn, time.monotonic() - _POOL_TTL_S - 1)

    wait_closed = asyncssh.SSHClientConnection.wait_closed
    evicting = asyncio.Event()
    go_on = asyncio.Event()

    async def _held_wait_closed(conn: asyncssh.SSHClientConnection) -> None:
        if conn is idle_conn and not go_on.is_set():
            evicting.set()
            await go_on.wait()
        await wait_closed(conn)

    with patch.object(asyncssh.SSHClientConnection, "wait_closed", _held_wait_closed):
        evict = asyncio.create_task(connector._run_command(old, "whoami", operator=alice))
        await asyncio.wait_for(evicting.wait(), timeout=5)
        new = _changed(harness, change, old, 1, minutes=5)
        assert (await connector._run_command(new, "whoami", operator=bob)).stdout == new_answer
        go_on.set()
        with pytest.raises(SshTargetChangedError):
            await evict

    assert harness.signins == [old_answer, new_answer]


# T9
@pytest.mark.asyncio
async def test_a_call_held_in_the_address_lookup_does_not_log_in_with_earlier_values(
    harness: _Harness, change: _Change
) -> None:
    alice = _person("alice")
    old = harness.target()
    old_answer, new_answer, _ = change.answers
    new = _changed(harness, change, old, 1, minutes=5)
    lookup = dial_guard_module.screen_dial_addresses_async
    in_lookup = asyncio.Event()
    go_on = asyncio.Event()

    async def _held_lookup(host: str, *args: Any, **kwargs: Any) -> list[str] | None:
        if not in_lookup.is_set():
            in_lookup.set()
            await go_on.wait()
        return await lookup(host, *args, **kwargs)

    with patch.object(dial_guard_module, "screen_dial_addresses_async", _held_lookup):
        held = asyncio.create_task(_call(old, alice))
        await asyncio.wait_for(in_lookup.wait(), timeout=5)
        assert await _login(new, alice) == new_answer
        go_on.set()
        result = await held

    assert result.status == "error"
    assert result.error == "connector_error: SshTargetChangedError"
    assert harness.signins == [new_answer]
    assert old_answer not in harness.signins
