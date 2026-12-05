# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The console way of ``policy_plan_e2e.py``: one run in the web console.

Only the web console makes a person. This driver signs in as the person
with a browser (Playwright, Chromium), selects the run's tenant by its ID,
opens the operation's run window from the Operations page address, fills
in the target, the parameters and the work reference in that window's
form, and clicks its run button. For a ``destructive`` operation it first
clicks the form's preview button, as the console asks. It reads the
answer from the ``data-run-status`` mark of the result.

Safety rules:

- :func:`may_act` is the one function that decides where the browser may
  act. The page's scheme, host and port must be exactly those of the
  install or of the named sign-in address. It is asked before every fill
  and every click, and for every request the browser sends, so a form is
  never sent to another address.
- In the run window, every fill and click is inside the run form.
- The run's tenant is an ID. The driver selects it by that ID and checks
  the active tenant before it opens the run form. A refused switch stops
  the run (:class:`ConsoleStopError`).
- :class:`ConsoleStopError` comes only before the run button is clicked.
- No text of a browser error leaves this module: only its kind.

Playwright is needed only for this. Without it, the console lines are
"not covered".
"""

from __future__ import annotations

import importlib
import json
import re
from collections.abc import Callable, Collection
from typing import Any
from urllib.parse import urlencode, urlsplit

from policy_plan_standin import Login, Operation

#: How long one step in the browser may take, in milliseconds.
STEP_MS = 30_000

#: The run window's form. Every fill and click of a run is inside it.
RUN_FORM = 'dialog[aria-label="Run operation"] form[hx-post="/ui/operations/call"]'
#: The answer of a run: a result mark that is not "running".
ANSWER = (
    'dialog[aria-label="Run operation"] #operations-run-result-region '
    '[data-run-status]:not([data-run-status="running"])'
)

_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_DEFAULT_PORTS = {"https": 443, "http": 80}


class ConsoleUnavailableError(RuntimeError):
    """The browser driver cannot start."""


class ConsoleStopError(RuntimeError):
    """The run must stop. Raised only before the run button is clicked.

    Its text is this module's own words, a login name and the tenant ID.
    """


def _origin(url: str) -> tuple[str, str, int] | None:
    """The scheme, host and port of *url*; None when it has none, or a user or password."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    scheme, host = parts.scheme.lower(), (parts.hostname or "").lower()
    if scheme not in _DEFAULT_PORTS or not host or parts.username or parts.password:
        return None
    return scheme, host, port if port is not None else _DEFAULT_PORTS[scheme]


def may_act(url: str, allowed: Collection[str]) -> bool:
    """Whether the browser may fill, click or send on *url*.

    The one function that decides: the scheme, host and port of *url* must
    be exactly those of one address in *allowed* (the install and the named
    sign-in address).
    """
    origin = _origin(url)
    return origin is not None and origin in {_origin(a) for a in allowed}


def run_window_path(op: Operation) -> str:
    """The Operations page address that opens the run window of *op*, with its target."""
    query = {"connector_id": op.connector, "op": op.op_id}
    if op.target:
        query["target"] = op.target
    return f"/ui/operations?{urlencode(query)}"


class ConsoleDriver:
    """Signs in once per login and runs an operation in its run window.

    *new_page* gives a fresh browser page with its own cookies.
    """

    def __init__(
        self, url: str, sign_in: str | None, new_page: Callable[[], Any], close: Callable[[], None]
    ) -> None:
        self._url = url.rstrip("/")
        self.allowed = tuple(a for a in (self._url, sign_in) if a)
        self._new_page = new_page
        self._close = close
        self._pages: dict[str, Any] = {}
        #: Login name -> the kind of fault of its failed sign-in.
        self._failed: dict[str, str] = {}

    # --- the one guard ----------------------------------------------------------

    def _check(self, page: Any) -> None:
        if not may_act(page.url, self.allowed):
            raise ConsoleStopError(
                "the browser is on a page that is not at the install's address or the "
                "named sign-in address (sign_in): it fills and clicks nothing there"
            )

    def _fill(self, page: Any, field: Any, value: str) -> None:
        self._check(page)
        field.fill(value)

    def _click(self, page: Any, button: Any) -> None:
        self._check(page)
        button.click()

    # --- sign-in and tenant -----------------------------------------------------

    def _page(self, login: Login, tenant: str) -> Any:
        if login.name in self._pages:
            return self._pages[login.name]
        if login.name in self._failed:
            raise _SignInFailedError(self._failed[login.name])
        if login.console is None:
            raise ConsoleStopError(f"the login {login.name} has no console block")
        page = self._new_page()
        try:
            page.goto(f"{self._url}/ui/")
            page.locator("#password").wait_for()
            self._fill(page, page.locator("#username"), login.console.username)
            self._fill(page, page.locator("#password"), login.console.password)
            self._click(page, page.locator("#kc-login"))
            page.wait_for_url(self._at_console)
        except ConsoleStopError:
            raise
        except Exception as exc:
            self._failed[login.name] = type(exc).__name__
            raise _SignInFailedError(type(exc).__name__) from None
        self._choose_tenant(page, login, tenant)
        self._pages[login.name] = page
        return page

    def _at_console(self, url: str) -> bool:
        return may_act(url, (self._url,)) and urlsplit(url).path.startswith("/ui/")

    def _choose_tenant(self, page: Any, login: Login, tenant: str) -> None:
        """Select *tenant* by its ID; stop the run when the console does not show it active."""
        if not _UUID.fullmatch(tenant):
            raise ConsoleStopError("the run's tenant is not an ID")
        page.goto(f"{self._url}/ui/tenant")
        form = page.locator(
            f'[data-field="tenant-choices"] form:has(input[name="tenant"][value="{tenant}"])'
        )
        if form.count() != 1:
            raise ConsoleStopError(
                f"the login {login.name} cannot select the tenant {tenant} in the console"
            )
        button = form.locator(f'button[data-tenant-id="{tenant}"]')
        if button.count():
            self._click(page, button)
            page.wait_for_load_state()
        page.goto(f"{self._url}/ui/")
        self._check_tenant(page, login, tenant)

    def _check_tenant(self, page: Any, login: Login, tenant: str) -> None:
        active = page.locator("body").get_attribute("data-meho-tenant")
        if active != tenant:
            raise ConsoleStopError(
                f"the console refused the tenant {tenant} for the login {login.name}"
            )

    # --- one run ----------------------------------------------------------------

    def call(self, login: Login, op: Operation, work_ref: str, tenant: str) -> dict[str, str]:
        """Run *op* as *login* in *tenant*.

        ``{"status": <the result mark>}``, with ``approval_request_id`` when the
        result shows one; or ``{"error": <the kind of fault>}``. Raises
        :class:`ConsoleStopError`, always before the run button is clicked.
        """
        try:
            return self._call(login, op, work_ref, tenant)
        except (ConsoleStopError, _SignInFailedError):
            raise
        except Exception as exc:
            # Only the kind of fault: its text may hold a value.
            return {"error": type(exc).__name__}

    def _call(self, login: Login, op: Operation, work_ref: str, tenant: str) -> dict[str, str]:
        page = self._page(login, tenant)
        page.goto(self._url + run_window_path(op))
        self._check_tenant(page, login, tenant)
        form = page.locator(RUN_FORM)
        form.wait_for()
        self._fill(page, form.locator('input[name="target"]'), op.target or "")
        self._fill(page, form.locator('textarea[name="params"]'), json.dumps(op.params))
        self._fill(page, form.locator('input[name="work_ref"]'), work_ref)
        preview = form.locator('button[data-action="run-preview"]')
        if preview.count():
            self._click(page, preview)
            form.locator('input[name="preview_hash"]').wait_for(state="attached")
        self._click(page, form.locator('button[data-action="run"]'))
        # The run is sent: from here on the driver only reads.
        mark = page.locator(ANSWER).first
        mark.wait_for()
        answer = {"status": mark.get_attribute("data-run-status") or ""}
        request = page.locator(
            'dialog[aria-label="Run operation"] #operations-run-result-region '
            "[data-approval-request-id]"
        )
        if request.count():
            answer["approval_request_id"] = request.first.inner_text().strip()
        return answer

    def close(self) -> None:
        self._close()


class _SignInFailedError(RuntimeError):
    """The sign-in of a login failed; its text is the kind of fault."""


def sign_in_failed(exc: BaseException) -> str | None:
    """The kind of fault when *exc* is a failed sign-in; else None."""
    return str(exc) if isinstance(exc, _SignInFailedError) else None


def route_guard(allowed: Collection[str]) -> Callable[[Any], None]:
    """The handler of every request the browser sends: it goes on only when :func:`may_act`."""

    def guard(route: Any) -> None:
        if may_act(route.request.url, allowed):
            route.continue_()
        else:
            route.abort()

    return guard


def start_playwright(url: str, sign_in: str | None) -> ConsoleDriver:
    """A :class:`ConsoleDriver` on Chromium; raises :class:`ConsoleUnavailableError`.

    Every request the browser sends is checked with :func:`may_act` first.
    A request to any other address is refused, so a form is never sent there.
    """
    try:
        # Imported by name: Playwright is optional, and only this way needs it.
        sync_api = importlib.import_module("playwright.sync_api")
    except ImportError as exc:
        raise ConsoleUnavailableError("Playwright is not installed") from exc
    allowed = tuple(a for a in (url.rstrip("/"), sign_in) if a)
    playwright = sync_api.sync_playwright().start()
    browser = playwright.chromium.launch()

    guard = route_guard(allowed)

    def new_page() -> Any:
        # A service worker could send a request past the route check: none may start.
        context = browser.new_context(service_workers="block")
        context.route("**/*", guard)
        page = context.new_page()
        page.set_default_timeout(STEP_MS)
        return page

    def close() -> None:
        browser.close()
        playwright.stop()

    return ConsoleDriver(url, sign_in, new_page, close)
