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
#            a unit test shard on this runner must get php and the GBK locale
#            data: they are in the runner image, or the Ubuntu archive
#            answers, so a shard whose package cache misses can install
#            them. The output says which of the two it was. This only
#            checks: it installs nothing and changes no apt file. The
#            check asks the archive for the file dists/<release>/InRelease,
#            not for a folder: the archive can refuse a folder while its
#            files work. <release> is the release name of the runner image
#            (for example noble), read from /etc/os-release.
#   <url>    the URLs this runner must reach. Name a file that exists: the
#            check needs a 2xx answer, after redirects. An error answer such
#            as a 502 from a proxy does not count as reached.
#
# A public server can be slow for a moment. So each URL and the image pull get
# up to three tries, with a pause of 10 seconds between them. One failed try
# does not fail the check. A failed try prints one line with its exit code.
# The Ubuntu archive gets the same three tries when php or the locale data
# are not in the runner image.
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

ubuntu_archive="http://archive.ubuntu.com/ubuntu/"
archive_url="${ubuntu_archive}"
i18n_dir="${MEHO_CI_I18N_DIR:-/usr/share/i18n}"
os_release="${MEHO_CI_OS_RELEASE:-/etc/os-release}"

# The same checks as ready() in the step "Install the GBK locale data" of
# ci.yml, and php for the step "Install PHP CLI".
in_image() {
  command -v php >/dev/null 2>&1 \
    && command -v localedef >/dev/null 2>&1 \
    && [[ -f "${i18n_dir}/locales/zh_CN" ]] \
    && [[ -f "${i18n_dir}/charmaps/GBK.gz" ]] \
    && [[ -f "${i18n_dir}/charmaps/GB18030.gz" ]]
}

# Prints the Ubuntu release name of the runner image, for example noble.
# UBUNTU_CODENAME wins over VERSION_CODENAME, so an image built on Ubuntu
# still gives the name the Ubuntu archive knows.
# A value may stand in double quotes, in single quotes or in no quotes.
release_name() {
  local key value ubuntu="" version=""
  local double_quoted='^"(.*)"$' single_quoted="^'(.*)'$"
  [[ -r "${os_release}" ]] || return 0
  while IFS='=' read -r key value || [[ -n "${key}" ]]; do
    if [[ "${value}" =~ ${double_quoted} || "${value}" =~ ${single_quoted} ]]; then
      value="${BASH_REMATCH[1]}"
    fi
    case "${key}" in
      UBUNTU_CODENAME) ubuntu="${value}" ;;
      VERSION_CODENAME) version="${value}" ;;
    esac
  done < "${os_release}"
  echo "${ubuntu:-${version}}"
}

# True when the archive gives a 2xx answer in up to three tries.
archive_answers() {
  local release
  release="$(release_name)"
  if [[ ! "${release}" =~ ^[a-z]+$ ]]; then
    why="no Ubuntu release name in ${os_release}"
    echo "cannot check ${ubuntu_archive}: ${why}"
    return 1
  fi
  archive_url="${ubuntu_archive}dists/${release}/InRelease"
  for (( try = 1; try <= tries; try++ )); do
    status="$(curl --silent --head --location --connect-timeout "${connect_seconds}" \
      --max-time "${reach_max_seconds}" --output /dev/null --write-out '%{http_code}' \
      "${archive_url}" 2>/dev/null)"
    code=$?
    if [[ "${code}" -eq 0 && "${status}" =~ ^2[0-9][0-9]$ ]]; then
      return 0
    fi
    if [[ "${code}" -ne 0 ]]; then
      why="curl exit code ${code}"
    else
      why="HTTP status ${status:-none}"
    fi
    echo "try ${try} of ${tries}: cannot reach ${archive_url} (${why})"
    if (( try < tries )); then
      sleep "${pause_seconds}"
    fi
  done
  return 1
}

packages_from=""
if [[ -n "${packages}" ]]; then
  if in_image; then
    packages_from="the runner image"
    echo "Ubuntu packages: php and the locale data are in the runner image"
  elif archive_answers; then
    packages_from="the archive"
    echo "Ubuntu packages: the archive ${archive_url} answered"
  else
    fail "php or the GBK locale data are missing in the runner image and the Ubuntu archive ${archive_url} did not answer (${why}), so a unit test shard whose package cache misses cannot install them, and this site must not count as online."
  fi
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
  echo "${title} passed: ${#} URL(s) reached, Ubuntu packages from ${packages_from}, 1 test image pulled, ${total} address(es) timed out."
else
  echo "${title} passed: ${#} URL(s) reached, 1 test image pulled, ${total} address(es) timed out."
fi
