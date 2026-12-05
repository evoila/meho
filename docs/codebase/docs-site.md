# Docs site (MkDocs Material + mike)

## Overview

MEHO's published documentation site — <https://evoila.github.io/meho/>
— is built with MkDocs Material from sources under `docs-site/` and
versioned with [mike](https://github.com/jimporter/mike) on the
`gh-pages` branch, which GitHub Pages serves. The top-level sections of
the `nav` in `mkdocs.yml` are *Start here*, *Install & operate*,
*Connect clients*, *Do real work*, *Extend MEHO*, *Reference* and
*Project*. *Reference* holds the generated pages under
`docs-site/reference/`.

The site is the *operator/adopter-facing* documentation. The `docs/`
tree (this directory's parent) remains the contributor-facing material
and is deliberately not the site's source: pointing MkDocs at `docs/`
would drag every internal walkthrough through the strict build and
force nav curation of files that were never written for outsiders.

## Key pieces

| Piece | Where | Role |
|---|---|---|
| `mkdocs.yml` | repo root | Site config: Material theme (light/dark toggle), strict mode, nav skeleton, mike version provider |
| `docs-site/` | repo root | Page sources; one directory per top-level nav section, `index.md` each |
| `docs-site-overrides/main.html` | repo root | Theme override (`theme.custom_dir`): the line at the top of the `dev` pages |
| `.github/workflows/docs-site.yml` | workflows | PR check (`mkdocs build --strict`) + tag-push deploy (mike → gh-pages) |
| `scripts/ci/docs_deploy.sh` | scripts/ci | The deploy step: which version a tag publishes under, and whether it moves `latest` |
| `scripts/ci/docs_publish_dev.sh` | scripts/ci | The main step: publishes main as the version `dev`; never moves `latest` |
| `scripts/ci/docs_pages.sh` | scripts/ci | Shared by both scripts: fetches `gh-pages` and tries again when a push is refused |
| `backend/pyproject.toml` `[dependency-groups].docs` | backend | Locked toolchain pins (mkdocs-material, mike) riding `uv.lock` + Dependabot |
| `gh-pages` branch | remote only | mike-managed publish target; never edited by hand |

## Versioning model

One docs version **per minor**, with a `latest` alias:

- Tag `v0.26.3` → mike deploys version `0.26` and re-points `latest`
  (`mike deploy --push --update-aliases 0.26 latest`).
- A patch tag republishes its minor's docs in place — no per-patch
  versions.
- `mike set-default --push latest` keeps the site root redirecting to
  the newest docs.
- Material's version selector is enabled via `extra.version.provider:
  mike` in `mkdocs.yml`; it reads mike's `versions.json` on gh-pages.
- A pre-release tag (it has a `-`, like `v1.0.0-rc.1`) runs only
  `mike deploy --push <version>`: no `latest` alias and no
  `set-default`. So `latest` and the site root stay on the last final
  release.
  - While its minor has no final tag, the rc deploys under the minor
    (`1.0`): the rc docs are that minor's docs in progress.
  - Once the minor has a final tag (`v1.0.1-rc.1` after `v1.0.0`), the
    rc deploys under its own name (`1.0.1-rc.1`). `latest` is a symlink
    to the `1.0` folder, so writing the rc into `1.0` would show rc
    pages to every reader of `latest`. The script finds final tags with
    `git ls-remote --tags origin`.
- Main is published as its own version `dev`, titled "next release
  (not released yet)". It never gets `latest` and is never the site
  default (see "Control flow (publish from main)").
- `scripts/ci/docs_deploy.sh` holds the tag rules.
  `backend/tests/test_ci_docs_deploy.py` runs it with the real mike
  against a local `origin` and checks the pages behind `latest`.

## Control flow (deploy)

1. `v*` tag push triggers the `deploy` job (`docs-site.yml`).
2. Job configures the `github-actions[bot]` committer identity and
   installs the locked toolchain via `uv sync --locked --only-group
   docs` in `backend/`.
3. `scripts/ci/docs_deploy.sh` fetches `gh-pages` if it exists (mike
   commits onto the local branch). `mike deploy` builds the site
   (strict — `strict: true` in `mkdocs.yml` applies to mike's internal
   build too) and commits the version + alias. A plain `git push` sends
   it to `gh-pages`.
4. GitHub Pages serves the branch. A job-level concurrency group
   (`docs-site-gh-pages`, no cancel) serialises publishes so two tags
   can't race the branch update.
5. A final **reachability gate** polls the freshly-published
   `https://evoila.github.io/meho/<version>/` (the version path
   this run wrote, passed from the deploy step via a `version` output —
   *not* the site root, whose redirect to `latest` would return 200 and
   mask a failed version publish) until it returns HTTP 200, up to a
   10-minute deadline at 15 s intervals. If the deadline passes the job
   fails with an error naming the one-time Pages setup. This turns a
   publish onto a repo where Pages was never enabled — which used to
   report `success` while the site 404'd (#2741, the v0.26.0 incident)
   — into a red run.

PRs touching the site (or the toolchain lock) get a `mkdocs build
--strict` check instead; nothing deploys from PRs.

## Control flow (publish from main)

The pages behind `latest` always come from the newest release tag. So
the install guide a person reads fits the release they install: it
never names a chart value or a CLI flag that came after that release.
Main is ahead of the newest release, so it has its own version.

1. A push to `main` that changes `docs-site/**`, `docs-site-overrides/**`
   or `mkdocs.yml` runs the
   same `deploy` job (a manual run of the workflow on `main` does too).
2. The deploy step runs `scripts/ci/docs_publish_dev.sh`.
3. `mike deploy --title "next release (not released yet)" dev` builds
   main and commits it onto the local `gh-pages` branch. No alias and no
   `set-default`: `latest` and the site root stay on the newest release.
4. Guards before the plain `git push` (they run again after a retry):
   - no push when the pages are the same as on the remote branch, so no
     empty commit. The build time line and the two files `sitemap.xml`
     and `sitemap.xml.gz` do not count, because each build writes its date
     there. When a page changed, the push takes the new sitemap files too;
   - no push when a file outside `dev/` would be deleted (the release
     versions, `versions.json`, the site root). Inside `dev/` the pages
     follow main: a page that main moved or removed goes away there, and
     the script lists it;
   - both file counts are printed.
5. The reachability gate runs as for a tag, on `<site>/dev/`. It is
   skipped when nothing was pushed.

A guide fix for a released version goes public with the next release,
or with a patch tag (a patch tag publishes its minor again in place).
To publish the docs of the newest release again (for example after a
failed run), run the workflow by hand on the tag of the newest release
only. A run on an older tag publishes that tag's pages and moves the
default page to the older release.

A tag deploy keeps the `docs-site-gh-pages`
concurrency group and is never cancelled. The main publish has its own
group (`docs-site-gh-pages-main`), because GitHub keeps only one waiting
run per group and a later main run would replace a waiting tag deploy.
The two can overlap. So when a push is refused because `gh-pages` moved,
both scripts fetch it again, build again and push again
(`scripts/ci/docs_pages.sh`). Before each try a release candidate checks
the tags again: has its minor got a final tag? The main publish checks
its guards again. Each script tries at most 3 times, then fails with a
message.

## What a reader of `dev` sees

- Every `dev` page shows one line at the top: the pages describe the
  next release, which is not released yet. The line links to the home
  page of `latest`, on every page. A page that is new on main has no
  copy under `latest` yet, and the build of `dev` cannot know which
  pages a release has, so the link never names the page.
- How it works: mike sets the variable `MIKE_DOCS_VERSION` while it
  builds a version. `mkdocs.yml` copies it into `extra.docs_version`
  (`!ENV`). `docs-site-overrides/main.html` fills Material's `announce`
  block only when that value is `dev`. For every other version, and for
  a plain `mkdocs build`, the block is empty and the theme shows no
  banner.
- The mike plugin has `canonical_version: latest`. So the canonical link
  of each page and the sitemap of each version point at `latest`, and
  search engines treat the pages of the newest release as the main
  ones. This holds for every version built from now on; versions already
  on `gh-pages` keep their old pages until they are built again.
- `backend/tests/test_ci_docs_deploy.py` builds the real site as `dev`
  and as a release and checks the line, the link and the canonical link.

## Local development

```bash
cd backend && uv sync --locked --only-group docs && cd ..
uv run --project backend --no-sync mkdocs serve   # live-reload preview
uv run --project backend --no-sync mkdocs build --strict
```

`site/` (the build output) is gitignored.

## Embedding contributor docs without moving them

`pymdownx.snippets` is configured with the repo root on its
`base_path`, so a site page can embed a contributor file in place:

```markdown
--8<-- "docs/deploying.md"
```

Use this when promoting existing material (e.g. `docs/deploying.md`,
`docs/cross-repo/mcp-client-setup.md`) so the in-repo file stays the
single source of truth. `check_paths: true` makes a missing snippet a
build failure, not a silent empty include.

## One-time setup

GitHub Pages must be enabled once by a maintainer (CI cannot safely
mutate repo settings — same custody rule as image.yml's GHCR
visibility flip): **Settings → Pages → Deploy from a branch →
`gh-pages` / root**. The branch exists after the first tag-triggered
deploy. The deploy job's reachability gate (control-flow step 5) makes
skipping this setup fail loudly: the run goes red instead of publishing
a site that returns 404 (#2741).

## Known issues / gotchas

- `mkdocs.yml` is strict: a page not referenced in `nav`, or any
  broken internal link, fails the build. Add new pages to `nav`.
- Mermaid diagrams render natively via the Material custom-fence
  config on `pymdownx.superfences` (#2671). That config uses the
  `!!python/name:` YAML tag, which `yaml.safe_load` rejects —
  `mkdocs.yml` is therefore excluded from the pre-commit `check-yaml`
  hook (the strict mkdocs build validates it far harder anyway).
- Cross-page anchor links are not validated by the strict build
  (only page links are). Heading slugs use the default python-markdown
  slugify: punctuation (em-dashes, colons, apostrophes) is stripped,
  whitespace collapses to single `-` — e.g. `## Step 1 — Pre-create…`
  → `#step-1-pre-create…`, never a double hyphen.
- The deploy job needs the `workflow`-scoped credential story only at
  *merge* time (the file under `.github/workflows/` requires the
  `workflow` OAuth scope to push).
- mike owns `gh-pages` entirely — manual commits there will be
  clobbered or cause non-fast-forward failures.

## References

- Initiative #2663 (information architecture), goal #2661.
- `docs/RELEASING.md` — the docs site is one of the artefacts a `v*`
  tag publishes.
- mkdocs-material versioning guide:
  <https://squidfunk.github.io/mkdocs-material/setup/setting-up-versioning/>
