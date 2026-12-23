# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The docs section "The MEHO sign-in look" matches what the chart ships."""

from __future__ import annotations

import re
from pathlib import Path

import yaml

from meho_backplane.core.keycloak_theme import HOW_TO, LOGIN_THEME

_REPO_ROOT = Path(__file__).resolve().parents[2]
_PAGE = "docs-site/install/keycloak-realm.md"
_HEADING = "The MEHO sign-in look"


def _section() -> str:
    text = (_REPO_ROOT / _PAGE).read_text(encoding="utf-8")
    parts = text.split(f"\n## {_HEADING}\n")
    assert len(parts) == 2
    return parts[1].split("\n## ", 1)[0]


def test_the_folder_the_section_names_is_the_theme() -> None:
    paths = set(re.findall(r"deploy/charts/[\w./-]+", _section()))
    assert len(paths) == 1
    folder = _REPO_ROOT / paths.pop()
    assert folder.name == LOGIN_THEME
    assert (folder / "login" / "theme.properties").is_file()


def test_the_section_names_the_keycloak_version_of_the_chart() -> None:
    values = _REPO_ROOT / "deploy/charts/meho/charts/keycloak/values.yaml"
    tag = yaml.safe_load(values.read_text(encoding="utf-8"))["image"]["tag"]
    assert f"built-in Keycloak: {tag}." in _section()


def test_the_log_line_names_the_page_and_the_section() -> None:
    assert _PAGE in HOW_TO
    assert _HEADING in HOW_TO
