#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group
#
# Checks one runner of the second or third runner site. The result decides
# if CI may use the site, so it fails on every doubt.
#
# Usage: second_site_smoke.sh [--site <site>] --image <image>
#                             [--ubuntu-packages] <url>...
#   --site   the site this runner must be on: site2 (the default) or site3
#   --image  a public test image; `docker pull` must get it (on the site it
#            comes through the site's own Docker Hub cache)
#   --ubuntu-packages
#            this runner must reach Ubuntu packages: the archive or one of
#            the mirrors in scripts/ci/ubuntu_package_sources.sh. One that
#            answers is enough, and the output says which one it was.
#   <url>    the URLs this runner must reach. Name a file that exists: the
#            check needs a 2xx answer, after redirects. An error answer such
#            as a 502 from a proxy does not count as reached.
#
# A public server can be slow for a moment. So each URL and the image pull get
# up to three tries, with a pause of 10 seconds between them. One failed try
# does not fail the check. A failed try prints one line with its exit code.
# For Ubuntu packages a try asks every source of the list once, and the
# check passes when one of them answers. A source that does not answer then
# gets a warning that names it: a site with an allow list needs its host on
# that list to use it when the archive is down.
# The addresses this runner must NOT reach get one try only, see below.
#
# The runner must have MEHO_CI_SITE=<site> in its pod env, for example
# MEHO_CI_SITE=site2. It proves the job reached that site.
#
# The addresses this runner must NOT reach come from the private pod env
# MEHO_CI_DENY_PROBE_HOSTS, a list of host or host:port. A comma or a line
# break ends an entry, so a list that wraps onto a new line is read whole. Each
# one must end in a curl timeout (exit code 28). Every other result fails the
# check: a success, a refused connection or a certificate error means the
# packets got through, and any other error means the check proved nothing.
# curl also ends with 28 when a name lookup times out. No connection was tried
# then, so a timeout counts only after the name was resolved.
#
# The logs of this public repository are public. So each address is masked
# with ::add-mask:: before it is used, and only its position and the exit code
# are printed, never the address. The output of `docker pull` is dropped for
# the same reason: an error text can name the cache.
set -uo pipefail

connect_seconds=5
deny_max_seconds=10
reach_max_seconds=30
# Each Ubuntu package source gets a shorter limit: each try asks every
# source of the list.
source_max_seconds=10
# A pull that hangs is stopped here and counts as a failed try. With the URL
# tries this keeps the whole check inside the job's limit of 15 minutes.
pull_max_seconds=40
tries=3
pause_seconds=10

site="site2"
title="Second runner site smoke"
fail() {
  echo "::error title=${title}::${1}"
  exit 1
}

# True for a curl time of zero, which means that step never finished. Also
# true for an empty value.
is_zero() {
  [[ "${1}" =~ ^0*(\.0*)?$ ]]
}

if [[ "${1:-}" == "--site" ]]; then
  site="${2:-}"
  shift 2 || shift $#
fi
case "${site}" in
  site2) name="second" ;;
  site3) name="third"; title="Third runner site smoke" ;;
  *) fail "No known site to check was given (--site site2 or --site site3)." ;;
esac
if [[ "${MEHO_CI_SITE:-}" != "${site}" ]]; then
  fail "MEHO_CI_SITE is not '${site}' on this runner, so this job did not reach the ${name} site."
fi
image=""
if [[ "${1:-}" == "--image" ]]; then
  image="${2:-}"
  shift 2 || shift $#
fi
packages=""
if [[ "${1:-}" == "--ubuntu-packages" ]]; then
  packages="yes"
  shift
fi
if [[ ! "${image}" =~ ^docker\.io/[A-Za-z0-9._/-]+(:[A-Za-z0-9._-]+|@sha256:[0-9a-f]{64})$ ]]; then
  fail "No public docker.io test image to pull was given (--image)."
fi
if [[ $# -eq 0 ]]; then
  fail "No URL to reach was given."
fi
if ! command -v curl >/dev/null 2>&1; then
  fail "curl is not installed on this runner."
fi
if ! command -v docker >/dev/null 2>&1; then
  fail "docker is not installed on this runner."
fi

# `read` stops at the first line break, so every line break becomes a comma
# first. Otherwise the entries after it would never be checked.
deny_list="${MEHO_CI_DENY_PROBE_HOSTS:-}"
deny_list="${deny_list//$'\r'/,}"
deny_list="${deny_list//$'\n'/,}"
IFS=',' read -ra raw_entries <<<"${deny_list}"
deny_urls=()
position=0
for entry in ${raw_entries[@]+"${raw_entries[@]}"}; do
  entry="${entry//[[:space:]]/}"
  [[ -n "${entry}" ]] || continue
  position=$(( position + 1 ))
  colons="${entry//[^:]/}"
  echo "::add-mask::${entry}"
  if [[ "${#colons}" -eq 1 ]]; then
    echo "::add-mask::${entry%:*}"
  fi
  # The shape check matters: the entry becomes part of a URL.
  if [[ ! "${entry}" =~ ^[A-Za-z0-9._:-]+$ ]]; then
    fail "Entry ${position} of MEHO_CI_DENY_PROBE_HOSTS is not a host or host:port."
  fi
  if [[ "${#colons}" -eq 1 && ! "${entry##*:}" =~ ^[0-9]+$ ]]; then
    fail "Entry ${position} of MEHO_CI_DENY_PROBE_HOSTS has a port that is not a number."
  fi
  if [[ "${#colons}" -gt 1 ]]; then
    # An IPv6 address needs brackets in a URL.
    deny_urls+=("https://[${entry}]/")
  else
    deny_urls+=("https://${entry}/")
  fi
done
total="${#deny_urls[@]}"
if [[ "${total}" -eq 0 ]]; then
  fail "MEHO_CI_DENY_PROBE_HOSTS is empty, so this check would prove nothing."
fi

for url in "$@"; do
  for (( try = 1; try <= tries; try++ )); do
    # Only a 2xx answer counts. A proxy that cannot reach the server answers
    # with an error status (for example 502), and curl still ends with 0.
    status="$(curl --silent --head --location --connect-timeout "${connect_seconds}" \
      --max-time "${reach_max_seconds}" --output /dev/null --write-out '%{http_code}' \
      "${url}" 2>/dev/null)"
    code=$?
    if [[ "${code}" -eq 0 && "${status}" =~ ^2[0-9][0-9]$ ]]; then
      break
    fi
    if [[ "${code}" -ne 0 ]]; then
      why="curl exit code ${code}"
    else
      why="HTTP status ${status:-none}"
    fi
    echo "try ${try} of ${tries}: cannot reach ${url} (${why})"
    if (( try < tries )); then
      sleep "${pause_seconds}"
    fi
  done
  if (( try > tries )); then
    fail "Cannot reach ${url} (${why}). Unit test shards need it, so this site must not count as online."
  fi
  if (( try > 1 )); then
    echo "reached ${url} (HTTP status ${status}) on try ${try} of ${tries}, after a retry"
  else
    echo "reached ${url} (HTTP status ${status})"
  fi
done

# Asks each Ubuntu package source once, in up to three tries of the whole
# list. Sets `answered` to the sources that answered in the last try, and
# `silent` to the others, each with the reason.
check_ubuntu_packages() {
  local here source status code why
  here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  # shellcheck source=scripts/ci/ubuntu_package_sources.sh
  . "${here}/ubuntu_package_sources.sh" || fail "Cannot read the list of Ubuntu package sources."
  for (( try = 1; try <= tries; try++ )); do
    answered=()
    silent=()
    for source in "${ubuntu_package_sources[@]}"; do
      status="$(curl --silent --head --location --connect-timeout "${connect_seconds}" \
        --max-time "${source_max_seconds}" --output /dev/null --write-out '%{http_code}' \
        "${source}" 2>/dev/null)"
      code=$?
      if [[ "${code}" -eq 0 && "${status}" =~ ^2[0-9][0-9]$ ]]; then
        answered+=("${source}")
        continue
      fi
      if [[ "${code}" -ne 0 ]]; then
        why="curl exit code ${code}"
      else
        why="HTTP status ${status:-none}"
      fi
      silent+=("${source} (${why})")
      echo "try ${try} of ${tries}: cannot reach ${source} (${why})"
    done
    if [[ "${#answered[@]}" -gt 0 ]]; then
      return 0
    fi
    if (( try < tries )); then
      sleep "${pause_seconds}"
    fi
  done
  return 1
}

if [[ -n "${packages}" ]]; then
  if ! check_ubuntu_packages; then
    tried=""
    for entry in "${silent[@]}"; do
      tried+="${tried:+, }${entry}"
    done
    fail "Cannot reach the Ubuntu package archive or any of its mirrors (${tried}), so unit test shards cannot install packages when their package cache misses, and this site must not count as online."
  fi
  if [[ "${answered[0]}" == "${ubuntu_package_sources[0]}" ]]; then
    echo "Ubuntu packages: the archive ${answered[0]} answered"
  else
    echo "Ubuntu packages: the archive ${ubuntu_package_sources[0]} did not answer, the mirror ${answered[0]} answered. Unit test shards use the mirrors when their package cache misses."
  fi
  for entry in ${silent[@]+"${silent[@]}"}; do
    echo "::warning title=${title}::The Ubuntu package source ${entry} does not answer on this runner. If this site has an allow list, the host of that source must be on it before the site can use it."
  done
fi

for (( try = 1; try <= tries; try++ )); do
  timeout --kill-after=5 "${pull_max_seconds}" docker pull --quiet "${image}" >/dev/null 2>&1
  code=$?
  if [[ "${code}" -eq 0 ]]; then
    break
  fi
  echo "try ${try} of ${tries}: docker pull ${image} failed (exit code ${code})"
  if (( try < tries )); then
    sleep "${pause_seconds}"
  fi
done
if (( try > tries )); then
  fail "docker pull ${image} failed (exit code ${code}). Unit test shards pull test images, so this site must not count as online."
fi
if (( try > 1 )); then
  echo "pulled ${image} on try ${try} of ${tries}, after a retry"
else
  echo "pulled ${image}"
fi

bad=0
# One try per address, never a retry: a single answer from such an address
# shows the packets got through, and a later timeout cannot undo that.
for (( i = 0; i < total; i++ )); do
  # No --insecure: a certificate error must count as "got through".
  # --noproxy: this checks the runner's own network path.
  # stderr is dropped because curl's error text can hold the address.
  timings="$(curl --silent --noproxy '*' --connect-timeout "${connect_seconds}" \
    --max-time "${deny_max_seconds}" --output /dev/null \
    --write-out '%{time_namelookup} %{time_connect}' "${deny_urls[$i]}" 2>/dev/null)"
  code=$?
  read -r resolved connected <<<"${timings}"
  # An IP address also shows a lookup time above zero. Measured on curl 7.81
  # and 8.18: only a lookup that never finished shows zero.
  if [[ "${code}" -ne 28 ]]; then
    why="Only a timeout (28) shows this site cannot reach it."
  elif is_zero "${resolved}"; then
    why="The name was never resolved, so no connection was tried."
  elif ! is_zero "${connected}"; then
    # curl also ends with 28 when a host accepts and then says nothing.
    why="The connection was made, so the packets got through."
  else
    echo "address $(( i + 1 )) of ${total}: exit code ${code}"
    continue
  fi
  echo "::error title=${title}::Address $(( i + 1 )) of ${total}: exit code ${code}. ${why}"
  bad=1
done

if [[ "${bad}" -ne 0 ]]; then
  exit 1
fi
if [[ -n "${packages}" ]]; then
  echo "${title} passed: ${#} URL(s) and Ubuntu packages (${answered[0]}) reached, 1 test image pulled, ${total} address(es) timed out."
else
  echo "${title} passed: ${#} URL(s) reached, 1 test image pulled, ${total} address(es) timed out."
fi
