#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group
#
# Publishes the docs of one `v*` tag with mike onto the gh-pages branch of
# the remote `origin`. .github/workflows/docs-site.yml runs it; its header
# explains the versions.
#
#   final tag (v1.0.0, v1.0.3)  publishes under MAJOR.MINOR (1.0). When it
#                               is the newest release, it moves `latest`
#                               there and points the site root at `latest`.
#   final tag of an older line  publishes under MAJOR.MINOR (0.9) only.
#   (v0.9.4 after v1.0.0)       `latest` and the site root stay on the
#                               newest release.
#   final tag, a newer patch    publishes nothing: the minor's folder holds
#   of its minor exists         the newer patch's pages, and they stay.
#   (v1.0.0 after v1.0.1)
#
# "Newest" is decided by the version numbers of the final tags on origin
# (`sort -V`), not by the date of a tag.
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
# A release tag has the form vMAJOR.MINOR or vMAJOR.MINOR.PATCH; an rc tag
# adds `-<name>` (v1.0.0-rc.1). A name with four or more numbers is not a
# release tag: the script refuses it as input and ignores it on origin.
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

# newest_final_tag <glob>: prints the newest final tag (vMAJOR.MINOR[.PATCH],
# no `-`) of origin that matches <glob>, by version number. TAG is counted
# too. Returns 1 when origin cannot be read.
newest_final_tag() {
  local refs
  refs=$(git ls-remote --tags origin "refs/tags/$1") || return 1
  {
    printf '%s\n' "${refs}" | awk '{print $2}' | sed -e 's#^refs/tags/##' -e 's#\^{}$##'
    printf '%s\n' "${TAG}"
  } | final_tags | sort -u -V | tail -n 1
}

attempt_deploy() {
  pages_fetch || return 1
  NOTHING_PUBLISHED=0
  DEFAULT_PAGE=kept
  case "${TAG}" in
    *-*)
      # Read on every attempt: the final tag of the minor can arrive while
      # this run waits. A failed read must stop the deploy, not count as
      # "no final tag".
      TAGS=$(git ls-remote --tags origin "refs/tags/v${MINOR}.*") || return 1
      if printf '%s\n' "${TAGS}" | awk '{print $2}' | sed -e 's#^refs/tags/##' -e 's#\^{}$##' \
        | final_tags >/dev/null; then
        VERSION="${TAG#v}"
      else
        VERSION="${MINOR}"
      fi
      "${MIKE[@]}" deploy "${VERSION}" || return 1
      ;;
    *)
      VERSION="${MINOR}"
      # Read on every attempt, like the rc case: a newer tag can arrive
      # while this run waits.
      NEWEST=$(newest_final_tag "v${MINOR}.*") || return 1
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
      ;;
  esac
  git push origin gh-pages || return 2
}

VERSION=""
NOTHING_PUBLISHED=0
DEFAULT_PAGE=kept
pages_publish attempt_deploy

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
