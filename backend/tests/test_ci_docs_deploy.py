# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Behaviour tests for the docs deploy of a tag (#3860) and of main.

``.github/workflows/docs-site.yml`` runs ``scripts/ci/docs_deploy.sh`` on
every ``v*`` tag. A final tag publishes under its minor and moves ``latest``
there. A release candidate (rc) tag must never change what readers of
``latest`` see: before its minor has a final tag it publishes under the
minor, after that under its own name.

A push to main runs ``scripts/ci/docs_publish_dev.sh``. It publishes main as
the version ``dev`` and never moves ``latest``, so the pages behind
``latest`` always come from the newest release tag.

The tests run the real script with the real mike against a bare ``origin``
repo in ``tmp_path``, with a tiny mkdocs site whose page names its tag. They
check the page content through ``latest`` on gh-pages, not only mike's
``versions.json``: ``latest`` is a symlink to a version folder, so a deploy
into that folder changes ``latest`` without touching the alias.
"""

from __future__ import annotations

import gzip
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

# backend/tests/<this> -> parents[2] == repo root
_REPO_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT = _REPO_ROOT / "scripts" / "ci" / "docs_deploy.sh"
_PUBLISH_DEV = _REPO_ROOT / "scripts" / "ci" / "docs_publish_dev.sh"
_MIKE = Path(sys.executable).parent / "mike"
# Git without the machine's own config (hooks, signing, default branch), so
# the test sees only what it sets up.
_GIT_ENV = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}

pytestmark = pytest.mark.skipif(
    not _MIKE.exists() or shutil.which("git") is None,
    reason="mike (docs dependency group) or git not installed",
)


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, env=_GIT_ENV, capture_output=True, text=True, check=True
    ).stdout


@pytest.fixture
def site(tmp_path: Path) -> Path:
    """A docs repo whose ``origin`` is a bare repo, like the CI checkout."""
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    work = tmp_path / "work"
    work.mkdir()
    _git(work, "init", "-q", "-b", "main")
    _git(work, "config", "user.name", "test")
    _git(work, "config", "user.email", "test@example.com")
    _git(work, "remote", "add", "origin", str(origin))
    (work / "mkdocs.yml").write_text("site_name: test\n")
    (work / "docs").mkdir()
    return work


def _deploy(site: Path, tag: str, mike: Path = _MIKE) -> subprocess.CompletedProcess[str]:
    """Commit a page that names ``tag``, push the tag, run the script."""
    (site / "docs" / "index.md").write_text(f"Docs of {tag} end.\n")
    _git(site, "add", "-A")
    _git(site, "commit", "-q", "-m", tag)
    _git(site, "tag", tag)
    _git(site, "push", "-q", "origin", "main", tag)
    return _run(site, mike, str(_SCRIPT), tag)


def _run(
    site: Path, mike: Path, *command: str, build_time: int | None = None
) -> subprocess.CompletedProcess[str]:
    """Run ``command``; ``build_time`` (Unix seconds) is the date the build writes."""
    output = site / "github_output"
    output.write_text("")
    env = {**_GIT_ENV, "MIKE": str(mike), "GITHUB_OUTPUT": str(output)}
    if build_time is not None:
        env["SOURCE_DATE_EPOCH"] = str(build_time)
    return subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", *command],
        cwd=site,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _published(site: Path) -> Path:
    """A fresh checkout of the remote gh-pages branch, as Pages serves it."""
    pages = site.parent / "pages"
    shutil.rmtree(pages, ignore_errors=True)
    _git(site.parent, "clone", "-q", "-b", "gh-pages", str(site.parent / "origin.git"), "pages")
    return pages


def _shows(pages: Path, version: str, tag: str) -> bool:
    """Whether the page of ``version`` is the one committed for ``tag``."""
    return f"Docs of {tag} end." in (pages / version / "index.html").read_text()


def _output_version(site: Path) -> str:
    return (site / "github_output").read_text().strip()


def test_rc_never_changes_the_pages_of_latest(site: Path) -> None:
    result = _deploy(site, "v0.9.0")
    assert result.returncode == 0, result.stderr
    assert _shows(_published(site), "latest", "v0.9.0")

    # rc of a minor with no final tag yet: publishes under the minor.
    result = _deploy(site, "v1.0.0-rc.1")
    assert result.returncode == 0, result.stderr
    assert _output_version(site) == "version=1.0"
    pages = _published(site)
    assert _shows(pages, "1.0", "v1.0.0-rc.1")
    assert _shows(pages, "latest", "v0.9.0")

    # The final tag moves latest to the minor.
    result = _deploy(site, "v1.0.0")
    assert result.returncode == 0, result.stderr
    assert _output_version(site) == "version=1.0"
    pages = _published(site)
    assert _shows(pages, "latest", "v1.0.0")
    assert json.loads((pages / "versions.json").read_text())[0]["aliases"] == ["latest"]

    # rc of a minor that already has a final tag: its own folder, and the
    # pages behind latest stay the final ones.
    result = _deploy(site, "v1.0.1-rc.1")
    assert result.returncode == 0, result.stderr
    pages = _published(site)
    assert _shows(pages, "latest", "v1.0.0")
    assert _shows(pages, "1.0", "v1.0.0")
    assert _shows(pages, "1.0.1-rc.1", "v1.0.1-rc.1")
    assert _output_version(site) == "version=1.0.1-rc.1"

    # The next final tag of the minor moves latest on.
    result = _deploy(site, "v1.0.1")
    assert result.returncode == 0, result.stderr
    assert _shows(_published(site), "latest", "v1.0.1")


def test_patch_tag_of_an_older_line_leaves_latest_alone(site: Path) -> None:
    assert _deploy(site, "v1.9.0").returncode == 0
    assert _deploy(site, "v1.10.0").returncode == 0

    # Tagged last, but 1.9 is the older line by version number.
    result = _deploy(site, "v1.9.1")
    assert result.returncode == 0, result.stderr
    assert _output_version(site) == "version=1.9"
    pages = _published(site)
    assert _shows(pages, "1.9", "v1.9.1")
    assert _shows(pages, "latest", "v1.10.0")
    assert _versions(pages)["1.10"]["aliases"] == ["latest"]
    assert _versions(pages)["1.9"]["aliases"] == []
    assert 'href="latest/"' in (pages / "index.html").read_text()


def test_newest_final_tag_moves_latest_also_with_a_newer_rc(site: Path) -> None:
    assert _deploy(site, "v1.0.0").returncode == 0
    assert _deploy(site, "v2.0.0-rc.1").returncode == 0

    result = _deploy(site, "v1.0.1")
    assert result.returncode == 0, result.stderr
    pages = _published(site)
    assert _shows(pages, "latest", "v1.0.1")
    assert _shows(pages, "2.0", "v2.0.0-rc.1")


def test_older_tag_of_the_newest_line_publishes_nothing(site: Path) -> None:
    assert _deploy(site, "v1.0.0").returncode == 0
    assert _deploy(site, "v1.0.1").returncode == 0
    before = _pages_head(site)

    # A run by hand on v1.0.0 would write older pages into the folder of latest.
    result = _run(site, _MIKE, str(_SCRIPT), "v1.0.0")
    assert result.returncode == 1
    assert "newer patch 'v1.0.1'" in result.stderr
    assert _output_version(site) == ""
    assert _pages_head(site) == before


def test_final_tag_publishes_nothing_when_the_tags_cannot_be_read(site: Path) -> None:
    assert _deploy(site, "v1.0.0").returncode == 0
    before = _pages_head(site)
    stub = site.parent / "stub-bin"
    stub.mkdir()
    (stub / "git").write_text(
        '#!/bin/sh\n[ "$1 $2" = "ls-remote --tags" ] && exit 128\n'
        f'exec {shutil.which("git")} "$@"\n'
    )
    (stub / "git").chmod(0o755)

    result = _run(site, _MIKE, "-c", f'PATH="{stub}:$PATH" exec bash {_SCRIPT} v1.0.0')
    assert result.returncode == 1
    assert _output_version(site) == ""
    assert _pages_head(site) == before


def test_malformed_tag_publishes_nothing(site: Path) -> None:
    result = _deploy(site, "v1-hotfix")
    assert result.returncode == 1
    assert "not a vMAJOR.MINOR" in result.stderr
    assert _output_version(site) == ""
    assert _git(site, "ls-remote", "--heads", "origin", "gh-pages") == ""


@pytest.mark.parametrize("tag", ["v1.0.3x", "v1.0.3.1", "v1.0.x"])
def test_final_tag_that_is_not_a_full_version_publishes_nothing(site: Path, tag: str) -> None:
    assert _deploy(site, "v0.9.0").returncode == 0
    before = _pages_head(site)

    result = _deploy(site, tag)
    assert result.returncode == 1
    assert "not a vMAJOR.MINOR" in result.stderr
    assert _output_version(site) == ""
    assert _pages_head(site) == before


def _publish_dev(
    site: Path, page: str | None, mike: Path = _MIKE, build_time: int | None = None
) -> subprocess.CompletedProcess[str]:
    """Commit a page that names ``page`` on main (when given), run the main publish."""
    if page is not None:
        (site / "docs" / "index.md").write_text(f"Docs of {page} end.\n")
        _git(site, "add", "-A")
        _git(site, "commit", "-q", "-m", page)
        _git(site, "push", "-q", "origin", "main")
    return _run(site, mike, str(_PUBLISH_DEV), build_time=build_time)


def _racing_mike(site: Path, before_first_deploy: str) -> Path:
    """A mike that runs ``before_first_deploy`` (bash) once, before its first deploy.

    The bash lines can push gh-pages from another clone, so the script's own
    push is refused, like when a tag deploy and a main publish overlap.
    """
    wrapper = site.parent / "mike-race"
    wrapper.write_text(
        "#!/usr/bin/env bash\n"
        "set -e\n"
        f"flag={site.parent}/raced\n"
        'if [ "$1" = deploy ] && [ ! -e "$flag" ]; then\n'
        '  touch "$flag"\n'
        f"{before_first_deploy}\n"
        "fi\n"
        f'exec {_MIKE} "$@"\n'
    )
    wrapper.chmod(0o755)
    return wrapper


def _other_run(site: Path) -> str:
    """Bash lines that push a commit onto gh-pages from another clone."""
    other = site.parent / "other"
    _git(site.parent, "clone", "-q", "-b", "gh-pages", str(site.parent / "origin.git"), "other")
    _git(other, "config", "user.name", "test")
    _git(other, "config", "user.email", "test@example.com")
    (other / "extra.txt").write_text("another run\n")
    _git(other, "add", "-A")
    _git(other, "commit", "-q", "-m", "another run")
    return f"git -C {other} push -q origin gh-pages"


def _pages_head(site: Path) -> str:
    return _git(site, "ls-remote", "origin", "refs/heads/gh-pages").split()[0]


def _versions(pages: Path) -> dict[str, dict[str, object]]:
    return {v["version"]: v for v in json.loads((pages / "versions.json").read_text())}


def test_main_publishes_under_dev_and_latest_stays_on_the_tag(site: Path) -> None:
    assert _deploy(site, "v0.9.0").returncode == 0
    assert _deploy(site, "v1.0.0").returncode == 0

    result = _publish_dev(site, "main-fix")
    assert result.returncode == 0, result.stderr
    assert _output_version(site) == "version=dev"
    pages = _published(site)
    # The pages behind latest and the release versions are the tags' pages.
    assert _shows(pages, "latest", "v1.0.0")
    assert _shows(pages, "1.0", "v1.0.0")
    assert _shows(pages, "0.9", "v0.9.0")
    # Main is its own version, never the default.
    assert _shows(pages, "dev", "main-fix")
    versions = _versions(pages)
    assert versions["dev"]["aliases"] == []
    assert versions["dev"]["title"] == "next release (not released yet)"
    assert versions["1.0"]["aliases"] == ["latest"]
    assert 'href="latest/"' in (pages / "index.html").read_text()


def test_a_later_tag_moves_latest_and_dev_keeps_main(site: Path) -> None:
    assert _deploy(site, "v1.0.0").returncode == 0
    assert _publish_dev(site, "main-fix").returncode == 0

    assert _deploy(site, "v1.1.0").returncode == 0
    pages = _published(site)
    assert _shows(pages, "latest", "v1.1.0")
    assert _shows(pages, "dev", "main-fix")
    assert _versions(pages)["1.1"]["aliases"] == ["latest"]


def test_main_publish_without_a_release_publishes_nothing(site: Path) -> None:
    result = _publish_dev(site, "main-fix")
    assert result.returncode == 1
    assert "a tag deploy makes it first" in result.stderr
    assert _git(site, "ls-remote", "--heads", "origin", "gh-pages") == ""


def test_main_publish_pushes_nothing_when_the_site_is_the_same(site: Path) -> None:
    assert _deploy(site, "v1.0.0").returncode == 0
    assert _publish_dev(site, "main-fix").returncode == 0
    head = _pages_head(site)

    result = _publish_dev(site, None)
    assert result.returncode == 0, result.stderr
    assert "nothing to push" in result.stdout
    assert _pages_head(site) == head
    assert _output_version(site) == ""


# Two build days: 2026-12-03 and 2026-12-04 (UTC).
_DAY_1 = 1_796_256_000
_DAY_2 = _DAY_1 + 86_400


def _with_site_url(site: Path) -> None:
    """Give the site a URL, so the sitemap lists the pages with their dates."""
    (site / "mkdocs.yml").write_text("site_name: test\nsite_url: https://example.com/\n")


def test_main_publish_pushes_nothing_when_only_the_sitemap_dates_differ(site: Path) -> None:
    _with_site_url(site)
    assert _deploy(site, "v1.0.0").returncode == 0
    assert _publish_dev(site, "main-fix", build_time=_DAY_1).returncode == 0
    head = _pages_head(site)

    result = _publish_dev(site, None, build_time=_DAY_2)
    assert result.returncode == 0, result.stderr
    # The new build has other dates in both sitemap files.
    sitemaps = ("dev/sitemap.xml", "dev/sitemap.xml.gz")
    changed = _git(site, "diff", "--name-only", "origin/gh-pages", "gh-pages", "--", *sitemaps)
    assert changed.split() == list(sitemaps)
    assert "nothing to push" in result.stdout
    assert _pages_head(site) == head
    assert _output_version(site) == ""


def test_main_publish_with_a_changed_page_pushes_the_new_sitemap(site: Path) -> None:
    _with_site_url(site)
    assert _deploy(site, "v1.0.0").returncode == 0
    assert _publish_dev(site, "main-fix", build_time=_DAY_1).returncode == 0
    head = _pages_head(site)

    result = _publish_dev(site, "main-fix-2", build_time=_DAY_2)
    assert result.returncode == 0, result.stderr
    assert _output_version(site) == "version=dev"
    assert _pages_head(site) != head
    pages = _published(site)
    assert _shows(pages, "dev", "main-fix-2")
    assert "<lastmod>2026-12-04</lastmod>" in (pages / "dev" / "sitemap.xml").read_text()
    with gzip.open(pages / "dev" / "sitemap.xml.gz", "rt") as sitemap:
        assert "<lastmod>2026-12-04</lastmod>" in sitemap.read()


def test_main_publish_tries_again_when_the_push_is_refused(site: Path) -> None:
    assert _deploy(site, "v1.0.0").returncode == 0

    result = _publish_dev(site, "main-fix", _racing_mike(site, _other_run(site)))
    assert result.returncode == 0, result.stderr
    assert "refused (attempt 1 of 3)" in result.stderr
    pages = _published(site)
    assert (pages / "extra.txt").exists()
    assert _shows(pages, "dev", "main-fix")
    assert _shows(pages, "latest", "v1.0.0")


def test_tag_deploy_tries_again_when_a_main_publish_pushed_first(site: Path) -> None:
    assert _deploy(site, "v1.0.0").returncode == 0

    result = _deploy(site, "v1.1.0", _racing_mike(site, _other_run(site)))
    assert result.returncode == 0, result.stderr
    assert "refused (attempt 1 of 3)" in result.stderr
    assert _output_version(site) == "version=1.1"
    pages = _published(site)
    assert (pages / "extra.txt").exists()
    assert _shows(pages, "latest", "v1.1.0")
    assert _shows(pages, "1.0", "v1.0.0")


def test_rc_deploy_checks_the_final_tag_again_after_a_refused_push(site: Path) -> None:
    assert _deploy(site, "v0.9.0").returncode == 0
    # While the rc deploy runs, the final tag of its minor is pushed.
    race = f"{_other_run(site)}\ngit tag v1.0.0\ngit push -q origin v1.0.0"

    result = _deploy(site, "v1.0.0-rc.1", _racing_mike(site, race))
    assert result.returncode == 0, result.stderr
    assert "refused (attempt 1 of 3)" in result.stderr
    assert _output_version(site) == "version=1.0.0-rc.1"
    pages = _published(site)
    assert not (pages / "1.0").exists()
    assert _shows(pages, "1.0.0-rc.1", "v1.0.0-rc.1")
    assert _shows(pages, "latest", "v0.9.0")


def test_main_publish_follows_a_release_that_arrives_during_the_run(site: Path) -> None:
    assert _deploy(site, "v1.0.0").returncode == 0
    # While the main publish runs, a newer release is tagged and deployed.
    other = site.parent / "tagger"
    _git(site.parent, "clone", "-q", str(site.parent / "origin.git"), "tagger")
    race = (
        f"(cd {other} && git config user.name test && git config user.email t@example.com"
        f" && echo 'Docs of v1.1.0 end.' > docs/index.md && git commit -qam v1.1.0"
        f" && git tag v1.1.0 && git push -q origin v1.1.0"
        f" && MIKE={_MIKE} bash {_SCRIPT} v1.1.0 >/dev/null 2>&1)"
    )

    result = _publish_dev(site, "main-fix", _racing_mike(site, race))
    assert result.returncode == 0, result.stderr
    assert "refused (attempt 1 of 3)" in result.stderr
    pages = _published(site)
    assert _shows(pages, "latest", "v1.1.0")
    assert _shows(pages, "dev", "main-fix")
    versions = _versions(pages)
    assert versions["1.1"]["aliases"] == ["latest"]
    assert versions["dev"]["aliases"] == []


def test_main_publish_refuses_to_delete_a_file_of_a_release(site: Path) -> None:
    assert _deploy(site, "v0.9.0").returncode == 0
    assert _deploy(site, "v1.0.0").returncode == 0
    head = _pages_head(site)
    # A mike whose deploy also swaps a page of the newest release for a new
    # one, so the file count stays the same.
    index = site.parent / "index"
    wrapper = site.parent / "mike-swap"
    wrapper.write_text(
        "#!/usr/bin/env bash\n"
        "set -e\n"
        f'{_MIKE} "$@"\n'
        'if [ "$1" = deploy ]; then\n'
        f"  export GIT_INDEX_FILE={index}\n"
        "  git read-tree gh-pages\n"
        "  git rm -q --cached 1.0/index.html\n"
        "  blob=$(echo new | git hash-object -w --stdin)\n"
        '  git update-index --add --cacheinfo "100644,${blob},1.0/new.html"\n'
        "  tree=$(git write-tree)\n"
        '  git update-ref refs/heads/gh-pages "$(git commit-tree "$tree" -p gh-pages -m swap)"\n'
        "fi\n"
    )
    wrapper.chmod(0o755)

    result = _publish_dev(site, "main-fix", wrapper)
    assert result.returncode == 1
    assert "would lose files outside dev/" in result.stderr
    assert "1.0/index.html" in result.stderr
    assert _pages_head(site) == head
    assert _output_version(site) == ""


def test_main_publish_removes_a_page_that_main_removed(site: Path) -> None:
    (site / "docs" / "old.md").write_text("Old page.\n")
    assert _deploy(site, "v1.0.0").returncode == 0
    assert _publish_dev(site, "main-before").returncode == 0
    _git(site, "rm", "-q", "docs/old.md")
    (site / "docs" / "new.md").write_text("New page.\n")

    result = _publish_dev(site, "main-fix")
    assert result.returncode == 0, result.stderr
    assert "dev/old/index.html" in result.stdout
    pages = _published(site)
    assert not (pages / "dev" / "old").exists()
    assert (pages / "dev" / "new" / "index.html").exists()
    assert _shows(pages, "dev", "main-fix")
    # The release keeps its own pages.
    assert (pages / "1.0" / "old" / "index.html").exists()
    assert _shows(pages, "latest", "v1.0.0")


# The real site: the `dev` pages say that they describe the next release, and
# every version names the page of the newest release as the canonical one.
_MKDOCS = Path(sys.executable).parent / "mkdocs"
_DEV_LINE = "These pages describe the next release, which is not released yet."


def _build_real_site(tmp_path: Path, version: str) -> Path:
    """Build the repo's docs site as mike builds ``version``."""
    from mike.mkdocs_utils import docs_version_var

    # The override reads the version from the variable mike sets.
    assert docs_version_var == "MIKE_DOCS_VERSION"
    out = tmp_path / "built"
    env = {**os.environ, docs_version_var: version, "NO_MKDOCS_2_WARNING": "1"}
    result = subprocess.run(
        [str(_MKDOCS), "build", "--strict", "--quiet", "--site-dir", str(out)],
        cwd=_REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return out


def test_dev_pages_say_they_describe_the_next_release(tmp_path: Path) -> None:
    out = _build_real_site(tmp_path, "dev")

    # Each page links to the home page of `latest`, at any depth. From
    # <site>/dev/<page>/ each link resolves to <site>/latest/.
    links = {
        "index.html": '<a href="././../latest/">',
        "install/index.html": '<a href="./../../latest/">',
        "install/login/ad-ldap/index.html": '<a href="./../../../../latest/">',
    }
    for path, link in links.items():
        page = (out / path).read_text()
        assert _DEV_LINE in page, path
        assert link in page, path
        assert "Go to the docs of the newest release." in page, path

    install = (out / "install" / "index.html").read_text()
    assert '<link rel="canonical" href="https://evoila.github.io/meho/latest/install/">' in install
    assert "https://evoila.github.io/meho/dev/" not in (out / "sitemap.xml").read_text()


def test_dev_page_link_never_names_the_page(tmp_path: Path) -> None:
    # A page that is new on main may not exist in the newest release.
    out = _build_real_site(tmp_path, "dev")

    page = (out / "install" / "try-on-laptop" / "index.html").read_text()
    banner = page[page.index('class="md-banner') :]
    banner = banner[: banner.index("</aside>")]
    assert '<a href="./../../../latest/">' in banner
    assert "try-on-laptop" not in banner


def test_release_pages_show_no_dev_line(tmp_path: Path) -> None:
    out = _build_real_site(tmp_path, "0.49")

    page = (out / "install" / "index.html").read_text()
    assert _DEV_LINE not in page
    assert "md-banner" not in page
    assert '<link rel="canonical" href="https://evoila.github.io/meho/latest/install/">' in page


def test_manual_older_tag_publish_keeps_latest_on_newest_release(site: Path) -> None:
    assert _deploy(site, "v0.9.0").returncode == 0
    assert _deploy(site, "v1.0.0").returncode == 0
    assert _shows(_published(site), "latest", "v1.0.0")

    # Republish v0.9.0 with updated content (simulating running main's script on v0.9.0).
    (site / "docs" / "index.md").write_text("Docs of v0.9.0-republished end.\n")
    result = _run(site, _MIKE, str(_SCRIPT), "--manual-release-tag", "v0.9.0")
    assert result.returncode == 0, result.stderr
    assert _output_version(site) == "version=0.9"
    pages = _published(site)
    assert _shows(pages, "0.9", "v0.9.0-republished")
    assert _shows(pages, "1.0", "v1.0.0")
    assert _shows(pages, "latest", "v1.0.0")
    assert _versions(pages)["1.0"]["aliases"] == ["latest"]
    assert _versions(pages)["0.9"]["aliases"] == []


def test_manual_newest_tag_publish_moves_latest(site: Path) -> None:
    assert _deploy(site, "v0.9.0").returncode == 0
    # Create v1.0.0 tag on origin and publish it via --manual-release-tag.
    (site / "docs" / "index.md").write_text("Docs of v1.0.0 end.\n")
    _git(site, "add", "-A")
    _git(site, "commit", "-q", "-m", "v1.0.0")
    _git(site, "tag", "v1.0.0")
    _git(site, "push", "-q", "origin", "main", "v1.0.0")

    result = _run(site, _MIKE, str(_SCRIPT), "--manual-release-tag", "v1.0.0")
    assert result.returncode == 0, result.stderr
    assert _output_version(site) == "version=1.0"
    pages = _published(site)
    assert _shows(pages, "1.0", "v1.0.0")
    assert _shows(pages, "latest", "v1.0.0")
    assert _versions(pages)["1.0"]["aliases"] == ["latest"]


@pytest.mark.parametrize(
    "bad_tag",
    ["", "main", "v1", "v1-hotfix", "v1.0.0-rc.1", "v1.0.0.1", "1.0.0", "v1.0;echo"],
)
def test_manual_release_tag_refuses_invalid_inputs(site: Path, bad_tag: str) -> None:
    result = _run(site, _MIKE, str(_SCRIPT), "--manual-release-tag", bad_tag)
    assert result.returncode == 1
    assert _output_version(site) == ""
    assert _git(site, "ls-remote", "--heads", "origin", "gh-pages") == ""


def test_manual_older_patch_of_same_minor_is_refused_and_latest_stays_intact(
    site: Path,
) -> None:
    assert _deploy(site, "v1.0.0").returncode == 0
    assert _deploy(site, "v1.0.3").returncode == 0
    assert _shows(_published(site), "latest", "v1.0.3")
    head = _pages_head(site)

    # Publishing older patch v1.0.0 must be refused so 1.0/ and latest/ never regress.
    (site / "docs" / "index.md").write_text("Docs of v1.0.0-stale end.\n")
    result = _run(site, _MIKE, str(_SCRIPT), "--manual-release-tag", "v1.0.0")
    assert result.returncode == 1
    assert "newer patch 'v1.0.3'" in result.stderr
    assert _output_version(site) == ""
    assert _pages_head(site) == head
    pages = _published(site)
    assert _shows(pages, "1.0", "v1.0.3")
    assert _shows(pages, "latest", "v1.0.3")


def test_final_tag_missing_from_origin_fails_closed(site: Path) -> None:
    assert _deploy(site, "v1.0.0").returncode == 0
    head = _pages_head(site)

    # Tag v0.9.0 does not exist on origin: must fail closed and leave gh-pages untouched.
    result = _run(site, _MIKE, str(_SCRIPT), "--manual-release-tag", "v0.9.0")
    assert result.returncode == 1
    assert "not found on origin" in result.stderr
    assert _output_version(site) == ""
    assert _pages_head(site) == head


def test_malformed_or_empty_remote_tag_listing_fails_closed(site: Path) -> None:
    assert _deploy(site, "v1.0.0").returncode == 0
    head = _pages_head(site)

    real_git = shutil.which("git")
    assert real_git is not None
    fake_bin = site.parent / "fake-git-bin"
    fake_bin.mkdir()
    fake_git = fake_bin / "git"

    # Case 1: git ls-remote --tags succeeds with empty stdout.
    fake_git.write_text(
        f"#!/usr/bin/env bash\n"
        f'if [ "$1" = "ls-remote" ] && [ "$2" = "--tags" ]; then exit 0; fi\n'
        f'exec "{real_git}" "$@"\n'
    )
    fake_git.chmod(0o755)
    output = site / "github_output"
    output.write_text("")
    env = {
        **_GIT_ENV,
        "PATH": f"{fake_bin}:{_GIT_ENV['PATH']}",
        "MIKE": str(_MIKE),
        "GITHUB_OUTPUT": str(output),
    }
    res_empty = subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", str(_SCRIPT), "v0.9.0"],
        cwd=site,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_empty.returncode == 1
    assert "empty" in res_empty.stderr
    assert _pages_head(site) == head

    # Case 2: git ls-remote --tags returns malformed output.
    fake_git.write_text(
        f"#!/usr/bin/env bash\n"
        f'if [ "$1" = "ls-remote" ] && [ "$2" = "--tags" ]; then echo "garbage-line"; exit 0; fi\n'
        f'exec "{real_git}" "$@"\n'
    )
    res_bad = subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", str(_SCRIPT), "v0.9.0"],
        cwd=site,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_bad.returncode == 1
    assert "Malformed" in res_bad.stderr
    assert _pages_head(site) == head


def test_docs_site_workflow_wires_manual_release_tag_dispatch() -> None:
    wf = (_REPO_ROOT / ".github" / "workflows" / "docs-site.yml").read_text(encoding="utf-8")
    assert "release_tag:" in wf
    assert "--manual-release-tag" in wf
    assert "inputs.release_tag" in wf
