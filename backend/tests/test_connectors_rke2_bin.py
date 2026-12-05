"""The RKE2 operations find the ``rke2`` program with one shared lookup.

The tests run the shell text each operation builds, on a fake node: every
known place of ``rke2`` is moved under ``tmp_path``, and a small fake ``rke2``
script stands in the places a test chooses. ``PATH`` holds only links to
``sh``, ``cat`` and ``head``, so the ``PATH`` lookup finds no real ``rke2`` of
the test host.
"""

from __future__ import annotations

import shlex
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
    RKE2_VERSION_SCRIPT,
    command_not_found_message,
    rke2_command,
)
from meho_backplane.connectors.rke2._sudo import run_remote_bash_with_sudo
from meho_backplane.connectors.rke2.ops_snapshot import Rke2SnapshotError
from meho_backplane.connectors.rke2.ops_write import (
    _VERSION_PREFLIGHT_SCRIPT,
    RKE2_TOKEN_PATH,
    _build_rotate_script,
    rke2_token_rotate,
)

_TARGET = MagicMock()
_TARGET.name = "rke2-node-test"

_INSTALL_SCRIPT_PLACE = "/usr/local/bin/rke2"
_OLD_PLACE = "/var/lib/rancher/rke2/bin/rke2"
_RPM_PLACE = "/usr/bin/rke2"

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
        for tool in ("sh", "cat", "head"):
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


def _preflight_fields(result: subprocess.CompletedProcess[str]) -> dict[str, str]:
    fields: dict[str, str] = {}
    for line in result.stdout.splitlines():
        key, _, value = line.partition("=")
        fields[key] = value
    return fields


@pytest.mark.parametrize("place", [_INSTALL_SCRIPT_PLACE, _OLD_PLACE])
def test_token_rotate_runs_the_rke2_the_check_found(node: _FakeNode, place: str) -> None:
    node.install(place)
    fields = _preflight_fields(node.run(_VERSION_PREFLIGHT_SCRIPT, shell="bash"))
    assert fields["RKE2_BIN"] == f"{node.root}{place}"
    assert fields["VERSION"] == f"RAN {node.root}{place} --version"

    result = node.run(_build_rotate_script(place), shell="bash")
    assert result.returncode == 0, result.stderr
    assert f"RAN {node.root}{place} token rotate" in result.stderr
    assert "MEHO_ROTATED_TOKEN=new-token" in result.stdout


def test_check_reads_the_version_of_the_rke2_it_names(node: _FakeNode) -> None:
    """Two rke2 programs: the version line comes from the one in RKE2_BIN."""
    node.install(_INSTALL_SCRIPT_PLACE)
    node.install(_RPM_PLACE)
    fields = _preflight_fields(node.run(_VERSION_PREFLIGHT_SCRIPT, shell="bash"))
    assert fields["RKE2_BIN"] == f"{node.root}{_INSTALL_SCRIPT_PLACE}"
    assert fields["VERSION"] == f"RAN {fields['RKE2_BIN']} --version"


def test_check_without_rke2_names_no_program(node: _FakeNode) -> None:
    fields = _preflight_fields(node.run(_VERSION_PREFLIGHT_SCRIPT, shell="bash"))
    assert fields["RKE2_BIN"] == ""
    assert "VERSION" not in fields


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


def test_gone_rke2_stops_token_rotate_before_the_token_changes(node: _FakeNode) -> None:
    result = node.run(_build_rotate_script(_INSTALL_SCRIPT_PLACE), shell="bash")
    assert result.returncode == 127
    assert node.token_file.read_text() == "old-token\n"
    assert "MEHO_ROTATED_TOKEN" not in result.stdout


def test_version_read_never_fails(node: _FakeNode) -> None:
    result = node.run(RKE2_VERSION_SCRIPT)
    assert result.returncode == 0
    assert result.stdout == ""

    node.install(_INSTALL_SCRIPT_PLACE)
    result = node.run(RKE2_VERSION_SCRIPT)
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
async def test_snapshot_op_other_exit_127_is_not_a_missing_rke2() -> None:
    """A login user without sudo: exit 127 with no lookup message gets its own line."""
    connector = Rke2SshConnector()
    no_sudo = _proc(stderr="bash: sudo: command not found", exit_status=127)
    with (
        patch.object(connector, "_run_command", new_callable=AsyncMock) as mock_cmd,
        patch.object(connector, "_resolve_secret", new_callable=AsyncMock) as mock_secret,
        patch(
            "meho_backplane.connectors.rke2.ops_snapshot.run_remote_bash_with_sudo",
            new_callable=AsyncMock,
        ) as mock_sudo,
    ):
        mock_cmd.return_value = _proc(stdout="needs-root\n")
        mock_secret.return_value = {"password": "made-up-pw"}
        mock_sudo.side_effect = [_proc(stdout="ok\n"), no_sudo]
        with pytest.raises(Rke2SnapshotError) as excinfo:
            await connector.etcd_snapshot_list(_TARGET, {})
    assert str(excinfo.value) == command_not_found_message(with_sudo=True)
    assert "sudo" in str(excinfo.value)
    assert RKE2_BIN_NOT_FOUND_MESSAGE not in str(excinfo.value)


def _preflight(rke2_bin: str, version: str = "rke2 version v1.29.3+rke2r2 (a)") -> str:
    lines = f"ACTIVE=active\nUNIT=rke2-server.service\nRKE2_BIN={rke2_bin}\n"
    return lines + (f"VERSION={version}\n" if rke2_bin else "")


async def _rotate(*sudo_results: Any) -> tuple[dict[str, Any], AsyncMock, AsyncMock]:
    connector = Rke2SshConnector()
    with (
        patch.object(connector, "_resolve_secret", new_callable=AsyncMock) as mock_secret,
        patch.object(connector, "_run_command", new_callable=AsyncMock) as mock_cmd,
        patch(
            "meho_backplane.connectors.rke2.ops_write.run_remote_bash_with_sudo",
            new_callable=AsyncMock,
        ) as mock_sudo,
    ):
        mock_secret.return_value = {"password": "made-up-pw"}
        mock_sudo.side_effect = list(sudo_results)
        result = await rke2_token_rotate(connector, _TARGET, {}, _OPERATOR)
    return result, mock_sudo, mock_cmd


@pytest.mark.asyncio
async def test_token_rotate_without_rke2_says_where_it_looked() -> None:
    """The check as root found no rke2: the error names PATH and every place."""
    result, mock_sudo, _ = await _rotate(_proc(stdout=_preflight("")))
    assert result["rotated"] is False
    assert result["gate"] == "version"
    assert RKE2_BIN_NOT_FOUND_MESSAGE in result["error"]
    assert mock_sudo.await_count == 1  # no rotation ran


@pytest.mark.asyncio
async def test_token_rotate_checks_and_runs_the_rke2_root_finds() -> None:
    """The login user would find /usr/local/bin/rke2; root finds /usr/bin/rke2.

    The check runs as root, so the version MEHO checks and the program that
    rotates are both /usr/bin/rke2. MEHO never runs a lookup as the login user.
    """
    blocked = _proc(stdout=_preflight(_RPM_PLACE, "rke2 version v1.27.10+rke2r1 (x)"))
    result, mock_sudo, mock_cmd = await _rotate(blocked)
    assert result["gate"] == "version"
    assert result["version"] == "v1.27.10+rke2r1"
    assert mock_sudo.await_count == 1
    mock_cmd.assert_not_awaited()

    allowed = _proc(stdout=_preflight(_RPM_PLACE))
    rotate = _proc(stdout="MEHO_ROTATED_TOKEN=x\n", exit_status=1)
    result, mock_sudo, mock_cmd = await _rotate(allowed, rotate)
    script = mock_sudo.await_args_list[1].args[2]
    assert f"\n{_RPM_PLACE} token rotate 1>&2\n" in script
    assert _INSTALL_SCRIPT_PLACE not in script
    assert "command -v" not in script  # no second lookup
    mock_cmd.assert_not_awaited()


@pytest.mark.asyncio
async def test_token_rotate_refuses_a_strange_rke2_path() -> None:
    result, mock_sudo, _ = await _rotate(_proc(stdout=_preflight("rke2; rm -rf /")))
    assert result["gate"] == "version"
    assert mock_sudo.await_count == 1


@pytest.mark.asyncio
async def test_token_rotate_without_sudo_is_not_a_missing_rke2() -> None:
    """No sudo on the node: the check exits 127, and the error says so plainly."""
    result, mock_sudo, _ = await _rotate(_proc(stderr="sudo: not found", exit_status=127))
    assert result["rotated"] is False
    assert result["gate"] == "preflight"
    assert "sudo" in result["error"]
    assert RKE2_BIN_NOT_FOUND_MESSAGE not in result["error"]
    assert mock_sudo.await_count == 1


@pytest.mark.asyncio
async def test_token_rotate_other_check_failure_is_reported() -> None:
    result, _, _ = await _rotate(_proc(exit_status=1))
    assert result["gate"] == "preflight"
    assert "exit 1" in result["error"]


@pytest.mark.asyncio
async def test_token_rotate_exit_127_names_the_checked_path() -> None:
    result, _, _ = await _rotate(
        _proc(stdout=_preflight(_INSTALL_SCRIPT_PLACE)), _proc(exit_status=127)
    )
    assert result["rotated"] is False
    assert result["gate"] == "rotate"
    assert _INSTALL_SCRIPT_PLACE in result["error"]
    assert RKE2_BIN_NOT_FOUND_MESSAGE not in result["error"]


def _login_shell_words(line: str) -> list[str]:
    """Split *line* the way a login shell such as fish reads it.

    Only plain words, single quotes and ``"'"`` (how shlex writes a quote) pass.
    Outside quotes, fish reads ``$``, ``(``, ``;``, ``|``, ``&`` and more as its
    own syntax, so any of them fails the check. Inside single quotes, fish reads
    a backslash before a backslash or a quote as an escape, so that fails too.
    """
    words: list[str] = []
    word: str | None = None
    rest = line
    while rest:
        if rest.startswith("'"):
            body, end, rest = rest[1:].partition("'")
            assert end, f"open quote in {line!r}"
            assert "\\\\" not in body and not body.endswith("\\"), f"fish escape in {line!r}"
            word = (word or "") + body
        elif rest.startswith('"\'"'):
            word, rest = (word or "") + "'", rest[3:]
        elif rest[0] == " ":
            if word is not None:
                words.append(word)
            word, rest = None, rest[1:]
        else:
            assert rest[0].isalnum() or rest[0] in "-_./=", f"the login shell reads {rest[0]!r}"
            word, rest = (word or "") + rest[0], rest[1:]
    if word is not None:
        words.append(word)
    return words


_SHELL_SCRIPT = 'f=$(printf \'%s\' "a;b"); echo "it\'s $f"'


@pytest.mark.asyncio
async def test_every_command_reaches_sh_as_one_word() -> None:
    """The plain command and the sudo command: the login shell only starts ``sh -c``."""
    from meho_backplane.connectors.rke2._sudo import build_sudo_bash_remote_cmd

    connector = Rke2SshConnector()
    with (
        patch.object(connector, "_connect", new_callable=AsyncMock),
        patch(
            "meho_backplane.connectors.adapters.ssh.run_capped", new_callable=AsyncMock
        ) as plain_run,
        patch(
            "meho_backplane.connectors.rke2._sudo.run_capped", new_callable=AsyncMock
        ) as sudo_run,
    ):
        plain_run.return_value = sudo_run.return_value = _proc()
        await connector._run_command(_TARGET, _SHELL_SCRIPT)
        await run_remote_bash_with_sudo(
            connector, _TARGET, _SHELL_SCRIPT, sudo_password="made-up-pw"
        )
    plain_line = plain_run.await_args_list[0].args[1]
    sudo_line = sudo_run.await_args_list[0].args[1]
    sudo_script = build_sudo_bash_remote_cmd(len(_SHELL_SCRIPT.encode("utf-8")))
    assert _login_shell_words(plain_line) == ["sh", "-c", _SHELL_SCRIPT]
    assert _login_shell_words(sudo_line) == ["sh", "-c", sudo_script]
    assert shlex.split(sudo_line) == ["sh", "-c", sudo_script]
    ran = subprocess.run(
        ["sh", "-c", plain_line], capture_output=True, text=True, check=False, timeout=30
    )
    assert ran.stdout == "it's a;b\n"


@pytest.mark.asyncio
async def test_about_version_comes_from_the_next_rke2_when_one_fails(node: _FakeNode) -> None:
    """``rke2 --version`` on PATH fails, the one in /usr/local/bin works: its version shows."""
    node.install(_INSTALL_SCRIPT_PLACE)
    broken = node.path_dir / "rke2"
    broken.write_text("#!/bin/sh\nexit 1\n")
    broken.chmod(0o755)
    connector = Rke2SshConnector()
    with patch.object(connector, "_run_command", new_callable=AsyncMock) as mock_cmd:
        mock_cmd.return_value = _proc()
        await connector.about(_TARGET, {})
    version_command = mock_cmd.await_args_list[1].args[1]
    result = node.run(version_command)
    assert result.returncode == 0
    assert result.stdout.strip() == f"RAN {node.root}{_INSTALL_SCRIPT_PLACE} --version"
