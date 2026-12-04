# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""After a sign-in the console sends the person only to a page under ``/ui/``.

``_safe_return_to`` is the one check for the return address of the console
login, the approval sign-in and their callbacks (the callbacks use the
value the sign-in stored after the check).
"""

from __future__ import annotations

import pytest

from meho_backplane.ui.auth.routes import _safe_return_to


@pytest.mark.parametrize(
    "raw",
    [
        "/ui/../x",
        "/ui/%2e%2e/x",
        "/ui/%2E%2E/x",
        "/ui/..%2fx",
        "/ui/..%5Cx",
        "/ui/../\\evil.example",
        "/ui/./../x",
        "/ui/a/../../x",
        "/ui/..",
        "/ui/%252e%252e/x",
        "/ui/.%09./x",
        "//evil.example",
        "https://evil.example",
        "/\\evil.example",
        "/api/v1/connectors",
        "",
        None,
    ],
)
def test_return_address_outside_ui_gives_the_console_home(raw: str | None) -> None:
    assert _safe_return_to(raw) == "/ui/"


@pytest.mark.parametrize(
    "raw",
    [
        "/ui/",
        "/ui",
        "/ui/operations?connector_id=a&op=b",
        "/ui/operations?next=/api/../x",
        "/ui/a/../b",
        "/ui/a/./b/",
        "/ui/kb/search%20term",
    ],
)
def test_return_address_under_ui_is_kept(raw: str) -> None:
    assert _safe_return_to(raw) == raw


def test_a_path_encoded_twice_gives_the_console_home() -> None:
    assert _safe_return_to("/ui/kb/a%2520b") == "/ui/"
