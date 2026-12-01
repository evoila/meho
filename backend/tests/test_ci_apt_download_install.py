# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests for ``scripts/ci/apt_download_install.sh``.

A unit test shard whose package cache misses downloads its Ubuntu packages
with this script. It tries the runner's own package sources first, then each
mirror of ``scripts/ci/ubuntu_package_sources.sh``. So an outage of Ubuntu's
main archive does not fail the shard.

The tests run the script with a stand-in ``apt-get``, ``sudo`` and
``timeout``. The stand-in ``apt-get`` logs each call and the package
sources it was pointed at. ``SERVING`` names the one place that answers:
``own`` for the runner's own sources, a mirror host, or nothing.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT = _REPO_ROOT / "scripts" / "ci" / "apt_download_install.sh"
_LIST = _REPO_ROOT / "scripts" / "ci" / "ubuntu_package_sources.sh"

_FAKE_APT = """#!/bin/bash
parts=""
args=("$@")
for (( i = 0; i < ${#args[@]}; i++ )); do
  case "${args[i]}" in Dir::Etc::sourceparts=*) parts="${args[i]#*=}" ;; esac
done
echo "apt-get $*" >> "$FAKE_LOG"
if [ -n "$parts" ]; then
  cat "$parts"/* "${parts%/*}/sources.list" | sed 's/^/  source: /' >> "$FAKE_LOG"
fi
serves=0
if [ -z "$parts" ]; then
  [ "${SERVING:-}" = own ] && serves=1
elif [ -n "${SERVING:-}" ] && grep -q "${SERVING}" "$parts"/* "${parts%/*}/sources.list"; then
  serves=1
fi
case " $* " in
  *" update "*) [ "$serves" = 1 ] && exit 0; exit 100 ;;
  *" install "*)
    [ "$serves" = 1 ] && exit 0
    echo "E: Unable to locate package" >&2
    exit 100 ;;
esac
"""

# Drops -n and the VAR=value words, runs the rest.
_FAKE_SUDO = """#!/bin/bash
while [ $# -gt 0 ]; do
  case "$1" in
    -n) shift ;;
    *=*) shift ;;
    *) break ;;
  esac
done
exec "$@"
"""

# Logs the limit it was given and runs the command without one.
_FAKE_TIMEOUT = """#!/bin/bash
echo "timeout $1" >> "$FAKE_LOG"
shift
exec "$@"
"""

_UBUNTU_SOURCES = """Types: deb
URIs: http://archive.ubuntu.com/ubuntu/
Suites: noble noble-updates
Components: main universe
Signed-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg

Types: deb
URIs: http://security.ubuntu.com/ubuntu/
Suites: noble-security
Components: main universe
Signed-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg
"""
_PPA = "deb https://ppa.launchpadcontent.net/git-core/ppa/ubuntu noble main\n"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="the script needs bash")


def _mirrors() -> list[str]:
    script = 'source "$1"; printf "%s\\n" "${ubuntu_package_sources[@]:1}"'
    done = subprocess.run(
        ["bash", "-c", script, "_", str(_LIST)], capture_output=True, text=True, check=True
    )
    return done.stdout.split()


_MIRROR_1, _MIRROR_2 = _mirrors()


def _host(url: str) -> str:
    return url.split("/")[2]


def _run(
    tmp_path: Path,
    *args: str,
    serving: str = "",
    sources: dict[str, str] | None = None,
) -> tuple[subprocess.CompletedProcess[str], str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, text in (("apt-get", _FAKE_APT), ("sudo", _FAKE_SUDO), ("timeout", _FAKE_TIMEOUT)):
        (bin_dir / name).write_text(text)
        (bin_dir / name).chmod(0o755)
    etc = tmp_path / "etc-apt"
    (etc / "sources.list.d").mkdir(parents=True)
    files = sources if sources is not None else {"sources.list.d/ubuntu.sources": _UBUNTU_SOURCES}
    for name, text in files.items():
        (etc / name).write_text(text)
    log = tmp_path / "apt.log"
    log.touch()
    temp = tmp_path / "temp"
    temp.mkdir()
    done = subprocess.run(
        ["bash", str(_SCRIPT), *args],
        capture_output=True,
        text=True,
        timeout=60,
        env={
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "FAKE_LOG": str(log),
            "SERVING": serving,
            "APT_ETC_DIR": str(etc),
            "RUNNER_TEMP": str(temp),
        },
        check=False,
    )
    # The folder with the sources of the mirrors is removed at the end.
    assert list(temp.iterdir()) == []
    return done, log.read_text()


def _apt_calls(log: str) -> list[str]:
    return [line for line in log.splitlines() if line.startswith("apt-get ")]


def test_the_runner_s_own_sources_come_first(tmp_path: Path) -> None:
    debs = tmp_path / "debs"
    done, log = _run(tmp_path, str(debs), "300", "php-cli", serving="own")
    assert done.returncode == 0, done.stdout + done.stderr
    assert "installed php-cli from the runner's own package sources" in done.stdout
    update, install = _apt_calls(log)
    assert "Dir::Etc" not in update + install
    assert " update -y" in update
    assert install.endswith("install -y --fix-broken --no-install-recommends php-cli")
    assert f"Dir::Cache::archives={debs}" in install
    assert "APT::Keep-Downloaded-Packages=true" in install
    assert (debs / "partial").is_dir()


def test_archive_down_installs_from_the_first_mirror(tmp_path: Path) -> None:
    done, log = _run(tmp_path, str(tmp_path / "debs"), "300", "locales", serving=_host(_MIRROR_1))
    assert done.returncode == 0, done.stdout + done.stderr
    assert "try 1 of 3: apt-get update, then install locales, from the runner's own" in (
        done.stdout
    )
    assert "::warning::locales did not install from the runner's own package sources" in (
        done.stdout
    )
    assert f"try 2 of 3: apt-get update, then install locales, from the mirror {_MIRROR_1}" in (
        done.stdout
    )
    assert f"installed locales from the mirror {_MIRROR_1}" in done.stdout
    calls = _apt_calls(log)
    assert len(calls) == 4
    for call in calls[2:]:
        assert "Dir::Etc::sourcelist=" in call
        assert "Dir::Etc::sourceparts=" in call
    # The archive and the security archive both point at the mirror, and
    # everything else of the source file stays.
    sources = [line for line in log.splitlines() if line.startswith("  source: ")]
    assert f"  source: URIs: {_MIRROR_1}" in sources
    assert not any("archive.ubuntu.com/ubuntu/" in s and _MIRROR_1 not in s for s in sources)
    assert not any("security.ubuntu.com" in s for s in sources)
    assert "  source: Signed-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg" in sources
    # The runner's own files do not change.
    etc_file = tmp_path / "etc-apt" / "sources.list.d" / "ubuntu.sources"
    assert etc_file.read_text() == _UBUNTU_SOURCES


def test_each_mirror_is_tried_in_the_order_of_the_list(tmp_path: Path) -> None:
    done, _ = _run(tmp_path, str(tmp_path / "debs"), "300", "php-cli", serving=_host(_MIRROR_2))
    assert done.returncode == 0, done.stdout + done.stderr
    assert f"::warning::php-cli did not install from the mirror {_MIRROR_1}" in done.stdout
    assert f"installed php-cli from the mirror {_MIRROR_2}" in done.stdout


def test_nothing_answers_says_setup_failure(tmp_path: Path) -> None:
    done, log = _run(tmp_path, str(tmp_path / "debs"), "300", "php-cli")
    assert done.returncode == 1
    assert done.stdout.splitlines()[-1] == (
        "::error::SETUP FAILURE, not a test failure: php-cli did not install from the runner's "
        "own package sources or from the Ubuntu mirrors (package mirror problem on the runner)"
    )
    assert sum(" install " in call for call in _apt_calls(log)) == 3
    # A failed update is only a warning: the install still runs.
    assert "::warning::apt-get update could not refresh every package index" in done.stdout


def test_one_line_sources_and_a_ppa(tmp_path: Path) -> None:
    """A PPA is left out of a mirror try; a one-line sources.list is rewritten."""
    one_line = (
        "deb http://archive.ubuntu.com/ubuntu jammy main\n"
        "deb http://security.ubuntu.com/ubuntu jammy-security main\n"
    )
    files = {"sources.list": one_line, "sources.list.d/git-core.list": _PPA}
    done, log = _run(
        tmp_path, str(tmp_path / "debs"), "300", "php-cli", serving=_host(_MIRROR_1), sources=files
    )
    assert done.returncode == 0, done.stdout + done.stderr
    sources = [line for line in log.splitlines() if line.startswith("  source: ")]
    assert f"  source: deb {_MIRROR_1} jammy main" in sources
    assert f"  source: deb {_MIRROR_1} jammy-security main" in sources
    assert not any("launchpadcontent" in line for line in sources)


def test_no_ubuntu_source_on_the_runner_tries_only_its_own_sources(tmp_path: Path) -> None:
    done, log = _run(
        tmp_path,
        str(tmp_path / "debs"),
        "300",
        "php-cli",
        serving=_host(_MIRROR_1),
        sources={"sources.list.d/git-core.list": _PPA},
    )
    assert done.returncode == 1
    assert "no Ubuntu package source found" in done.stdout
    assert "SETUP FAILURE" in done.stdout
    assert len(_apt_calls(log)) == 2


def test_no_try_starts_without_enough_time(tmp_path: Path) -> None:
    done, log = _run(tmp_path, str(tmp_path / "debs"), "20", "php-cli", serving="own")
    assert done.returncode == 1
    assert "not enough time left" in done.stdout
    assert "SETUP FAILURE" in done.stdout
    assert _apt_calls(log) == []


def test_each_apt_call_has_a_short_wait_and_a_limit(tmp_path: Path) -> None:
    _, log = _run(tmp_path, str(tmp_path / "debs"), "200", "php-cli")
    for call in _apt_calls(log):
        assert "Acquire::http::Timeout=10" in call
        assert "Acquire::https::Timeout=10" in call
        assert "Acquire::Retries=0" in call
    limits = [int(line.split()[1]) for line in log.splitlines() if line.startswith("timeout ")]
    assert limits, log
    assert all(0 < limit <= 150 for limit in limits)
    # The first call gets the full 150 s, and no call goes past the 200 s.
    assert limits[0] == 150


@pytest.mark.parametrize("args", [[], ["debs"], ["debs", "300"], ["debs", "soon", "php-cli"]])
def test_usage(tmp_path: Path, args: list[str]) -> None:
    done, log = _run(tmp_path, *args)
    assert done.returncode == 2
    assert "usage:" in done.stderr
    assert log == ""
