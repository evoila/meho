# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Write the design values of the MEHO look on Keycloak's sign-in pages.

The colours, corners and font names come from the installed ``meho-ui``
package, the same source as the web console. This script writes them into
``resources/css/meho-brand.css`` of the login theme in the Keycloak
subchart. The theme has no font file: a computer without the fonts uses its
own. The hand-written ``meho-login.css`` next to it uses
only these variables and has no colour of its own.

How the sign-in pages stay in line with the console: when an update of
``meho-ui`` changes a value, ``tests/test_keycloak_login_theme.py`` fails.
The pull request of that update then runs this script again.

Run from ``backend/``::

    uv run python scripts/generate_keycloak_theme.py
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from meho_ui.brand import tokens

_REPO_ROOT = Path(__file__).resolve().parents[2]
THEME_DIR = _REPO_ROOT / "deploy/charts/meho/charts/keycloak/files/theme/meho"
CSS_FILE = "login/resources/css/meho-brand.css"
_GEOMETRY = ("radius-field", "radius-box")
_TYPOGRAPHY = ("font-display", "font-sans", "font-mono")

_HEADER = """\
/* Made by backend/scripts/generate_keycloak_theme.py from the meho-ui package.
 * Do not edit by hand. When meho-ui changes a value, run the script again:
 *   cd backend && uv run python scripts/generate_keycloak_theme.py
 */
"""


def _colours(theme: Mapping[str, str], brand: Mapping[str, str]) -> dict[str, str]:
    return {
        **{f"color-{slot}": value for slot, value in theme.items()},
        "color-headline": brand["headline"],
    }


def _lines(values: Mapping[str, str], indent: str) -> str:
    return "".join(f"{indent}--meho-{name}: {value};\n" for name, value in values.items())


def render_css() -> str:
    """The text of ``meho-brand.css``: light on ``:root``, dark by the computer's setting."""
    light = {
        **_colours(tokens.THEME, tokens.BRAND),
        **{name: tokens.GEOMETRY[name] for name in _GEOMETRY},
        **{name: tokens.TYPOGRAPHY[name] for name in _TYPOGRAPHY},
        **tokens.FOCUS,
    }
    dark = {**_colours(tokens.DARK_THEME, tokens.DARK_BRAND), **tokens.DARK_FOCUS}
    return (
        f"{_HEADER}\n:root {{\n  color-scheme: light;\n{_lines(light, '  ')}}}\n\n"
        "@media (prefers-color-scheme: dark) {\n  :root {\n    color-scheme: dark;\n"
        f"{_lines(dark, '    ')}  }}\n}}\n"
    )


def main() -> None:
    """Write the file into the theme folder."""
    target = THEME_DIR / CSS_FILE
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(render_css(), encoding="utf-8")
    print(f"wrote {target.relative_to(_REPO_ROOT)}")


if __name__ == "__main__":
    main()
