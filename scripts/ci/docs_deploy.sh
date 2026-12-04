#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group
#
# Publishes the docs of one `v*` tag with mike onto the gh-pages branch of
# the remote `origin`. .github/workflows/docs-site.yml runs it; its header
# explains the versions.
#
#   release tag (v1.0, v1.0.3)  publishes under MAJOR.MINOR (1.0). When it
#                               is the newest release, it moves `latest`
#                               there and points the site root at `latest`.
#   release tag of an older     publishes under MAJOR.MINOR (0.9) only.
#   line (v0.9.4 after v1.0.0)  `latest` and the site root stay on the
#                               newest release.
#   release tag, a newer patch  publishes nothing: the minor's folder holds
#   of its line exists          the newer patch's pages, and they stay.
#   (v1.0.0 after v1.0.1)
#   any other tag (v1.0.1-rc.1) publishes nothing. Only a release tag
#                               publishes release docs.
#
# A release tag has exactly the form vMAJOR.MINOR or vMAJOR.MINOR.PATCH.
# The release line of a tag is its MAJOR.MINOR; its tags are vMAJOR.MINOR
# itself and every vMAJOR.MINOR.PATCH. "Newest" is decided by the version
# numbers of the release tags on origin (`sort -V`), not by the date of a
# tag. A name with four or more numbers is not a release tag: the script
# refuses it as input and ignores it on origin.
#
# mike commits locally; the script pushes with a plain `git push`. When the
# push is refused because a main publish (docs_publish_dev.sh) moved
# gh-pages, it fetches gh-pages again, picks the version again and builds
# again, at most 3 times (scripts/ci/docs_pages.sh).
#
# Usage: docs_deploy.sh <tag name>
# Prints the published version. When GITHUB_OUTPUT is set, it writes there:
#   published=true|false   false when the script decided to publish nothing.
#                          Then no version folder was written, and the
#                          reachability check is skipped.
#   version=<it>           the published version, only when published=true.
#   default_page=moved|kept  whether `latest` and the site root moved.
# MIKE (optional) is the mike command; default: the locked docs toolchain.
set -euo pipefail

TAG="${1:?usage: docs_deploy.sh <tag name>}"
read -r -a MIKE <<< "${MIKE:-uv run --project backend --no-sync mike}"

# A malformed tag (e.g. `v1-hotfix`, `v1.0.0.1`) must fail here, not
# publish a garbage entry in the version selector.
RELEASE_RE='v[0-9]+\.[0-9]+(\.[0-9]+)?'
FINAL_TAG_RE="^${RELEASE_RE}\$"
if ! [[ "${TAG}" =~ ^${RELEASE_RE}(-.+)?$ ]]; then
  echo "Ref '${TAG}' is not a vMAJOR.MINOR[.PATCH] tag — nothing to deploy." >&2
  exit 1
fi
MINOR=$(printf '%s' "${TAG#v}" | sed -E 's/^([0-9]+\.[0-9]+).*/\1/')

# shellcheck source=scripts/ci/docs_pages.sh
. "$(dirname "${BASH_SOURCE[0]}")/docs_pages.sh"

# final_tags: keeps only the release tags (FINAL_TAG_RE) of the tag names on
# stdin.
final_tags() {
  grep -E "${FINAL_TAG_RE}"
}

# newest_final_tag <pattern>...: prints the newest release tag of origin that
# matches one of the ls-remote patterns, by version number. TAG is counted
# too. Returns 1 when origin cannot be read.
newest_final_tag() {
  local refs pattern
  local -a patterns=()
  for pattern in "$@"; do
    patterns+=("refs/tags/${pattern}")
  done
  refs=$(git ls-remote --tags origin "${patterns[@]}") || return 1
  {
    printf '%s\n' "${refs}" | awk '{print $2}' | sed -e 's#^refs/tags/##' -e 's#\^{}$##'
    printf '%s\n' "${TAG}"
  } | final_tags | sort -u -V | tail -n 1
}

attempt_deploy() {
  pages_fetch || return 1
  NOTHING_PUBLISHED=0
  DEFAULT_PAGE=kept
  VERSION="${MINOR}"
  # Read on every attempt: a newer tag can arrive while this run waits.
  NEWEST=$(newest_final_tag "v${MINOR}" "v${MINOR}.*") || return 1
  if [ "${NEWEST}" != "${TAG}" ]; then
    echo "${NEWEST} is newer than ${TAG} and has the same docs version ${VERSION}. Its pages stay — nothing to publish."
    NOTHING_PUBLISHED=1
    return 0
  fi
  NEWEST=$(newest_final_tag "v*") || return 1
  if [ "${NEWEST}" = "${TAG}" ]; then
    "${MIKE[@]}" deploy --update-aliases "${VERSION}" latest || return 1
    "${MIKE[@]}" set-default latest || return 1
    DEFAULT_PAGE=moved
  else
    echo "${NEWEST} is the newest release, so \`latest\` and the site root stay on it."
    "${MIKE[@]}" deploy "${VERSION}" || return 1
  fi
  git push origin gh-pages || return 2
}

VERSION=""
NOTHING_PUBLISHED=0
DEFAULT_PAGE=kept
if [[ "${TAG}" =~ ${FINAL_TAG_RE} ]]; then
  pages_publish attempt_deploy
else
  echo "${TAG} is not a release tag. Only a release tag publishes docs — nothing to publish."
  NOTHING_PUBLISHED=1
fi

if [ "${NOTHING_PUBLISHED}" -eq 0 ]; then
  echo "Published docs version ${VERSION}."
fi
if [ -n "${GITHUB_OUTPUT:-}" ]; then
  if [ "${NOTHING_PUBLISHED}" -eq 1 ]; then
    printf 'published=false\n' >> "${GITHUB_OUTPUT}"
  else
    printf 'published=true\nversion=%s\n' "${VERSION}" >> "${GITHUB_OUTPUT}"
  fi
  printf 'default_page=%s\n' "${DEFAULT_PAGE}" >> "${GITHUB_OUTPUT}"
fi
