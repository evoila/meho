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
from pathlib import Path

import pytest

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
            "validate failed and the old content could not be put back: the file holds the "
            "new content, and a file whose name starts with .meho-keep. in the same folder "
            "holds the old content"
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
        "validate failed and the new file could not be removed: the file holds the new content"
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


def test_second_write_during_the_check_does_not_break_the_restore(folder: Path) -> None:
    """Each write keeps the old file under its own name, so the first one still restores."""
    target = folder / "app.conf"
    target.write_text("old\n")
    second = build_file_write_script(str(target), "second\n", backup=True, validate_command="true")
    second_file = folder / "second.sh"
    second_file.write_text(second)
    # The check of the first write runs a full second write, then fails.
    first = build_file_write_script(
        str(target), "first\n", backup=True, validate_command=f"bash {second_file}; false"
    )

    proc = _run(first)
    result = parse_file_write_output(
        str(target), proc.stdout, proc.returncode, backup=True, validated=True
    )

    assert proc.returncode == 3
    assert result["rolled_back"] is True
    assert result["backup_path"] is None
    assert target.read_text() == "old\n"
    # The backup on the host is the one the second write made.
    assert (folder / "app.conf.meho.bak").read_text() == "first\n"
    assert _leftover_temp_files(folder) == []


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
