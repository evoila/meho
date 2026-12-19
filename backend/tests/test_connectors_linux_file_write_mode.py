# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``linux.file.write`` keeps the mode and owner of a file that already exists.

These tests run the rendered write script with the local ``bash`` against a
file under ``tmp_path``. The script has no root-only step, so it runs as the
test user. This checks what the script really does, not only its text.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

from meho_backplane.connectors.linux import ops_write
from meho_backplane.connectors.linux.ops_write import (
    LinuxWriteOwnMessageError,
    build_file_write_script,
    parse_file_write_output,
)
from tests._time_limits import wallclock_limit

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="the write script uses GNU stat -c")


def _run(script: str, *, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", "-c", script],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def _leftover_temp_files(directory: Path) -> list[str]:
    return [
        p.name for p in directory.iterdir() if p.name.startswith((".meho-write.", ".meho-keep."))
    ]


def _fake_tool(tmp_path: Path, name: str, body: str) -> dict[str, str]:
    """Put a fake *name* first on PATH. ``$REAL`` in *body* is the real tool."""
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir(exist_ok=True)
    real = shutil.which(name)
    assert real is not None
    fake = fake_bin / name
    fake.write_text(f"#!/bin/sh\nREAL={real}\n{body}\n")
    fake.chmod(0o755)
    return {**os.environ, "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}"}


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    """An empty folder: ``tmp_path`` itself can hold files of other fixtures."""
    made = tmp_path / "etc"
    made.mkdir()
    return made


def _names(directory: Path) -> list[str]:
    return sorted(p.name for p in directory.iterdir())


_BUSY_SENTENCE = "another linux.file.write to this host is running, so nothing was changed"
_KEPT_THERE = (
    "in the folder where the write started, a file whose name starts with .meho-keep. "
    "holds the old content"
)
_NOT_REGULAR_SENTENCE = (
    "the path is a link, a folder or another thing that is not a regular file, so nothing "
    "was changed"
)


@pytest.fixture(autouse=True)
def lock_file(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The lock file of the test "host": the test user cannot open the one in root's home.

    It is in a folder of its own, as on a host, so no test finds it next to the file it writes.
    """
    path = tmp_path_factory.mktemp("root-home") / "meho-file-write.lock"
    monkeypatch.setattr(ops_write, "_FILE_WRITE_LOCK_FILE", str(path))
    return path


@pytest.fixture(autouse=True)
def write_roots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[str, ...]:
    """The write roots of the test "host": the folder of the test, not /etc and the others."""
    roots = (str(tmp_path),)
    monkeypatch.setattr(ops_write, "LINUX_WRITE_ROOTS", roots)
    return roots


def _hold_lock(path: Path, flags: int) -> int:
    """Open *path* and take a ``flock`` on it. The caller closes the returned file."""
    # Imported here, so the test file also loads on a system without fcntl.
    import fcntl

    held = os.open(path, flags, 0o600)
    fcntl.flock(held, fcntl.LOCK_EX)
    return held


def _start(script: str) -> subprocess.Popen[str]:
    return subprocess.Popen(
        ["bash", "-c", script], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
    )


def _wait_for_content(path: Path, content: str) -> None:
    deadline = time.monotonic() + 10
    while not path.is_file() or path.read_text() != content:
        assert time.monotonic() < deadline
        time.sleep(0.05)


@pytest.mark.parametrize("backup", [True, False])
def test_existing_file_keeps_its_mode_and_owner(tmp_path: Path, backup: bool) -> None:
    target = tmp_path / "db.example.zone"
    target.write_text("old\n")
    target.chmod(0o644)
    before = target.stat()

    proc = _run(build_file_write_script(str(target), "new\n", backup=backup, validate_command=None))

    assert proc.returncode == 0, proc.stderr
    assert "===MEHO_WRITE_OK===" in proc.stdout
    assert target.read_text() == "new\n"
    after = target.stat()
    assert _mode(target) == 0o644
    assert (after.st_uid, after.st_gid) == (before.st_uid, before.st_gid)
    assert _leftover_temp_files(tmp_path) == []


def test_existing_file_with_special_mode_bits_keeps_them(tmp_path: Path) -> None:
    target = tmp_path / "app.conf"
    target.write_text("old\n")
    target.chmod(0o2640)

    proc = _run(build_file_write_script(str(target), "new\n", backup=True, validate_command=None))

    assert proc.returncode == 0, proc.stderr
    assert _mode(target) == 0o2640


def test_new_file_is_created_0600(tmp_path: Path) -> None:
    target = tmp_path / "new.conf"

    proc = _run(build_file_write_script(str(target), "x\n", backup=True, validate_command=None))

    assert proc.returncode == 0, proc.stderr
    assert target.read_text() == "x\n"
    assert _mode(target) == 0o600
    assert not (tmp_path / "new.conf.meho.bak").exists()


def test_write_of_a_new_file_names_no_backup(tmp_path: Path) -> None:
    target = tmp_path / "new.conf"

    proc = _run(build_file_write_script(str(target), "x\n", backup=True, validate_command=None))
    result = parse_file_write_output(
        str(target), proc.stdout, proc.returncode, backup=True, validated=False
    )

    assert result["written"] is True
    assert result["backup_path"] is None
    assert not (tmp_path / "new.conf.meho.bak").exists()


def test_write_over_a_file_names_its_backup(tmp_path: Path) -> None:
    target = tmp_path / "app.conf"
    target.write_text("old\n")

    proc = _run(build_file_write_script(str(target), "new\n", backup=True, validate_command=None))
    result = parse_file_write_output(
        str(target), proc.stdout, proc.returncode, backup=True, validated=False
    )

    assert result["written"] is True
    assert result["backup_path"] == f"{target}.meho.bak"
    assert (tmp_path / "app.conf.meho.bak").read_text() == "old\n"


def test_write_over_a_file_without_backup_names_none(tmp_path: Path) -> None:
    target = tmp_path / "app.conf"
    target.write_text("old\n")

    proc = _run(build_file_write_script(str(target), "new\n", backup=False, validate_command=None))
    result = parse_file_write_output(
        str(target), proc.stdout, proc.returncode, backup=False, validated=False
    )

    assert result["written"] is True
    assert result["backup_path"] is None


def test_failed_backup_stops_the_write(tmp_path: Path) -> None:
    """When the backup copy fails, the file keeps its old content and the answer is an error."""
    target = tmp_path / "app.conf"
    target.write_text("old\n")
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_cp = fake_bin / "cp"
    fake_cp.write_text("#!/bin/sh\necho 'cp: cannot create regular file' >&2\nexit 1\n")
    fake_cp.chmod(0o755)
    env = {**os.environ, "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}"}

    script = build_file_write_script(str(target), "new\n", backup=True, validate_command="false")
    proc = _run(script, env=env)

    assert proc.returncode == 4
    assert target.read_text() == "old\n"
    assert not (tmp_path / "app.conf.meho.bak").exists()
    assert _leftover_temp_files(tmp_path) == []
    with pytest.raises(LinuxWriteOwnMessageError) as raised:
        parse_file_write_output(
            str(target), proc.stdout, proc.returncode, backup=True, validated=True
        )
    assert str(raised.value) == (
        "backup failed: the copy of the file could not be made, so the file was not changed"
    )


def test_failed_validation_puts_the_old_file_back_and_names_no_backup(tmp_path: Path) -> None:
    target = tmp_path / "app.conf"
    target.write_text("old\n")

    proc = _run(
        build_file_write_script(str(target), "bad\n", backup=True, validate_command="false")
    )
    result = parse_file_write_output(
        str(target), proc.stdout, proc.returncode, backup=True, validated=True
    )

    assert result["rolled_back"] is True
    assert result["backup_path"] is None
    assert target.read_text() == "old\n"
    assert not (tmp_path / "app.conf.meho.bak").exists()


def test_backup_path_that_is_a_folder_stops_the_write(tmp_path: Path) -> None:
    """``cp`` would copy into the folder; the script refuses before any copy."""
    target = tmp_path / "app.conf"
    target.write_text("old\n")
    (tmp_path / "app.conf.meho.bak").mkdir()

    script = build_file_write_script(str(target), "new\n", backup=True, validate_command="false")
    proc = _run(script)

    assert proc.returncode == 4
    assert target.read_text() == "old\n"
    assert list((tmp_path / "app.conf.meho.bak").iterdir()) == []
    assert _leftover_temp_files(tmp_path) == []
    with pytest.raises(LinuxWriteOwnMessageError) as raised:
        parse_file_write_output(
            str(target), proc.stdout, proc.returncode, backup=True, validated=True
        )
    assert str(raised.value) == (
        "backup failed: the backup place of this file is a folder, so the file was not changed"
    )
    assert str(target) not in str(raised.value)


def test_failed_restore_is_an_error_with_a_fixed_sentence(tmp_path: Path) -> None:
    """When the old content cannot be moved back, the answer never says "rolled back"."""
    work = tmp_path / "etc"
    work.mkdir()
    target = work / "app.conf"
    target.write_text("old\n")
    # The temp file still moves into place; only the move of the kept file back fails.
    env = _fake_tool(tmp_path, "mv", 'case "$2" in *.meho-keep.*) exit 1;; esac\nexec $REAL "$@"')

    for backup in (True, False):
        target.write_text("old\n")
        script = build_file_write_script(
            str(target), "bad\n", backup=backup, validate_command="false"
        )
        proc = _run(script, env=env)

        assert proc.returncode == 5
        assert "===MEHO_WRITE_VALIDATE_FAILED===" not in proc.stdout
        assert target.read_text() == "bad\n"
        kept = [p for p in work.iterdir() if p.name.startswith(".meho-keep.")]
        assert [p.read_text() for p in kept] == ["old\n"]
        with pytest.raises(LinuxWriteOwnMessageError) as raised:
            parse_file_write_output(
                str(target), proc.stdout, proc.returncode, backup=backup, validated=True
            )
        assert str(raised.value) == (
            "validate failed and the old content could not be put back: MEHO has not checked "
            f"what the file holds now, and {_KEPT_THERE}"
        )
        assert str(target) not in str(raised.value)
        kept[0].unlink()


def test_failed_check_without_backup_puts_the_old_content_back(folder: Path) -> None:
    target = folder / "app.conf"
    target.write_text("old\n")
    target.chmod(0o640)

    proc = _run(
        build_file_write_script(str(target), "bad\n", backup=False, validate_command="false")
    )
    result = parse_file_write_output(
        str(target), proc.stdout, proc.returncode, backup=False, validated=True
    )

    assert proc.returncode == 3
    assert result == {
        "written": False,
        "path": str(target),
        "backup_path": None,
        "validated": False,
        "rolled_back": True,
    }
    assert target.read_text() == "old\n"
    assert _mode(target) == 0o640
    assert _names(folder) == ["app.conf"]


def test_passed_check_without_backup_leaves_no_extra_file(folder: Path) -> None:
    target = folder / "app.conf"
    target.write_text("old\n")

    proc = _run(
        build_file_write_script(str(target), "new\n", backup=False, validate_command="true")
    )
    result = parse_file_write_output(
        str(target), proc.stdout, proc.returncode, backup=False, validated=True
    )

    assert result["written"] is True
    assert result["validated"] is True
    assert result["rolled_back"] is False
    assert result["backup_path"] is None
    assert target.read_text() == "new\n"
    assert _names(folder) == ["app.conf"]


def test_passed_check_with_backup_names_the_backup(folder: Path) -> None:
    target = folder / "app.conf"
    target.write_text("old\n")

    proc = _run(build_file_write_script(str(target), "new\n", backup=True, validate_command="true"))
    result = parse_file_write_output(
        str(target), proc.stdout, proc.returncode, backup=True, validated=True
    )

    assert result["written"] is True
    assert result["backup_path"] == f"{target}.meho.bak"
    assert target.read_text() == "new\n"
    assert (folder / "app.conf.meho.bak").read_text() == "old\n"
    assert _names(folder) == ["app.conf", "app.conf.meho.bak"]


@pytest.mark.parametrize("backup", [True, False])
def test_new_file_with_a_failing_check_leaves_no_file(folder: Path, backup: bool) -> None:
    target = folder / "new.conf"

    proc = _run(
        build_file_write_script(str(target), "bad\n", backup=backup, validate_command="false")
    )
    result = parse_file_write_output(
        str(target), proc.stdout, proc.returncode, backup=backup, validated=True
    )

    assert result["written"] is False
    assert result["rolled_back"] is True
    assert result["backup_path"] is None
    assert _names(folder) == []


def test_new_file_that_cannot_be_removed_is_an_error(tmp_path: Path) -> None:
    """A new file that stays after a failed check is never called "rolled back"."""
    work = tmp_path / "etc"
    work.mkdir()
    target = work / "new.conf"
    env = _fake_tool(tmp_path, "rm", "exit 1")

    proc = _run(
        build_file_write_script(str(target), "bad\n", backup=False, validate_command="false"),
        env=env,
    )

    assert proc.returncode == 5
    assert "===MEHO_WRITE_VALIDATE_FAILED===" not in proc.stdout
    assert target.read_text() == "bad\n"
    with pytest.raises(LinuxWriteOwnMessageError) as raised:
        parse_file_write_output(
            str(target), proc.stdout, proc.returncode, backup=False, validated=True
        )
    assert str(raised.value) == (
        "validate failed and the new file could not be removed: MEHO has not checked what "
        "the file holds now"
    )


@pytest.mark.parametrize("backup", [True, False])
@pytest.mark.parametrize("validate_command", [None, "true", "false"])
def test_a_folder_as_the_path_is_refused_and_not_changed(
    folder: Path, backup: bool, validate_command: str | None
) -> None:
    target = folder / "conf.d"
    target.mkdir()
    (target / "a.conf").write_text("a\n")

    proc = _run(
        build_file_write_script(
            str(target), "new\n", backup=backup, validate_command=validate_command
        )
    )

    assert proc.returncode == 4
    assert _names(folder) == ["conf.d"]
    assert _names(target) == ["a.conf"]
    assert (target / "a.conf").read_text() == "a\n"
    with pytest.raises(LinuxWriteOwnMessageError) as raised:
        parse_file_write_output(
            str(target),
            proc.stdout,
            proc.returncode,
            backup=backup,
            validated=validate_command is not None,
        )
    assert str(raised.value) == _NOT_REGULAR_SENTENCE


def test_old_file_that_cannot_be_kept_stops_the_write(tmp_path: Path) -> None:
    """Without a backup, a failed copy for the check stops before the new content is written."""
    work = tmp_path / "etc"
    work.mkdir()
    target = work / "app.conf"
    target.write_text("old\n")
    env = _fake_tool(tmp_path, "cp", "exit 1")

    proc = _run(
        build_file_write_script(str(target), "new\n", backup=False, validate_command="true"),
        env=env,
    )

    assert proc.returncode == 4
    assert target.read_text() == "old\n"
    assert _names(work) == ["app.conf"]
    with pytest.raises(LinuxWriteOwnMessageError) as raised:
        parse_file_write_output(
            str(target), proc.stdout, proc.returncode, backup=False, validated=True
        )
    assert str(raised.value) == (
        "the old content could not be kept for the time of the check, so the file was not changed"
    )


def test_second_write_during_the_check_does_not_break_the_restore(
    folder: Path, tmp_path: Path
) -> None:
    """A second write that starts inside the check of the first one is refused."""
    target = folder / "app.conf"
    target.write_text("old\n")
    second_file = tmp_path / "second.sh"
    second_file.write_text(
        build_file_write_script(str(target), "second\n", backup=True, validate_command="true")
    )
    second_out = tmp_path / "second.out"
    # The check of the first write runs a full second write, then fails.
    first = build_file_write_script(
        str(target),
        "first\n",
        backup=True,
        validate_command=f"bash {second_file} > {second_out}; false",
    )

    proc = _run(first)
    result = parse_file_write_output(
        str(target), proc.stdout, proc.returncode, backup=True, validated=True
    )

    assert proc.returncode == 3
    assert result["rolled_back"] is True
    assert result["backup_path"] is None
    assert second_out.read_text().splitlines() == ["===MEHO_WRITE_BUSY==="]
    with pytest.raises(LinuxWriteOwnMessageError) as raised:
        parse_file_write_output(str(target), second_out.read_text(), 4, backup=True, validated=True)
    assert str(raised.value) == _BUSY_SENTENCE
    assert target.read_text() == "old\n"
    assert _names(folder) == ["app.conf"]


def test_backup_that_cannot_be_put_in_place_is_an_error(tmp_path: Path) -> None:
    """The answer names a backup only after the move to the backup name has worked."""
    work = tmp_path / "etc"
    work.mkdir()
    target = work / "app.conf"
    target.write_text("old\n")
    env = _fake_tool(tmp_path, "mv", 'case "$3" in *.meho.bak) exit 1;; esac\nexec $REAL "$@"')

    proc = _run(
        build_file_write_script(str(target), "new\n", backup=True, validate_command="true"),
        env=env,
    )

    assert proc.returncode == 6
    assert "===MEHO_WRITE_BACKUP_MADE===" not in proc.stdout
    assert "===MEHO_WRITE_OK===" not in proc.stdout
    assert target.read_text() == "new\n"
    kept = [p for p in work.iterdir() if p.name.startswith(".meho-keep.")]
    assert [p.read_text() for p in kept] == ["old\n"]
    with pytest.raises(LinuxWriteOwnMessageError) as raised:
        parse_file_write_output(
            str(target), proc.stdout, proc.returncode, backup=True, validated=True
        )
    assert str(raised.value) == (
        "the new content is written and the check passed, but the backup could not be put "
        f"in its place: {_KEPT_THERE}"
    )


def test_validator_output_never_reads_as_a_status_line(tmp_path: Path) -> None:
    """A validator that prints the status text cannot fake a backup or a rollback."""
    target = tmp_path / "new.conf"
    validator = "echo ===MEHO_WRITE_BACKUP_MADE===; echo ===MEHO_WRITE_VALIDATE_FAILED==="

    proc = _run(
        build_file_write_script(str(target), "x\n", backup=True, validate_command=validator)
    )
    result = parse_file_write_output(
        str(target), proc.stdout, proc.returncode, backup=True, validated=True
    )

    assert "===MEHO_WRITE_BACKUP_MADE===" in proc.stderr
    assert result["written"] is True
    assert result["rolled_back"] is False
    assert result["backup_path"] is None
    assert not (tmp_path / "new.conf.meho.bak").exists()


def test_failed_rollback_restores_the_original_mode(tmp_path: Path) -> None:
    target = tmp_path / "named.conf"
    target.write_text("good\n")
    target.chmod(0o644)

    proc = _run(
        build_file_write_script(str(target), "bad\n", backup=True, validate_command="false")
    )

    assert proc.returncode == 3
    assert "===MEHO_WRITE_VALIDATE_FAILED===" in proc.stdout
    assert target.read_text() == "good\n"
    assert _mode(target) == 0o644


def test_mode_copy_failure_stops_before_the_rename(tmp_path: Path) -> None:
    """When the mode cannot be copied, the original file must stay untouched."""
    target = tmp_path / "zone.db"
    target.write_text("original\n")
    target.chmod(0o644)

    # A fake chmod that allows only the first ``chmod 0600`` and fails the copy.
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_chmod = fake_bin / "chmod"
    real_chmod = shutil.which("chmod")
    assert real_chmod is not None
    fake_chmod.write_text(
        f'#!/bin/sh\nif [ "$1" = 0600 ]; then exec {real_chmod} "$@"; fi\nexit 1\n'
    )
    fake_chmod.chmod(0o755)
    env = {**os.environ, "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}"}

    script = build_file_write_script(str(target), "replaced\n", backup=False, validate_command=None)
    proc = _run(script, env=env)

    assert proc.returncode == 4
    assert "===MEHO_WRITE_ERR:mode===" in proc.stderr
    assert "===MEHO_WRITE_OK===" not in proc.stdout
    assert target.read_text() == "original\n"
    assert _mode(target) == 0o644
    assert _leftover_temp_files(tmp_path) == []

    result = parse_file_write_output(
        str(target), proc.stdout, proc.returncode, backup=False, validated=False
    )
    assert result["written"] is False
    assert result["error"] == "atomic file write did not complete"


def test_a_write_that_passed_its_check_is_not_undone_by_an_overlapping_write(
    folder: Path, tmp_path: Path
) -> None:
    """A second write during the check of a first write either keeps its content or is refused."""
    target = folder / "app.conf"
    target.write_text("old\n")
    second_file = tmp_path / "second.sh"
    second_file.write_text(
        build_file_write_script(str(target), "second\n", backup=True, validate_command="true")
    )
    second_out = tmp_path / "second.out"
    # The check of the first write runs a full second write (with a time limit, so a
    # second write that waits cannot hang the test), then fails.
    first = build_file_write_script(
        str(target),
        "first\n",
        backup=True,
        validate_command=f"timeout 10 bash {second_file} > {second_out}; false",
    )

    proc = _run(first)

    assert proc.returncode == 3
    if "===MEHO_WRITE_OK===" in second_out.read_text():
        # The second write was told it worked, so its content must still be there.
        assert target.read_text() == "second\n"
    else:
        assert target.read_text() == "old\n"


def test_a_write_without_a_check_is_refused_while_the_lock_is_held(
    folder: Path, lock_file: Path
) -> None:
    """A refused write changes nothing; the same write works when the lock is free."""
    target = folder / "app.conf"
    target.write_text("old\n")
    script = build_file_write_script(str(target), "new\n", backup=True, validate_command=None)
    held = _hold_lock(lock_file, os.O_WRONLY | os.O_CREAT)
    try:
        proc = _run(script)

        assert proc.returncode == 4
        assert proc.stdout.splitlines() == ["===MEHO_WRITE_BUSY==="]
        assert target.read_text() == "old\n"
        assert _names(folder) == ["app.conf"]
        with pytest.raises(LinuxWriteOwnMessageError) as raised:
            parse_file_write_output(
                str(target), proc.stdout, proc.returncode, backup=True, validated=False
            )
        assert str(raised.value) == _BUSY_SENTENCE
        assert raised.value.remediation == "Send the same call again."
        assert str(target) not in str(raised.value)
    finally:
        os.close(held)

    proc = _run(script)

    assert proc.returncode == 0, proc.stderr
    assert target.read_text() == "new\n"
    assert (folder / "app.conf.meho.bak").read_text() == "old\n"


def test_a_second_write_waits_for_a_short_first_write(folder: Path) -> None:
    """The second write starts after the first has ended, so its backup is the first content."""
    target = folder / "app.conf"
    target.write_text("old\n")
    first = _start(
        build_file_write_script(str(target), "first\n", backup=True, validate_command="sleep 2")
    )
    try:
        # The first write holds the lock from before its content is in place.
        _wait_for_content(target, "first\n")

        second = _run(
            build_file_write_script(str(target), "second\n", backup=True, validate_command="true")
        )
        first_out, _ = first.communicate(timeout=10)
    finally:
        first.kill()

    assert first.returncode == 0
    assert "===MEHO_WRITE_OK===" in first_out
    assert second.returncode == 0, second.stderr
    assert "===MEHO_WRITE_OK===" in second.stdout
    assert target.read_text() == "second\n"
    assert (folder / "app.conf.meho.bak").read_text() == "first\n"
    assert _names(folder) == ["app.conf", "app.conf.meho.bak"]


def test_a_second_write_after_the_first_ended_works(folder: Path) -> None:
    target = folder / "app.conf"
    target.write_text("old\n")

    first = _run(
        build_file_write_script(str(target), "first\n", backup=True, validate_command="false")
    )
    second = _run(
        build_file_write_script(str(target), "second\n", backup=True, validate_command="true")
    )
    result = parse_file_write_output(
        str(target), second.stdout, second.returncode, backup=True, validated=True
    )

    assert first.returncode == 3
    assert second.returncode == 0, second.stderr
    assert result["written"] is True
    assert target.read_text() == "second\n"
    assert (folder / "app.conf.meho.bak").read_text() == "old\n"
    assert _names(folder) == ["app.conf", "app.conf.meho.bak"]


def test_a_process_the_check_leaves_running_does_not_hold_the_lock(folder: Path) -> None:
    """The lock ends with the write, also when its check started a process that lives on."""
    target = folder / "app.conf"
    target.write_text("old\n")
    # Longer than the wait for the lock: a lock held by this process would refuse the second write.
    validator = "sleep 8 > /dev/null 2>&1 &"

    first = _run(
        build_file_write_script(str(target), "first\n", backup=False, validate_command=validator)
    )
    second = _run(
        build_file_write_script(str(target), "second\n", backup=False, validate_command=None)
    )

    assert first.returncode == 0, first.stderr
    assert second.returncode == 0, second.stderr
    assert "===MEHO_WRITE_OK===" in second.stdout
    assert target.read_text() == "second\n"


def test_a_host_without_flock_is_refused_before_any_change(tmp_path: Path) -> None:
    work = tmp_path / "etc"
    work.mkdir()
    target = work / "app.conf"
    target.write_text("old\n")
    # A PATH with the two tools the script needs before the lock, and no flock.
    bare_bin = tmp_path / "bin"
    bare_bin.mkdir()
    for tool in ("bash", "dirname"):
        real = shutil.which(tool)
        assert real is not None
        (bare_bin / tool).symlink_to(real)

    proc = _run(
        build_file_write_script(str(target), "new\n", backup=True, validate_command="true"),
        env={**os.environ, "PATH": str(bare_bin)},
    )

    assert proc.returncode == 4
    assert proc.stdout.splitlines() == ["===MEHO_WRITE_NO_LOCK_TOOL==="]
    assert target.read_text() == "old\n"
    assert _names(work) == ["app.conf"]
    with pytest.raises(LinuxWriteOwnMessageError) as raised:
        parse_file_write_output(
            str(target), proc.stdout, proc.returncode, backup=True, validated=True
        )
    assert str(raised.value) == (
        "the host has no flock tool, and a write needs it to keep two writes to one host "
        "apart, so nothing was changed"
    )


@pytest.mark.parametrize("validate_command", [None, "true"])
def test_a_link_to_the_backup_name_keeps_the_old_content(
    folder: Path, validate_command: str | None
) -> None:
    """When the path is a link to its own backup name, the write is refused and changes nothing."""
    backup = folder / "app.conf.meho.bak"
    backup.write_text("old\n")
    target = folder / "app.conf"
    target.symlink_to("app.conf.meho.bak")

    proc = _run(
        build_file_write_script(
            str(target), "new\n", backup=True, validate_command=validate_command
        )
    )

    assert proc.returncode == 4
    assert proc.stdout.splitlines() == ["===MEHO_WRITE_NOT_A_REGULAR_FILE==="]
    assert _names(folder) == ["app.conf", "app.conf.meho.bak"]
    assert os.readlink(target) == "app.conf.meho.bak"
    assert not backup.is_symlink()
    assert backup.read_text() == "old\n"


def _state(directory: Path) -> dict[str, str]:
    """Each name in *directory* with where it points (a link) or what it holds."""
    state = {}
    for p in sorted(directory.iterdir()):
        if p.is_symlink():
            state[p.name] = "-> " + os.readlink(p)
        elif p.is_dir():
            state[p.name] = "<folder> " + ",".join(_names(p))
        else:
            state[p.name] = p.read_text()
    return state


_LINK_KINDS = ("own-backup", "other-file", "outside-the-roots", "folder", "nowhere")


def _make_link(kind: str, folder: Path, outside: Path) -> None:
    """Put at ``folder/app.conf`` a link of *kind*, with the things it points to."""
    target = folder / "app.conf"
    if kind == "own-backup":
        (folder / "app.conf.meho.bak").write_text("old\n")
        target.symlink_to("app.conf.meho.bak")
    elif kind == "other-file":
        (folder / "other.conf").write_text("other\n")
        target.symlink_to("other.conf")
    elif kind == "outside-the-roots":
        target.symlink_to(outside / "outside.conf")
    elif kind == "folder":
        (folder / "conf.d").mkdir()
        (folder / "conf.d" / "a.conf").write_text("a\n")
        target.symlink_to("conf.d")
    else:
        target.symlink_to("missing")


@pytest.mark.parametrize("validate_command", [None, "true", "false"])
@pytest.mark.parametrize("backup", [True, False])
@pytest.mark.parametrize("kind", _LINK_KINDS)
def test_a_link_at_the_path_is_refused_and_changes_nothing_on_either_side(
    folder: Path,
    tmp_path_factory: pytest.TempPathFactory,
    kind: str,
    backup: bool,
    validate_command: str | None,
) -> None:
    """Only a regular file is written. A link at the path, of any kind, is refused."""
    outside = tmp_path_factory.mktemp("outside")
    (outside / "outside.conf").write_text("outside\n")
    _make_link(kind, folder, outside)
    before = (_state(folder), _state(outside))

    proc = _run(
        build_file_write_script(
            str(folder / "app.conf"), "new\n", backup=backup, validate_command=validate_command
        )
    )

    assert proc.returncode == 4
    assert proc.stdout.splitlines() == ["===MEHO_WRITE_NOT_A_REGULAR_FILE==="]
    assert (_state(folder), _state(outside)) == before
    with pytest.raises(LinuxWriteOwnMessageError) as raised:
        parse_file_write_output(
            str(folder / "app.conf"),
            proc.stdout,
            proc.returncode,
            backup=backup,
            validated=validate_command is not None,
        )
    assert str(raised.value) == _NOT_REGULAR_SENTENCE


def test_a_folder_made_at_the_path_during_a_failed_check_is_a_restore_error(
    folder: Path,
) -> None:
    """The kept file is never moved into a folder, and the answer never says "rolled back"."""
    target = folder / "app.conf"
    target.write_text("old\n")
    validator = 'rm -f "$MEHO_FILE" && mkdir "$MEHO_FILE"; false'

    proc = _run(
        build_file_write_script(str(target), "bad\n", backup=False, validate_command=validator)
    )

    assert proc.returncode == 5
    assert proc.stdout.splitlines() == [
        "===MEHO_WRITE_RESTORE_FAILED_FOLDER===",
    ]
    kept = [p for p in folder.iterdir() if p.name.startswith(".meho-keep.")]
    assert [p.read_text() for p in kept] == ["old\n"]
    assert _names(target) == []
    with pytest.raises(LinuxWriteOwnMessageError) as raised:
        parse_file_write_output(
            str(target), proc.stdout, proc.returncode, backup=False, validated=True
        )
    # The error says what is true: a folder has the name, and where the old content is.
    assert str(raised.value) == (
        "validate failed and the old content could not be put back: a folder has the name "
        f"of the file now, and {_KEPT_THERE}"
    )


def test_a_restore_that_fails_with_a_file_at_the_path_does_not_say_what_the_file_holds(
    tmp_path: Path,
) -> None:
    work = tmp_path / "etc"
    work.mkdir()
    target = work / "app.conf"
    target.write_text("old\n")
    # The check puts its own content at the path and fails. Then the move back fails.
    validator = 'echo other > "$MEHO_FILE"; false'
    env = _fake_tool(tmp_path, "mv", 'case "$2" in *.meho-keep.*) exit 1;; esac\nexec $REAL "$@"')

    proc = _run(
        build_file_write_script(str(target), "bad\n", backup=False, validate_command=validator),
        env=env,
    )

    assert proc.returncode == 5
    assert proc.stdout.splitlines() == ["===MEHO_WRITE_RESTORE_FAILED==="]
    assert target.read_text() == "other\n"
    kept = [p for p in work.iterdir() if p.name.startswith(".meho-keep.")]
    assert [p.read_text() for p in kept] == ["old\n"]
    with pytest.raises(LinuxWriteOwnMessageError) as raised:
        parse_file_write_output(
            str(target), proc.stdout, proc.returncode, backup=False, validated=True
        )
    assert str(raised.value) == (
        "validate failed and the old content could not be put back: MEHO has not checked "
        f"what the file holds now, and {_KEPT_THERE}"
    )


def test_a_restore_that_fails_with_nothing_at_the_path_says_so(tmp_path: Path) -> None:
    work = tmp_path / "etc"
    work.mkdir()
    target = work / "app.conf"
    target.write_text("old\n")
    validator = 'rm -f "$MEHO_FILE"; false'
    env = _fake_tool(tmp_path, "mv", 'case "$2" in *.meho-keep.*) exit 1;; esac\nexec $REAL "$@"')

    proc = _run(
        build_file_write_script(str(target), "bad\n", backup=False, validate_command=validator),
        env=env,
    )

    assert proc.returncode == 5
    assert proc.stdout.splitlines() == [
        "===MEHO_WRITE_RESTORE_FAILED_NOTHING===",
    ]
    assert not target.exists()
    kept = [p for p in work.iterdir() if p.name.startswith(".meho-keep.")]
    assert [p.read_text() for p in kept] == ["old\n"]
    with pytest.raises(LinuxWriteOwnMessageError) as raised:
        parse_file_write_output(
            str(target), proc.stdout, proc.returncode, backup=False, validated=True
        )
    assert str(raised.value) == (
        "validate failed and the old content could not be put back: nothing has the name "
        f"of the file now, and {_KEPT_THERE}"
    )


def test_a_new_file_that_the_check_turned_into_a_folder_is_not_called_a_file(
    folder: Path,
) -> None:
    target = folder / "new.conf"
    validator = 'rm -f "$MEHO_FILE" && mkdir "$MEHO_FILE"; false'

    proc = _run(
        build_file_write_script(str(target), "bad\n", backup=False, validate_command=validator)
    )

    assert proc.returncode == 5
    assert proc.stdout.splitlines() == [
        "===MEHO_WRITE_REMOVE_FAILED_FOLDER===",
    ]
    assert target.is_dir()
    with pytest.raises(LinuxWriteOwnMessageError) as raised:
        parse_file_write_output(
            str(target), proc.stdout, proc.returncode, backup=False, validated=True
        )
    assert str(raised.value) == (
        "validate failed and the new file could not be removed: a folder has the name of "
        "the file now"
    )


def test_a_folder_made_at_the_path_before_the_move_gets_no_file_moved_into_it(
    tmp_path: Path,
) -> None:
    """The new content goes to the exact path, never into a folder that is at the path."""
    work = tmp_path / "etc"
    work.mkdir()
    target = work / "new.conf"
    # The folder appears after the script looked at the path and before it moves the content.
    env = _fake_tool(tmp_path, "mktemp", f'mkdir "{target}"\nexec $REAL "$@"')

    proc = _run(
        build_file_write_script(str(target), "new\n", backup=False, validate_command=None),
        env=env,
    )

    assert proc.returncode == 4
    assert "===MEHO_WRITE_OK===" not in proc.stdout
    assert _names(target) == []
    assert _names(work) == ["new.conf"]


def test_a_kept_copy_that_cannot_be_removed_is_not_a_success(tmp_path: Path) -> None:
    """With no backup asked, a passed check must not report success while the old copy stays."""
    work = tmp_path / "etc"
    work.mkdir()
    target = work / "app.conf"
    target.write_text("old\n")
    env = _fake_tool(tmp_path, "rm", 'case "$2" in *.meho-keep.*) exit 1;; esac\nexec $REAL "$@"')

    proc = _run(
        build_file_write_script(str(target), "new\n", backup=False, validate_command="true"),
        env=env,
    )

    kept = [p for p in work.iterdir() if p.name.startswith(".meho-keep.")]
    assert [p.read_text() for p in kept] == ["old\n"]
    assert "===MEHO_WRITE_OK===" not in proc.stdout
    assert proc.returncode == 6
    assert target.read_text() == "new\n"
    with pytest.raises(LinuxWriteOwnMessageError) as raised:
        parse_file_write_output(
            str(target), proc.stdout, proc.returncode, backup=False, validated=True
        )
    assert str(raised.value) == (
        "the new content is in place and the check passed, but a copy of the old content "
        f"could not be removed: {_KEPT_THERE}"
    )
    assert str(target) not in str(raised.value)


def test_a_write_to_another_folder_of_the_host_is_refused_after_the_wait(
    tmp_path: Path, folder: Path
) -> None:
    """One lock per host: a write to another folder waits, and is then refused."""
    target = folder / "app.conf"
    target.write_text("old\n")
    other_folder = tmp_path / "opt"
    other_folder.mkdir()
    other = other_folder / "other.conf"
    other.write_text("other old\n")
    # The check of the first write runs longer than the wait for the lock.
    first = _start(
        build_file_write_script(str(target), "first\n", backup=False, validate_command="sleep 9")
    )
    try:
        _wait_for_content(target, "first\n")

        started = time.monotonic()
        second = _run(
            build_file_write_script(str(other), "second\n", backup=True, validate_command=None)
        )
        waited = time.monotonic() - started
        first_out, _ = first.communicate(timeout=20)
    finally:
        first.kill()

    assert second.returncode == 4
    assert second.stdout.splitlines() == ["===MEHO_WRITE_BUSY==="]
    assert waited >= 5
    assert other.read_text() == "other old\n"
    assert _names(other_folder) == ["other.conf"]
    assert first.returncode == 0
    assert "===MEHO_WRITE_OK===" in first_out


def test_a_second_write_to_another_folder_waits_for_a_short_first_write(
    tmp_path: Path, folder: Path
) -> None:
    target = folder / "app.conf"
    target.write_text("old\n")
    other_folder = tmp_path / "opt"
    other_folder.mkdir()
    other = other_folder / "other.conf"
    done = tmp_path / "first-check-done"
    first = _start(
        build_file_write_script(
            str(target), "first\n", backup=False, validate_command=f"sleep 2; touch {done}"
        )
    )
    try:
        _wait_for_content(target, "first\n")

        # The check of the second write sees that the first check has ended.
        second = _run(
            build_file_write_script(
                str(other), "second\n", backup=False, validate_command=f"test -e {done}"
            )
        )
        first.communicate(timeout=10)
    finally:
        first.kill()

    assert first.returncode == 0
    assert second.returncode == 0, second.stderr
    assert "===MEHO_WRITE_OK===" in second.stdout
    assert other.read_text() == "second\n"


def test_a_path_link_that_moves_during_a_failed_check_lets_no_second_write_in(
    tmp_path: Path,
) -> None:
    """A second write cannot land while the first script runs, so no rollback removes its file."""
    release_a = tmp_path / "release-a"
    release_b = tmp_path / "release-b"
    release_a.mkdir()
    release_b.mkdir()
    current = tmp_path / "current"
    current.symlink_to(release_a)
    path = current / "new.conf"
    second_script = build_file_write_script(
        str(path), "second\n", backup=False, validate_command="true"
    )
    second_file = tmp_path / "second.sh"
    second_file.write_text(second_script)
    second_out = tmp_path / "second.out"
    # The check moves the link to the other folder, runs a full second write to the
    # same path (with a time limit above the wait for the lock), and fails.
    validator = (
        f"ln -sfn {release_b} {current}; timeout 20 bash {second_file} > {second_out}; false"
    )

    first = _run(
        build_file_write_script(str(path), "first\n", backup=False, validate_command=validator)
    )

    assert first.returncode == 3
    # The second write was refused, and nothing of it is in the folder the link names now.
    assert second_out.read_text().splitlines() == ["===MEHO_WRITE_BUSY==="]
    assert _names(release_b) == []

    # The first script has ended: the same second write lands, and its file stays.
    second = _run(second_script)

    assert second.returncode == 0, second.stderr
    assert "===MEHO_WRITE_OK===" in second.stdout
    assert (release_b / "new.conf").read_text() == "second\n"


def test_a_lock_on_the_folder_of_the_file_does_not_stop_the_write(folder: Path) -> None:
    """The write takes the lock of the host. A lock that someone holds on the folder is not it."""
    target = folder / "app.conf"
    target.write_text("old\n")
    held = _hold_lock(folder, os.O_RDONLY)
    try:
        proc = _run(
            build_file_write_script(str(target), "new\n", backup=False, validate_command="true")
        )
    finally:
        os.close(held)

    assert proc.returncode == 0, proc.stderr
    assert "===MEHO_WRITE_OK===" in proc.stdout
    assert target.read_text() == "new\n"


def test_the_lock_file_has_mode_0600_and_is_open_for_writing(
    tmp_path: Path, folder: Path, lock_file: Path
) -> None:
    target = folder / "app.conf"
    target.write_text("old\n")
    # A lock file that is there with a wider mode gets mode 0600 too.
    lock_file.write_text("")
    lock_file.chmod(0o644)
    seen = tmp_path / "seen"
    # The check runs under the script's shell ($PPID), which holds the lock on descriptor 9.
    validator = f"readlink /proc/$PPID/fd/9 > {seen}; grep ^flags: /proc/$PPID/fdinfo/9 >> {seen}"

    proc = _run(
        build_file_write_script(str(target), "new\n", backup=False, validate_command=validator)
    )

    assert proc.returncode == 0, proc.stderr
    assert _mode(lock_file) == 0o600
    opened_file, flags_line = seen.read_text().splitlines()
    assert opened_file == str(lock_file)
    assert int(flags_line.split()[1], 8) & os.O_ACCMODE == os.O_WRONLY
    assert _names(folder) == ["app.conf"]


def test_a_new_lock_file_is_made_with_mode_0600(folder: Path, lock_file: Path) -> None:
    target = folder / "app.conf"

    proc = _run(build_file_write_script(str(target), "new\n", backup=True, validate_command=None))

    assert proc.returncode == 0, proc.stderr
    assert _mode(lock_file) == 0o600
    assert lock_file.read_text() == ""


def test_a_lock_file_that_cannot_be_opened_for_writing_is_refused(
    folder: Path, lock_file: Path
) -> None:
    target = folder / "app.conf"
    target.write_text("old\n")
    # A folder at the place of the lock file: also root cannot open it for writing.
    lock_file.mkdir()

    proc = _run(build_file_write_script(str(target), "new\n", backup=True, validate_command="true"))

    assert proc.returncode == 4
    assert proc.stdout.splitlines() == ["===MEHO_WRITE_NO_LOCK_FILE==="]
    assert target.read_text() == "old\n"
    assert _names(folder) == ["app.conf"]
    with pytest.raises(LinuxWriteOwnMessageError) as raised:
        parse_file_write_output(
            str(target), proc.stdout, proc.returncode, backup=True, validated=True
        )
    assert str(raised.value) == (
        "the lock file of linux.file.write on the host (/root/.meho-file-write.lock) could "
        "not be opened for writing, so nothing was changed"
    )
    assert str(target) not in str(raised.value)


def test_the_lock_is_held_until_the_script_ends_also_when_its_caller_is_gone(
    tmp_path: Path, folder: Path
) -> None:
    target = folder / "app.conf"
    target.write_text("old\n")
    done = tmp_path / "first-check-done"
    first_file = tmp_path / "first.sh"
    first_file.write_text(
        build_file_write_script(
            str(target), "first\n", backup=False, validate_command=f"sleep 9; touch {done}"
        )
    )
    second = build_file_write_script(str(target), "second\n", backup=False, validate_command=None)

    # The caller starts the write and ends at once. The script runs on without it.
    caller = _run(f"bash {first_file} > /dev/null 2>&1 &")
    assert caller.returncode == 0
    _wait_for_content(target, "first\n")

    refused = _run(second)

    assert not done.exists()
    assert refused.returncode == 4
    assert refused.stdout.splitlines() == ["===MEHO_WRITE_BUSY==="]
    assert target.read_text() == "first\n"

    deadline = time.monotonic() + 20
    while not done.exists():
        assert time.monotonic() < deadline
        time.sleep(0.05)
    # The first script has ended: the lock is free again.
    passed = _run(second)

    assert passed.returncode == 0, passed.stderr
    assert target.read_text() == "second\n"


def _content(directory: Path) -> dict[str, str]:
    """Each name in *directory* with what it holds (a folder is "<folder>")."""
    return {
        p.name: p.read_text() if p.is_file() else "<folder>" for p in sorted(directory.iterdir())
    }


@pytest.fixture
def releases(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Two folders and a link ``current`` that points to the first one."""
    release_a = tmp_path / "release-a"
    release_b = tmp_path / "release-b"
    release_a.mkdir()
    release_b.mkdir()
    current = tmp_path / "current"
    current.symlink_to(release_a)
    return release_a, release_b, current


@pytest.mark.parametrize("file_is_there", [True, False])
def test_a_failed_check_that_moves_the_path_link_rolls_back_in_the_folder_of_the_start(
    releases: tuple[Path, Path, Path], file_is_there: bool
) -> None:
    """The rollback works in the real folder of the start, not where the link points later."""
    release_a, release_b, current = releases
    if file_is_there:
        (release_a / "app.conf").write_text("old\n")
    (release_b / "app.conf").write_text("other\n")
    before = _content(release_a)
    path = current / "app.conf"
    validator = f"ln -sfn {release_b} {current}; false"

    proc = _run(
        build_file_write_script(str(path), "bad\n", backup=False, validate_command=validator)
    )
    result = parse_file_write_output(
        str(path), proc.stdout, proc.returncode, backup=False, validated=True
    )

    assert proc.returncode == 3
    assert result["rolled_back"] is True
    # The file of the second folder is untouched, and the first folder has its old state back.
    assert _content(release_b) == {"app.conf": "other\n"}
    assert _content(release_a) == before


_LINK_SWITCH_STEPS = ("before-the-lock", "after-the-real-folder", "in-the-check", "at-the-rollback")


@pytest.mark.parametrize("step", _LINK_SWITCH_STEPS)
@pytest.mark.parametrize("other_folder_has_the_file", [False, True])
@pytest.mark.parametrize("file_is_there", [False, True])
def test_a_path_link_that_moves_at_any_step_changes_no_file_outside_the_real_folder(
    tmp_path: Path,
    releases: tuple[Path, Path, Path],
    step: str,
    other_folder_has_the_file: bool,
    file_is_there: bool,
) -> None:
    """The link moves at one step of a write with a failing check. Both folders stay as they were.

    The real folder is the one the link names when the script finds it, right after the lock.
    """
    release_a, release_b, current = releases
    if file_is_there:
        (release_a / "app.conf").write_text("old\n")
    if other_folder_has_the_file:
        (release_b / "app.conf").write_text("other\n")
    before_a, before_b = _content(release_a), _content(release_b)
    switch = f"ln -sfn {release_b} {current}"
    seen = tmp_path / "seen"
    env = None
    if step == "before-the-lock":
        env = _fake_tool(tmp_path, "flock", f'{switch}\nexec $REAL "$@"')
    elif step == "after-the-real-folder":
        # The script makes its first temp name after it has found the real folder.
        env = _fake_tool(tmp_path, "mktemp", f'{switch}\nexec $REAL "$@"')
    elif step == "at-the-rollback":
        # The rollback moves the saved copy back, or removes the new file.
        _fake_tool(tmp_path, "mv", f'case "$2" in *.meho-keep.*) {switch};; esac\nexec $REAL "$@"')
        env = _fake_tool(
            tmp_path, "rm", f'case "$2" in */app.conf) {switch};; esac\nexec $REAL "$@"'
        )
    in_check = f"{switch}; " if step == "in-the-check" else ""
    validator = f'{in_check}echo "$MEHO_FILE" > {seen}; cat "$MEHO_FILE" >> {seen}; false'
    path = current / "app.conf"

    proc = _run(
        build_file_write_script(str(path), "new\n", backup=False, validate_command=validator),
        env=env,
    )
    result = parse_file_write_output(
        str(path), proc.stdout, proc.returncode, backup=False, validated=True
    )

    real = release_b if step == "before-the-lock" else release_a
    # The link did move, and the check saw the new content in the real folder.
    assert os.readlink(current) == str(release_b)
    assert seen.read_text() == f"{real}/app.conf\nnew\n"
    assert proc.returncode == 3
    assert result["rolled_back"] is True
    assert _content(release_a) == before_a
    assert _content(release_b) == before_b


@pytest.mark.parametrize(
    ("lock_folder_is_in_a_write_root", "status"),
    [(False, "===MEHO_WRITE_OUTSIDE_ROOTS==="), (True, "===MEHO_WRITE_IS_LOCK_FILE===")],
)
def test_a_parent_link_to_the_folder_of_the_lock_file_is_refused_and_the_lock_stays(
    tmp_path: Path,
    folder: Path,
    lock_file: Path,
    lock_folder_is_in_a_write_root: bool,
    status: str,
) -> None:
    roots = (str(tmp_path),)
    if lock_folder_is_in_a_write_root:
        roots += (str(lock_file.parent),)
    lock_file.write_text("")
    lock_before = lock_file.stat().st_ino
    link = folder / "link"
    link.symlink_to(lock_file.parent)
    check_ran = tmp_path / "check-ran"

    proc = _run(
        build_file_write_script(
            str(link / lock_file.name),
            "x\n",
            backup=False,
            validate_command=f"touch {check_ran}",
            write_roots=roots,
        )
    )

    assert proc.returncode == 4
    assert proc.stdout.splitlines() == [status]
    assert not check_ran.exists()
    # The lock file is still the same file, and nothing was made next to it.
    assert lock_file.stat().st_ino == lock_before
    assert lock_file.read_text() == ""
    assert _names(lock_file.parent) == [lock_file.name]

    # While a write runs, its lock is on that same file: a second call cannot take it.
    target = folder / "app.conf"
    first = _start(
        build_file_write_script(
            str(target), "first\n", backup=False, validate_command="sleep 1", write_roots=roots
        )
    )
    try:
        _wait_for_content(target, "first\n")
        second = subprocess.run(["flock", "-n", str(lock_file), "true"], check=False)
        first.communicate(timeout=10)
    finally:
        first.kill()

    assert second.returncode == 1
    assert first.returncode == 0
    assert lock_file.stat().st_ino == lock_before


def test_a_file_in_the_folder_of_the_lock_file_and_a_second_name_of_it_are_refused(
    tmp_path: Path, folder: Path, lock_file: Path
) -> None:
    """Also when the folder of the lock file is inside a write root."""
    roots = (str(tmp_path), str(lock_file.parent))
    lock_file.write_text("")
    lock_before = lock_file.stat().st_ino
    second_name = folder / "alias.conf"
    os.link(lock_file, second_name)

    for path in (lock_file, lock_file.parent / "other.conf", second_name):
        proc = _run(
            build_file_write_script(
                str(path), "x\n", backup=True, validate_command="true", write_roots=roots
            )
        )

        assert proc.returncode == 4
        assert proc.stdout.splitlines() == ["===MEHO_WRITE_IS_LOCK_FILE==="]
        with pytest.raises(LinuxWriteOwnMessageError) as raised:
            parse_file_write_output(
                str(path), proc.stdout, proc.returncode, backup=True, validated=True
            )
        assert str(raised.value) == (
            "the path leads to the lock file of linux.file.write or to its folder, so "
            "nothing was changed"
        )
        assert str(path) not in str(raised.value)
    assert _names(lock_file.parent) == [lock_file.name]
    assert _names(folder) == ["alias.conf"]
    assert second_name.stat().st_ino == lock_before
    assert lock_file.read_text() == ""


@pytest.mark.parametrize("file_is_there", [True, False])
@pytest.mark.parametrize("validate_command", [None, "true", "false"])
def test_a_parent_link_to_a_folder_outside_the_write_roots_is_refused(
    tmp_path_factory: pytest.TempPathFactory,
    folder: Path,
    file_is_there: bool,
    validate_command: str | None,
) -> None:
    outside = tmp_path_factory.mktemp("outside")
    if file_is_there:
        (outside / "app.conf").write_text("old\n")
    before = _content(outside)
    link = folder / "link"
    link.symlink_to(outside)
    path = link / "app.conf"

    proc = _run(
        build_file_write_script(str(path), "new\n", backup=True, validate_command=validate_command)
    )

    assert proc.returncode == 4
    assert proc.stdout.splitlines() == ["===MEHO_WRITE_OUTSIDE_ROOTS==="]
    assert _content(outside) == before
    assert _names(folder) == ["link"]
    with pytest.raises(LinuxWriteOwnMessageError) as raised:
        parse_file_write_output(
            str(path),
            proc.stdout,
            proc.returncode,
            backup=True,
            validated=validate_command is not None,
        )
    assert str(raised.value) == (
        "a link in the path leads to a folder outside the write roots, so nothing was changed"
    )
    assert str(outside) not in str(raised.value)


def test_a_folder_whose_name_only_starts_like_a_write_root_is_outside(tmp_path: Path) -> None:
    """The real folder is compared with the folder boundary: ``etc-other`` is not in ``etc``."""
    root = tmp_path / "etc"
    root.mkdir()
    neighbour = tmp_path / "etc-other"
    neighbour.mkdir()
    (root / "link").symlink_to(neighbour)

    proc = _run(
        build_file_write_script(
            str(root / "link" / "app.conf"),
            "new\n",
            backup=True,
            validate_command=None,
            write_roots=(str(root),),
        )
    )

    assert proc.returncode == 4
    assert proc.stdout.splitlines() == ["===MEHO_WRITE_OUTSIDE_ROOTS==="]
    assert _names(neighbour) == []


@pytest.mark.parametrize("validate_command", [None, "false"])
def test_a_path_that_is_a_write_root_itself_is_not_a_regular_file(
    tmp_path: Path, validate_command: str | None
) -> None:
    """A write to ``/etc`` itself: a folder, not a link that leads outside the write roots."""
    root = tmp_path / "etc"
    root.mkdir()
    (root / "a.conf").write_text("a\n")

    proc = _run(
        build_file_write_script(
            str(root),
            "new\n",
            backup=True,
            validate_command=validate_command,
            write_roots=(str(root),),
        )
    )

    assert proc.returncode == 4
    assert proc.stdout.splitlines() == ["===MEHO_WRITE_NOT_A_REGULAR_FILE==="]
    assert root.is_dir()
    assert _names(root) == ["a.conf"]
    assert (root / "a.conf").read_text() == "a\n"
    with pytest.raises(LinuxWriteOwnMessageError) as raised:
        parse_file_write_output(
            str(root),
            proc.stdout,
            proc.returncode,
            backup=True,
            validated=validate_command is not None,
        )
    assert str(raised.value) == _NOT_REGULAR_SENTENCE


def test_a_parent_link_to_another_folder_inside_the_write_roots_writes_in_the_real_folder(
    tmp_path: Path, folder: Path
) -> None:
    real = tmp_path / "opt"
    real.mkdir()
    (real / "app.conf").write_text("old\n")
    link = folder / "link"
    link.symlink_to(real)
    path = link / "app.conf"
    # The check gets the real path of the file.
    validator = f'test "$MEHO_FILE" = {real}/app.conf'

    proc = _run(
        build_file_write_script(str(path), "new\n", backup=True, validate_command=validator)
    )

    assert proc.returncode == 0, proc.stderr
    assert "===MEHO_WRITE_OK===" in proc.stdout
    assert _content(real) == {"app.conf": "new\n", "app.conf.meho.bak": "old\n"}
    assert _names(folder) == ["link"]


def test_a_write_root_that_is_a_link_is_resolved_like_the_folder_of_the_file(
    tmp_path: Path,
) -> None:
    real_root = tmp_path / "data"
    real_root.mkdir()
    root = tmp_path / "srv"
    root.symlink_to(real_root)

    proc = _run(
        build_file_write_script(
            str(root / "app.conf"),
            "new\n",
            backup=False,
            validate_command=None,
            write_roots=(str(root), str(tmp_path / "not-there")),
        )
    )

    assert proc.returncode == 0, proc.stderr
    assert _content(real_root) == {"app.conf": "new\n"}


def test_a_path_in_a_folder_that_is_not_there_changes_nothing(folder: Path) -> None:
    path = folder / "missing" / "app.conf"

    proc = _run(build_file_write_script(str(path), "new\n", backup=True, validate_command="true"))
    result = parse_file_write_output(
        str(path), proc.stdout, proc.returncode, backup=True, validated=True
    )

    assert proc.returncode == 4
    assert proc.stdout == ""
    assert result["written"] is False
    assert result["error"] == "atomic file write did not complete"
    assert _names(folder) == []


def test_the_check_runs_in_the_folder_where_the_script_started(
    tmp_path: Path, folder: Path
) -> None:
    target = folder / "app.conf"
    seen = tmp_path / "seen"

    proc = _run(
        build_file_write_script(
            str(target), "new\n", backup=False, validate_command=f"pwd -P > {seen}"
        )
    )

    assert proc.returncode == 0, proc.stderr
    assert seen.read_text() == f"{Path.cwd().resolve()}\n"


def test_the_restore_error_names_no_folder_from_the_host(
    releases: tuple[Path, Path, Path],
) -> None:
    """The link moves in the check. The copy stays in the folder where the write started.

    The error says that folder in fixed words: the path leads to another folder at the end.
    """
    release_a, release_b, current = releases
    (release_a / "app.conf").write_text("old\n")
    path = current / "app.conf"
    # The check moves the link, puts a folder in place of the file, and fails.
    validator = f'ln -sfn {release_b} {current}; rm -f "$MEHO_FILE"; mkdir "$MEHO_FILE"; false'

    proc = _run(
        build_file_write_script(str(path), "bad\n", backup=False, validate_command=validator)
    )

    assert proc.returncode == 5
    assert proc.stdout.splitlines() == [
        "===MEHO_WRITE_RESTORE_FAILED_FOLDER===",
    ]
    kept = [p for p in release_a.iterdir() if p.name.startswith(".meho-keep.")]
    assert [p.read_text() for p in kept] == ["old\n"]
    assert _names(release_b) == []
    with pytest.raises(LinuxWriteOwnMessageError) as raised:
        parse_file_write_output(
            str(path), proc.stdout, proc.returncode, backup=False, validated=True
        )
    assert str(raised.value) == (
        "validate failed and the old content could not be put back: a folder has the name "
        f"of the file now, and {_KEPT_THERE}"
    )
    for name in (release_a.name, release_b.name, current.name):
        assert name not in str(raised.value)


def test_the_saved_copy_stays_in_the_real_folder_when_the_check_renames_it(
    folder: Path,
) -> None:
    """The check gives the real folder a new name. The saved copy is there, under that name."""
    (folder / "app.conf").write_text("old\n")
    renamed = folder.with_name("etc-renamed")
    validator = f'rm -f "$MEHO_FILE"; mkdir "$MEHO_FILE"; mv {folder} {renamed}; false'

    proc = _run(
        build_file_write_script(
            str(folder / "app.conf"), "bad\n", backup=False, validate_command=validator
        )
    )

    assert proc.returncode == 5
    assert proc.stdout.splitlines() == [
        "===MEHO_WRITE_RESTORE_FAILED_FOLDER===",
    ]
    kept = [p for p in renamed.iterdir() if p.name.startswith(".meho-keep.")]
    assert [p.read_text() for p in kept] == ["old\n"]


def test_a_saved_copy_that_is_gone_is_not_reported_as_there(folder: Path) -> None:
    target = folder / "app.conf"
    target.write_text("old\n")
    # The check removes the saved copy, puts a folder in place of the file, and fails.
    validator = f'rm -f {folder}/.meho-keep.*; rm -f "$MEHO_FILE"; mkdir "$MEHO_FILE"; false'

    proc = _run(
        build_file_write_script(str(target), "bad\n", backup=False, validate_command=validator)
    )

    assert proc.returncode == 5
    assert proc.stdout.splitlines() == [
        "===MEHO_WRITE_KEPT_GONE===",
        "===MEHO_WRITE_RESTORE_FAILED_FOLDER===",
    ]
    with pytest.raises(LinuxWriteOwnMessageError) as raised:
        parse_file_write_output(
            str(target), proc.stdout, proc.returncode, backup=False, validated=True
        )
    assert str(raised.value) == (
        "validate failed and the old content could not be put back: a folder has the name "
        "of the file now, and the copy of the old content that MEHO saved in the folder where "
        "the write started is gone"
    )


def test_a_link_at_the_backup_name_to_a_file_outside_the_write_roots_is_not_followed(
    folder: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    outside = tmp_path_factory.mktemp("outside") / "other.conf"
    outside.write_text("other\n")
    target = folder / "app.conf"
    target.write_text("old\n")
    backup = folder / "app.conf.meho.bak"
    backup.symlink_to(outside)

    proc = _run(build_file_write_script(str(target), "new\n", backup=True, validate_command=None))

    assert proc.returncode == 0, proc.stderr
    assert outside.read_text() == "other\n"
    assert not backup.is_symlink()
    assert backup.read_text() == "old\n"
    assert target.read_text() == "new\n"
    assert _leftover_temp_files(folder) == []


def test_a_link_at_the_backup_name_to_a_file_inside_the_write_roots_is_not_followed(
    folder: Path,
) -> None:
    inside = folder / "other.conf"
    inside.write_text("other\n")
    target = folder / "app.conf"
    target.write_text("old\n")
    backup = folder / "app.conf.meho.bak"
    backup.symlink_to(inside)

    proc = _run(build_file_write_script(str(target), "new\n", backup=True, validate_command=None))

    assert proc.returncode == 0, proc.stderr
    assert inside.read_text() == "other\n"
    assert not backup.is_symlink()
    assert backup.read_text() == "old\n"
    assert _leftover_temp_files(folder) == []


_CONTROL_SIGN_SENTENCE = (
    "the real path of the folder of the file, or of a write root, holds a line break or "
    "another control sign, so nothing was changed"
)


def test_a_folder_whose_name_is_a_write_root_and_a_line_break_is_refused(
    tmp_path: Path, write_roots: tuple[str, ...]
) -> None:
    """The real folder is the write root with a line break at the end: a folder outside it."""
    odd = Path(write_roots[0] + "\n")
    odd.mkdir()
    link = tmp_path / "conf"
    link.symlink_to(odd)
    target = link / "app.conf"

    proc = _run(build_file_write_script(str(target), "new\n", backup=True, validate_command=None))

    assert proc.returncode == 4
    assert proc.stdout.splitlines() == ["===MEHO_WRITE_CONTROL_SIGN==="]
    assert _names(odd) == []
    with pytest.raises(LinuxWriteOwnMessageError) as raised:
        parse_file_write_output(
            str(target), proc.stdout, proc.returncode, backup=True, validated=False
        )
    assert str(raised.value) == _CONTROL_SIGN_SENTENCE


def test_a_write_root_whose_real_path_holds_a_line_break_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    odd = tmp_path / "root\n"
    odd.mkdir()
    (tmp_path / "odd-root").symlink_to(odd)
    good = tmp_path / "good"
    good.mkdir()
    monkeypatch.setattr(ops_write, "LINUX_WRITE_ROOTS", (str(tmp_path / "odd-root"), str(good)))
    target = good / "app.conf"
    target.write_text("old\n")

    proc = _run(build_file_write_script(str(target), "new\n", backup=True, validate_command=None))

    assert proc.returncode == 4
    assert proc.stdout.splitlines() == ["===MEHO_WRITE_CONTROL_SIGN==="]
    assert target.read_text() == "old\n"
    assert _names(good) == ["app.conf"]


_CHECK_TIMED_OUT_SENTENCE = (
    "the check did not end within 40 seconds, so MEHO stopped it and undid the write: "
    "the old content is back, or a new file is removed"
)


@pytest.fixture
def short_stop_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """One second between the normal stop signal and the hard one, so no test waits long."""
    monkeypatch.setattr(ops_write, "_FILE_WRITE_CHECK_STOP_WAIT_S", 1)


def test_the_check_has_a_time_limit_of_40_seconds() -> None:
    """The product value: below the 60 seconds of the call, with room for the other steps."""
    script = build_file_write_script(
        "/etc/app.conf", "new\n", backup=False, validate_command="true"
    )

    assert ops_write._FILE_WRITE_CHECK_LIMIT_S == 40
    assert "wait_while 'kill -0 $check 2>/dev/null' 400" in script
    assert "timeout " not in script


@pytest.mark.parametrize("backup", [True, False])
def test_a_check_that_does_not_end_is_stopped_and_the_old_content_is_back(
    folder: Path, short_stop_wait: None, backup: bool
) -> None:
    target = folder / "app.conf"
    target.write_text("old\n")

    started = time.monotonic()
    proc = _run(
        build_file_write_script(
            str(target), "new\n", backup=backup, validate_command="sleep 300", check_limit_s=1
        )
    )
    took = time.monotonic() - started
    result = parse_file_write_output(
        str(target), proc.stdout, proc.returncode, backup=backup, validated=True
    )

    assert took < wallclock_limit(5.0)
    assert target.read_text() == "old\n"
    assert _names(folder) == ["app.conf"]
    assert result == {
        "written": False,
        "path": str(target),
        "backup_path": None,
        "validated": False,
        "rolled_back": True,
        "error": _CHECK_TIMED_OUT_SENTENCE,
    }


def test_after_a_stopped_check_the_next_write_to_the_host_works(
    folder: Path, short_stop_wait: None
) -> None:
    target = folder / "app.conf"
    target.write_text("old\n")

    first = _run(
        build_file_write_script(
            str(target), "first\n", backup=False, validate_command="sleep 300", check_limit_s=1
        )
    )
    second = _run(
        build_file_write_script(str(target), "second\n", backup=False, validate_command=None)
    )

    assert "===MEHO_WRITE_CHECK_TIMED_OUT===" in first.stdout
    assert second.returncode == 0, second.stdout
    assert "===MEHO_WRITE_OK===" in second.stdout
    assert target.read_text() == "second\n"


def test_a_stopped_check_leaves_no_process_also_one_that_ignores_the_stop_signal(
    tmp_path: Path, folder: Path, short_stop_wait: None
) -> None:
    target = folder / "app.conf"
    target.write_text("old\n")
    pids = tmp_path / "pids"
    validator = (
        f"(trap '' TERM; sleep 300) & echo $! > {pids}; "
        f"sh -c 'trap \"\" TERM; sleep 300' & echo $! >> {pids}; wait"
    )

    proc = _run(
        build_file_write_script(
            str(target), "new\n", backup=False, validate_command=validator, check_limit_s=1
        )
    )

    assert "===MEHO_WRITE_CHECK_TIMED_OUT===" in proc.stdout
    assert target.read_text() == "old\n"
    for pid in pids.read_text().split():
        with pytest.raises(ProcessLookupError):
            os.kill(int(pid), 0)


@pytest.mark.parametrize(("validator", "written"), [("true", True), ("false", False)])
def test_a_check_that_ends_in_time_passes_or_fails_as_its_exit_says(
    folder: Path, validator: str, written: bool
) -> None:
    target = folder / "app.conf"
    target.write_text("old\n")

    proc = _run(
        build_file_write_script(
            str(target), "new\n", backup=False, validate_command=validator, check_limit_s=1
        )
    )
    result = parse_file_write_output(
        str(target), proc.stdout, proc.returncode, backup=False, validated=True
    )

    assert result["written"] is written
    assert result["rolled_back"] is not written
    assert "error" not in result
    assert target.read_text() == ("new\n" if written else "old\n")


def test_a_stopped_check_whose_old_content_cannot_be_put_back_is_the_restore_error(
    folder: Path, short_stop_wait: None
) -> None:
    target = folder / "app.conf"
    target.write_text("old\n")
    # The check removes the saved copy, then does not end.
    validator = f'rm -f -- "$(dirname "$MEHO_FILE")"/{ops_write._KEEP_PREFIX}*; sleep 300'

    proc = _run(
        build_file_write_script(
            str(target), "new\n", backup=False, validate_command=validator, check_limit_s=1
        )
    )

    with pytest.raises(LinuxWriteOwnMessageError) as caught:
        parse_file_write_output(
            str(target), proc.stdout, proc.returncode, backup=False, validated=True
        )
    assert str(caught.value).startswith(
        "validate failed and the old content could not be put back:"
    )
    assert "is gone" in str(caught.value)


def test_a_path_under_a_write_root_that_is_not_on_the_host_says_so(
    tmp_path: Path, folder: Path
) -> None:
    missing = tmp_path / "srv"

    proc = _run(
        build_file_write_script(
            str(missing / "app.conf"),
            "new\n",
            backup=False,
            validate_command=None,
            write_roots=(str(folder), str(missing)),
        )
    )

    with pytest.raises(LinuxWriteOwnMessageError) as caught:
        parse_file_write_output(
            str(missing / "app.conf"), proc.stdout, proc.returncode, backup=False, validated=False
        )
    assert str(caught.value) == (
        "the write root of the path is not there on the host, so nothing was changed"
    )
    assert not missing.exists()
