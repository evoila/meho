#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group
#
# Publishes the docs of one `v*` tag with mike onto the gh-pages branch of
# the remote `origin`. .github/workflows/docs-site.yml runs it; its header
# explains the versions.
#
#   final tag of the newest     publishes under MAJOR.MINOR (1.0), moves
#   release (v1.0.3)            `latest` there and points the site root at
#                               `latest`. "Newest" is by version number of
#                               the final tags, not by the date of a tag.
#   final tag of an older line  publishes under its MAJOR.MINOR (0.9).
#   (v0.9.4 after v1.0.0)       `latest` and the site root stay where they
#                               are.
#   older final tag of the      fails and publishes nothing: `latest` serves
#   newest line (v1.0.2 after   that line's folder, so it would show older
#   v1.0.3)                     pages to every reader of `latest`.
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
# Usage: docs_deploy.sh <tag name>
# Prints the published version and, when GITHUB_OUTPUT is set, writes
# `version=<it>` there for the reachability check.
# MIKE (optional) is the mike command; default: the locked docs toolchain.
set -euo pipefail

TAG="${1:?usage: docs_deploy.sh <tag name>}"
read -r -a MIKE <<< "${MIKE:-uv run --project backend --no-sync mike}"

# Require a full vMAJOR.MINOR prefix: a malformed tag (e.g. `v1-hotfix`)
# must fail here, not publish a garbage entry in the version selector.
# A final tag must match the whole form: `latest` is picked by comparing
# final tags by version number, and a tag like `v1.0.3x` has none.
case "${TAG}" in
  v[0-9]*.[0-9]*-*) ;;
  v[0-9]*.[0-9]*) [[ "${TAG}" =~ ^v[0-9]+\.[0-9]+(\.[0-9]+)?$ ]] || TAG_BAD=1 ;;
  *) TAG_BAD=1 ;;
esac
if [ -n "${TAG_BAD:-}" ]; then
  echo "Ref '${TAG}' is not a vMAJOR.MINOR[.PATCH] tag — nothing to deploy." >&2
  exit 1
fi
MINOR=$(printf '%s' "${TAG#v}" | sed -E 's/^([0-9]+\.[0-9]+).*/\1/')

# shellcheck source=scripts/ci/docs_pages.sh disable=SC1091 # checked on its own
. "$(dirname "${BASH_SOURCE[0]}")/docs_pages.sh"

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
      # Read on every attempt, like the rc case: a newer release can arrive
      # while this run waits.
      TAGS=$(git ls-remote --tags origin 'refs/tags/v*') || return 1
      NEWEST=$(
        { printf '%s\n' "${TAGS}" | awk '{print $2}' | sed -e 's#^refs/tags/##' -e 's/\^{}$//'
          printf '%s\n' "${TAG}"; } \
          | grep -E '^v[0-9]+\.[0-9]+(\.[0-9]+)?$' | sort -V | tail -n 1
      ) || return 1
      [ -n "${NEWEST}" ] || return 1
      VERSION="${MINOR}"
      if [ "${NEWEST}" = "${TAG}" ]; then
        "${MIKE[@]}" deploy --update-aliases "${VERSION}" latest || return 1
        "${MIKE[@]}" set-default latest || return 1
      elif [ "$(printf '%s' "${NEWEST#v}" | sed -E 's/^([0-9]+\.[0-9]+).*/\1/')" = "${MINOR}" ]; then
        echo "${NEWEST} is a newer release of ${MINOR}. Publish from ${NEWEST}, not from ${TAG}." >&2
        return 1
      else
        "${MIKE[@]}" deploy "${VERSION}" || return 1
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
