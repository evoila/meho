# shellcheck shell=bash
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group
#
# Where CI gets Ubuntu packages: Ubuntu's main archive first, then a short
# fixed list of official Ubuntu country mirrors. The country mirrors are
# run by other people on other servers, so they still answer when the main
# archive is down. Each one carries the whole archive, also the security
# updates.
#
# Two scripts read this list, so they always agree:
# - scripts/ci/second_site_smoke.sh --ubuntu-packages: a runner site counts
#   as online when one of these answers.
# - scripts/ci/apt_download_install.sh: a unit test shard whose package
#   cache misses tries the runner's own package sources, then each mirror.
#
# Each entry ends in /ubuntu/. Keep the list short: the smoke check tries
# every entry, and its worst case must fit the time limit of the smoke job
# (backend/tests/test_ci_second_runner_site.py checks this).
#
# shellcheck disable=SC2034
ubuntu_package_sources=(
  http://archive.ubuntu.com/ubuntu/
  http://de.archive.ubuntu.com/ubuntu/
  http://nl.archive.ubuntu.com/ubuntu/
)
