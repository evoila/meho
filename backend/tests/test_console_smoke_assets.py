# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The smoke scripts check CSS and JS files that the console really loads.

``pr-smoke.sh`` and ``install-verify.sh`` each hold the list
``CONSOLE_ASSETS``, because ``install-verify.sh`` is also used as a single
downloaded file. A renamed file must change both lists, or every install
check would fail on a file that no longer exists.
``scripts/tests/test_console_smoke_checks.py`` checks that the lists are
the same: it also runs for a change of only one script.
"""

from __future__ import annotations

import re
from pathlib import Path

from meho_backplane.ui.paths import static_mounts

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT = _REPO_ROOT / "scripts" / "acceptance" / "install-verify.sh"
_TEMPLATES = _REPO_ROOT / "backend" / "src" / "meho_backplane" / "ui" / "templates"


def _console_assets() -> list[str]:
    block = re.search(r"^CONSOLE_ASSETS=\(\n(.*?)^\)", _SCRIPT.read_text("utf-8"), re.M | re.S)
    assert block, "install-verify.sh has no CONSOLE_ASSETS list"
    return block.group(1).split()


def test_every_checked_file_is_loaded_by_the_console_pages() -> None:
    pages = "".join(
        (_TEMPLATES / name).read_text("utf-8") for name in ("base.html", "_head_assets.html")
    )
    for asset in _console_assets():
        assert re.search(rf'(?:href|src)="{re.escape(asset)}"', pages), asset


def test_the_list_has_a_file_from_every_place_with_css_or_js() -> None:
    """Each static mount is a way of its own to lose the console's files."""
    prefixes = sorted((prefix for prefix, _ in static_mounts()), key=len, reverse=True)
    covered = {
        next(prefix for prefix in prefixes if asset.startswith(f"{prefix}/"))
        for asset in _console_assets()
    }
    with_css_or_js = {
        prefix
        for prefix, directory in static_mounts()
        if any(path.suffix in {".css", ".js"} for path in Path(directory).rglob("*"))
    }
    assert covered == with_css_or_js
