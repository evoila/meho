# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests of the console way of the policy plan runner (``policy_plan_console.py``).

A made-up browser page (:class:`FakePage`) stands for Playwright. It
records every fill and click with the page address at that moment. No
browser starts and no real install is contacted. Every user name and
password is made at run time.
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "acceptance"))

from policy_plan_console import (
    RUN_FORM,
    ConsoleDriver,
    ConsoleStopError,
    may_act,
    route_guard,
    run_window_path,
    sign_in_failed,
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

    def goto(self, url: str) -> None:
        self.visited.append(url)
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
        if last == "#kc-login":
            self.url = f"{INSTALL}/ui/"
        elif "data-tenant-id" in last:
            self.active = self.switch_to
        if self.move_after and len(self.actions) == self.move_after[0]:
            self.url = self.move_after[1]


def _driver(page: FakePage, sign_in: str | None = SIGN_IN) -> ConsoleDriver:
    return ConsoleDriver(INSTALL, sign_in, lambda: page, lambda: None)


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
        class Route:
            def __init__(self, url: str) -> None:
                self.request = type("Request", (), {"url": url})()
                self.done = ""

            def continue_(self) -> None:
                self.done = "continue"

            def abort(self) -> None:
                self.done = "abort"

        guard = route_guard((INSTALL, SIGN_IN))
        for url, done in (
            (f"{SIGN_IN}/realms/meho/login-actions/authenticate", "continue"),
            (f"{INSTALL}/ui/operations/call", "continue"),
            ("http://login.example.test/realms/meho/login-actions/authenticate", "abort"),
            ("https://meho.example.test:8443/ui/operations/call", "abort"),
        ):
            route = Route(url)
            guard(route)
            self.assertEqual(route.done, done, url)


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
            with self.assertRaises(Exception) as caught:
                driver.call(_login(), OP, "ref-1", TENANT)
            self.assertEqual(sign_in_failed(caught.exception), "TimeoutError")
            self.assertNotIn(PASSWORD, str(caught.exception))
        self.assertEqual(page.actions, [])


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
        for kind, chain, _, url in run:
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

    def test_the_console_user_name_and_password_are_hidden(self) -> None:
        console = {"username_env": "U", "password_env": "P"}
        extra = {
            "logins": {
                "a": {"kind": "person", "role": "Admin", "token_env": "T", "console": console}
            }
        }
        stand_in, hider = self._load(extra, {"U": USERNAME, "P": PASSWORD})
        self.assertEqual(stand_in.admin.console, Console(USERNAME, PASSWORD))
        self.assertEqual(hider(f"{USERNAME} {PASSWORD}"), "*** ***")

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


if __name__ == "__main__":
    unittest.main()
