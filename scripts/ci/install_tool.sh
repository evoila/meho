#!/usr/bin/env bash
# Put one pinned tool on the PATH of a CI job, without a download when
# possible. It checks the sha256 of every file it uses, in every case.
#
# Usage: install_tool.sh <name> <version> <url> <sha256> [<archive-member>]
#
# Order of choices:
#   1. The program on the PATH is the pinned file (its sha256 is <sha256>):
#      use it. Only a plain program can match; a program from an archive
#      on the PATH is never used.
#   2. The tool folder (the job restores that folder with actions/cache,
#      keyed by the version) holds the downloaded file and its sha256 is
#      <sha256>: use it.
#   3. Download it with fetch_with_retry.sh, check the sha256, and keep the
#      downloaded file in the tool folder so the cache can save it.
#
# The tool folder keeps the file as downloaded, never a program taken out
# of it. A file there that is not the pinned download fails the check and
# is replaced.
# <archive-member> is the path of the program inside a .tar.gz file. Leave
# it out when the URL is the program itself.
# VERSION_ARG is the argument that makes the tool print its version
# (default: --version).
set -euo pipefail

if [[ $# -lt 4 || $# -gt 5 ]]; then
  echo "usage: $0 <name> <version> <url> <sha256> [<archive-member>]" >&2
  exit 2
fi

name="$1"
version="$2"
url="$3"
sha="$4"
member="${5:-}"
version_arg="${VERSION_ARG:---version}"

if [[ ! "${sha}" =~ ^[0-9a-fA-F]{64}$ ]]; then
  echo "${name}: the sha256 must be 64 hex characters; nothing is installed." >&2
  exit 2
fi

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
tool_dir="${HOME}/.cache/meho-ci-tools/${name}-${version}"
bin_dir="${HOME}/.local/bin"

add_to_path() {
  if [[ -n "${GITHUB_PATH:-}" ]]; then
    echo "$1" >> "${GITHUB_PATH}"
  fi
}

# Whether the file $1 has the pinned sha256.
pinned() {
  echo "${sha}  $1" | sha256sum -c --status - 2>/dev/null
}

on_path="$(command -v "${name}" || true)"
if [[ -z "${member}" && -n "${on_path}" ]] && pinned "${on_path}"; then
  echo "${name} ${version} is already on the runner."
  exit 0
fi

work="$(mktemp -d)"
trap 'rm -rf "${work}"' EXIT
# The script uses its own copy, the one it checked.
file="${work}/download"
if [[ -f "${tool_dir}/download" ]] && cp "${tool_dir}/download" "${file}" \
   && pinned "${file}"; then
  echo "${name} ${version} comes from the cache."
else
  echo "${name} ${version} is not on the runner or in the cache. Downloading it."
  rm -rf "${tool_dir}" "${file}"
  "${here}/fetch_with_retry.sh" "${url}" "${file}" "${sha}"
  mkdir -p "${tool_dir}"
  cp "${file}" "${tool_dir}/download"
fi

mkdir -p "${bin_dir}"
if [[ -n "${member}" ]]; then
  tar -xzf "${file}" -C "${work}" "${member}"
  install -m 0755 "${work}/${member}" "${bin_dir}/${name}"
else
  install -m 0755 "${file}" "${bin_dir}/${name}"
fi
add_to_path "${bin_dir}"
"${bin_dir}/${name}" "${version_arg}"
