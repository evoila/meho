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


@pytest.fixture(autouse=True)
def lock_file(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The lock file of the test "host": the test user cannot open the one in root's home.

    It is in a folder of its own, as on a host, so no test finds it next to the file it writes.
    """
    path = tmp_path_factory.mktemp("root-home") / "meho-file-write.lock"
    monkeypatch.setattr(ops_write, "_FILE_WRITE_LOCK_FILE", str(path))
    return path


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
            "validate failed and the old content could not be put back: a file is at the "
            "path and MEHO has not checked what it holds, and a file whose name starts with "
            ".meho-keep. in the same folder holds the old content"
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


def test_failed_check_puts_back_a_link_that_points_nowhere(folder: Path) -> None:
    target = folder / "app.conf"
    target.symlink_to(folder / "missing")

    proc = _run(
        build_file_write_script(str(target), "bad\n", backup=False, validate_command="false")
    )

    assert proc.returncode == 3
    assert "===MEHO_WRITE_VALIDATE_FAILED===" in proc.stdout
    assert target.is_symlink()
    assert _names(folder) == ["app.conf"]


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
        "the path holds now"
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
    assert str(raised.value) == "the path is a folder, not a file, so nothing was changed"


def test_a_link_to_a_folder_as_the_path_is_refused(folder: Path) -> None:
    real = folder / "conf.d"
    real.mkdir()
    link = folder / "link"
    link.symlink_to(real)

    proc = _run(build_file_write_script(str(link), "new\n", backup=True, validate_command="false"))

    assert proc.returncode == 4
    assert "===MEHO_WRITE_TARGET_IS_FOLDER===" in proc.stdout
    assert _names(real) == []
    assert _names(folder) == ["conf.d", "link"]
    assert link.is_symlink()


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
        "in its place: a file whose name starts with .meho-keep. in the same folder holds "
        "the old content"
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


def test_a_link_to_the_backup_name_keeps_the_old_content(folder: Path) -> None:
    """When the path is a link to its own backup name, the old content is never lost."""
    backup = folder / "app.conf.meho.bak"
    backup.write_text("old\n")
    target = folder / "app.conf"
    target.symlink_to("app.conf.meho.bak")

    _run(build_file_write_script(str(target), "new\n", backup=True, validate_command="true"))

    assert not backup.is_symlink()
    assert backup.read_text() == "old\n"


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
    assert proc.stdout.splitlines() == ["===MEHO_WRITE_RESTORE_FAILED_FOLDER==="]
    kept = [p for p in folder.iterdir() if p.name.startswith(".meho-keep.")]
    assert [p.read_text() for p in kept] == ["old\n"]
    assert _names(target) == []
    with pytest.raises(LinuxWriteOwnMessageError) as raised:
        parse_file_write_output(
            str(target), proc.stdout, proc.returncode, backup=False, validated=True
        )
    # The error says what is true: the path is a folder, and where the old content is.
    assert str(raised.value) == (
        "validate failed and the old content could not be put back: the path is a folder "
        "now, and a file whose name starts with .meho-keep. in the same folder holds the "
        "old content"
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
        "validate failed and the old content could not be put back: a file is at the path "
        "and MEHO has not checked what it holds, and a file whose name starts with "
        ".meho-keep. in the same folder holds the old content"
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
    assert proc.stdout.splitlines() == ["===MEHO_WRITE_RESTORE_FAILED_NOTHING==="]
    assert not target.exists()
    kept = [p for p in work.iterdir() if p.name.startswith(".meho-keep.")]
    assert [p.read_text() for p in kept] == ["old\n"]
    with pytest.raises(LinuxWriteOwnMessageError) as raised:
        parse_file_write_output(
            str(target), proc.stdout, proc.returncode, backup=False, validated=True
        )
    assert str(raised.value) == (
        "validate failed and the old content could not be put back: nothing is at the path "
        "now, and a file whose name starts with .meho-keep. in the same folder holds the "
        "old content"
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
    assert proc.stdout.splitlines() == ["===MEHO_WRITE_REMOVE_FAILED_FOLDER==="]
    assert target.is_dir()
    with pytest.raises(LinuxWriteOwnMessageError) as raised:
        parse_file_write_output(
            str(target), proc.stdout, proc.returncode, backup=False, validated=True
        )
    assert str(raised.value) == (
        "validate failed and the new file could not be removed: the path is a folder now"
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
        "could not be removed: a file whose name starts with .meho-keep. in the same "
        "folder holds the old content"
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
