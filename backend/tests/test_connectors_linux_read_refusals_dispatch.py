"""The Linux read ops refuse secret files, and hide bind passwords, through the dispatcher.

Each case runs ``linux.file.read`` or ``linux.log.tail`` through
:func:`dispatch` against a Linux connector whose SSH runner records each
command and answers like a host. The checks:

* a refused path gives ``status: error`` before any command is sent;
* a symlink to a refused file gives ``status: error`` and no content;
* a ``bindpw`` or ``rootpw`` line comes back hidden, in the answer and in
  the audit row.

All values are made up.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from typing import Any
from unittest.mock import MagicMock
from uuid import UUID

import pytest
from sqlalchemy import select

from meho_backplane.auth.operator import Operator, PrincipalKind, TenantRole
from meho_backplane.connectors.linux import LinuxSshConnector
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import AuditLog
from meho_backplane.operations import dispatch, reset_dispatcher_caches
from meho_backplane.operations._handler_resolve import _CONNECTOR_INSTANCE_CACHE
from meho_backplane.settings import get_settings

_CONNECTOR_ID = "linux-ssh-1.x"
_TENANT_ID = UUID("00000000-0000-0000-0000-000000000517")
_BIND_VALUE = "made-up-bind-value-7Qx"

#: One path for each file or folder the read ops refuse.
_REFUSED_PATHS: list[str] = [
    "/etc/openvpn/auth.txt",
    "/etc/openvpn/server/server.conf",
    "/etc/nslcd.conf",
    "/etc/vault.d/vault.hcl",
    "/var/lib/vault/vault.db",
    "/etc/mysql/debian.cnf",
    "/run/containerd/io.containerd.runtime.v2.task/k8s.io/abc123/config.json",
    "/run/k3s/containerd/io.containerd.runtime.v2.task/k8s.io/abc123/config.json",
    "/etc/apt/auth.conf",
    "/etc/apt/auth.conf.d/vendor.conf",
    "/etc/credstore/db.password",
    "/run/credstore/db.password",
    "/var/lib/rabbitmq/.erlang.cookie",
    "/var/lib/kubelet/config.json",
]


@pytest.fixture(autouse=True)
def _required_settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture(autouse=True)
def _reset_caches() -> Iterator[None]:
    reset_dispatcher_caches()
    yield
    reset_dispatcher_caches()


def _proc(stdout: str) -> Any:
    proc = MagicMock()
    proc.stdout = stdout
    proc.stderr = ""
    proc.exit_status = 0
    return proc


def _opened(real_path: str, content: str) -> str:
    """The answer of the read command: the opened file's path in hex, its size, the content."""
    hex_path = (real_path + "\n").encode("utf-8").hex()
    return f"{hex_path}\n{len(content)}\n===MEHO_CONTENT===\n{content}"


class _RecordingLinux(LinuxSshConnector):
    """A Linux connector that records each command and gives one fixed answer."""

    def __init__(self, answer: str = "") -> None:
        super().__init__()
        self._answer = answer
        self.commands: list[str] = []

    async def _run_command(
        self,
        target: Any,
        cmd: str,
        *,
        operator: Any = None,
        timeout: float = 30.0,
        stdin: str | None = None,
    ) -> Any:
        self.commands.append(cmd)
        return _proc(self._answer)


class _FakeFingerprint:
    version = "1.x"


class _FakeLinuxTarget:
    def __init__(self) -> None:
        self.product = "linux"
        self.fingerprint = _FakeFingerprint()
        self.preferred_impl_id: str | None = "linux-ssh"
        self.id: UUID = uuid.uuid4()
        self.tenant_id: UUID = _TENANT_ID
        self.name = "linux-read-host"
        self.host = "linux-host.test.invalid"
        self.port = 22
        self.auth_model = "shared_service_account"


def _operator() -> Operator:
    return Operator(
        sub="op-linux-read",
        name="Linux Read Refusals",
        email=None,
        raw_jwt="<test-raw-jwt>",
        tenant_id=_TENANT_ID,
        tenant_role=TenantRole.OPERATOR,
        principal_kind=PrincipalKind.USER,
    )


async def _run(op_id: str, params: dict[str, Any], answer: str = "") -> tuple[Any, _RecordingLinux]:
    recorder = _RecordingLinux(answer)
    await LinuxSshConnector.register_operations()
    _CONNECTOR_INSTANCE_CACHE[LinuxSshConnector] = recorder  # type: ignore[assignment]
    result = await dispatch(
        operator=_operator(),
        connector_id=_CONNECTOR_ID,
        op_id=op_id,
        target=_FakeLinuxTarget(),
        params=params,
    )
    return result, recorder


async def _audit_rows(op_id: str) -> list[AuditLog]:
    async with get_sessionmaker()() as session:
        rows = await session.execute(select(AuditLog).where(AuditLog.path == op_id))
        return list(rows.scalars().all())


@pytest.mark.asyncio
@pytest.mark.parametrize("op_id", ["linux.file.read", "linux.log.tail"])
@pytest.mark.parametrize("path", _REFUSED_PATHS)
async def test_read_ops_refuse_a_secret_file_before_any_command(op_id: str, path: str) -> None:
    result, recorder = await _run(op_id, {"path": path})

    assert result.status == "error", result
    assert result.extras["exception_class"] == "PathConfinementError"
    assert result.handle is None
    assert recorder.commands == []
    rows = await _audit_rows(op_id)
    assert len(rows) == 1
    assert rows[0].payload["result_status"] == "error"


@pytest.mark.asyncio
async def test_file_read_refuses_a_symlink_to_the_ldap_client_config() -> None:
    answer = _opened("/etc/nslcd.conf", f"bindpw {_BIND_VALUE}\n")
    result, recorder = await _run("linux.file.read", {"path": "/etc/app/ldap.conf"}, answer)

    assert result.status == "error", result
    assert result.extras["exception_class"] == "PathConfinementError"
    assert len(recorder.commands) == 1
    dumped = json.dumps(result.model_dump(mode="json"))
    assert _BIND_VALUE not in dumped
    rows = await _audit_rows("linux.file.read")
    assert len(rows) == 1
    assert _BIND_VALUE not in json.dumps(rows[0].payload, default=str)


@pytest.mark.asyncio
@pytest.mark.parametrize("label", ["bindpw", "rootpw", "  BindPW"])
async def test_file_read_hides_a_bind_password_line_in_the_answer_and_audit(label: str) -> None:
    content = f"uri ldap://ldap.test.invalid/\n{label} {_BIND_VALUE}\n# set bindpw for the bind\n"
    answer = _opened("/etc/app/ldap.conf", content)
    result, _ = await _run("linux.file.read", {"path": "/etc/app/ldap.conf"}, answer)

    assert result.status == "ok", result
    shown = result.result["content"]
    assert _BIND_VALUE not in shown
    assert "# set bindpw for the bind" in shown
    rows = await _audit_rows("linux.file.read")
    assert len(rows) == 1
    assert _BIND_VALUE not in json.dumps(rows[0].payload, default=str)


#: A ``rootpw`` value longer than 4,096 characters, with a tail to look for.
_LONG_VALUE = "x" * 4096 + "TAIL7Qx"


@pytest.mark.asyncio
@pytest.mark.parametrize("op_id", ["linux.file.read", "linux.log.tail"])
async def test_read_ops_hide_a_long_root_password_line_to_its_end(op_id: str) -> None:
    content = f"rootpw {_LONG_VALUE}\nsuffix cn=reader\n"
    answer = _opened("/var/log/app/slapd.log", content)
    result, _ = await _run(op_id, {"path": "/var/log/app/slapd.log"}, answer)

    assert result.status == "ok", result
    dumped = json.dumps(result.model_dump(mode="json"))
    assert "TAIL7Qx" not in dumped
    assert "x" * 64 not in dumped
    assert "suffix cn=reader" in dumped
    rows = await _audit_rows(op_id)
    assert len(rows) == 1
    assert "TAIL7Qx" not in json.dumps(rows[0].payload, default=str)


#: The folders ``linux.file.read`` may read.
_FILE_READ_FOLDERS = ["/etc", "/var/log", "/var/lib", "/run"]

#: The folders ``linux.dir.list`` may list with no extra setting.
_DIR_LIST_FOLDERS = [
    *_FILE_READ_FOLDERS,
    *["/srv", "/mnt", "/media", "/data", "/export", "/exports", "/opt"],
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("op_id", "folders"),
    [("linux.file.read", _FILE_READ_FOLDERS), ("linux.dir.list", _DIR_LIST_FOLDERS)],
)
@pytest.mark.parametrize("path", ["/home/user-a/notes.txt", "/home", "/etc/../home/user-a"])
async def test_read_outside_the_folders_is_a_refusal_that_names_them(
    op_id: str, folders: list[str], path: str
) -> None:
    result, recorder = await _run(op_id, {"path": path})

    assert result.status == "error", result
    assert result.extras["error_code"] == "path_not_allowed"
    assert result.extras["allowed_folders"] == folders
    assert ", ".join(folders) in result.extras["exception_message"]
    assert "user-a" not in result.extras["exception_message"]
    assert result.error.startswith("path_not_allowed: ")
    assert recorder.commands == []
    rows = await _audit_rows(op_id)
    assert len(rows) == 1
    assert rows[0].status_code == 400
    assert rows[0].payload["result_status"] == "error"
    assert rows[0].payload["error"]["error_code"] == "path_not_allowed"


@pytest.mark.asyncio
async def test_dir_list_refusal_names_a_folder_from_the_setting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LINUX_DIR_LIST_ROOTS", "/backup")
    result, recorder = await _run("linux.dir.list", {"path": "/home"})

    assert result.extras["error_code"] == "path_not_allowed"
    assert result.extras["allowed_folders"] == [*_DIR_LIST_FOLDERS, "/backup"]
    assert recorder.commands == []


@pytest.mark.asyncio
async def test_a_secret_file_inside_the_folders_keeps_its_own_refusal() -> None:
    result, recorder = await _run("linux.file.read", {"path": "/etc/nslcd.conf"})

    assert result.extras["error_code"] == "connector_error"
    assert "allowed_folders" not in result.extras
    assert recorder.commands == []
    rows = await _audit_rows("linux.file.read")
    assert rows[0].status_code == 500
