#!/usr/bin/env bash
# Install Ubuntu packages for a CI job, and try again when the package
# mirror answers with an error.
#
# Usage: apt_install.sh <package> [<package>...]
#
# Each try runs `apt-get update`, then `apt-get install`. It tries five
# times and waits longer after each failed try (10, 20, 40, 60 s). apt
# retries one file a few times by itself, but only for a few seconds, so a
# mirror that answers with an error for a minute still failed the job.
#
# A failed `apt-get update` is only a warning: one mirror that does not
# answer makes it exit 100 even when the Ubuntu indexes downloaded, and the
# install fails on its own when the package is not in the indexes. After
# the last try the script fails with the exit code of `apt-get install`;
# apt's own error is in the log above.
#
# It runs apt as root: directly when the job is root, else with `sudo -n`.
set -uo pipefail

if [[ $# -lt 1 ]]; then
  echo "usage: $0 <package> [<package>...]" >&2
  exit 2
fi

as_root=()
if [[ "$(id -u)" != "0" ]] && command -v sudo >/dev/null 2>&1; then
  as_root=(sudo -n)
fi

run_apt() {
  "${as_root[@]}" env DEBIAN_FRONTEND=noninteractive apt-get "$@"
}

pauses=(10 20 40 60)
tries=$((${#pauses[@]} + 1))

for ((try = 1; try <= tries; try++)); do
  if ! run_apt update -y; then
    echo "::warning::apt-get update failed (try ${try} of ${tries}); installing from the package indexes that did download"
  fi
  run_apt install -y --no-install-recommends "$@" && exit 0
  status=$?
  if ((try < tries)); then
    pause="${pauses[$((try - 1))]}"
    echo "::warning::apt-get install $* failed (try ${try} of ${tries}). Trying again in ${pause} s."
    sleep "${pause}"
  fi
done

echo "::error::apt-get install $* failed after ${tries} tries. The apt error is above."
exit "${status}"
