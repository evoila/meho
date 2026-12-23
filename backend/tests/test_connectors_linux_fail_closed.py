# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Fail-closed tests for Linux SSH log reads (#5780) and script runs (#6832)."""

from __future__ import annotations

import os
import subprocess
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID

import pytest
from sqlalchemy import select

from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.connectors.adapters.ssh import (
    _KEEPALIVE_COUNT_MAX,
    _KEEPALIVE_INTERVAL_S,
    _dial,
)
from meho_backplane.connectors.linux import LinuxSshConnector
from meho_backplane.connectors.linux.logs_file import build_log_file_command, read_log_file
from meho_backplane.connectors.linux.ops_file import (
    CONTENT_MARKER,
    LinuxFileReadError,
    build_log_tail_command,
)
from meho_backplane.connectors.linux.ops_inspect import LinuxInspectError
from meho_backplane.connectors.linux.ops_write import (
    LinuxWriteOwnMessageError,
    linux_script_run,
    linux_script_run_as_root,
)
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AuditLog
from meho_backplane.operations import dispatch, reset_dispatcher_caches
from meho_backplane.operations._handler_resolve import _CONNECTOR_INSTANCE_CACHE
from meho_backplane.settings import get_settings

_TENANT_ID = UUID("00000000-0000-0000-0000-000000000578")
_FAKE_SECRET = "meho-fake-secret-b157-9Qx7Lm"


class _FakeFingerprint:
    version = "1.x"


class _FakeTarget:
    def __init__(self, *, tenant_id: UUID = _TENANT_ID) -> None:
        self.product = "linux"
        self.fingerprint = _FakeFingerprint()
        self.preferred_impl_id: str | None = "linux-ssh"
        self.id: UUID = uuid.uuid4()
        self.tenant_id: UUID = tenant_id
        self.name = "linux-b157-host"
        self.host = "10.0.0.57"
        self.port = 22
        self.secret_ref = "meho/testing/linux/b157"
        self.auth_model = "shared_service_account"
        self.updated_at = None


def _proc(
    stdout: str = "",
    stderr: str = "",
    exit_status: Any = 0,
    exit_signal: Any = None,
) -> MagicMock:
    proc = MagicMock()
    proc.stdout = stdout
    proc.stderr = stderr
    proc.exit_status = exit_status
    proc.exit_signal = exit_signal
    return proc


def _opened_stdout(real_path: str, content: str, size: int = 0) -> str:
    hex_path = (real_path + "\n").encode("utf-8").hex()
    return f"{hex_path}\n{size}\n{CONTENT_MARKER}\n{content}"


def _operator() -> Operator:
    return Operator(
        sub="op-linux-b157",
        name="Linux Fail Closed Test",
        email=None,
        raw_jwt="<test-raw-jwt>",
        tenant_id=_TENANT_ID,
        tenant_role=TenantRole.OPERATOR,
        principal_kind=PrincipalKind.USER,
    )


@pytest.fixture()
def _dispatch_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    reset_dispatcher_caches()
    yield
    reset_dispatcher_caches()
    get_settings.cache_clear()


# ---------------------------------------------------------------------------
# #5780: linux.log.tail and linux.logs.read fail closed on unreadable files
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_log_tail_unreadable_file_raises_permission_denied() -> None:
    connector = LinuxSshConnector()
    target = _FakeTarget()
    with patch.object(connector, "_run_command", new_callable=AsyncMock) as mock_cmd:
        mock_cmd.return_value = _proc(
            stdout="===MEHO_FILE_UNREADABLE===\npermission_denied\n",
            stderr="head: cannot open '/var/log/rootonly.log' for reading: Permission denied\n",
        )
        with pytest.raises(LinuxFileReadError) as raised:
            await connector.log_tail(target, {"path": "/var/log/rootonly.log"})
    msg = str(raised.value)
    assert msg.startswith("permission_denied: could not read '/var/log/rootonly.log'.")
    assert "Permission denied" in msg


@pytest.mark.asyncio
async def test_log_tail_file_in_unsearchable_folder_raises_permission_denied() -> None:
    connector = LinuxSshConnector()
    target = _FakeTarget()
    with patch.object(connector, "_run_command", new_callable=AsyncMock) as mock_cmd:
        mock_cmd.return_value = _proc(
            stdout="===MEHO_FILE_UNREADABLE===\npermission_denied\n",
            stderr="head: cannot open '/var/log/locked/app.log' for reading: Permission denied\n",
        )
        with pytest.raises(LinuxFileReadError) as raised:
            await connector.log_tail(target, {"path": "/var/log/locked/app.log"})
    assert str(raised.value).startswith(
        "permission_denied: could not read '/var/log/locked/app.log'."
    )


@pytest.mark.asyncio
async def test_log_tail_folder_raises_not_a_file() -> None:
    connector = LinuxSshConnector()
    target = _FakeTarget()
    with patch.object(connector, "_run_command", new_callable=AsyncMock) as mock_cmd:
        mock_cmd.return_value = _proc(
            stdout=_opened_stdout("/var/log/locked", "", 4096),
            exit_status=20,
        )
        with pytest.raises(LinuxFileReadError) as raised:
            await connector.log_tail(target, {"path": "/var/log/locked"})
    assert str(raised.value) == "not_a_file: could not read '/var/log/locked'. It is a folder."


@pytest.mark.asyncio
async def test_log_tail_reader_failure_raises_read_failed_without_partial_content() -> None:
    connector = LinuxSshConnector()
    target = _FakeTarget()
    with patch.object(connector, "_run_command", new_callable=AsyncMock) as mock_cmd:
        mock_cmd.return_value = _proc(
            stdout=_opened_stdout("/var/log/app.log", "partial-line\n", 1024),
            stderr="tail: error reading 'standard input': Input/output error\n",
            exit_status=21,
        )
        with pytest.raises(LinuxFileReadError) as raised:
            await connector.log_tail(target, {"path": "/var/log/app.log"})
    msg = str(raised.value)
    assert msg.startswith("read_failed: could not read '/var/log/app.log'.")
    assert "partial-line" not in msg


@pytest.mark.asyncio
async def test_logs_read_unreadable_file_names_permission_denied() -> None:
    connector = LinuxSshConnector()
    target = _FakeTarget()
    with patch.object(connector, "_run_command", new_callable=AsyncMock) as mock_cmd:
        mock_cmd.return_value = _proc(
            stdout="===MEHO_FILE_UNREADABLE===\npermission_denied\n",
            stderr="head: cannot open '/var/log/locked/app.log' for reading: Permission denied\n",
        )
        with pytest.raises(LinuxInspectError) as raised:
            await read_log_file(connector, target, "/var/log/locked/app.log", 50, None)
    msg = str(raised.value)
    assert "could not be read" in msg
    assert "permission_denied" in msg
    assert "does not exist" not in msg


@pytest.mark.asyncio
async def test_logs_read_pipeline_failure_raises_read_failed_without_partial_logs() -> None:
    connector = LinuxSshConnector()
    target = _FakeTarget()
    with patch.object(connector, "_run_command", new_callable=AsyncMock) as mock_cmd:
        mock_cmd.return_value = _proc(
            stdout=_opened_stdout("/var/log/app.log", "MEHO_LOG_LINES 0 0\npartial-line\n", 1024),
            stderr="tail: error reading 'standard input': Input/output error\n",
            exit_status=21,
        )
        with pytest.raises(LinuxInspectError) as raised:
            await read_log_file(connector, target, "/var/log/app.log", 50, None)
    msg = str(raised.value)
    assert "could not be read" in msg
    assert "read_failed" in msg
    assert "partial-line" not in msg


@pytest.mark.parametrize("shell", ["bash", "sh"])
def test_log_file_pipeline_propagates_upstream_stage_failure(shell: str, tmp_path: Path) -> None:
    """Every stage of the generated ``build_log_file_command`` pipeline fails closed (exit 21)."""
    sample = tmp_path / "app.log"
    sample.write_text("line1\nline2\nline3\n", encoding="utf-8")
    cmd = build_log_file_command(str(sample), 2)
    assert "[ \"$s\" = '0:0:0:' ]" in cmd

    # Extract the exact generated reader + exit-21 guard so the test executes
    # production shell syntax across both Linux and non-/proc dev hosts.
    reader_part = cmd.split("exit 20; fi; ", 1)[1].split(" } 3<", 1)[0]

    happy = subprocess.run(
        [shell, "-c", f"{{ {reader_part} }} 3<{sample}"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert happy.returncode == 0
    assert happy.stdout.splitlines() == ["MEHO_LOG_LINES 1 0", "line1", "line2", "line3"]

    # Inject a failing command at each of the three generated stages in turn.
    stage_faults = [
        ("stage1-tail-n", reader_part.replace("tail -n ", "sh -c 'echo partial; exit 1' -- ", 1)),
        ("stage2-tail-c", reader_part.replace("tail -c ", "sh -c 'echo partial; exit 1' -- ", 1)),
        ("stage3-awk", reader_part.replace("LC_ALL=C awk ", "sh -c 'exit 1' -- ", 1)),
    ]
    for label, faulty in stage_faults:
        assert faulty != reader_part, label
        done = subprocess.run(
            [shell, "-c", f"{{ {faulty} }} 3<{sample}"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert done.returncode == 21, (shell, label, done.returncode, done.stdout, done.stderr)


def test_log_tail_and_logs_read_commands_open_before_checking_missing() -> None:
    for cmd in (
        build_log_tail_command("/var/log/locked/app.log", 100),
        build_log_file_command("/var/log/locked/app.log", 100),
    ):
        assert "if [ ! -e " not in cmd
        assert "LC_ALL=C head -c 0 -- " in cmd
        assert "No such file or directory" in cmd
        assert "Permission denied" in cmd
        assert "if [ -d /proc/self/fd/3 ]; then exit 20; fi" in cmd
        assert "|| exit 21;" in cmd


@pytest.mark.skipif(
    os.geteuid() == 0 or not Path("/proc/self/fd").exists(),
    reason="requires non-root Linux /proc/self/fd",
)
@pytest.mark.parametrize("shell", ["bash", "sh"])
def test_log_tail_command_real_shell_distinguishes_permission_denied_from_missing(
    shell: str, tmp_path: Path
) -> None:
    locked_dir = tmp_path / "locked"
    locked_dir.mkdir()
    secret_log = locked_dir / "app.log"
    secret_log.write_text("line1\n")
    unreadable = tmp_path / "rootonly.log"
    unreadable.write_text("line2\n")
    try:
        unreadable.chmod(0o000)
        locked_dir.chmod(0o000)
        for path in (unreadable, secret_log):
            cmd = build_log_tail_command(str(path), 10)
            done = subprocess.run([shell, "-c", cmd], capture_output=True, text=True, check=False)
            assert done.returncode == 0
            assert done.stdout == "===MEHO_FILE_UNREADABLE===\npermission_denied\n"
    finally:
        locked_dir.chmod(0o700)
        unreadable.chmod(0o600)


# ---------------------------------------------------------------------------
# #6832: linux.script.run fails closed on missing exit_status + SSH keepalive
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("use_sudo", [False, True])
async def test_script_run_missing_exit_status_raises_own_message_error(use_sudo: bool) -> None:
    connector = LinuxSshConnector()
    target = _FakeTarget()
    cut_proc = _proc(stdout="first line\n", stderr="", exit_status=None, exit_signal=None)
    if use_sudo:
        with (
            patch(
                "meho_backplane.connectors.linux.ops_write._resolve_sudo_password",
                new_callable=AsyncMock,
                return_value="made-up-sudo-pw",
            ),
            patch(
                "meho_backplane.connectors.linux.ops_write.run_remote_bash_with_sudo",
                new_callable=AsyncMock,
                return_value=cut_proc,
            ),
            pytest.raises(LinuxWriteOwnMessageError) as raised,
        ):
            await linux_script_run_as_root(
                connector,
                target,
                {"script": "sleep 400; echo done", "timeout_seconds": 600},
            )
    else:
        with (
            patch.object(connector, "_run_command", new_callable=AsyncMock, return_value=cut_proc),
            pytest.raises(LinuxWriteOwnMessageError) as raised,
        ):
            await linux_script_run(
                connector,
                target,
                {"script": "sleep 400; echo done", "timeout_seconds": 600},
            )
    assert "lost the SSH connection before returning an exit code" in str(raised.value)
    assert raised.value.remediation is not None
    assert "first line" not in str(raised.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exit_status", "exit_signal"),
    [
        (-1, ("KILL", False, f"killed {_FAKE_SECRET}", "")),
        (-1, "TERM"),
        (None, ("KILL", False, f"killed {_FAKE_SECRET}", "")),
    ],
)
async def test_script_run_killed_by_signal_raises_without_leaking_text(
    exit_status: Any,
    exit_signal: Any,
) -> None:
    connector = LinuxSshConnector()
    target = _FakeTarget()
    killed_proc = _proc(
        stdout=f"out {_FAKE_SECRET}\n",
        stderr=f"err {_FAKE_SECRET}\n",
        exit_status=exit_status,
        exit_signal=exit_signal,
    )
    with (
        patch.object(connector, "_run_command", new_callable=AsyncMock, return_value=killed_proc),
        pytest.raises(LinuxWriteOwnMessageError) as raised,
    ):
        await linux_script_run(connector, target, {"script": f"echo {_FAKE_SECRET}"})
    assert "ended by a signal before returning an exit code" in str(raised.value)
    assert _FAKE_SECRET not in str(raised.value)
    assert _FAKE_SECRET not in (raised.value.remediation or "")


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_exit_status", [-1, True, False, "0"])
async def test_script_run_non_int_or_negative_exit_status_fails_closed(
    bad_exit_status: Any,
) -> None:
    connector = LinuxSshConnector()
    target = _FakeTarget()
    weird_proc = _proc(stdout="ok\n", exit_status=bad_exit_status)
    with (
        patch.object(connector, "_run_command", new_callable=AsyncMock, return_value=weird_proc),
        pytest.raises(LinuxWriteOwnMessageError),
    ):
        await linux_script_run(connector, target, {"script": "echo ok"})


@pytest.mark.asyncio
async def test_script_run_dispatch_cut_connection_is_error_uncertain_and_redacts_secret(
    _dispatch_env: None,
) -> None:
    class _CutLinux(LinuxSshConnector):
        async def _run_command(
            self,
            target: Any,
            cmd: str,
            *,
            operator: Any = None,
            timeout: float = 30.0,
            stdin: str | None = None,
        ) -> Any:
            return _proc(
                stdout=f"partial {_FAKE_SECRET}\n",
                stderr=f"stderr {_FAKE_SECRET}\n",
                exit_status=None,
            )

    await LinuxSshConnector.register_operations()
    _CONNECTOR_INSTANCE_CACHE[LinuxSshConnector] = _CutLinux()  # type: ignore[assignment]
    result = await dispatch(
        operator=_operator(),
        connector_id="linux-ssh-1.x",
        op_id="linux.script.run",
        target=_FakeTarget(),
        params={"script": f"echo {_FAKE_SECRET}", "timeout_seconds": 600},
        _approved=True,
    )
    assert result.status == "error"
    assert result.extras.get("execution_outcome") == "uncertain"
    assert result.extras.get("retry") is False
    assert result.extras.get("exception_class") == "LinuxWriteOwnMessageError"
    assert "lost the SSH connection before returning an exit code" in str(
        result.extras.get("exception_message") or ""
    )
    assert "MEHO does not know if the change happened" in (result.error or "")
    assert _FAKE_SECRET not in str(result.model_dump())

    async with get_sessionmaker()() as session:
        rows = (
            (await session.execute(select(AuditLog).where(AuditLog.path == "linux.script.run")))
            .scalars()
            .all()
        )
    assert rows, "expected synchronous audit row"
    for row in rows:
        assert _FAKE_SECRET not in str(row.payload or "")


@pytest.mark.asyncio
async def test_ssh_connect_pinned_sets_keepalive_for_long_running_commands() -> None:
    captured: dict[str, Any] = {}

    async def _fake_connect(*_args: Any, **kwargs: Any) -> MagicMock:
        captured.update(kwargs)
        return MagicMock()

    target = _FakeTarget()
    auth = {"username": "meho", "client_keys": None, "password": None, "known_hosts": None}
    with patch("asyncssh.connect", side_effect=_fake_connect):
        await _dial(target, auth)

    assert captured["keepalive_interval"] == 30.0
    assert captured["keepalive_count_max"] == 4
    assert captured["keepalive_interval"] == _KEEPALIVE_INTERVAL_S
    assert captured["keepalive_count_max"] == _KEEPALIVE_COUNT_MAX
