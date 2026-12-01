#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group
#
# Downloads Ubuntu packages into a cache folder and installs them. The unit
# test shards run it only when their package cache misses (the steps
# "Install PHP CLI" and "Install the GBK locale data" in ci.yml).
#
# Usage: apt_download_install.sh <cache folder> <seconds> <package>...
#   <cache folder>  apt keeps the downloaded package files here, so the
#                   next step can save them to the workflow cache
#   <seconds>       the time this script may use in all; it starts no new
#                   try when less than min_try_seconds are left
#
# Where the packages come from, one try each, in this order:
# 1. The runner's own package sources. On the runner sites that is Ubuntu's
#    main archive.
# 2. Each mirror of scripts/ci/ubuntu_package_sources.sh (the entries after
#    the archive). For such a try the script writes a copy of the runner's
#    Ubuntu package sources that names the mirror instead, and points apt at
#    the copy. Other sources (for example a PPA) are left out of that try.
#    The files in /etc/apt do not change.
# So an outage of the archive does not stop the install.
#
# Each try runs `apt-get update`, then `apt-get install`. Each apt call stops
# after at most 150 seconds. apt waits 10 seconds for a server that does not
# answer and does not retry a file, so a dead server is skipped quickly. A
# failed update is only a warning: one source that does not answer makes it
# exit 100 even when the Ubuntu indexes downloaded. If no try works, the
# script prints "SETUP FAILURE" so a person and the fleet loop can tell it
# from a test failure, and exits 1.
#
# APT_ETC_DIR replaces /etc/apt, for the tests.
set -uo pipefail

call_max_seconds=150
min_try_seconds=30

if [[ $# -lt 3 || ! "$2" =~ ^[0-9]+$ ]]; then
  echo "usage: $0 <cache folder> <seconds> <package>..." >&2
  exit 2
fi
debs="$1"
deadline=$(( SECONDS + 10#$2 ))
shift 2
packages="$*"

here="${BASH_SOURCE[0]%/*}"
[[ "${here}" != "${BASH_SOURCE[0]}" ]] || here="."
# shellcheck source=scripts/ci/ubuntu_package_sources.sh
. "${here}/ubuntu_package_sources.sh" || exit 2
etc="${APT_ETC_DIR:-/etc/apt}"
# The hosts of Ubuntu's archive, its security archive and its mirrors.
ubuntu_uri='https?://([A-Za-z0-9-]+\.)*(archive|security)\.ubuntu\.com/ubuntu/?'

work="$(mktemp -d "${RUNNER_TEMP:-/tmp}/apt-mirror.XXXXXX")" || exit 1
trap 'rm -rf "${work}"' EXIT

# Writes a copy of the runner's Ubuntu package sources that uses mirror $1
# into folder $2. Returns 1 when the runner has no Ubuntu package source.
mirror_sources() {
  local mirror="$1" out="$2" file target found=1
  mkdir -p "${out}/sources.list.d" || return 1
  : >"${out}/sources.list" || return 1
  for file in "${etc}/sources.list" "${etc}/sources.list.d/"*.list "${etc}/sources.list.d/"*.sources; do
    if [[ ! -f "${file}" ]] || ! grep -Eq "${ubuntu_uri}" "${file}"; then
      continue
    fi
    if [[ "${file}" == "${etc}/sources.list" ]]; then
      target="${out}/sources.list"
    else
      target="${out}/sources.list.d/${file##*/}"
    fi
    sed -E "s#${ubuntu_uri}#${mirror}#g" "${file}" >"${target}" || return 1
    found=0
  done
  return "${found}"
}

# The time limit of the next apt call: at most call_max_seconds, and never
# past the deadline.
limit() {
  local left=$(( deadline - SECONDS ))
  echo $(( left < call_max_seconds ? left : call_max_seconds ))
}

mkdir -p "${debs}/partial" || exit 1
apt_opts=(-o Acquire::http::Timeout=10 -o Acquire::https::Timeout=10 -o Acquire::Retries=0)
cache_opts=(-o Dir::Cache::archives="${debs}" -o APT::Keep-Downloaded-Packages=true)
sources=("" "${ubuntu_package_sources[@]:1}")
total="${#sources[@]}"

for (( i = 0; i < total; i++ )); do
  source="${sources[i]}"
  options=("${apt_opts[@]}")
  if [[ -z "${source}" ]]; then
    name="the runner's own package sources"
  else
    name="the mirror ${source}"
    if ! mirror_sources "${source}" "${work}/${i}"; then
      echo "::warning::no Ubuntu package source found in ${etc}, so the mirrors cannot be tried"
      break
    fi
    options+=(-o Dir::Etc::sourcelist="${work}/${i}/sources.list"
      -o Dir::Etc::sourceparts="${work}/${i}/sources.list.d")
  fi
  if (( deadline - SECONDS < min_try_seconds )); then
    echo "::warning::not enough time left for a try with ${name}"
    break
  fi
  echo "try $(( i + 1 )) of ${total}: apt-get update, then install ${packages}, from ${name}"
  if ! timeout "$(limit)" sudo -n DEBIAN_FRONTEND=noninteractive apt-get "${options[@]}" update -y; then
    echo "::warning::apt-get update could not refresh every package index from ${name}; installing from the indexes that did download"
  fi
  if (( deadline - SECONDS > 0 )) \
    && timeout "$(limit)" sudo -n DEBIAN_FRONTEND=noninteractive apt-get "${options[@]}" \
      "${cache_opts[@]}" install -y --fix-broken --no-install-recommends "$@"; then
    echo "installed ${packages} from ${name}"
    exit 0
  fi
  echo "::warning::${packages} did not install from ${name}, or the install ran out of time"
done

echo "::error::SETUP FAILURE, not a test failure: ${packages} did not install from the runner's own package sources or from the Ubuntu mirrors (package mirror problem on the runner)"
exit 1
