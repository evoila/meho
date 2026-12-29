# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Sign in to a running MEHO console in a real browser and open every menu page.

Run it with ``scripts/acceptance/web-smoke.sh`` after a deploy. It signs in
through the login server's own form (Keycloak), reads the side menu, and opens
each page of it. It only reads: it opens pages and sends no form but the sign-in.

A page passes only when all of this holds: it answers 200, no request of the
page fails or gets an error status, no script fails, nothing is written to the
browser's error log, the page finishes loading, it has a heading, and it is a
page of the tenant of this run. Anything else is a ``[FAIL]``, also an answer
that never comes.

Exit code: 0 when every page passed, 1 when anything failed, 2 for a wrong
setting. The password comes from a file and is never printed. Printed addresses
have no query part. See ``docs/acceptance/web-smoke.md``.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import (
    Browser,
    BrowserContext,
    ConsoleMessage,
    Page,
    Request,
    Response,
    sync_playwright,
)
from playwright.sync_api import Error as BrowserError
from playwright.sync_api import TimeoutError as BrowserTimeout

#: The first page, and pages that every signed-in person has in the menu. A
#: menu without them is not the console's menu, so a short list never passes.
HOME = "/ui/"
CORE = frozenset({HOME, "/ui/approvals", "/ui/audit", "/ui/connectors", "/ui/operations"})

#: How long one page may take to open, and then to load its parts, in seconds.
OPEN_LIMIT_S = 30.0
SETTLE_LIMIT_S = 20.0
#: No request for this long: the page has loaded its parts.
QUIET_S = 0.5

_LONGEST_TEXT = 300
_LOCAL = frozenset({"localhost", "127.0.0.1", "::1"})


class SettingError(Exception):
    """A setting of the run is wrong; nothing was opened."""


class SignInError(Exception):
    """Nobody is signed in, so no page can be checked."""


def origin(url: str) -> str:
    """Scheme, host and port of *url*."""
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


def _is_safe(url: str) -> bool:
    """A password may go there: HTTPS, or this computer."""
    parts = urlsplit(url)
    return parts.scheme == "https" or (parts.scheme == "http" and parts.hostname in _LOCAL)


def _login_url_is_safe(console: str, login_url: str) -> bool:
    """Reject HTTPS-to-HTTP downgrades (even to localhost) when *console* is on HTTPS."""
    if urlsplit(console).scheme == "https":
        return urlsplit(login_url).scheme == "https"
    return _is_safe(login_url)


def console_address(text: str) -> str:
    """*text* as the address of a console, without a ``/`` at the end."""
    try:
        parts = urlsplit(text)
        good = bool(parts.hostname) and parts.port != 0
    except ValueError:
        good = False
    if not good or "@" in text or text.rstrip("/") != origin(text) or not _is_safe(text):
        raise SettingError("--url must look like https://meho.example.test, with no path")
    return origin(text)


def read_password(path: Path) -> str:
    try:
        password = path.read_text(encoding="utf-8").rstrip("\r\n")
    except (OSError, UnicodeDecodeError) as error:
        raise SettingError(
            f"--password-file cannot be read ({type(error).__name__}): {path}"
        ) from None
    if not password:
        raise SettingError(f"--password-file is empty: {path}")
    return password


def _first_line(error: BrowserError) -> str:
    """What went wrong, without the browser's log of the steps before it."""
    return error.message.partition("\n")[0]


def clean(text: str, password: str) -> str:
    """*text* on one short line, without the password and the query of any address."""
    if password:
        text = text.replace(password, "***")
    text = re.sub(
        r"(?<![^\s\"'<>()])([^/\s?#\"'<>()]*/[^\s?#\"'<>()]*)[?#][^\s\"'<>()]*",
        r"\1?***",
        text,
    )
    return " ".join(text.split())[:_LONGEST_TEXT]


@dataclass
class Watch:
    """Notes all that goes wrong in one browser tab, and waits for its requests."""

    page: Page
    problems: list[str] = field(default_factory=list)
    _open: set[Request] = field(default_factory=set)

    def __post_init__(self) -> None:
        self.page.on("pageerror", lambda error: self.problems.append(f"script error: {error}"))
        self.page.on("console", self._on_console)
        self.page.on("crash", lambda _: self.problems.append("the page crashed the browser tab"))
        self.page.on("request", self._open.add)
        self.page.on("requestfinished", self._open.discard)
        self.page.on("requestfailed", self._on_failed)
        self.page.on("response", self._on_response)

    def _on_console(self, message: ConsoleMessage) -> None:
        # The browser also logs each error status, without its address.
        # ``_on_response`` and ``_on_failed`` note those with the address.
        if message.type == "error" and not message.text.startswith("Failed to load resource"):
            self.problems.append(f"console error: {message.text}")

    def _on_failed(self, request: Request) -> None:
        self._open.discard(request)
        self.problems.append(f"no answer ({request.failure}): {request.url}")

    def _on_response(self, response: Response) -> None:
        # A live feed stays open for as long as the page does. Its answer has begun.
        if response.request.resource_type == "eventsource":
            self._open.discard(response.request)
        if response.status >= 400:
            self.problems.append(f"HTTP {response.status}: {response.url}")

    def settle(self) -> None:
        """Wait until the page has loaded its parts; a part that never comes is a problem."""
        end = time.monotonic() + SETTLE_LIMIT_S
        last_busy = time.monotonic()
        while time.monotonic() < end:
            if self._open:
                last_busy = time.monotonic()
            elif time.monotonic() - last_busy >= QUIET_S:
                return
            self.page.wait_for_timeout(50)
        waiting = sorted({request.url for request in self._open}) or ["one request after another"]
        self.problems.append(f"still loading after {SETTLE_LIMIT_S:g} s: {', '.join(waiting)}")


@dataclass(frozen=True)
class Visit:
    """What one page gave: its problems, its tenant, and the addresses in its menu and tabs."""

    problems: list[str]
    tenant: str | None = None
    menu: tuple[str, ...] = ()


def visit(context: BrowserContext, console: str, path: str) -> Visit:
    """Open *path* in a new tab and check all that comes back."""
    page = context.new_page()
    watch = Watch(page)
    tenant, menu = None, ()
    try:
        response = page.goto(console + path, wait_until="load")
        watch.settle()
        if response is None:
            watch.problems.append("the page gave no answer")
        elif response.status != 200:
            watch.problems.append(f"HTTP {response.status}: {response.url}")
        if origin(page.url) != console or urlsplit(page.url).path.startswith("/ui/auth/"):
            watch.problems.append(f"the console asks for a sign-in again: {page.url}")
        else:
            if not page.locator("h1").first.is_visible():
                watch.problems.append("the page has no heading")
            tenant = page.locator("body").get_attribute("data-meho-tenant") or None
            menu = tuple(
                page.locator(
                    'nav:is(.meho-nav, .meho-tabs, .meho-views) a[href^="/ui/"]'
                ).evaluate_all("links => links.map(link => link.getAttribute('href'))")
            )
    except BrowserTimeout:
        watch.problems.append(f"the page did not load in {OPEN_LIMIT_S:g} s")
    except BrowserError as error:
        watch.problems.append(f"the browser could not open the page: {_first_line(error)}")
    # A copy: closing the tab stops its live feed, which is no problem of the page.
    problems = list(dict.fromkeys(watch.problems))
    with suppress(BrowserError):
        page.close()
    return Visit(problems, tenant, menu)


def sign_in(context: BrowserContext, console: str, username: str, password: str) -> None:
    """Sign in through the form of the login server.

    No text of the browser's own errors goes into the message of a failed step
    after the password is known to the page: such a text can repeat what was typed.
    """
    page = context.new_page()
    try:
        page.goto(f"{console}/ui/auth/login", wait_until="load")
    except BrowserError as error:
        raise SignInError(f"the sign-in page did not open: {_first_line(error)}") from None
    if origin(page.url) == console:
        raise SignInError("the console did not send the browser to the login server")
    if not _login_url_is_safe(console, page.url):
        raise SignInError(f"the login server is not on HTTPS: {origin(page.url)}")
    step = "the login page has no form with a user name and a password"
    try:
        page.locator("#username").fill(username)
        page.locator("#password").fill(password)
        page.locator("#kc-login").click(no_wait_after=True)
        step = "the login server did not let this person in"
        page.wait_for_url(
            lambda url: origin(url) == console and not urlsplit(url).path.startswith("/ui/auth/"),
            wait_until="commit",
        )
    except BrowserError:
        raise SignInError(
            f"{step}. The browser is at {page.url}. Check the user name and the password, and "
            "that the login needs no second step and no new password"
        ) from None
    page.close()


@contextmanager
def _home_with_ca(ca_file: Path) -> Iterator[str]:
    """A home folder for the browser whose certificate store trusts *ca_file* too."""
    try:
        found = re.findall(
            r"-----BEGIN CERTIFICATE-----.+?-----END CERTIFICATE-----",
            ca_file.read_text(encoding="utf-8"),
            re.DOTALL,
        )
    except (OSError, UnicodeDecodeError):
        found = []
    if not found:
        raise SettingError(f"--ca-file holds no certificate that can be read: {ca_file}")
    with tempfile.TemporaryDirectory(prefix="meho-web-smoke-") as home:
        store = Path(home) / ".pki" / "nssdb"
        store.mkdir(parents=True)
        base = ["certutil", "-d", f"sql:{store}"]
        try:
            subprocess.run([*base, "-N", "--empty-password"], check=True, capture_output=True)
            for number, certificate in enumerate(found):
                subprocess.run(
                    [*base, "-A", "-n", f"ca-{number}", "-t", "C,,"],
                    input=certificate.encode() + b"\n",
                    check=True,
                    capture_output=True,
                )
        except FileNotFoundError:
            raise SettingError(
                "--ca-file needs the program certutil (package libnss3-tools)"
            ) from None
        except subprocess.CalledProcessError:
            raise SettingError(f"certutil cannot use the certificate in {ca_file}") from None
        yield home


@contextmanager
def open_browser(ca_file: Path | None) -> Iterator[Browser]:
    with sync_playwright() as playwright:
        if ca_file is None:
            browser = playwright.chromium.launch()
            try:
                yield browser
            finally:
                browser.close()
            return
        with _home_with_ca(ca_file) as home:
            browser = playwright.chromium.launch(env={**os.environ, "HOME": home})
            try:
                yield browser
            finally:
                browser.close()


def run(
    browser: Browser, console: str, username: str, password: str, tenant: str | None = None
) -> bool:
    """Check the console and print one line for each page. True when all passed.

    *tenant* is the id of the tenant the run must be in. Without it, the tenant
    of the first page counts.
    """
    failed = 0

    def report(what: str, problems: list[str]) -> None:
        nonlocal failed
        failed += bool(problems)
        print(f"{'[FAIL]' if problems else '[ok]'} {clean(what, password)}", flush=True)
        for problem in problems:
            print(f"       {clean(problem, password)}", flush=True)

    # Without a service worker every request of a page is seen here.
    context = browser.new_context(
        viewport={"width": 1440, "height": 900}, locale="en-US", service_workers="block"
    )
    context.set_default_timeout(OPEN_LIMIT_S * 1000)
    try:
        try:
            sign_in(context, console, username, password)
        except SignInError as error:
            report("sign-in", [str(error)])
            return False
        report("sign-in", [])

        home = visit(context, console, HOME)
        wanted = (tenant or home.tenant or "").lower()
        # The menu opens one page of each workspace. The others are its tabs
        # and the views of a tab, so
        # the list grows while the pages are opened.
        paths, offered = [HOME], set[str]()
        for path in paths:
            seen = home if path == HOME else visit(context, console, path)
            offered |= set(seen.menu)
            paths += [found for found in dict.fromkeys(seen.menu) if found not in paths]
            problems = list(seen.problems)
            if not wanted or (seen.tenant or "").lower() != wanted:
                problems.append(
                    f"the page is for tenant {seen.tenant or 'unknown'}, "
                    f"not for {wanted or 'a known tenant'}"
                )
            report(path, problems)
        missing = sorted(CORE - offered)
        report("menu", [f"the menu does not offer {path}" for path in missing])
    finally:
        context.close()
    print(
        f"web smoke {'failed' if failed else 'passed'}: {len(paths)} pages opened, "
        f"{failed} failed checks, tenant {wanted or 'unknown'}",
        flush=True,
    )
    return not failed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="web-smoke.sh",
        description="Sign in to a running MEHO console and open every page of its menu.",
    )
    parser.add_argument("--url", required=True, help="address of the console, without a path")
    parser.add_argument("--username", required=True, help="a tenant admin of a test tenant")
    parser.add_argument("--password-file", required=True, type=Path, help="file with the password")
    parser.add_argument("--tenant", help="id of the tenant that the run must be in")
    parser.add_argument("--ca-file", type=Path, help="PEM file of an internal CA to trust too")
    args = parser.parse_args(argv)
    try:
        console = console_address(args.url)
        password = read_password(args.password_file)
        with open_browser(args.ca_file) as browser:
            passed = run(browser, console, args.username, password, args.tenant)
    except SettingError as error:
        print(f"web-smoke: {error}", file=sys.stderr)
        return 2
    except BrowserError as error:
        print(f"[FAIL] the browser stopped: {clean(_first_line(error), password)}", flush=True)
        return 1
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
