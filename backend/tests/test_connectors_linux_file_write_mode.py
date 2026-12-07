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
    return [p.name for p in directory.iterdir() if p.name.startswith(".meho-write.")]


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
    """When the backup cannot be moved back, the answer never says "rolled back"."""
    target = tmp_path / "app.conf"
    target.write_text("old\n")
    backup_file = tmp_path / "app.conf.meho.bak"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_mv = fake_bin / "mv"
    real_mv = shutil.which("mv")
    assert real_mv is not None
    # The temp file still moves into place; only the move of the backup back fails.
    fake_mv.write_text(f'#!/bin/sh\ncase "$2" in *.meho.bak) exit 1;; esac\nexec {real_mv} "$@"\n')
    fake_mv.chmod(0o755)
    env = {**os.environ, "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}"}

    script = build_file_write_script(str(target), "bad\n", backup=True, validate_command="false")
    proc = _run(script, env=env)

    assert proc.returncode == 5
    assert "===MEHO_WRITE_VALIDATE_FAILED===" not in proc.stdout
    assert target.read_text() == "bad\n"
    assert backup_file.read_text() == "old\n"
    with pytest.raises(LinuxWriteOwnMessageError) as raised:
        parse_file_write_output(
            str(target), proc.stdout, proc.returncode, backup=True, validated=True
        )
    assert str(raised.value) == (
        "validate failed and the old content could not be put back: the file holds the new "
        "content, and a file with the suffix .meho.bak next to it may hold the old content"
    )
    assert str(target) not in str(raised.value)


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
