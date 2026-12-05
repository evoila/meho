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
  never sent to another address. A page at another address stops the run
  at once, before the driver waits for any field.
- The browser follows a redirect without asking the request check again.
  So the driver sends each request with a body itself, reads the redirect
  in its answer, and stops the run when it points to another address
  (:func:`route_guard`).
- The user name and the password are typed only on an ``https://`` page,
  or on a plain ``http://`` page on the loopback address when the stand-in
  file sets ``console_http_loopback: true``.
- The console way does not start while a debug setting of the browser
  tool is on (:data:`DEBUG_SETTINGS`): it would print what is typed.
- In the run window, every fill and click is inside the run form.
- The run's tenant is an ID. The driver selects it by that ID and checks
  the active tenant before it opens the run form. A refused switch stops
  the run (:class:`ConsoleStopError`).
- A fault before the run button is clicked raises :class:`ConsoleNotSentError`:
  no call was sent. A :class:`ConsoleStopError` after the click says so
  (``sent``).
- No text of a browser error leaves this module: only its kind.

Playwright is needed only for this. Without it, the console lines are
"not covered". When the browser cannot start, they fail.
"""

from __future__ import annotations

import importlib
import json
import os
import re
from collections.abc import Callable, Collection, Mapping
from typing import Any
from urllib.parse import urlencode, urljoin, urlsplit

from policy_plan_standin import LOOPBACK_HOSTS, Login, Operation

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

#: The debug settings of the browser tool that print what the browser types.
#: Playwright's Python part prints every message when ``DEBUGP`` is set at all.
DEBUG_SETTINGS = ("DEBUGP", "DEBUG", "PWDEBUG")


class ConsoleUnavailableError(RuntimeError):
    """Playwright is not installed: the console lines are not covered."""


class BrowserStartError(ConsoleUnavailableError):
    """The browser cannot start: the console lines fail. Its text is this module's own words."""


class ConsoleStopError(RuntimeError):
    """The run must stop.

    Its text is this module's own words, a login name, the tenant ID and
    addresses without a path. ``sent`` says whether the run button was clicked.
    """

    def __init__(self, text: str, *, sent: bool = False) -> None:
        super().__init__(text)
        self.sent = sent


class ConsoleNotSentError(RuntimeError):
    """A fault before the run button was clicked: no call was sent.

    Its text is this module's own words and the kind of the fault.
    """


class _SignInFailedError(ConsoleNotSentError):
    """The sign-in of a login failed."""


def debug_setting(env: Mapping[str, str]) -> str | None:
    """The name of a debug setting of the browser tool that is on in *env*; else None."""
    if "DEBUGP" in env:
        return "DEBUGP"
    return next((name for name in DEBUG_SETTINGS if env.get(name)), None)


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


def shown(url: str) -> str:
    """The scheme, host and port of *url*, without its path and query."""
    origin = _origin(url)
    return (
        f"{origin[0]}://{origin[1]}:{origin[2]}"
        if origin
        else "an address that is not https or http"
    )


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
        self,
        url: str,
        sign_in: str | None,
        new_page: Callable[[], Any],
        close: Callable[[], None],
        http_loopback: bool = False,
    ) -> None:
        self._url = url.rstrip("/")
        self.allowed = tuple(a for a in (self._url, sign_in) if a)
        self._new_page = new_page
        self._close = close
        self._http_loopback = http_loopback
        self._pages: dict[str, Any] = {}
        #: Login name -> why its sign-in failed.
        self._failed: dict[str, str] = {}
        #: Why the request check refused a page or a redirect; the run stops.
        self.blocked: str | None = None

    def block(self, why: str) -> None:
        """Called by the request check when it refused a page or a redirect."""
        if self.blocked is None:
            self.blocked = why

    # --- the one guard ----------------------------------------------------------

    def _check(self, page: Any) -> None:
        if self.blocked is not None:
            raise ConsoleStopError(self.blocked)
        if not may_act(page.url, self.allowed):
            raise ConsoleStopError(
                f"the browser is on a page at {shown(page.url)}, which is not the install's "
                "address or the named sign-in address (sign_in): it fills and clicks nothing there"
            )

    def _check_sign_in(self, page: Any) -> None:
        """:meth:`_check`, and the page must be https (or loopback http, when allowed)."""
        self._check(page)
        parts = urlsplit(page.url)
        if parts.scheme == "https":
            return
        if self._http_loopback and (parts.hostname or "").lower() in LOOPBACK_HOSTS:
            return
        raise ConsoleStopError(
            f"the sign-in page is on plain http ({shown(page.url)}): the browser types no "
            "user name or password there (console_http_loopback allows it only on the "
            "loopback address)"
        )

    def _type_secret(self, page: Any, field: Any, value: str) -> None:
        self._check_sign_in(page)
        field.fill(value)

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
            # The address first: a page elsewhere stops the run before any wait.
            self._check_sign_in(page)
            page.locator("#password").wait_for()
            self._type_secret(page, page.locator("#username"), login.console.username)
            self._type_secret(page, page.locator("#password"), login.console.password)
            self._check_sign_in(page)
            page.locator("#kc-login").click()
            page.wait_for_url(self._at_console)
            self._check(page)
            self._choose_tenant(page, login, tenant)
        except ConsoleStopError:
            raise
        except Exception as exc:
            if self.blocked is not None:
                raise ConsoleStopError(self.blocked) from None
            why = f"the console sign-in failed ({type(exc).__name__})"
            self._failed[login.name] = why
            raise _SignInFailedError(why) from None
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
        result shows one; or ``{"error": <the kind of fault>}`` for a fault after
        the run button was clicked. Raises :class:`ConsoleNotSentError` for a
        fault before the click, and :class:`ConsoleStopError` to stop the run.
        """
        clicked: list[bool] = []
        try:
            return self._call(login, op, work_ref, tenant, clicked)
        except ConsoleStopError as exc:
            raise ConsoleStopError(str(exc), sent=bool(clicked)) from None
        except ConsoleNotSentError:
            raise
        except Exception as exc:
            # Only the kind of fault: its text may hold a value.
            if self.blocked is not None:
                raise ConsoleStopError(self.blocked, sent=bool(clicked)) from None
            if not clicked:
                raise ConsoleNotSentError(
                    f"the console run was not sent ({type(exc).__name__})"
                ) from None
            return {"error": type(exc).__name__}

    def _call(
        self, login: Login, op: Operation, work_ref: str, tenant: str, clicked: list[bool]
    ) -> dict[str, str]:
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
        self._check(page)
        clicked.append(True)
        form.locator('button[data-action="run"]').click()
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


def not_sent(exc: BaseException) -> str | None:
    """Why no call was sent, when *exc* is a fault before the run button; else None."""
    return str(exc) if isinstance(exc, ConsoleNotSentError) else None


def route_guard(allowed: Collection[str], on_block: Callable[[str], None]) -> Callable[[Any], None]:
    """The handler of every request the browser sends.

    A request goes on only when :func:`may_act`. The browser follows a
    redirect without calling this handler again, and on a 307 or 308 it
    sends the body on. So a request with a body is sent from here, without
    following a redirect: a redirect to another address is refused, and
    *on_block* gets why, with the two addresses without a path.
    """

    def guard(route: Any) -> None:
        request = route.request
        if not may_act(request.url, allowed):
            if request.is_navigation_request():
                on_block(
                    f"the browser was sent to {shown(request.url)}, which is not the install's "
                    "address or the named sign-in address (sign_in): it did not go there"
                )
            route.abort()
            return
        if request.method in ("GET", "HEAD"):
            route.continue_()
            return
        answer = route.fetch(max_redirects=0)
        target = answer.headers.get("location")
        if 300 <= answer.status < 400 and target:
            target = urljoin(request.url, target)
            if not may_act(target, allowed):
                on_block(
                    f"{shown(request.url)} answered a form with a redirect to {shown(target)}: "
                    "the browser did not send the form there"
                )
                route.abort()
                return
        route.fulfill(response=answer)

    return guard


def start_playwright(
    url: str,
    sign_in: str | None,
    http_loopback: bool = False,
    env: Mapping[str, str] = os.environ,
) -> ConsoleDriver:
    """A :class:`ConsoleDriver` on Chromium.

    Raises :class:`ConsoleUnavailableError` without Playwright, and
    :class:`BrowserStartError` when a debug setting is on (before Playwright
    is loaded) or the browser cannot start. Every request the browser sends
    is checked by :func:`route_guard`.
    """
    setting = debug_setting(env)
    if setting is not None:
        raise BrowserStartError(
            f"the debug setting {setting} of the browser tool is on: the console way "
            "does not start, because the browser tool would print what it types"
        )
    try:
        # Imported by name: Playwright is optional, and only this way needs it.
        sync_api = importlib.import_module("playwright.sync_api")
    except ImportError as exc:
        raise ConsoleUnavailableError("Playwright is not installed") from exc
    try:
        playwright = sync_api.sync_playwright().start()
    except Exception as exc:
        raise BrowserStartError(f"the browser did not start ({type(exc).__name__})") from None
    try:
        browser = playwright.chromium.launch()
    except Exception as exc:
        playwright.stop()
        raise BrowserStartError(f"the browser did not start ({type(exc).__name__})") from None

    allowed = tuple(a for a in (url.rstrip("/"), sign_in) if a)
    driver: ConsoleDriver

    def new_page() -> Any:
        # A service worker could send a request past the route check: none may start.
        context = browser.new_context(service_workers="block")
        context.route("**/*", route_guard(allowed, driver.block))
        page = context.new_page()
        page.set_default_timeout(STEP_MS)
        return page

    def close() -> None:
        browser.close()
        playwright.stop()

    driver = ConsoleDriver(url, sign_in, new_page, close, http_loopback)
    return driver
