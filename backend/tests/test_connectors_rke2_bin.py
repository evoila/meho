"""The RKE2 operations find the ``rke2`` program with one shared lookup.

The tests run the shell text each operation builds, on a fake node: every
known place of ``rke2`` is moved under ``tmp_path``, and a small fake ``rke2``
script stands in the places a test chooses. ``PATH`` holds only links to
``sh`` and ``cat``, so the ``PATH`` lookup finds no real ``rke2`` of the test host.
"""

from __future__ import annotations

import shutil
import subprocess
import uuid
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.connectors.rke2 import Rke2SshConnector
from meho_backplane.connectors.rke2._rke2_bin import (
    RKE2_BIN_NOT_FOUND_EXIT,
    RKE2_BIN_NOT_FOUND_MESSAGE,
    RKE2_BIN_PLACES,
    RKE2_VERSION_CMD,
    rke2_command,
)
from meho_backplane.connectors.rke2.ops_snapshot import Rke2SnapshotError
from meho_backplane.connectors.rke2.ops_write import (
    RKE2_TOKEN_PATH,
    _build_rotate_script,
    rke2_token_rotate,
)

_TARGET = MagicMock()
_TARGET.name = "rke2-node-test"

_INSTALL_SCRIPT_PLACE = "/usr/local/bin/rke2"
_OLD_PLACE = "/var/lib/rancher/rke2/bin/rke2"

_OPERATOR = Operator(
    sub="rke2-bin-test",
    name="RKE2 Bin Test",
    email=None,
    raw_jwt="<rke2-bin-raw-jwt>",
    tenant_id=uuid.UUID("00000000-0000-0000-0000-000000007848"),
    tenant_role=TenantRole.TENANT_ADMIN,
)


def _proc(*, stdout: str = "", stderr: str = "", exit_status: int | None = 0) -> Any:
    proc = MagicMock()
    proc.stdout = stdout
    proc.stderr = stderr
    proc.exit_status = exit_status
    return proc


class _FakeNode:
    """A folder that stands in for the file system of a node."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.path_dir = root / "path-bin"
        self.path_dir.mkdir()
        for tool in ("sh", "cat"):
            (self.path_dir / tool).symlink_to(shutil.which(tool) or f"/bin/{tool}")
        self.token_file = root / RKE2_TOKEN_PATH.lstrip("/")
        self.token_file.parent.mkdir(parents=True)
        self.token_file.write_text("old-token\n")

    def moved(self, text: str) -> str:
        """Return *text* with every node path moved under the fake root."""
        for place in (*RKE2_BIN_PLACES, RKE2_TOKEN_PATH):
            text = text.replace(place, f"{self.root}{place}")
        return text

    def install(self, place: str) -> None:
        """Put a fake ``rke2`` at *place*: it prints how it ran, and rotates."""
        fake = self.root / place.lstrip("/")
        fake.parent.mkdir(parents=True, exist_ok=True)
        fake.write_text(
            "#!/bin/sh\n"
            'echo "RAN $0 $*"\n'
            f'if [ "$1" = token ]; then echo new-token > {self.token_file}; fi\n'
        )
        fake.chmod(0o755)

    def run(self, command: str, shell: str = "sh") -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [shutil.which(shell) or f"/bin/{shell}", "-c", self.moved(command)],
            capture_output=True,
            text=True,
            env={"PATH": str(self.path_dir)},
            check=False,
            timeout=30,
        )


@pytest.fixture
def node(tmp_path: Path) -> _FakeNode:
    return _FakeNode(tmp_path)


async def _snapshot_command(op: str) -> str:
    """Run a snapshot handler as root and return the ``rke2`` command it sent."""
    connector = Rke2SshConnector()
    listing = "Name Location Size Created\n"
    with patch.object(connector, "_run_command", new_callable=AsyncMock) as mock_cmd:
        mock_cmd.side_effect = [_proc(stdout="ok\n"), _proc(stdout=listing)]
        if op == "list":
            await connector.etcd_snapshot_list(_TARGET, {})
        else:
            await connector.etcd_snapshot_save(_TARGET, {"name": "before-upgrade"})
    command: str = mock_cmd.await_args_list[1].args[1]
    return command


_EXPECTED_ARGS = {
    "list": "etcd-snapshot list",
    "save": "etcd-snapshot save --name before-upgrade",
}


@pytest.mark.asyncio
@pytest.mark.parametrize("op", ["list", "save"])
@pytest.mark.parametrize("place", [_INSTALL_SCRIPT_PLACE, _OLD_PLACE])
async def test_snapshot_ops_run_rke2_where_it_is(node: _FakeNode, op: str, place: str) -> None:
    node.install(place)
    result = node.run(await _snapshot_command(op))
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == f"RAN {node.root}{place} {_EXPECTED_ARGS[op]}"


@pytest.mark.parametrize("place", [_INSTALL_SCRIPT_PLACE, _OLD_PLACE])
def test_token_rotate_runs_rke2_where_it_is(node: _FakeNode, place: str) -> None:
    node.install(place)
    result = node.run(_build_rotate_script(), shell="bash")
    assert result.returncode == 0, result.stderr
    assert f"RAN {node.root}{place} token rotate" in result.stderr
    assert "MEHO_ROTATED_TOKEN=new-token" in result.stdout


def test_lookup_prefers_path_then_the_install_script_place(node: _FakeNode) -> None:
    node.install(_INSTALL_SCRIPT_PLACE)
    node.install(_OLD_PLACE)
    result = node.run(rke2_command("etcd-snapshot", "list"))
    assert result.stdout.strip() == f"RAN {node.root}{_INSTALL_SCRIPT_PLACE} etcd-snapshot list"

    on_path = node.path_dir / "rke2"
    on_path.write_text('#!/bin/sh\necho "RAN $0 $*"\n')
    on_path.chmod(0o755)
    result = node.run(rke2_command("etcd-snapshot", "list"))
    assert result.stdout.strip() == f"RAN {on_path} etcd-snapshot list"


def test_no_rke2_names_every_place(node: _FakeNode) -> None:
    result = node.run(rke2_command("etcd-snapshot", "list"))
    assert result.returncode == RKE2_BIN_NOT_FOUND_EXIT
    assert result.stderr.strip() == node.moved(RKE2_BIN_NOT_FOUND_MESSAGE)
    for place in RKE2_BIN_PLACES:
        assert place in RKE2_BIN_NOT_FOUND_MESSAGE
    assert "PATH" in RKE2_BIN_NOT_FOUND_MESSAGE


def test_no_rke2_stops_token_rotate_before_the_token_changes(node: _FakeNode) -> None:
    result = node.run(_build_rotate_script(), shell="bash")
    assert result.returncode == RKE2_BIN_NOT_FOUND_EXIT
    assert node.token_file.read_text() == "old-token\n"
    assert "MEHO_ROTATED_TOKEN" not in result.stdout


def test_version_read_never_fails(node: _FakeNode) -> None:
    result = node.run(RKE2_VERSION_CMD)
    assert result.returncode == 0
    assert result.stdout == ""

    node.install(_INSTALL_SCRIPT_PLACE)
    result = node.run(RKE2_VERSION_CMD)
    assert result.stdout.strip() == f"RAN {node.root}{_INSTALL_SCRIPT_PLACE} --version"


@pytest.mark.asyncio
@pytest.mark.parametrize("op", ["list", "save"])
async def test_snapshot_op_without_rke2_says_where_it_looked(op: str) -> None:
    connector = Rke2SshConnector()
    missing = _proc(stderr=RKE2_BIN_NOT_FOUND_MESSAGE, exit_status=RKE2_BIN_NOT_FOUND_EXIT)
    with patch.object(connector, "_run_command", new_callable=AsyncMock) as mock_cmd:
        mock_cmd.side_effect = [_proc(stdout="ok\n"), missing]
        handler = connector.etcd_snapshot_list if op == "list" else connector.etcd_snapshot_save
        with pytest.raises(Rke2SnapshotError) as excinfo:
            await handler(_TARGET, {})
    assert str(excinfo.value) == RKE2_BIN_NOT_FOUND_MESSAGE


@pytest.mark.asyncio
async def test_token_rotate_without_rke2_says_where_it_looked() -> None:
    connector = Rke2SshConnector()
    preflight = "ACTIVE=active\nUNIT=rke2-server.service\nVERSION=rke2 version v1.29.3+rke2r2 (a)\n"
    with (
        patch.object(connector, "_resolve_secret", new_callable=AsyncMock) as mock_secret,
        patch.object(connector, "_run_command", new_callable=AsyncMock) as mock_cmd,
        patch(
            "meho_backplane.connectors.rke2.ops_write.run_remote_bash_with_sudo",
            new_callable=AsyncMock,
        ) as mock_sudo,
    ):
        mock_secret.return_value = {"password": "made-up-pw"}
        mock_cmd.return_value = _proc(stdout=preflight)
        mock_sudo.return_value = _proc(exit_status=RKE2_BIN_NOT_FOUND_EXIT)
        result = await rke2_token_rotate(connector, _TARGET, {}, _OPERATOR)
    assert result["rotated"] is False
    assert result["error"] == RKE2_BIN_NOT_FOUND_MESSAGE
    assert result["gate"] == "rotate"
