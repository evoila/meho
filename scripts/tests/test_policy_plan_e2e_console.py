# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests of the console way of the policy plan runner (``policy_plan_console.py``).

A made-up browser page (:class:`FakePage`) stands for Playwright. It
records every fill and click with the page address at that moment. No
browser starts and no real install is contacted. The redirect tests send
the sign-in form to two small HTTP servers on 127.0.0.1. Every user name
and password is made at run time.
"""

from __future__ import annotations

import http.client
import json
import sys
import tempfile
import threading
import unittest
import uuid
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "acceptance"))

from policy_plan_console import (
    RUN_FORM,
    BrowserStartError,
    ConsoleDriver,
    ConsoleNotSentError,
    ConsoleStopError,
    debug_setting,
    may_act,
    not_sent,
    route_guard,
    run_window_path,
    start_playwright,
)
from policy_plan_install import Hider, Key
from policy_plan_standin import Console, Login, Operation, StandInError, load_stand_in

INSTALL = "https://meho.example.test"
SIGN_IN = "https://login.example.test"
TENANT = str(uuid.uuid5(uuid.NAMESPACE_DNS, "console-test.example.test"))
OTHER_TENANT = str(uuid.uuid5(uuid.NAMESPACE_DNS, "other.example.test"))
REQUEST = str(uuid.uuid4())

#: A made-up password with a quote and a letter that JSON writes escaped.
PASSWORD = "".join(("pw", chr(0x22), chr(0xE9), uuid.uuid4().hex[:10]))
USERNAME = "-".join(("made", "up", "user", uuid.uuid4().hex[:8]))


def _login(console: bool = True) -> Login:
    hider = Hider()
    return Login(
        name="operator",
        kind="person",
        role="Operator",
        key=Key("operator", "-".join(("made", "up", uuid.uuid4().hex)), hider),
        console=Console(USERNAME, PASSWORD) if console else None,
    )


OP = Operation(connector="demo-1.0", op_id="demo.caution", target="demo-a", params={"n": 1})


class FakeLocator:
    def __init__(self, page: FakePage, chain: tuple[str, ...]) -> None:
        self.page = page
        self.chain = chain

    @property
    def first(self) -> FakeLocator:
        return self

    def locator(self, selector: str) -> FakeLocator:
        return FakeLocator(self.page, (*self.chain, selector))

    def _last(self) -> str:
        return self.chain[-1]

    def fill(self, value: str) -> None:
        self.page.act("fill", self.chain, value)

    def click(self) -> None:
        self.page.act("click", self.chain, "")

    def wait_for(self, state: str | None = None) -> None:
        self.page.waits.append(self._last())
        if self.page.fail_wait_on and self.page.fail_wait_on in self._last():
            raise TimeoutError(f"waiting for the page, it showed {PASSWORD}")

    def count(self) -> int:
        last = self._last()
        if "tenant-choices" in last:
            return 1 if any(f'value="{t}"' in last for t in self.page.tenants) else 0
        if "data-tenant-id" in last:
            return 0 if self.page.active == self.page.wanted else 1
        if "run-preview" in last:
            return 1 if self.page.destructive else 0
        if "data-approval-request-id" in last:
            return 1 if self.page.request else 0
        return 1

    def get_attribute(self, name: str) -> str | None:
        if name == "data-meho-tenant":
            return self.page.active
        if name == "data-run-status":
            return self.page.status
        return None

    def inner_text(self) -> str:
        return self.page.request


class FakePage:
    """A made-up browser page of the console. Its knobs break one thing."""

    def __init__(self) -> None:
        self.url = ""
        #: Every address the browser opened.
        self.visited: list[str] = []
        #: Each fill and click: (kind, selector chain, value, page address then).
        self.actions: list[tuple[str, tuple[str, ...], str, str]] = []
        #: Where the sign-in page is, and where the browser is after each step.
        self.sign_in_page = f"{SIGN_IN}/realms/meho/login"
        self.tenants = [TENANT, OTHER_TENANT]
        self.active: str | None = OTHER_TENANT
        self.wanted = TENANT
        #: The tenant that the switch makes active (a refused switch: unchanged).
        self.switch_to: str | None = TENANT
        self.destructive = False
        self.status = "awaiting_approval"
        self.request = REQUEST
        #: The address the page moves to after this many actions.
        self.move_after: tuple[int, str] | None = None
        self.fail_wait_on = ""
        #: Opening an address that holds this text fails.
        self.fail_goto_on = ""
        #: Every element the driver waited for.
        self.waits: list[str] = []
        #: Called when the sign-in form is sent; the page then stays where it is.
        self.on_submit: Callable[[], None] | None = None
        #: Called when the run button is clicked.
        self.on_run: Callable[[], None] | None = None

    def goto(self, url: str) -> None:
        self.visited.append(url)
        if self.fail_goto_on and self.fail_goto_on in url:
            raise TimeoutError(f"opening the page, it showed {PASSWORD}")
        self.url = self.sign_in_page if url.endswith("/ui/") and not self.signed_in else url

    @property
    def signed_in(self) -> bool:
        return any(a[1][-1] == "#kc-login" for a in self.actions)

    def locator(self, selector: str) -> FakeLocator:
        return FakeLocator(self, (selector,))

    def wait_for_url(self, check: Any) -> None:
        if not check(self.url):
            raise TimeoutError("not at the console")

    def wait_for_load_state(self) -> None:
        return None

    def act(self, kind: str, chain: tuple[str, ...], value: str) -> None:
        self.actions.append((kind, chain, value, self.url))
        last = chain[-1]
        if last == "#kc-login" and self.on_submit is not None:
            self.on_submit()
        elif last == "#kc-login":
            self.url = f"{INSTALL}/ui/"
        elif last == 'button[data-action="run"]' and self.on_run is not None:
            self.on_run()
        elif "data-tenant-id" in last:
            self.active = self.switch_to
        if self.move_after and len(self.actions) == self.move_after[0]:
            self.url = self.move_after[1]


def _driver(page: FakePage, sign_in: str | None = SIGN_IN) -> ConsoleDriver:
    return ConsoleDriver(INSTALL, sign_in, lambda: page, lambda: None)


class Route:
    """A made-up Playwright route. :meth:`fetch` sends the request for real, without redirects."""

    def __init__(self, url: str, method: str = "GET", body: bytes = b"", nav: bool = True) -> None:
        self.request = SimpleNamespace(url=url, method=method, is_navigation_request=lambda: nav)
        self.body = body
        self.done = ""

    def continue_(self) -> None:
        self.done = "continue"

    def abort(self) -> None:
        self.done = "abort"

    def fulfill(self, response: Any) -> None:
        self.done = f"fulfill {response.status}"

    def fetch(self, max_redirects: int) -> Any:
        assert max_redirects == 0
        parts = urlsplit(self.request.url)
        connection = http.client.HTTPConnection(parts.hostname or "", parts.port, timeout=10)
        connection.request(self.request.method, parts.path, body=self.body)
        answer = connection.getresponse()
        answer.read()
        connection.close()
        headers = {name.lower(): value for name, value in answer.getheaders()}
        return SimpleNamespace(status=answer.status, headers=headers)


class _Server:
    """A small HTTP server on 127.0.0.1 that records every request it gets."""

    def __init__(self, answer: int = 200, location: str = "") -> None:
        self.got: list[tuple[str, str, bytes]] = []
        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_: Any) -> None:
                return None

            def do_GET(self) -> None:
                self._answer()

            def do_POST(self) -> None:
                self._answer()

            def _answer(self) -> None:
                size = int(self.headers.get("Content-Length") or 0)
                server.got.append((self.command, self.path, self.rfile.read(size)))
                self.send_response(answer)
                if location:
                    self.send_header("Location", location)
                self.send_header("Content-Length", "0")
                self.end_headers()

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.http.server_port}"
        threading.Thread(target=self.http.serve_forever, daemon=True).start()

    def stop(self) -> None:
        self.http.shutdown()
        self.http.server_close()


class MayActTest(unittest.TestCase):
    def test_only_the_same_scheme_host_and_port_may_act(self) -> None:
        allowed = (INSTALL, SIGN_IN)
        for url, good in (
            (f"{INSTALL}/ui/operations", True),
            ("https://meho.example.test:443/ui/", True),
            ("https://MEHO.example.test/ui/", True),
            (f"{SIGN_IN}/realms/meho/login", True),
            # A change from https to http.
            ("http://meho.example.test/ui/", False),
            ("http://login.example.test/realms/meho/login", False),
            # A change of the port.
            ("https://meho.example.test:8443/ui/", False),
            ("https://login.example.test:8443/realms/meho/login", False),
            # Another host, and an address with a user name and a password in it.
            ("https://meho.example.test.other.test/ui/", False),
            ("https://" + ":".join(("user", "word")) + "@meho.example.test/ui/", False),
            ("about:blank", False),
            ("", False),
        ):
            with self.subTest(url=url):
                self.assertIs(may_act(url, allowed), good)

    def test_every_request_of_the_browser_is_checked(self) -> None:
        blocked: list[str] = []
        guard = route_guard((INSTALL, SIGN_IN), blocked.append)
        for url, done in (
            (f"{SIGN_IN}/realms/meho/login", "continue"),
            (f"{INSTALL}/ui/operations", "continue"),
            ("http://login.example.test/realms/meho/login", "abort"),
            ("https://meho.example.test:8443/ui/operations", "abort"),
        ):
            route = Route(url)
            guard(route)
            self.assertEqual(route.done, done, url)
        # A page at another address stops the run; it names no path.
        self.assertEqual(len(blocked), 2)
        self.assertIn("http://login.example.test:80", blocked[0])
        self.assertNotIn("/realms", " ".join(blocked))

    def test_a_request_that_is_not_a_page_is_refused_without_a_stop(self) -> None:
        blocked: list[str] = []
        route = Route("https://other.example.test/x.js", nav=False)
        route_guard((INSTALL,), blocked.append)(route)
        self.assertEqual((route.done, blocked), ("abort", []))


class RedirectTest(unittest.TestCase):
    """The sign-in form, answered with a redirect to another address, goes nowhere else."""

    def setUp(self) -> None:
        self.second = _Server()
        self.addCleanup(self.second.stop)

    def _sign_in_server(self, code: int) -> _Server:
        server = _Server(code, f"{self.second.url}/collect?from=sign-in")
        self.addCleanup(server.stop)
        return server

    def test_a_307_or_308_to_another_address_gets_no_form(self) -> None:
        for code in (307, 308):
            with self.subTest(code=code):
                first = self._sign_in_server(code)
                blocked: list[str] = []
                route = Route(f"{first.url}/login", "POST", PASSWORD.encode())
                route_guard((first.url,), blocked.append)(route)
                self.assertEqual(route.done, "abort")
                self.assertEqual([g[0] for g in first.got], ["POST"])
                self.assertEqual(self.second.got, [])
                self.assertEqual(
                    blocked,
                    [
                        f"{first.url} answered a form with a redirect to {self.second.url}: "
                        "the browser did not send the form there"
                    ],
                )

    def test_a_redirect_to_an_allowed_address_is_given_to_the_browser(self) -> None:
        first = _Server(302, "/ui/")
        self.addCleanup(first.stop)
        route = Route(f"{first.url}/login", "POST", b"x")
        route_guard((first.url,), lambda _: None)(route)
        self.assertEqual(route.done, "fulfill 302")

    def test_the_run_stops_when_the_sign_in_form_is_redirected_away(self) -> None:
        for code in (307, 308):
            with self.subTest(code=code):
                self._stop_on_redirect(code)

    def _stop_on_redirect(self, code: int) -> None:
        first = self._sign_in_server(code)
        page = FakePage()
        page.sign_in_page = f"{first.url}/realms/meho/login"
        driver = ConsoleDriver(INSTALL, first.url, lambda: page, lambda: None, http_loopback=True)
        guard = route_guard(driver.allowed, driver.block)
        page.on_submit = lambda: guard(Route(f"{first.url}/login", "POST", PASSWORD.encode()))
        with self.assertRaises(ConsoleStopError) as caught:
            driver.call(_login(), OP, "ref-1", TENANT)
        self.assertEqual(self.second.got, [])
        text = str(caught.exception)
        self.assertIn(first.url, text)
        self.assertIn(self.second.url, text)
        for part in ("/login", "/collect", "sign-in", PASSWORD):
            self.assertNotIn(part, text)
        self.assertFalse(caught.exception.sent)


class SignInTest(unittest.TestCase):
    def test_a_sign_in_page_on_http_gets_no_password(self) -> None:
        page = FakePage()
        page.sign_in_page = "http://login.example.test/realms/meho/login"
        with self.assertRaises(ConsoleStopError):
            _driver(page).call(_login(), OP, "ref-1", TENANT)
        self.assertEqual(page.actions, [])

    def test_a_sign_in_page_on_another_port_gets_no_password(self) -> None:
        page = FakePage()
        page.sign_in_page = "https://login.example.test:8443/realms/meho/login"
        with self.assertRaises(ConsoleStopError):
            _driver(page).call(_login(), OP, "ref-1", TENANT)
        self.assertEqual(page.actions, [])

    def test_without_a_named_sign_in_address_only_the_install_is_allowed(self) -> None:
        page = FakePage()
        with self.assertRaises(ConsoleStopError):
            _driver(page, sign_in=None).call(_login(), OP, "ref-1", TENANT)
        self.assertEqual(page.actions, [])

    def test_a_page_elsewhere_stops_the_run_before_any_wait(self) -> None:
        page = FakePage()
        page.sign_in_page = "https://elsewhere.example.test/login"
        # The page there has no password field: the driver must not wait for one.
        page.fail_wait_on = "#password"
        with self.assertRaisesRegex(ConsoleStopError, "https://elsewhere.example.test:443"):
            _driver(page).call(_login(), OP, "ref-1", TENANT)
        self.assertEqual((page.waits, page.actions), ([], []))

    def test_a_plain_http_sign_in_page_gets_nothing_without_its_key(self) -> None:
        for allowed in (False, True):
            with self.subTest(console_http_loopback=allowed):
                self._http_sign_in(allowed)

    def _http_sign_in(self, allowed: bool) -> None:
        install = "http://127.0.0.1:8080"
        page = FakePage()
        page.sign_in_page = f"{install}/realms/meho/login"
        driver = ConsoleDriver(install, None, lambda: page, lambda: None, allowed)
        if allowed:
            # It types the user name and password. The made-up page then goes
            # to an https address that is not this install, so the sign-in fails.
            with self.assertRaises(ConsoleNotSentError):
                driver.call(_login(), OP, "ref-1", TENANT)
            self.assertEqual([a[2] for a in page.actions][:2], [USERNAME, PASSWORD])
        else:
            with self.assertRaisesRegex(ConsoleStopError, "plain http"):
                driver.call(_login(), OP, "ref-1", TENANT)
            self.assertEqual((page.actions, page.waits), ([], []))

    def test_a_page_that_moves_to_http_between_two_fills_gets_nothing_more(self) -> None:
        page = FakePage()
        page.move_after = (1, "http://login.example.test/realms/meho/login")
        with self.assertRaises(ConsoleStopError):
            _driver(page).call(_login(), OP, "ref-1", TENANT)
        self.assertEqual([a[2] for a in page.actions], [USERNAME])

    def test_a_failed_sign_in_gives_only_its_kind_and_is_not_tried_again(self) -> None:
        page = FakePage()
        page.fail_wait_on = "#password"
        driver = _driver(page)
        for _ in range(2):
            with self.assertRaises(ConsoleNotSentError) as caught:
                driver.call(_login(), OP, "ref-1", TENANT)
            self.assertEqual(
                not_sent(caught.exception), "the console sign-in failed (TimeoutError)"
            )
            self.assertNotIn(PASSWORD, str(caught.exception))
        self.assertEqual(page.actions, [])

    def test_a_fault_in_the_tenant_step_is_a_failed_sign_in(self) -> None:
        page = FakePage()
        page.fail_goto_on = "/ui/tenant"
        with self.assertRaises(ConsoleNotSentError) as caught:
            _driver(page).call(_login(), OP, "ref-1", TENANT)
        self.assertEqual(not_sent(caught.exception), "the console sign-in failed (TimeoutError)")


class TenantTest(unittest.TestCase):
    def test_the_tenant_is_selected_by_its_id(self) -> None:
        page = FakePage()
        self.assertEqual(_driver(page).call(_login(), OP, "ref-1", TENANT)["status"], page.status)
        clicks = [a[1][-1] for a in page.actions if a[0] == "click"]
        self.assertIn(f'button[data-tenant-id="{TENANT}"]', clicks)
        self.assertTrue(any(f'value="{TENANT}"' in a[1][0] for a in page.actions))

    def test_a_refused_switch_stops_the_run_before_the_run_form(self) -> None:
        page = FakePage()
        page.switch_to = OTHER_TENANT
        with self.assertRaisesRegex(ConsoleStopError, f"refused the tenant {TENANT}"):
            _driver(page).call(_login(), OP, "ref-1", TENANT)
        # It stops right after the switch, before it opens the Operations page.
        self.assertFalse([u for u in page.visited if "/ui/operations" in u])
        self.assertFalse([a for a in page.actions if a[1][0] == RUN_FORM])

    def test_a_tenant_the_person_cannot_select_stops_the_run(self) -> None:
        page = FakePage()
        page.tenants = [OTHER_TENANT]
        with self.assertRaisesRegex(ConsoleStopError, f"cannot select the tenant {TENANT}"):
            _driver(page).call(_login(), OP, "ref-1", TENANT)
        self.assertFalse([a for a in page.actions if a[1][0] == RUN_FORM])

    def test_the_active_tenant_is_checked_before_each_run_form(self) -> None:
        page = FakePage()
        driver = _driver(page)
        driver.call(_login(), OP, "ref-1", TENANT)
        before = len(page.actions)
        # The tenant changed in another window of the same person.
        page.active = OTHER_TENANT
        with self.assertRaises(ConsoleStopError):
            driver.call(_login(), OP, "ref-2", TENANT)
        self.assertEqual(len(page.actions), before)

    def test_a_tenant_that_is_not_an_id_stops_the_run(self) -> None:
        page = FakePage()
        with self.assertRaisesRegex(ConsoleStopError, "not an ID"):
            _driver(page).call(_login(), OP, "ref-1", "lab-test")


class RunFormTest(unittest.TestCase):
    def _run(self, page: FakePage) -> tuple[dict[str, str], list[Any]]:
        answer = _driver(page).call(_login(), OP, "ref-1", TENANT)
        # Every action after the tenant step: the run window's.
        first = next(i for i, a in enumerate(page.actions) if a[1][0] == RUN_FORM)
        return answer, page.actions[first:]

    def test_every_fill_and_click_of_a_run_is_inside_the_run_form(self) -> None:
        page = FakePage()
        page.destructive = True
        answer, run = self._run(page)
        self.assertEqual(answer, {"status": "awaiting_approval", "approval_request_id": REQUEST})
        self.assertTrue(run)
        for _, chain, _, url in run:
            self.assertEqual(chain[0], RUN_FORM)
            self.assertTrue(url.startswith(INSTALL), url)
        values = {chain[-1]: value for kind, chain, value, _ in run if kind == "fill"}
        self.assertEqual(values['input[name="target"]'], "demo-a")
        self.assertEqual(json.loads(values['textarea[name="params"]']), {"n": 1})
        self.assertEqual(values['input[name="work_ref"]'], "ref-1")
        clicks = [chain[-1] for kind, chain, _, _ in run if kind == "click"]
        self.assertEqual(clicks, ['button[data-action="run-preview"]', 'button[data-action="run"]'])

    def test_a_page_that_changes_its_port_before_the_run_gets_no_click(self) -> None:
        page = FakePage()
        # After the sign-in, the tenant click and two fills, the page moves to another port.
        page.move_after = (5, "https://meho.example.test:8443/ui/operations")
        with self.assertRaises(ConsoleStopError):
            _driver(page).call(_login(), OP, "ref-1", TENANT)
        clicks = [a[1][-1] for a in page.actions if a[0] == "click"]
        self.assertNotIn('button[data-action="run"]', clicks)

    def test_the_run_window_address_holds_no_parameter(self) -> None:
        path = run_window_path(OP)
        self.assertTrue(path.startswith("/ui/operations?"))
        self.assertIn("op=demo.caution", path)
        self.assertNotIn("n=", path.split("?", 1)[1].replace("connector_id", ""))

    def test_a_browser_fault_gives_only_its_kind(self) -> None:
        page = FakePage()
        page.fail_wait_on = "data-run-status"
        answer = _driver(page).call(_login(), OP, "ref-1", TENANT)
        self.assertEqual(answer, {"error": "TimeoutError"})

    def test_a_fault_before_the_run_click_says_nothing_was_sent(self) -> None:
        page = FakePage()
        page.destructive = True
        # The preview answered with an error: the form gets no preview_hash.
        page.fail_wait_on = "preview_hash"
        with self.assertRaises(ConsoleNotSentError) as caught:
            _driver(page).call(_login(), OP, "ref-1", TENANT)
        self.assertEqual(not_sent(caught.exception), "the console run was not sent (TimeoutError)")
        clicks = [a[1][-1] for a in page.actions if a[0] == "click"]
        self.assertNotIn('button[data-action="run"]', clicks)

    def test_a_stop_after_the_run_click_says_the_call_may_be_sent(self) -> None:
        page = FakePage()
        driver = _driver(page)
        page.on_run = lambda: driver.block("a redirect was refused")
        page.fail_wait_on = "data-run-status"
        with self.assertRaises(ConsoleStopError) as caught:
            driver.call(_login(), OP, "ref-1", TENANT)
        self.assertTrue(caught.exception.sent)


class StartTest(unittest.TestCase):
    def test_a_debug_setting_stops_the_start_before_playwright_is_loaded(self) -> None:
        for env, name in (
            ({"DEBUGP": ""}, "DEBUGP"),
            ({"DEBUG": "pw:protocol"}, "DEBUG"),
            ({"PWDEBUG": "1"}, "PWDEBUG"),
        ):
            with (
                self.subTest(name=name),
                mock.patch("importlib.import_module") as load,
            ):
                with self.assertRaisesRegex(BrowserStartError, f"debug setting {name} "):
                    start_playwright(INSTALL, None, env=env)
                load.assert_not_called()
        self.assertIsNone(debug_setting({"DEBUG": "", "PWDEBUG": ""}))

    def test_a_browser_that_cannot_start_gives_only_its_kind(self) -> None:
        stopped: list[bool] = []

        class Chromium:
            def launch(self) -> None:
                raise OSError(f"no browser at the path, {PASSWORD}")

        started = SimpleNamespace(chromium=Chromium(), stop=lambda: stopped.append(True))
        api = SimpleNamespace(sync_playwright=lambda: SimpleNamespace(start=lambda: started))
        load = mock.patch("importlib.import_module", return_value=api)
        with load, self.assertRaises(BrowserStartError) as caught:
            start_playwright(INSTALL, None, env={})
        self.assertEqual(str(caught.exception), "the browser did not start (OSError)")
        self.assertIsNone(caught.exception.__cause__)
        self.assertEqual(stopped, [True])


class StandInConsoleTest(unittest.TestCase):
    def _load(self, extra: dict[str, Any], env: dict[str, str]) -> Any:
        data = {
            "install": INSTALL,
            "admin": "a",
            "logins": {"a": {"kind": "person", "role": "Admin", "token_env": "T"}},
            **extra,
        }
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "stand-in.yaml"
            path.write_text(json.dumps(data), encoding="utf-8")
            hider = Hider()
            return load_stand_in(path, {"T": "value", **env}, hider, [], []), hider

    def test_only_the_console_password_is_hidden(self) -> None:
        console = {"username_env": "U", "password_env": "P"}
        extra = {
            "logins": {
                "a": {"kind": "person", "role": "Admin", "token_env": "T", "console": console}
            }
        }
        # A user name that is a plain word stays in every note.
        stand_in, hider = self._load(extra, {"U": "operator", "P": PASSWORD})
        self.assertEqual(stand_in.admin.console, Console("operator", PASSWORD))
        self.assertEqual(hider(f"the login operator, {PASSWORD}"), "the login operator, ***")

    def test_only_a_person_has_a_console_block(self) -> None:
        console = {"username_env": "U", "password_env": "P"}
        extra = {
            "logins": {
                "a": {"kind": "person", "role": "Admin", "token_env": "T"},
                "b": {"kind": "agent", "role": "Operator", "token_env": "T", "console": console},
            }
        }
        with self.assertRaisesRegex(StandInError, "only a person signs in"):
            self._load(extra, {"U": USERNAME, "P": PASSWORD})

    def test_the_sign_in_address_must_be_https(self) -> None:
        self.assertEqual(self._load({"sign_in": SIGN_IN}, {})[0].sign_in, SIGN_IN)
        for bad in ("http://login.example.test", "http://127.0.0.1:8080"):
            with self.subTest(address=bad), self.assertRaisesRegex(StandInError, "sign_in:"):
                self._load({"sign_in": bad}, {})

    def test_plain_http_on_the_loopback_needs_its_own_key(self) -> None:
        loopback = "http://127.0.0.1:8080"
        found = self._load({"sign_in": loopback, "console_http_loopback": True}, {})[0]
        self.assertEqual((found.sign_in, found.console_http_loopback), (loopback, True))
        self.assertIs(self._load({}, {})[0].console_http_loopback, False)
        with self.assertRaisesRegex(StandInError, "sign_in:"):
            self._load({"sign_in": "http://login.example.test", "console_http_loopback": True}, {})
        with self.assertRaisesRegex(StandInError, "console_http_loopback: must be true or false"):
            self._load({"console_http_loopback": "yes"}, {})


if __name__ == "__main__":
    unittest.main()
