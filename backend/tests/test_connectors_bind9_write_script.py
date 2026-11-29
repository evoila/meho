# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The bind9 write script, run for real under bash in a temp folder.

The tests build the script that :func:`atomic_apply` sends and run it
with ``bash`` against a folder in *tmp_path*. ``rndc`` and ``chown`` are
fakes on ``PATH`` (the tests do not run as root); ``chmod``, ``tar``,
``mv`` and ``realpath`` are real, so the tests read modes, content and
paths from disk.

They cover:

* a write keeps the mode and owner of a file, and a new file gets 640
  and ``root:bind``;
* an archive write sets the final mode in a private folder before a
  file reaches its live path;
* a failed ``chown`` fails the stage and rolls the write back;
* the real-path step of a config write (as root, under the lock, before
  the snapshot) refuses a file whose real path is outside the bind root,
  and a record write has no such step;
* a bind root that is a symlink is saved and restored by a failed write;
* the mode and owner go back on exactly the file whose name was read,
  also when the name ends in a space or a tab;
* a new folder of an archive write gets mode 750 and ``root:bind``;
* a failed record write puts back a zone file outside the bind root.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

from meho_backplane.connectors.bind9._atomic import (
    AtomicApplyError,
    _build_pipeline_script,
    _compose_full_script,
    _interpret_pipeline_result,
    _parse_pipeline_output,
)
from meho_backplane.connectors.bind9.ops_config import pack_views_tar

pytestmark = pytest.mark.skipif(
    shutil.which("flock") is None
    or shutil.which("stat") is None
    or shutil.which("realpath") is None
    or os.uname().sysname != "Linux",
    reason="needs Linux flock, GNU stat and realpath",
)

# The fake ``chown`` logs its arguments. For a file in the private stage
# folder of an archive write it also logs the mode of that folder, so a
# test can show that the folder is private while the final mode is set.
_FAKE_CHOWN = """\
printf "%s\\n" "$*" >> {log}
case "$3" in
    */.meho-stage.*/*)
        stage=$(printf "%s" "$3" | sed 's|\\(/\\.meho-stage\\.[^/]*\\)/.*|\\1|')
        printf "stage-mode %s\\n" "$(stat -c %a "$stage")" >> {log}
        ;;
esac
exit {rc}
"""


def _sandbox(tmp_path: Path, *, chown_rc: int = 0) -> tuple[Path, Path, dict[str, str]]:
    bind_root = tmp_path / "bind"
    bind_root.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "chown.log"
    log.write_text("")
    for name, body in (
        ("rndc", "exit 0\n"),
        ("chown", _FAKE_CHOWN.format(log=log, rc=chown_rc)),
    ):
        prog = bin_dir / name
        prog.write_text("#!/bin/sh\n" + body)
        prog.chmod(prog.stat().st_mode | stat.S_IXUSR)
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"}
    return bind_root, log, env


def _run(
    tmp_path: Path,
    bind_root: Path,
    env: dict[str, str],
    *,
    audit_slice: Path,
    staged_bytes: bytes | None = None,
    staged_tar_bytes: bytes | None = None,
    check_real_paths: bool = False,
    validate_command: str = "true",
) -> dict[str, str]:
    pipeline = _build_pipeline_script(
        snapshot_path=str(tmp_path / "snap.tar.gz"),
        audit_slice_path=str(audit_slice),
        zone_name="",
        bind_root=str(bind_root),
        lock_path=str(tmp_path / "lock" / "apply.lock"),
        check_real_paths=check_real_paths,
    )
    script = _compose_full_script(
        staged_bytes=staged_bytes,
        staged_tar_bytes=staged_tar_bytes,
        validate_command=validate_command,
        verify_command="true",
        pipeline_script=pipeline,
    )
    proc = subprocess.run(
        ["bash", "-c", script], env=env, capture_output=True, text=True, timeout=60, check=False
    )
    return _parse_pipeline_output(proc.stdout)


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def _owner(path: Path) -> str:
    st = path.stat()
    return f"{st.st_uid}:{st.st_gid}"


def _log_lines(log: Path) -> list[str]:
    return log.read_text().splitlines()


# ---------------------------------------------------------------------------
# Mode and owner of the written files
# ---------------------------------------------------------------------------


def test_single_file_write_keeps_the_mode_and_owner_of_an_existing_file(tmp_path: Path) -> None:
    bind_root, log, env = _sandbox(tmp_path)
    key = bind_root / "named.conf.keys"
    key.write_text("old\n")
    key.chmod(0o600)
    out = _run(tmp_path, bind_root, env, audit_slice=key, staged_bytes=b"new\n")
    assert "SUCCESS" in out, out
    assert key.read_text() == "new\n"
    assert _mode(key) == 0o600
    assert _log_lines(log) == [f"-- {_owner(key)} {key}"]


def test_single_file_write_gives_a_new_file_640_and_root_bind(tmp_path: Path) -> None:
    bind_root, log, env = _sandbox(tmp_path)
    new = bind_root / "named.conf.new"
    out = _run(tmp_path, bind_root, env, audit_slice=new, staged_bytes=b"new\n")
    assert "SUCCESS" in out, out
    assert new.read_text() == "new\n"
    assert _mode(new) == 0o640
    assert _log_lines(log) == [f"-- root:bind {new}"]


def test_archive_write_keeps_old_modes_and_gives_new_files_640(tmp_path: Path) -> None:
    bind_root, log, env = _sandbox(tmp_path)
    old = bind_root / "named.conf.local"
    old.write_text("old\n")
    old.chmod(0o600)
    tar_bytes = pack_views_tar(
        {"named.conf.local": "new\n", "views/a b.conf": "a\n"}, bind_root=str(bind_root)
    )
    out = _run(tmp_path, bind_root, env, audit_slice=old, staged_tar_bytes=tar_bytes)
    assert "SUCCESS" in out, out
    new = bind_root / "views" / "a b.conf"
    assert old.read_text() == "new\n"
    assert new.read_text() == "a\n"
    assert _mode(old) == 0o600
    assert _mode(new) == 0o640
    chowns = [line for line in _log_lines(log) if line.startswith("-- ")]
    files = [line for line in chowns if not line.endswith(str(bind_root / "views"))]
    assert sorted(line.split(" ", 2)[1] for line in files) == sorted([_owner(old), "root:bind"])
    # No stage folder is left behind.
    assert not list(bind_root.glob(".meho-stage.*"))


def test_archive_write_sets_the_final_mode_in_a_private_folder_first(tmp_path: Path) -> None:
    """The owner and mode are set on the staged copy, in a folder of mode 700.

    So the new content of a mode 600 file is never at its live path with
    the archive's mode 640, and no other user can open the staged copy.
    """
    bind_root, log, env = _sandbox(tmp_path)
    old = bind_root / "named.conf.local"
    old.write_text("old\n")
    old.chmod(0o600)
    tar_bytes = pack_views_tar({"named.conf.local": "new\n"}, bind_root=str(bind_root))
    out = _run(tmp_path, bind_root, env, audit_slice=old, staged_tar_bytes=tar_bytes)
    assert "SUCCESS" in out, out
    lines = _log_lines(log)
    assert len(lines) == 2, lines
    chown_line, stage_line = lines
    owner, staged = chown_line.split(" ", 2)[1:]
    assert owner == _owner(old)
    assert "/.meho-stage." in staged
    assert staged.endswith(str(old))
    assert stage_line == "stage-mode 700"
    assert _mode(old) == 0o600


# ---------------------------------------------------------------------------
# A failed chown fails the stage
# ---------------------------------------------------------------------------


def test_failed_chown_of_a_new_file_rolls_the_single_file_write_back(tmp_path: Path) -> None:
    bind_root, _log, env = _sandbox(tmp_path, chown_rc=1)
    new = bind_root / "named.conf.new"
    out = _run(tmp_path, bind_root, env, audit_slice=new, staged_bytes=b"new\n")
    assert out.get("FAILED_STEP") == "stage", out
    assert not new.exists()


def test_failed_chown_of_a_new_file_rolls_the_archive_write_back(tmp_path: Path) -> None:
    bind_root, _log, env = _sandbox(tmp_path, chown_rc=1)
    old = bind_root / "named.conf.local"
    old.write_text("old\n")
    tar_bytes = pack_views_tar(
        {"named.conf.local": "new\n", "views/new.conf": "a\n"}, bind_root=str(bind_root)
    )
    out = _run(tmp_path, bind_root, env, audit_slice=old, staged_tar_bytes=tar_bytes)
    assert out.get("FAILED_STEP") == "stage", out
    assert old.read_text() == "old\n"
    assert not (bind_root / "views").exists()
    assert not list(bind_root.glob(".meho-stage.*"))


# ---------------------------------------------------------------------------
# The real-path step of a config write
# ---------------------------------------------------------------------------


def test_config_write_refused_before_the_snapshot_when_the_real_path_is_outside(
    tmp_path: Path,
) -> None:
    bind_root, _log, env = _sandbox(tmp_path)
    outside = tmp_path / "outside.conf"
    outside.write_text("outside\n")
    link = bind_root / "named.conf.local"
    link.symlink_to(outside)
    out = _run(
        tmp_path,
        bind_root,
        env,
        audit_slice=link,
        staged_bytes=b"new\n",
        check_real_paths=True,
    )
    assert out.get("FAILED_STEP") == "path", out
    assert "outside" in out["FAILED_DETAIL"]
    assert outside.read_text() == "outside\n"
    assert not (tmp_path / "snap.tar.gz").exists()


def test_archive_config_write_refused_when_a_member_folder_leads_outside(tmp_path: Path) -> None:
    bind_root, _log, env = _sandbox(tmp_path)
    keep = bind_root / "named.conf.local"
    keep.write_text("old\n")
    outside_dir = tmp_path / "elsewhere"
    outside_dir.mkdir()
    (bind_root / "views").symlink_to(outside_dir)
    tar_bytes = pack_views_tar(
        {"named.conf.local": "new\n", "views/a.conf": "a\n"}, bind_root=str(bind_root)
    )
    out = _run(
        tmp_path,
        bind_root,
        env,
        audit_slice=keep,
        staged_tar_bytes=tar_bytes,
        check_real_paths=True,
    )
    assert out.get("FAILED_STEP") == "path", out
    assert keep.read_text() == "old\n"
    assert not (outside_dir / "a.conf").exists()
    assert not (tmp_path / "snap.tar.gz").exists()


def test_config_write_inside_the_root_is_written(tmp_path: Path) -> None:
    bind_root, _log, env = _sandbox(tmp_path)
    (bind_root / "real.conf").write_text("old\n")
    link = bind_root / "named.conf.local"
    link.symlink_to(bind_root / "real.conf")
    out = _run(
        tmp_path,
        bind_root,
        env,
        audit_slice=link,
        staged_bytes=b"new\n",
        check_real_paths=True,
    )
    assert "SUCCESS" in out, out
    assert (bind_root / "real.conf").read_text() == "new\n"


def test_record_write_script_has_no_real_path_step() -> None:
    script = _build_pipeline_script(
        snapshot_path="/tmp/s",
        audit_slice_path="/var/lib/bind/db.example.test",
        zone_name="example.test",
        bind_root="/etc/bind",
    )
    assert "realpath" not in script
    assert "===FAILED_STEP===path" not in script


def test_config_write_script_checks_real_paths_after_the_lock_before_reads() -> None:
    script = _build_pipeline_script(
        snapshot_path="/tmp/s",
        audit_slice_path="/etc/bind/named.conf.local",
        zone_name="",
        bind_root="/etc/bind",
        check_real_paths=True,
    )
    lock = script.index("flock -x")
    path_step = script.index('REAL_ROOT=$(realpath -e -- "$BIND_ROOT"')
    conflict = script.index('if [ -n "$BIND9_EXPECTED_SHA256" ]')
    snapshot = script.index('tar -czf "$SNAPSHOT_PATH"')
    assert lock < path_step < conflict < snapshot


# ---------------------------------------------------------------------------
# A bind root that is a symlink
# ---------------------------------------------------------------------------


def test_failed_write_through_a_symlinked_root_restores_the_original_bytes(
    tmp_path: Path,
) -> None:
    bind_root, _log, env = _sandbox(tmp_path)
    real_root = tmp_path / "real-bind"
    bind_root.rename(real_root)
    bind_root.symlink_to(real_root)
    original = b'options { directory "/var/cache/bind"; };\n'
    (real_root / "named.conf.options").write_bytes(original)
    out = _run(
        tmp_path,
        bind_root,
        env,
        audit_slice=bind_root / "named.conf.options",
        staged_bytes=b"broken\n",
        check_real_paths=True,
        validate_command="false",
    )
    assert out.get("FAILED_STEP") == "checkconf", out
    assert (real_root / "named.conf.options").read_bytes() == original
    assert bind_root.is_symlink()


def test_a_failed_path_step_raises_with_step_path() -> None:
    proc = type("Proc", (), {"stdout": "", "stderr": ""})()
    proc.stdout = (
        "===FAILED_STEP===path\n===FAILED_DETAIL_BEGIN===\noutside\n===FAILED_DETAIL_END===\n"
    )
    with pytest.raises(AtomicApplyError) as info:
        _interpret_pipeline_result(proc, audit_slice_path="/etc/bind/a.conf")
    assert info.value.step == "path"
    assert info.value.detail == "outside"


# ---------------------------------------------------------------------------
# The exact file name in ``restore_modes``
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("suffix", [" ", "\t"], ids=["space", "tab"])
def test_restore_modes_sets_the_mode_on_exactly_the_named_file(tmp_path: Path, suffix: str) -> None:
    bind_root, log, env = _sandbox(tmp_path)
    other = bind_root / "named.conf.local"
    other.write_text("other\n")
    other.chmod(0o600)
    target = bind_root / f"named.conf.local{suffix}"
    target.write_text("old\n")
    target.chmod(0o644)
    out = _run(tmp_path, bind_root, env, audit_slice=target, staged_bytes=b"new\n")
    assert "SUCCESS" in out, out
    assert target.read_text() == "new\n"
    assert _mode(target) == 0o644
    assert _mode(other) == 0o600
    assert other.read_text() == "other\n"
    assert _log_lines(log) == [f"-- {_owner(target)} {target}"]


# ---------------------------------------------------------------------------
# Archive members: folders in the way, parent folders outside, new folders
# ---------------------------------------------------------------------------


def test_archive_member_whose_live_path_is_a_folder_is_refused(tmp_path: Path) -> None:
    bind_root, _log, env = _sandbox(tmp_path)
    keep = bind_root / "named.conf.local"
    keep.write_text("old\n")
    views = bind_root / "views"
    views.mkdir()
    (views / "a.conf").write_text("a\n")
    tar_bytes = pack_views_tar(
        {"named.conf.local": "new\n", "views": "x\n"}, bind_root=str(bind_root)
    )
    out = _run(
        tmp_path,
        bind_root,
        env,
        audit_slice=keep,
        staged_tar_bytes=tar_bytes,
        check_real_paths=True,
    )
    assert out.get("FAILED_STEP") == "path", out
    assert "folder" in out["FAILED_DETAIL"]
    assert (views / "a.conf").read_text() == "a\n"
    assert not (views / "views").exists()
    assert keep.read_text() == "old\n"
    assert not (tmp_path / "snap.tar.gz").exists()


def test_archive_members_in_an_existing_folder_are_written(tmp_path: Path) -> None:
    bind_root, _log, env = _sandbox(tmp_path)
    keep = bind_root / "named.conf.local"
    keep.write_text("old\n")
    views = bind_root / "views"
    views.mkdir()
    tar_bytes = pack_views_tar(
        {"named.conf.local": "new\n", "views/b.conf": "b\n"}, bind_root=str(bind_root)
    )
    out = _run(
        tmp_path,
        bind_root,
        env,
        audit_slice=keep,
        staged_tar_bytes=tar_bytes,
        check_real_paths=True,
    )
    assert "SUCCESS" in out, out
    assert (views / "b.conf").read_text() == "b\n"
    assert keep.read_text() == "new\n"


def test_archive_member_whose_parent_folder_is_outside_is_refused(tmp_path: Path) -> None:
    """The member's folder leads outside, the member itself links back inside."""
    bind_root, _log, env = _sandbox(tmp_path)
    keep = bind_root / "named.conf.local"
    keep.write_text("old\n")
    inside = bind_root / "inside.conf"
    inside.write_text("inside\n")
    outside_dir = tmp_path / "elsewhere"
    outside_dir.mkdir()
    (outside_dir / "a.conf").symlink_to(inside)
    (bind_root / "views").symlink_to(outside_dir)
    tar_bytes = pack_views_tar(
        {"named.conf.local": "new\n", "views/a.conf": "a\n"}, bind_root=str(bind_root)
    )
    out = _run(
        tmp_path,
        bind_root,
        env,
        audit_slice=keep,
        staged_tar_bytes=tar_bytes,
        check_real_paths=True,
    )
    assert out.get("FAILED_STEP") == "path", out
    assert (outside_dir / "a.conf").is_symlink()
    assert inside.read_text() == "inside\n"
    assert keep.read_text() == "old\n"
    assert not (tmp_path / "snap.tar.gz").exists()


def test_archive_member_whose_parent_folder_links_inside_is_written(tmp_path: Path) -> None:
    bind_root, _log, env = _sandbox(tmp_path)
    keep = bind_root / "named.conf.local"
    keep.write_text("old\n")
    real_views = bind_root / "real-views"
    real_views.mkdir()
    (bind_root / "views").symlink_to(real_views)
    tar_bytes = pack_views_tar(
        {"named.conf.local": "new\n", "views/a.conf": "a\n"}, bind_root=str(bind_root)
    )
    out = _run(
        tmp_path,
        bind_root,
        env,
        audit_slice=keep,
        staged_tar_bytes=tar_bytes,
        check_real_paths=True,
    )
    assert "SUCCESS" in out, out
    assert (real_views / "a.conf").read_text() == "a\n"
    assert (bind_root / "views").is_symlink()


def test_new_folders_of_an_archive_write_let_the_bind_group_in(tmp_path: Path) -> None:
    """Each new folder gets mode 750 and ``root:bind``, so named can reach the file."""
    bind_root, log, env = _sandbox(tmp_path)
    keep = bind_root / "named.conf.local"
    keep.write_text("old\n")
    tar_bytes = pack_views_tar(
        {"named.conf.local": "new\n", "views/sub/a.conf": "a\n"}, bind_root=str(bind_root)
    )
    # The SSH login of the bind9 connector runs the script under umask 077.
    umask_rc = tmp_path / "umask.rc"
    umask_rc.write_text("umask 077\n")
    result = _run(
        tmp_path,
        bind_root,
        {**env, "BASH_ENV": str(umask_rc)},
        audit_slice=keep,
        staged_tar_bytes=tar_bytes,
        check_real_paths=True,
    )
    assert "SUCCESS" in result, result
    views = bind_root / "views"
    sub = views / "sub"
    assert (sub / "a.conf").read_text() == "a\n"
    assert _mode(views) == 0o750
    assert _mode(sub) == 0o750
    assert _mode(sub / "a.conf") == 0o640
    lines = _log_lines(log)
    assert f"-- root:bind {views}" in lines
    assert f"-- root:bind {sub}" in lines
    assert f"-- root:bind {sub / 'a.conf'}" not in lines  # set on the staged copy


# ---------------------------------------------------------------------------
# A failed record write puts back a zone file outside the bind root
# ---------------------------------------------------------------------------


def test_failed_chown_restores_a_zone_file_outside_the_bind_root(tmp_path: Path) -> None:
    bind_root, _log, env = _sandbox(tmp_path, chown_rc=1)
    zones = tmp_path / "zones"
    zones.mkdir()
    zone = zones / "db.example.test"
    original = b"$ORIGIN example.test.\n@ IN SOA ns. admin. 1 1 1 1 1\n"
    zone.write_bytes(original)
    zone.chmod(0o644)
    out = _run(tmp_path, bind_root, env, audit_slice=zone, staged_bytes=b"new zone\n")
    assert out.get("FAILED_STEP") == "stage", out
    assert zone.read_bytes() == original
    assert _mode(zone) == 0o644


def test_failed_check_restores_a_zone_file_outside_the_bind_root(tmp_path: Path) -> None:
    bind_root, _log, env = _sandbox(tmp_path)
    zones = tmp_path / "zones"
    zones.mkdir()
    zone = zones / "db.example.test"
    original = b"old zone\n"
    zone.write_bytes(original)
    out = _run(
        tmp_path,
        bind_root,
        env,
        audit_slice=zone,
        staged_bytes=b"new zone\n",
        validate_command="false",
    )
    assert out.get("FAILED_STEP") == "checkconf", out
    assert zone.read_bytes() == original


def test_failed_write_of_a_new_zone_file_outside_the_bind_root_removes_it(
    tmp_path: Path,
) -> None:
    bind_root, _log, env = _sandbox(tmp_path, chown_rc=1)
    zones = tmp_path / "zones"
    zones.mkdir()
    zone = zones / "db.new.test"
    out = _run(tmp_path, bind_root, env, audit_slice=zone, staged_bytes=b"new zone\n")
    assert out.get("FAILED_STEP") == "stage", out
    assert not zone.exists()
