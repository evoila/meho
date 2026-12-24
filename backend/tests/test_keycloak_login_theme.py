# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The MEHO login theme of the Keycloak subchart (``files/theme/meho``).

The theme changes only the look: no page template, no text, no script, and
nothing from another host. Its colours, corners and font names are those of
the installed ``meho-ui`` package, like in the web console.
"""

from __future__ import annotations

import json
import re

import pytest
from meho_ui.brand import tokens
from scripts.generate_keycloak_theme import CSS_FILE, THEME_DIR, render_css

_FILES = {
    path.relative_to(THEME_DIR).as_posix(): path
    for path in sorted(THEME_DIR.rglob("*"))
    if path.is_file()
}
_BY_HAND = {"login/theme.properties", "login/resources/css/meho-login.css"}
_LOGIN_CSS = THEME_DIR / "login/resources/css/meho-login.css"
_REALM_FILE = THEME_DIR.parents[1] / "meho-realm.json"
_THEMES = {
    "light": (tokens.THEME, tokens.BRAND["headline"]),
    "dark": (tokens.DARK_THEME, tokens.DARK_BRAND["headline"]),
}


def _rules(css: str) -> str:
    return re.sub(r"/\*.*?\*/", "", css, flags=re.DOTALL)


def _properties() -> dict[str, str]:
    lines = _FILES["login/theme.properties"].read_text().splitlines()
    pairs = [line.split("=", 1) for line in lines if line.strip() and not line.startswith("#")]
    return {key.strip(): value.strip() for key, value in pairs}


def test_the_generated_css_matches_the_installed_meho_ui() -> None:
    assert set(_FILES) == {CSS_FILE} | _BY_HAND
    assert _FILES[CSS_FILE].read_text(encoding="utf-8") == render_css(), (
        f"{CSS_FILE} differs from the installed meho-ui. Run "
        "`cd backend && uv run python scripts/generate_keycloak_theme.py`."
    )


def test_the_hand_written_css_has_no_colour_of_its_own() -> None:
    rules = _rules(_LOGIN_CSS.read_text())
    found = re.findall(
        r"#[0-9a-fA-F]{3,8}\b(?=[^{}]*;)|\b(?:rgba?|hsla?|oklch|oklab|lab|lch)\(", rules
    )
    assert not found
    # Names of colours count as well; these properties take only a variable.
    for name, value in re.findall(
        r"(?<![-\w])(color|background|background-color):\s*([^;]+);", rules
    ):
        assert value.startswith("var(--meho-"), f"{name}: {value}"


def test_every_variable_the_css_reads_exists() -> None:
    rules = _rules(_LOGIN_CSS.read_text())
    brand = _FILES[CSS_FILE].read_text()
    known = set(re.findall(r"(--meho-[\w-]+):", brand + rules))
    assert set(re.findall(r"var\((--meho-[\w-]+)", rules)) <= known


def test_the_css_hides_nothing() -> None:
    rules = _rules(_LOGIN_CSS.read_text())
    assert not re.search(r"display:\s*none|visibility:\s*hidden|opacity:\s*0(?![.\d])", rules)


def test_nothing_loads_from_another_host() -> None:
    for name, path in _FILES.items():
        rules = _rules(path.read_text())
        assert "@import" not in rules, name
        for target in re.findall(r"url\(\s*[\"']?([^\"')]+)", rules):
            assert not re.match(r"[a-z]+:|/", target), f"{name}: {target}"
            assert (path.parent / target).is_file(), f"{name}: {target}"


def test_no_script_no_page_template_and_no_texts() -> None:
    assert {path.suffix for path in _FILES.values()} == {".css", ".properties"}
    assert not [name for name in _FILES if "messages" in name.split("/")]
    properties = _properties()
    assert set(properties) == {"parent", "import", "styles", "darkMode"}
    assert properties["parent"] == "keycloak.v2"
    # Off: Keycloak's own dark mode is a script.
    assert properties["darkMode"] == "false"
    # The parent's file first, then the values, then the rules that use them.
    assert properties["styles"].split() == [
        "css/styles.css",
        "css/meho-brand.css",
        "css/meho-login.css",
    ]


def test_the_realm_file_names_the_login_theme_only() -> None:
    realm = json.loads(_REALM_FILE.read_text())
    assert realm["loginTheme"] == "meho"
    assert "accountTheme" not in realm
    assert "emailTheme" not in realm


def _mix(first: str, second: str, share: int) -> str:
    """CSS ``color-mix(in srgb, first share%, second)`` as ``#RRGGBB``."""

    def channels(colour: str) -> list[int]:
        return [int(colour[i : i + 2], 16) for i in (1, 3, 5)]

    pairs = zip(channels(first), channels(second), strict=True)
    return "#" + "".join(f"{round((a * share + b * (100 - share)) / 100):02X}" for a, b in pairs)


def _share(name: str) -> int:
    match = re.search(rf"{name}: color-mix\(in srgb, [^%]*? (\d+)%", _LOGIN_CSS.read_text())
    assert match, name
    return int(match.group(1))


@pytest.mark.parametrize("mode", list(_THEMES))
def test_text_is_readable_in_light_and_dark(mode: str) -> None:
    theme, headline = _THEMES[mode]
    hover = _mix(theme["primary"], headline, _share("--meho-primary-hover"))
    pairs = {
        "text on the card": (theme["base-content"], theme["base-100"]),
        "text in a message": (theme["base-content"], theme["base-200"]),
        "a button that is off": (theme["base-content"], theme["base-300"]),
        "title on the card": (headline, theme["base-100"]),
        "name on the page": (headline, theme["base-200"]),
        "link on the card": (theme["primary"], theme["base-100"]),
        "link under the pointer": (hover, theme["base-100"]),
        "main button": (theme["primary-content"], theme["primary"]),
        "main button under the pointer": (theme["primary-content"], hover),
        "error text on the card": (theme["error"], theme["base-100"]),
        "small help text": (theme["neutral-content"], theme["neutral"]),
    }
    low = {
        name: round(ratio, 2)
        for name, pair in pairs.items()
        if (ratio := tokens.contrast_ratio(*pair)) < tokens.MIN_CONTRAST
    }
    assert not low
    line = _mix(theme["base-content"], theme["base-100"], _share("--meho-field-line"))
    assert tokens.contrast_ratio(line, theme["base-100"]) >= tokens.MIN_FOCUS_CONTRAST
