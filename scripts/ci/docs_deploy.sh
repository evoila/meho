#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group
#
# Publishes the docs of one `v*` tag with mike onto the gh-pages branch of
# the remote `origin`. .github/workflows/docs-site.yml runs it; its header
# explains the versions.
#
#   newest final tag            publishes under MAJOR.MINOR (1.0), moves
#   (v1.0.0, v1.0.3)            `latest` there and points the site root at
#                               `latest`.
#   older final tag             publishes under its own MAJOR.MINOR (0.9)
#   (v0.9.0 when v1.0.0 exists) without moving `latest` or the site root.
#   rc tag, minor not final yet publishes under MAJOR.MINOR (1.0): the rc
#   (v1.0.0-rc.1, no v1.0.x)    docs are that minor's docs in progress.
#                               `latest` and the site root stay where they
#                               are.
#   rc tag, minor already final publishes under the rc's own name
#   (v1.0.1-rc.1 after v1.0.0)  (1.0.1-rc.1). `latest` points at the 1.0
#                               folder, so writing the rc into 1.0 would
#                               show rc pages to every reader of `latest`.
#
# mike commits locally; the script pushes with a plain `git push`. When the
# push is refused because a main publish (docs_publish_dev.sh) moved
# gh-pages, it fetches gh-pages again, picks the version again and builds
# again, at most 3 times (scripts/ci/docs_pages.sh).
#
# Usage:
#   docs_deploy.sh <tag name>
#   docs_deploy.sh --manual-release-tag <vMAJOR.MINOR[.PATCH]>
#
# Prints the published version and, when GITHUB_OUTPUT is set, writes
# `version=<it>` there for the reachability check.
# MIKE (optional) is the mike command; default: the locked docs toolchain.
set -euo pipefail

MANUAL_RELEASE_TAG=0
if [ "${1:-}" = "--manual-release-tag" ]; then
  MANUAL_RELEASE_TAG=1
  shift
fi

TAG="${1:?usage: docs_deploy.sh [--manual-release-tag] <tag name>}"
if [ "$#" -ne 1 ]; then
  echo "usage: docs_deploy.sh [--manual-release-tag] <tag name>" >&2
  exit 1
fi
read -r -a MIKE <<< "${MIKE:-uv run --project backend --no-sync mike}"

if [ "${MANUAL_RELEASE_TAG}" -eq 1 ]; then
  # Manual hand publish from main accepts only vMAJOR.MINOR or vMAJOR.MINOR.PATCH.
  if ! [[ "${TAG}" =~ ^v[0-9]+\.[0-9]+(\.[0-9]+)?$ ]]; then
    echo "Input '${TAG}' is not a release tag of the form vMAJOR.MINOR or vMAJOR.MINOR.PATCH — nothing to deploy." >&2
    exit 1
  fi
else
  # Require a full vMAJOR.MINOR[.PATCH][-rc...] shape: a malformed tag (e.g. `v1-hotfix`)
  # must fail here, not publish a garbage entry in the version selector.
  if ! [[ "${TAG}" =~ ^v[0-9]+\.[0-9]+(\.[0-9]+)?(-[A-Za-z0-9.]+)?$ ]]; then
    echo "Ref '${TAG}' is not a vMAJOR.MINOR[.PATCH] tag — nothing to deploy." >&2
    exit 1
  fi
fi
MINOR=$(printf '%s' "${TAG#v}" | sed -E 's/^([0-9]+\.[0-9]+).*/\1/')

# shellcheck source=scripts/ci/docs_pages.sh disable=SC1091
. "$(dirname "${BASH_SOURCE[0]}")/docs_pages.sh"

# Returns 0 when TAG is the newest final vMAJOR.MINOR[.PATCH] tag on origin
# (no strictly higher final tag exists), 1 when a strictly newer final tag
# exists, and 2 on parse/runtime failure.
is_newest_final_tag() {
  local tag="$1"
  local remote_tags="$2"
  python3 - "$tag" "$remote_tags" <<'PY'
import re
import sys

tag = sys.argv[1]
remote_lines = sys.argv[2].splitlines()
final_re = re.compile(r"^v([0-9]+)\.([0-9]+)(?:\.([0-9]+))?$")

def parse_ver(name: str) -> tuple[int, int, int] | None:
    m = final_re.match(name)
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3) or 0))

target = parse_ver(tag)
if target is None:
    sys.exit(2)

highest = target
for line in remote_lines:
    parts = line.split()
    if len(parts) < 2:
        continue
    ref = parts[1]
    if ref.endswith("^{}") or not ref.startswith("refs/tags/"):
        continue
    v = parse_ver(ref[len("refs/tags/"):])
    if v is not None and v > highest:
        highest = v

sys.exit(0 if target >= highest else 1)
PY
}

attempt_deploy() {
  pages_fetch || return 1
  case "${TAG}" in
    *-*)
      # Read on every attempt: the final tag of the minor can arrive while
      # this run waits. A failed read must stop the deploy, not count as
      # "no final tag".
      TAGS=$(git ls-remote --tags origin "refs/tags/v${MINOR}.*") || return 1
      if printf '%s\n' "${TAGS}" | awk '{print $2}' | grep -q -v -e '-' -e '^$'; then
        VERSION="${TAG#v}"
      else
        VERSION="${MINOR}"
      fi
      "${MIKE[@]}" deploy "${VERSION}" || return 1
      ;;
    *)
      VERSION="${MINOR}"
      ALL_TAGS=$(git ls-remote --tags origin "refs/tags/v*") || return 1
      set +e
      is_newest_final_tag "${TAG}" "${ALL_TAGS}"
      newest_rc=$?
      set -e
      if [ "${newest_rc}" -eq 0 ]; then
        "${MIKE[@]}" deploy --update-aliases "${VERSION}" latest || return 1
        "${MIKE[@]}" set-default latest || return 1
      elif [ "${newest_rc}" -eq 1 ]; then
        "${MIKE[@]}" deploy "${VERSION}" || return 1
      else
        echo "Failed to compare '${TAG}' against remote release tags — aborting." >&2
        return 1
      fi
      ;;
  esac
  git push origin gh-pages || return 2
}

VERSION=""
pages_publish attempt_deploy

echo "Published docs version ${VERSION}."
if [ -n "${GITHUB_OUTPUT:-}" ]; then
  printf 'version=%s\n' "${VERSION}" >> "${GITHUB_OUTPUT}"
fi
