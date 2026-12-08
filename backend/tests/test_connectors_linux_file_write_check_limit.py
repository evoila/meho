# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``linux.file.write`` ends a ``validate_command`` that runs longer than its time limit.

These tests run the rendered write script with the local ``bash`` against a
file under ``tmp_path``, as ``test_connectors_linux_file_write_mode.py`` does.
The script is made for a Linux host: it uses GNU ``stat`` and ``flock``, and it
reads ``/proc``. The tests themselves read no process list. They see that
every process of a script has ended by a pipe that each of them holds open
(:class:`_Watch`). Each test sets a small time limit through the script
builder, so no test waits for the limit of the product.
"""

from __future__ import annotations

import contextlib
import inspect
import os
import select
import shlex
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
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
_MAY_RUN_SENTENCE = (
    "the check (validate_command) ran over its time limit of 40 seconds, so MEHO ended it and "
    "put the old content back (a new file is removed); MEHO cannot tell if every process that "
    "the check started has ended, so one of them may still run on the host"
)
_ROLLED_BACK = {"written": False, "backup_path": None, "validated": False, "rolled_back": True}
_TIMED_OUT_ANSWER = {**_ROLLED_BACK, "error": _TIMED_OUT_SENTENCE}
_MAY_RUN_ANSWER = {**_ROLLED_BACK, "error": _MAY_RUN_SENTENCE}
#: What the error of a write says about the saved copy of the old content, when it is there.
_KEPT_WORDS = "a file whose name starts with .meho-keep. holds the old content"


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
    script: str,
    *,
    stdin: int = subprocess.DEVNULL,
    env: dict[str, str] | None = None,
    pass_fds: tuple[int, ...] = (),
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", "-c", script],
        capture_output=True,
        text=True,
        check=False,
        stdin=stdin,
        env=env,
        pass_fds=pass_fds,
        timeout=_SCRIPT_MUST_END_S,
    )


class _Watch:
    """Tells when every process that a script started has ended.

    The script gets the write end of a pipe. Each process it starts holds
    that end open for as long as it runs. The read end is at its end only
    when the last of them has ended. This works the same on Linux and macOS.
    """

    def __init__(self) -> None:
        # Imported here, so the test file also loads on a system without fcntl.
        import fcntl

        self._read_end, write_end = os.pipe()
        # The script uses 9 for its lock, so it gets the pipe at a higher number.
        self._write_end: int | None = fcntl.fcntl(write_end, fcntl.F_DUPFD, 10)
        os.close(write_end)

    def run(self, script: str) -> subprocess.CompletedProcess[str]:
        assert self._write_end is not None
        try:
            return _run(script, pass_fds=(self._write_end,))
        finally:
            self._close_write_end()

    def all_ended(self, wait_s: float = 2) -> bool:
        """True when no process of the script is left, at the latest after *wait_s* seconds."""
        ready, _, _ = select.select([self._read_end], [], [], wallclock_limit(wait_s))
        return bool(ready)

    def _close_write_end(self) -> None:
        if self._write_end is not None:
            os.close(self._write_end)
            self._write_end = None

    def close(self) -> None:
        self._close_write_end()
        os.close(self._read_end)


@pytest.fixture
def watch() -> Iterator[_Watch]:
    made = _Watch()
    yield made
    made.close()


def _lock_is_free(lock_file: Path) -> bool:
    """True when this process can take the lock of the test "host" at once."""
    # Imported here, so the test file also loads on a system without fcntl.
    import fcntl

    opened = os.open(lock_file, os.O_WRONLY)
    try:
        fcntl.flock(opened, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    finally:
        os.close(opened)
    return True


def _names(directory: Path) -> list[str]:
    return sorted(p.name for p in directory.iterdir())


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


def test_a_write_to_the_host_takes_the_lock_and_runs_after_a_check_that_did_not_end(
    tmp_path: Path, folder: Path, lock_file: Path
) -> None:
    """The first script has ended, so the lock of the host is free for the next write."""
    first_target = folder / "app.conf"
    first_target.write_text("old\n")
    other_folder = tmp_path / "opt"
    other_folder.mkdir()
    second_target = other_folder / "other.conf"
    second_target.write_text("old\n")
    # This check passes only while another process holds the lock: the write that runs it.
    lock_is_held = f"! flock -n {shlex.quote(str(lock_file))} true"

    first = _run(_script(first_target, "first\n", "sleep 600", limit_s=_LIMIT_S))
    free_after_first = _lock_is_free(lock_file)
    second = _run(_script(second_target, "second\n", lock_is_held, limit_s=_LIMIT_S))
    again = _run(_script(first_target, "again\n", lock_is_held, limit_s=_LIMIT_S))

    assert first.stdout.splitlines() == ["===MEHO_WRITE_CHECK_TIMED_OUT==="]
    assert free_after_first
    assert second.returncode == 0, second.stderr
    assert second.stdout.splitlines() == ["===MEHO_WRITE_OK==="]
    assert second_target.read_text() == "second\n"
    assert again.returncode == 0, again.stderr
    assert first_target.read_text() == "again\n"
    assert _lock_is_free(lock_file)


@pytest.mark.parametrize("stop_signal", ["obeyed", "ignored"])
def test_ending_a_check_ends_every_process_it_started(
    folder: Path, watch: _Watch, stop_signal: str
) -> None:
    """With the normal stop signal ignored, the hard one ends the check and its child."""
    target = folder / "app.conf"
    target.write_text("old\n")
    ignore = "trap '' TERM; " if stop_signal == "ignored" else ""

    proc = watch.run(_script(target, "new\n", f"{ignore}sleep 600 & wait", limit_s=_LIMIT_S))

    assert proc.returncode == 3
    assert proc.stdout.splitlines() == ["===MEHO_WRITE_CHECK_TIMED_OUT==="]
    assert watch.all_ended()
    assert target.read_text() == "old\n"
    assert _names(folder) == ["app.conf"]


#: A process that makes a child in a session of its own and ends, so the child has no parent
#: among the processes of the check.
_CHILD_IN_OWN_SESSION = f"{shlex.quote(sys.executable)} -c " + shlex.quote(
    "import os, time; os.fork() and os._exit(0); os.setsid(); time.sleep(600)"
)


@pytest.mark.parametrize(
    "validate_command",
    [
        pytest.param("set -m; sleep 600 & wait", id="own process group"),
        pytest.param(
            "trap '' TERM; set -m; sleep 600 & wait", id="own process group, stop signal ignored"
        ),
        pytest.param(f"{_CHILD_IN_OWN_SESSION}; sleep 600", id="own session, parent gone"),
    ],
)
def test_ending_a_check_ends_a_child_that_left_its_process_group(
    folder: Path, watch: _Watch, validate_command: str
) -> None:
    """The child is gone when the script has ended, and the answer names the time limit."""
    target = folder / "app.conf"
    target.write_text("old\n")

    proc = watch.run(_script(target, "new\n", validate_command, limit_s=_LIMIT_S))
    result = parse_file_write_output(
        str(target), proc.stdout, proc.returncode, backup=False, validated=True
    )

    assert proc.returncode == 3
    assert proc.stdout.splitlines() == ["===MEHO_WRITE_CHECK_TIMED_OUT==="]
    assert watch.all_ended()
    assert result == {"path": str(target), **_TIMED_OUT_ANSWER}
    assert "40 seconds" in result["error"]
    assert target.read_text() == "old\n"
    assert _names(folder) == ["app.conf"]


def test_the_answer_says_when_a_process_of_an_ended_check_may_still_run(
    tmp_path: Path, folder: Path, watch: _Watch, lock_file: Path
) -> None:
    """A check that runs without its mark: the script cannot tell what it started.

    The check starts again with an empty environment, and then starts a child
    in a process group of its own. So the child has no mark and is in no group
    that the script knows.
    """
    target = folder / "app.conf"
    target.write_text("old\n")
    child_pid_file = tmp_path / "child.pid"
    inner = (
        f"set -m; sleep 600 > /dev/null 2>&1 & echo $! > {shlex.quote(str(child_pid_file))}; wait"
    )
    validate_command = f"exec env -i bash -c {shlex.quote(inner)}"

    try:
        proc = watch.run(_script(target, "new\n", validate_command, limit_s=_LIMIT_S))
        result = parse_file_write_output(
            str(target), proc.stdout, proc.returncode, backup=False, validated=True
        )

        assert proc.returncode == 3
        assert proc.stdout.splitlines() == ["===MEHO_WRITE_CHECK_TIMED_OUT_MAY_RUN==="]
        assert result == {"path": str(target), **_MAY_RUN_ANSWER}
        assert "40 seconds" in result["error"]
        assert str(target) not in result["error"]
        assert target.read_text() == "old\n"
        assert _names(folder) == ["app.conf"]
        # The answer is true: the child still runs. It does not hold the lock of the host.
        assert not watch.all_ended(wait_s=0)
        assert _lock_is_free(lock_file)
    finally:
        # The test ends the child itself, also when a check above failed.
        if child_pid_file.exists():
            with contextlib.suppress(ProcessLookupError):
                os.kill(int(child_pid_file.read_text()), signal.SIGKILL)
    # The child was the only process that was left.
    assert watch.all_ended()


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
    folder: Path,
    watch: _Watch,
    validate_command: str,
    exit_code: int,
    status_line: str,
    content: str,
) -> None:
    target = folder / "app.conf"
    target.write_text("old\n")

    started = time.monotonic()
    proc = watch.run(_script(target, "new\n", validate_command, limit_s=600))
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
    assert watch.all_ended()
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
        f"what the file holds now, and in the folder where the write started, {_KEPT_WORDS}"
    )


def test_the_time_limit_leaves_time_for_the_rollback_inside_the_wait_for_the_script() -> None:
    """Lock wait, time limit and both stop waits end 8 seconds before MEHO stops waiting."""
    call_wait_s = inspect.signature(run_remote_bash_with_sudo).parameters["timeout"].default
    longest_script_s = (
        ops_write._FILE_WRITE_LOCK_WAIT_S
        + ops_write._FILE_WRITE_CHECK_LIMIT_S
        + ops_write._FILE_WRITE_CHECK_STOP_WAIT_S
        + ops_write._FILE_WRITE_CHECK_HARD_STOP_ROUNDS
    )

    assert ops_write._FILE_WRITE_CHECK_LIMIT_S == 40
    assert longest_script_s <= call_wait_s - 8


@pytest.mark.parametrize(
    ("status_line", "answer"),
    [
        ("===MEHO_WRITE_CHECK_TIMED_OUT===", _TIMED_OUT_ANSWER),
        ("===MEHO_WRITE_CHECK_TIMED_OUT_MAY_RUN===", _MAY_RUN_ANSWER),
    ],
)
@pytest.mark.asyncio
async def test_the_handler_uses_the_time_limit_of_the_product_and_answers_with_the_sentence(
    status_line: str, answer: dict[str, object]
) -> None:
    connector = LinuxSshConnector()
    target = MagicMock()
    target.name = "host-a"
    proc = MagicMock(stdout=f"{status_line}\n", stderr="", exit_status=3)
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
    assert result == {"path": "/etc/app/conf.yaml", **answer}
    jsonschema.validate(result, ops_write._FILE_WRITE_OP.response_schema)


def test_the_description_says_the_time_limit_and_the_wait_for_the_lock() -> None:
    description = ops_write._FILE_WRITE_OP.description

    assert "validate_command may run for 40 seconds" in description
    assert "one may still run on the host" in description
    assert "waits up to 5 seconds for the lock of the host" in description


def test_the_description_says_what_the_error_gives_about_the_saved_copy() -> None:
    """The same words as in the error: the start of the name of the copy, not its full name."""
    description = " ".join(ops_write._FILE_WRITE_OP.description.split())

    assert f"an error that says that {_KEPT_WORDS}" in description
    assert "the error gives only this start of the name" in description
    assert "or that this saved copy is gone" in description
