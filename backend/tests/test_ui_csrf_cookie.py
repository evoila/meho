# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Unit and source-guard tests for ``meho_backplane.ui.csrf.set_csrf_cookie``."""

from __future__ import annotations

import ast
from pathlib import Path

from fastapi.responses import HTMLResponse, RedirectResponse, Response

from meho_backplane.ui.csrf import CSRF_COOKIE_NAME, set_csrf_cookie

_UI_ROOT = Path(__file__).resolve().parents[1] / "src" / "meho_backplane" / "ui"


def _set_cookie_header(response: Response) -> str:
    headers = [v.decode("latin-1") for k, v in response.raw_headers if k.lower() == b"set-cookie"]
    assert len(headers) == 1
    return headers[0]


def test_set_csrf_cookie_attributes() -> None:
    response = HTMLResponse("<p>ok</p>")
    cookie_val = "test-csrf-cookie-value"
    set_csrf_cookie(response, cookie_val)

    header = _set_cookie_header(response)
    assert header.startswith(f"{CSRF_COOKIE_NAME}={cookie_val};")
    lower = header.lower()
    assert "path=/ui" in lower
    assert "samesite=strict" in lower
    assert "secure" in lower
    assert "httponly" not in lower


def test_set_csrf_cookie_handles_empty_token_and_response_subclasses() -> None:
    for resp in (Response(), RedirectResponse("/ui/", status_code=303)):
        set_csrf_cookie(resp, "")
        header = _set_cookie_header(resp)
        assert header.startswith(f'{CSRF_COOKIE_NAME}="";') or header.startswith(
            f"{CSRF_COOKIE_NAME}=;"
        )
        lower = header.lower()
        assert "path=/ui" in lower
        assert "samesite=strict" in lower
        assert "secure" in lower
        assert "httponly" not in lower


def test_no_ui_module_duplicates_csrf_cookie_helper_or_inline_set_cookie() -> None:
    violations: list[str] = []
    for path in sorted(_UI_ROOT.rglob("*.py")):
        rel = path.relative_to(_UI_ROOT).as_posix()
        if rel == "csrf.py":
            continue
        src = path.read_text(encoding="utf-8")
        tree = ast.parse(src, filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in {
                "set_csrf_cookie",
                "_set_csrf_cookie",
            }:
                violations.append(f"{rel}:{node.lineno}: duplicate {node.name}()")
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "set_cookie"
            ):
                seg = ast.get_source_segment(src, node) or ""
                if "CSRF_COOKIE_NAME" in seg or "meho_csrf" in seg:
                    violations.append(f"{rel}:{node.lineno}: inline set_cookie for CSRF cookie")
    assert violations == []
