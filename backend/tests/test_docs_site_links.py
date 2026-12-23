# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Every link from the code to the docs site names a version and a real page.

The docs site serves each page under a version (``latest``, ``dev`` or a
release number). An address without a version gives "not found".
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_CODE = ("backend/src", "cli", "deploy/charts/meho/templates")
_SUFFIXES = {".go", ".py", ".html", ".js", ".yaml", ".yml", ".json", ".toml", ".txt"}
_LINK = re.compile(r"https://evoila\.github\.io/meho([^\s\"'`<>()\\]*)")
#: The end of one string and the start of the next, in Python and in Go.
_SPLIT_STRING = re.compile(r"[\"`]\s*\+?\s*\n\s*f?[\"`]")
_VERSIONED = re.compile(r"/(?:latest|dev|\d+\.\d+)/(?P<page>[^#]*)(?:#(?P<anchor>.+))?")


def _links(text: str) -> list[str]:
    """The part after the site address of every docs site link in *text*."""
    return [link.rstrip(".,;:") for link in _LINK.findall(_SPLIT_STRING.sub("", text))]


def _code_links() -> Iterator[tuple[str, str]]:
    for folder in _CODE:
        for path in sorted((_REPO_ROOT / folder).rglob("*")):
            if path.suffix in _SUFFIXES and path.is_file():
                text = path.read_text(encoding="utf-8", errors="replace")
                for link in _links(text):
                    yield path.relative_to(_REPO_ROOT).as_posix(), link


def _anchors(markdown: str) -> set[str]:
    """The anchors the docs build makes from the headings of a page."""
    found = set()
    for heading in re.findall(r"^#{1,6} +(.+?) *$", markdown, flags=re.MULTILINE):
        own = re.search(r"\{ *#([\w-]+)[^}]*\}$", heading)
        slug = re.sub(r"[^\w\s-]", "", heading).strip().lower()
        found.add(own[1] if own else re.sub(r"[-\s]+", "-", slug))
    return found


def _problem(link: str) -> str | None:
    """What is wrong with *link*, or ``None``. The front page needs no version."""
    if link in ("", "/"):
        return None
    match = _VERSIONED.fullmatch(link)
    if match is None:
        return "no version in the address, for example /latest/"
    page = match["page"].strip("/")
    docs = _REPO_ROOT / "docs-site"
    file = next((f for f in (docs / f"{page}.md", docs / page / "index.md") if f.is_file()), None)
    if file is None:
        return "no such page in docs-site/"
    if match["anchor"] and match["anchor"] not in _anchors(file.read_text(encoding="utf-8")):
        return "no such heading on the page"
    return None


def test_every_docs_site_link_in_the_code_has_a_version_and_a_page() -> None:
    links = list(_code_links())
    files = {path for path, _ in links}
    assert "cli/internal/cmd/doctor.go" in files
    assert "backend/src/meho_backplane/ui/routes/connectors/credential.py" in files
    assert "deploy/charts/meho/templates/NOTES.txt" in files
    problems = [f"{path}: {link}: {why}" for path, link in links if (why := _problem(link))]
    assert not problems, "\n".join(problems)


@pytest.mark.parametrize(
    ("link", "ok"),
    [
        ("/", True),
        ("/latest/clients/troubleshooting/", True),
        ("/0.52/clients/troubleshooting/", True),
        ("/latest/guides/targets-and-secrets/#store-the-credential-through-meho", True),
        ("/clients/troubleshooting/", False),
        ("/latestclients/troubleshooting/", False),
        ("/latest/clients/no-such-page/", False),
        ("/latest/guides/targets-and-secrets/#no-such-heading", False),
    ],
)
def test_the_check_finds_a_bad_link(link: str, ok: bool) -> None:
    assert (_problem(link) is None) is ok


def test_a_link_split_over_two_strings_is_read_whole() -> None:
    site = "https://evoila.github.io/meho"
    assert _links(f'"{site}/latest/a/"\n    "#b"') == ["/latest/a/#b"]
    assert _links(f'"See {site}/a/. " +\n\t"More"') == ["/a/"]
