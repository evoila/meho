# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``linux.file.write`` ends a ``validate_command`` that runs longer than its time limit.

These tests run the rendered write script with the local ``bash`` against a
file under ``tmp_path``, as ``test_connectors_linux_file_write_mode.py`` does.
They need Linux: the script uses GNU ``stat``, and the tests read ``/proc``.
Each test sets a small time limit through the script builder, so no test waits
for the limit of the product.
"""

from __future__ import annotations

import inspect
import os
import shutil
import subprocess
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import jsonschema
import pytest

from meho_backplane.connectors.linux import ops_write
from meho_backplane.connectors.linux._sudo import run_remote_bash_with_sudo
from meho_backplane.connectors.linux.connector import LinuxSshConnector
from meho_backplane.connectors.linux.ops_write import (
    LinuxWriteOwnMessageError,
    build_file_write_script,
    linux_file_write,
    parse_file_write_output,
)
from tests._time_limits import wallclock_limit

#: The time limit of the check in these tests, and the wait before the hard stop signal.
_LIMIT_S = 1
_STOP_WAIT_S = 1
#: A script that runs longer than this did not end its check: the test fails and does not hang.
_SCRIPT_MUST_END_S = _LIMIT_S + _STOP_WAIT_S + 15

_TIMED_OUT_SENTENCE = (
    "the check (validate_command) did not end within 40 seconds, so MEHO ended it and put "
    "the old content back (a new file is removed)"
)
_TIMED_OUT_ANSWER = {
    "written": False,
    "backup_path": None,
    "validated": False,
    "rolled_back": True,
    "error": _TIMED_OUT_SENTENCE,
}


@pytest.fixture(autouse=True)
def lock_file(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The lock file of the test "host", in a folder of its own."""
    path = tmp_path_factory.mktemp("root-home") / "meho-file-write.lock"
    monkeypatch.setattr(ops_write, "_FILE_WRITE_LOCK_FILE", str(path))
    return path


@pytest.fixture(autouse=True)
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The test "host": its write root is the folder of the test, and a stop takes one second."""
    monkeypatch.setattr(ops_write, "LINUX_WRITE_ROOTS", (str(tmp_path),))
    monkeypatch.setattr(ops_write, "_FILE_WRITE_CHECK_STOP_WAIT_S", _STOP_WAIT_S)


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    made = tmp_path / "etc"
    made.mkdir()
    return made


def _script(
    target: Path, content: str, validate_command: str, *, backup: bool = False, limit_s: int
) -> str:
    return build_file_write_script(
        str(target),
        content,
        backup=backup,
        validate_command=validate_command,
        check_limit_s=limit_s,
    )


def _run(
    script: str, *, stdin: int = subprocess.DEVNULL, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", "-c", script],
        capture_output=True,
        text=True,
        check=False,
        stdin=stdin,
        env=env,
        timeout=_SCRIPT_MUST_END_S,
    )


def _names(directory: Path) -> list[str]:
    return sorted(p.name for p in directory.iterdir())


def _can_run(pid: int) -> bool:
    """True while *pid* is a process that can still run. A process that has ended cannot."""
    try:
        stat_line = Path(f"/proc/{pid}/stat").read_text()
    except (FileNotFoundError, ProcessLookupError):
        return False
    # The state is the first field after the command name: Z is a process that has ended.
    return stat_line.rsplit(")", 1)[1].split()[0] != "Z"


def _wait_until_none_can_run(pids: list[int]) -> None:
    """The hard stop signal is sent before the script ends; the system needs a moment for it."""
    deadline = time.monotonic() + 2
    while any(_can_run(pid) for pid in pids):
        assert time.monotonic() < deadline, f"still running: {[p for p in pids if _can_run(p)]}"
        time.sleep(0.02)


def _pids_with_command(command: list[str]) -> list[int]:
    wanted = b"\0".join(part.encode() for part in command) + b"\0"
    found = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            if (entry / "cmdline").read_bytes() == wanted:
                found.append(int(entry.name))
        except OSError:
            continue
    return found


@pytest.mark.parametrize("check", ["sleeps", "waits for input"])
@pytest.mark.parametrize("backup", [True, False])
def test_a_check_that_does_not_end_is_ended_and_the_old_content_is_back(
    folder: Path, check: str, backup: bool
) -> None:
    target = folder / "app.conf"
    target.write_text("old\n")
    target.chmod(0o640)
    # "waits for input": cat reads a pipe that stays open and gets no data.
    read_end, write_end = os.pipe()
    validate_command = "sleep 600" if check == "sleeps" else "cat"
    started = time.monotonic()
    try:
        proc = _run(
            _script(target, "new\n", validate_command, backup=backup, limit_s=_LIMIT_S),
            stdin=read_end,
        )
    finally:
        os.close(read_end)
        os.close(write_end)
    took = time.monotonic() - started

    assert proc.returncode == 3
    assert proc.stdout.splitlines() == ["===MEHO_WRITE_CHECK_TIMED_OUT==="]
    assert took < wallclock_limit(_LIMIT_S + _STOP_WAIT_S + 10)
    assert target.read_text() == "old\n"
    assert target.stat().st_mode & 0o777 == 0o640
    assert _names(folder) == ["app.conf"]
    result = parse_file_write_output(
        str(target), proc.stdout, proc.returncode, backup=backup, validated=True
    )
    assert result == {"path": str(target), **_TIMED_OUT_ANSWER}
    assert str(target) not in result["error"]
    assert folder.name not in result["error"]


def test_a_new_file_whose_check_does_not_end_is_removed(folder: Path) -> None:
    target = folder / "new.conf"

    proc = _run(_script(target, "new\n", "sleep 600", backup=True, limit_s=_LIMIT_S))
    result = parse_file_write_output(
        str(target), proc.stdout, proc.returncode, backup=True, validated=True
    )

    assert proc.returncode == 3
    assert result == {"path": str(target), **_TIMED_OUT_ANSWER}
    assert _names(folder) == []


def test_a_write_to_the_host_works_after_a_check_that_did_not_end(
    tmp_path: Path, folder: Path
) -> None:
    """The first script has ended, so the lock of the host is free for the next write."""
    first_target = folder / "app.conf"
    first_target.write_text("old\n")
    other_folder = tmp_path / "opt"
    other_folder.mkdir()
    second_target = other_folder / "other.conf"
    second_target.write_text("old\n")

    first = _run(_script(first_target, "first\n", "sleep 600", limit_s=_LIMIT_S))
    started = time.monotonic()
    second = _run(_script(second_target, "second\n", "true", limit_s=_LIMIT_S))
    again = _run(_script(first_target, "again\n", "true", limit_s=_LIMIT_S))
    took = time.monotonic() - started

    assert first.stdout.splitlines() == ["===MEHO_WRITE_CHECK_TIMED_OUT==="]
    assert second.returncode == 0, second.stderr
    assert second.stdout.splitlines() == ["===MEHO_WRITE_OK==="]
    assert second_target.read_text() == "second\n"
    assert again.returncode == 0, again.stderr
    assert first_target.read_text() == "again\n"
    # Neither write waited for the lock: a wait takes at least one second.
    assert took < wallclock_limit(1)


@pytest.mark.parametrize("stop_signal", ["obeyed", "ignored"])
def test_ending_a_check_ends_every_process_it_started(
    tmp_path: Path, folder: Path, stop_signal: str
) -> None:
    """With the normal stop signal ignored, the hard one ends the check and its child."""
    target = folder / "app.conf"
    target.write_text("old\n")
    check_pid_file = tmp_path / "check.pid"
    child_pid_file = tmp_path / "child.pid"
    ignore = "trap '' TERM; " if stop_signal == "ignored" else ""
    validate_command = (
        f'{ignore}echo "$$" > {check_pid_file}; sleep 600 & echo "$!" > {child_pid_file}; wait'
    )

    proc = _run(_script(target, "new\n", validate_command, limit_s=_LIMIT_S))
    pids = [int(check_pid_file.read_text()), int(child_pid_file.read_text())]

    assert proc.returncode == 3
    assert proc.stdout.splitlines() == ["===MEHO_WRITE_CHECK_TIMED_OUT==="]
    _wait_until_none_can_run(pids)
    assert target.read_text() == "old\n"
    assert _names(folder) == ["app.conf"]


@pytest.mark.parametrize(
    ("validate_command", "exit_code", "status_line", "content"),
    [
        ("true", 0, "===MEHO_WRITE_OK===", "new\n"),
        ("sleep 1", 0, "===MEHO_WRITE_OK===", "new\n"),
        ("false", 3, "===MEHO_WRITE_VALIDATE_FAILED===", "old\n"),
        ("exit 7", 3, "===MEHO_WRITE_VALIDATE_FAILED===", "old\n"),
        # A check that ends itself with the stop signal is a failed check, not an ended one.
        ("kill -TERM $$", 3, "===MEHO_WRITE_VALIDATE_FAILED===", "old\n"),
    ],
)
def test_a_check_that_ends_in_time_passes_or_fails_by_its_exit_code(
    folder: Path, validate_command: str, exit_code: int, status_line: str, content: str
) -> None:
    target = folder / "app.conf"
    target.write_text("old\n")
    # A limit no other test uses, so the timer of this script can be found by its command.
    limit_s = 31337 + os.getpid() % 1000

    started = time.monotonic()
    proc = _run(_script(target, "new\n", validate_command, limit_s=limit_s))
    took = time.monotonic() - started
    result = parse_file_write_output(
        str(target), proc.stdout, proc.returncode, backup=False, validated=True
    )

    assert proc.returncode == exit_code, proc.stderr
    assert proc.stdout.splitlines() == [status_line]
    assert target.read_text() == content
    assert "error" not in result
    assert result["written"] is (exit_code == 0)
    assert result["rolled_back"] is (exit_code != 0)
    assert took < wallclock_limit(10)
    # The timer ends with the check: nothing of the script sleeps on.
    _wait_until_none_can_run(_pids_with_command(["sleep", str(limit_s)]))
    assert _names(folder) == ["app.conf"]


def test_old_content_that_cannot_be_put_back_after_an_ended_check_is_the_restore_error(
    tmp_path: Path, folder: Path
) -> None:
    """The same error as after a failed check whose old content cannot be put back."""
    target = folder / "app.conf"
    target.write_text("old\n")
    # The new file still moves into place; only the move of the kept file back fails.
    real_mv = shutil.which("mv")
    assert real_mv is not None
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_mv = fake_bin / "mv"
    fake_mv.write_text(
        f'#!/bin/sh\ncase "$2" in *.meho-keep.*) exit 1;; esac\nexec {real_mv} "$@"\n'
    )
    fake_mv.chmod(0o755)
    env = {**os.environ, "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}"}

    proc = _run(_script(target, "bad\n", "sleep 600", limit_s=_LIMIT_S), env=env)

    assert proc.returncode == 5
    assert proc.stdout.splitlines() == ["===MEHO_WRITE_RESTORE_FAILED==="]
    assert target.read_text() == "bad\n"
    kept = [p for p in folder.iterdir() if p.name.startswith(".meho-keep.")]
    assert [p.read_text() for p in kept] == ["old\n"]
    with pytest.raises(LinuxWriteOwnMessageError) as raised:
        parse_file_write_output(
            str(target), proc.stdout, proc.returncode, backup=False, validated=True
        )
    assert str(raised.value) == (
        "validate failed and the old content could not be put back: MEHO has not checked "
        "what the file holds now, and in the folder where the write started, a file whose "
        "name starts with .meho-keep. holds the old content"
    )


def test_the_time_limit_leaves_time_for_the_rollback_inside_the_wait_for_the_script() -> None:
    """Lock wait, time limit and stop wait end at least 10 seconds before MEHO stops waiting."""
    call_wait_s = inspect.signature(run_remote_bash_with_sudo).parameters["timeout"].default
    longest_script_s = (
        ops_write._FILE_WRITE_LOCK_WAIT_S
        + ops_write._FILE_WRITE_CHECK_LIMIT_S
        + ops_write._FILE_WRITE_CHECK_STOP_WAIT_S
    )

    assert ops_write._FILE_WRITE_CHECK_LIMIT_S == 40
    assert longest_script_s <= call_wait_s - 10


@pytest.mark.asyncio
async def test_the_handler_uses_the_time_limit_of_the_product_and_answers_with_the_sentence() -> (
    None
):
    connector = LinuxSshConnector()
    target = MagicMock()
    target.name = "host-a"
    proc = MagicMock(stdout="===MEHO_WRITE_CHECK_TIMED_OUT===\n", stderr="", exit_status=3)
    secret = {"username": "root", "sudo_password": "not-a-real-sudo-pass"}
    with (
        patch.object(connector, "_resolve_secret", AsyncMock(return_value=secret)),
        patch(
            "meho_backplane.connectors.linux.ops_write.run_remote_bash_with_sudo",
            AsyncMock(return_value=proc),
        ) as run_script,
    ):
        result = await linux_file_write(
            connector,
            target,
            {"path": "/etc/app/conf.yaml", "content": "x", "validate_command": "sleep 600"},
        )

    script = run_script.await_args.args[2]
    assert "\n  sleep 40\n" in script
    assert result == {"path": "/etc/app/conf.yaml", **_TIMED_OUT_ANSWER}
    jsonschema.validate(result, ops_write._FILE_WRITE_OP.response_schema)


def test_the_description_says_the_time_limit_and_the_wait_for_the_lock() -> None:
    description = ops_write._FILE_WRITE_OP.description

    assert "validate_command may run for 40 seconds" in description
    assert "waits up to 5 seconds for the lock of the host" in description
    assert "names the saved copy" in description
    assert "says so when it is gone" in description
