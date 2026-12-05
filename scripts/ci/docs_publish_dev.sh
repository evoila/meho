#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group
#
# Publishes the docs of the current checkout (main) as the docs version `dev`,
# with the title "next release (not released yet)".
# .github/workflows/docs-site.yml runs it after a push to main that changes
# docs-site/, docs-site-overrides/ or mkdocs.yml.
#
# `dev` never gets the `latest` alias and is never the site default. Only a
# release tag moves `latest` (scripts/ci/docs_deploy.sh). So the pages behind
# `latest` always come from the same commit as the newest release, and a
# guide never names a setting that the installed release does not know yet.
#
# Guards on the gh-pages branch:
#   * mike commits locally first, the script pushes only after its checks;
#   * it pushes nothing when the site is the same as on the remote branch
#     (no empty commit; the build time line of the pages and the dates in
#     sitemap.xml and sitemap.xml.gz do not count);
#   * it refuses to push when a file outside the `dev/` folder would be
#     deleted (the release versions, versions.json, the site root). Inside
#     that folder the pages follow main: a page that main moved or removed
#     goes away there, and the script lists it;
#   * the push is a plain push, and the file counts before and after are
#     printed;
#   * when the push is refused because gh-pages moved (a tag deploy), it
#     fetches the branch again, builds again and checks again, at most 3
#     times, then fails (scripts/ci/docs_pages.sh).
#
# Usage: docs_publish_dev.sh
# Prints the published version and, when GITHUB_OUTPUT is set, writes
# `version=dev` there for the reachability check. Nothing is written when
# nothing was published.
# MIKE (optional) is the mike command; default: the locked docs toolchain.
set -euo pipefail

read -r -a MIKE <<< "${MIKE:-uv run --project backend --no-sync mike}"

# shellcheck source=scripts/ci/docs_pages.sh
. "$(dirname "${BASH_SOURCE[0]}")/docs_pages.sh"

VERSION="dev"
TITLE="next release (not released yet)"

attempt_publish() {
  # The branch exists after the first tag deploy.
  pages_fetch || return 1
  git show-ref --verify --quiet refs/heads/gh-pages || {
    echo "gh-pages does not exist yet — a tag deploy makes it first." >&2
    return 1
  }
  BEFORE_COUNT=$(git ls-tree -r --name-only refs/remotes/origin/gh-pages | wc -l) || return 1

  # No alias and no set-default: `latest` and the site root stay on the
  # newest release.
  "${MIKE[@]}" deploy --title "${TITLE}" "${VERSION}" || return 1

  AFTER_COUNT=$(git ls-tree -r --name-only refs/heads/gh-pages | wc -l) || return 1
  echo "gh-pages file count: ${BEFORE_COUNT} (remote), ${AFTER_COUNT} (new)."

  # The build writes its build date into the pages ("Build Date UTC") and
  # into the sitemap, so the trees differ on every build. That line and the
  # two sitemap files do not count as a change. When a page changed, the push
  # takes the new sitemap files with it.
  if git diff --quiet -I'^Build Date UTC' refs/remotes/origin/gh-pages refs/heads/gh-pages \
    -- . ":(exclude)${VERSION}/sitemap.xml" ":(exclude)${VERSION}/sitemap.xml.gz"; then
    echo "The published site is already the same — nothing to push."
    NOTHING_PUSHED=1
    return 0
  fi
  DELETED=$(git diff --name-only --no-renames --diff-filter=D \
    refs/remotes/origin/gh-pages refs/heads/gh-pages) || return 1
  OUTSIDE=$(printf '%s\n' "${DELETED}" | grep -v -e "^${VERSION}/" -e '^$' || true)
  if [ -n "${OUTSIDE}" ]; then
    echo "gh-pages would lose files outside ${VERSION}/ — not pushing:" >&2
    printf '%s\n' "${OUTSIDE}" >&2
    return 1
  fi
  if [ -n "${DELETED}" ]; then
    echo "Pages that main removed, deleted from ${VERSION}/:"
    printf '%s\n' "${DELETED}"
  fi

  git push origin gh-pages || return 2
}

NOTHING_PUSHED=0
pages_publish attempt_publish
if [ "${NOTHING_PUSHED}" -eq 1 ]; then
  exit 0
fi

echo "Published docs version ${VERSION}."
if [ -n "${GITHUB_OUTPUT:-}" ]; then
  printf 'version=%s\n' "${VERSION}" >> "${GITHUB_OUTPUT}"
fi
