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


def _outputs(site: Path) -> list[str]:
    return (site / "github_output").read_text().split()


def _output_version(site: Path) -> str:
    return "".join(line for line in _outputs(site) if line.startswith("version="))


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


def _redeploy(site: Path, tag: str) -> subprocess.CompletedProcess[str]:
    """Run the script again on a tag that exists, like a hand run of the workflow."""
    _git(site, "checkout", "-q", "-f", tag)
    return _run(site, _MIKE, str(_SCRIPT), tag)


def test_a_patch_of_an_older_line_does_not_move_latest(site: Path) -> None:
    assert _deploy(site, "v0.9.0").returncode == 0
    assert _deploy(site, "v0.10.0").returncode == 0

    # The newest tag by date is v0.9.1, the newest release by version
    # number is v0.10.0 (0.10 is newer than 0.9).
    result = _deploy(site, "v0.9.1")
    assert result.returncode == 0, result.stderr
    assert "v0.10.0 is the newest release" in result.stdout
    assert _output_version(site) == "version=0.9"
    pages = _published(site)
    assert _shows(pages, "0.9", "v0.9.1")
    assert _shows(pages, "latest", "v0.10.0")
    versions = _versions(pages)
    assert versions["0.10"]["aliases"] == ["latest"]
    assert versions["0.9"]["aliases"] == []
    assert 'href="latest/"' in (pages / "index.html").read_text()

    # A publish from the newest tag moves latest, as before.
    result = _deploy(site, "v0.10.1")
    assert result.returncode == 0, result.stderr
    pages = _published(site)
    assert _shows(pages, "latest", "v0.10.1")
    assert _shows(pages, "0.9", "v0.9.1")


def test_a_hand_run_on_an_older_tag_leaves_latest_alone(site: Path) -> None:
    assert _deploy(site, "v1.0.0").returncode == 0
    assert _deploy(site, "v1.1.0").returncode == 0

    result = _redeploy(site, "v1.0.0")
    assert result.returncode == 0, result.stderr
    assert _output_version(site) == "version=1.0"
    pages = _published(site)
    assert _shows(pages, "1.0", "v1.0.0")
    assert _shows(pages, "latest", "v1.1.0")
    assert _versions(pages)["1.1"]["aliases"] == ["latest"]

    # A hand run on the newest tag keeps latest on it.
    result = _redeploy(site, "v1.1.0")
    assert result.returncode == 0, result.stderr
    assert _shows(_published(site), "latest", "v1.1.0")


def test_an_older_patch_of_the_same_minor_publishes_nothing(site: Path) -> None:
    assert _deploy(site, "v1.0.0").returncode == 0
    assert _deploy(site, "v1.0.1").returncode == 0
    head = _pages_head(site)

    # Both tags publish into the folder 1.0, which latest serves: the older
    # tag must not put its pages back there.
    result = _redeploy(site, "v1.0.0")
    assert result.returncode == 0, result.stderr
    assert "v1.0.1 is newer than v1.0.0" in result.stdout
    assert "Published docs version" not in result.stdout
    assert _outputs(site) == ["published=false", "default_page=kept"]
    assert _pages_head(site) == head
    pages = _published(site)
    assert _shows(pages, "1.0", "v1.0.1")
    assert _shows(pages, "latest", "v1.0.1")


def test_a_skipped_publish_names_no_folder_for_the_reachability_check(site: Path) -> None:
    assert _deploy(site, "v0.9.0").returncode == 0
    # v1.0.1 is tagged before the publish of v1.0.0 runs: no 1.0 folder yet.
    for tag in ("v1.0.0", "v1.0.1"):
        (site / "docs" / "index.md").write_text(f"Docs of {tag} end.\n")
        _git(site, "commit", "-q", "-am", tag)
        _git(site, "tag", tag)
    _git(site, "push", "-q", "origin", "main", "v1.0.0", "v1.0.1")

    result = _redeploy(site, "v1.0.0")
    assert result.returncode == 0, result.stderr
    assert "v1.0.1 is newer than v1.0.0" in result.stdout
    assert _outputs(site) == ["published=false", "default_page=kept"]
    assert _output_version(site) == ""
    assert not (_published(site) / "1.0").exists()


def test_published_and_default_page_outputs(site: Path) -> None:
    assert _deploy(site, "v1.1.0").returncode == 0
    assert _outputs(site) == ["published=true", "version=1.1", "default_page=moved"]

    assert _deploy(site, "v1.0.0").returncode == 0
    assert _outputs(site) == ["published=true", "version=1.0", "default_page=kept"]


def test_a_patch_of_an_older_line_publishes_its_line_while_a_newer_tag_is_unpublished(
    site: Path,
) -> None:
    assert _deploy(site, "v1.0.0").returncode == 0
    # v1.1.0 is tagged, but its docs publish failed: latest is still on 1.0.
    (site / "docs" / "index.md").write_text("Docs of v1.1.0 end.\n")
    _git(site, "commit", "-q", "-am", "v1.1.0")
    _git(site, "tag", "v1.1.0")
    _git(site, "push", "-q", "origin", "main", "v1.1.0")
    _git(site, "checkout", "-q", "-b", "line-1.0", "v1.0.0")

    result = _deploy(site, "v1.0.1")
    assert result.returncode == 0, result.stderr
    assert "v1.1.0 is the newest release" in result.stdout
    assert _outputs(site) == ["published=true", "version=1.0", "default_page=kept"]
    pages = _published(site)
    assert _shows(pages, "1.0", "v1.0.1")
    # The default page stays on line 1.0; it does not move to another line.
    assert _versions(pages)["1.0"]["aliases"] == ["latest"]
    assert set(_versions(pages)) == {"1.0"}
    assert 'href="latest/"' in (pages / "index.html").read_text()


def test_a_tag_with_four_numbers_is_not_a_release(site: Path) -> None:
    _git(site, "commit", "-q", "--allow-empty", "-m", "v2.0.0.1")
    _git(site, "tag", "v2.0.0.1")
    _git(site, "push", "-q", "origin", "v2.0.0.1")

    result = _deploy(site, "v1.0.0")
    assert result.returncode == 0, result.stderr
    pages = _published(site)
    assert _versions(pages)["1.0"]["aliases"] == ["latest"]
    assert _shows(pages, "latest", "v1.0.0")
    assert _outputs(site) == ["published=true", "version=1.0", "default_page=moved"]

    # An rc counts the minor as final only for a release tag of that minor.
    _git(site, "commit", "-q", "--allow-empty", "-m", "v1.1.0.1")
    _git(site, "tag", "v1.1.0.1")
    _git(site, "push", "-q", "origin", "v1.1.0.1")
    result = _deploy(site, "v1.1.0-rc.1")
    assert result.returncode == 0, result.stderr
    assert _output_version(site) == "version=1.1"

    # As input, a name with four numbers is refused.
    result = _deploy(site, "v2.0.0.2")
    assert result.returncode == 1
    assert "not a vMAJOR.MINOR" in result.stderr
    assert _outputs(site) == []


def test_malformed_tag_publishes_nothing(site: Path) -> None:
    result = _deploy(site, "v1-hotfix")
    assert result.returncode == 1
    assert "not a vMAJOR.MINOR" in result.stderr
    assert _output_version(site) == ""
    assert _git(site, "ls-remote", "--heads", "origin", "gh-pages") == ""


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


def test_main_publish_after_only_a_release_candidate(site: Path) -> None:
    assert _deploy(site, "v1.0.0-rc.1").returncode == 0

    result = _publish_dev(site, "main-fix")
    assert result.returncode == 0, result.stderr
    assert _output_version(site) == "version=dev"
    pages = _published(site)
    assert _shows(pages, "dev", "main-fix")
    assert _shows(pages, "1.0", "v1.0.0-rc.1")
    # No release yet, so nothing is the default page.
    assert not (pages / "latest").exists()
    assert not (pages / "index.html").exists()
    assert all(v["aliases"] == [] for v in _versions(pages).values())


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
