# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The person column of ``policy_plan_e2e.py``: one click in the web console.

A person is a person only in the web console. This driver signs in as the
person with a browser (Playwright, Chromium), opens the operation's run
window, fills in the target, the parameters and the work reference, and
clicks the run button. For a ``destructive`` operation it first clicks the
preview button, as the console asks. It reads the answer from the
``data-run-status`` mark of the result.

Playwright is needed only for this. Without it, or without a console block
in the stand-in file, the cases of the person column are "not covered".
"""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import quote

from policy_plan_install import Hider
from policy_plan_standin import Login, Operation

#: How long one step in the browser may take, in milliseconds.
STEP_MS = 30_000

#: The answer marks of the console's result; "running" is not an answer yet.
_ANSWERS = ("ok", "awaiting_approval", "denied", "error", "form_error")


class ConsoleUnavailableError(RuntimeError):
    """The browser driver cannot run."""


class PlaywrightConsole:
    """Signs in once per login and clicks the run button of an operation."""

    def __init__(self, url: str, hider: Hider) -> None:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise ConsoleUnavailableError("Playwright is not installed") from exc
        self._url = url.rstrip("/")
        self._hider = hider
        self._playwright = sync_playwright().start()
        self._browser = self._playwright.chromium.launch()
        self._pages: dict[str, Any] = {}

    def _page(self, login: Login) -> Any:
        if login.name in self._pages:
            return self._pages[login.name]
        if login.console is None:
            raise ConsoleUnavailableError(f"the login {login.name} has no console block")
        page = self._browser.new_context().new_page()
        page.set_default_timeout(STEP_MS)
        page.goto(f"{self._url}/ui/")
        # Keycloak's sign-in form.
        page.fill("#username", login.console.username)
        page.fill("#password", login.console.password)
        page.click("#kc-login")
        page.wait_for_url(f"{self._url}/ui/**")
        self._pages[login.name] = page
        return page

    def call(self, login: Login, op: Operation, work_ref: str) -> dict[str, str]:
        """Run *op* as *login*; ``{"status": <the console's mark>}`` or ``{"error": ...}``."""
        try:
            return self._call(login, op, work_ref)
        except Exception as exc:
            return {"error": self._hider(f"{type(exc).__name__}: {exc}")[:300]}

    def _call(self, login: Login, op: Operation, work_ref: str) -> dict[str, str]:
        page = self._page(login)
        page.goto(
            f"{self._url}/ui/operations?connector_id={quote(op.connector)}&q={quote(op.op_id)}"
        )
        hit = page.locator(f'li[data-op-id="{op.op_id}"]')
        hit.get_by_role("button", name="View operation detail").click()
        page.click('button[data-action="open-run"]')
        page.fill('input[name="target"]', op.target or "")
        page.fill('textarea[name="params"]', json.dumps(op.params))
        page.fill('input[name="work_ref"]', work_ref)
        preview = page.locator('button[data-action="run-preview"]')
        if preview.count():
            preview.click()
            page.wait_for_selector(
                '#operations-run-preview-region input[name="preview_hash"]', state="attached"
            )
        page.click('button[data-action="run"]')
        marks = ", ".join(
            f'#operations-run-result-region [data-run-status="{mark}"]' for mark in _ANSWERS
        )
        status = page.locator(marks).first
        status.wait_for()
        answer = {"status": status.get_attribute("data-run-status") or ""}
        request = page.locator("#operations-run-result-region [data-approval-request-id]")
        if request.count():
            answer["approval_request_id"] = request.first.inner_text().strip()
        return answer

    def close(self) -> None:
        self._browser.close()
        self._playwright.stop()
