#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group
"""The first login to MEHO's web console, made as a browser makes it (#4816).

The release test of the appliance runs this script on the runner. It opens
the start address (the console's /ui/auth/login), which sends it on to
Keycloak's login page. Then it fills in Keycloak's own pages over HTTPS:

- the login form, with the first-login user name and password;
- the password change, with the new password;
- the code-app setup: it opens the page's manual mode, reads the code
  app's secret on the page as a person would, and sends a code made from it;
- the recovery codes page, which it confirms;
- the profile page (email, first and last name), which Keycloak's default
  user profile shows because the first admin is made without them.

Keycloak may ask for these in any order. The login is done when Keycloak
sends the browser back to the start site. When that is a page under /ui/,
the console must have set its session cookie.

The realm needs no test-only setting. The script uses only the Python
standard library, so the runner needs nothing more.

Secrets come from the environment, never from the command line:
MEHO_FIRST_LOGIN_USERNAME, MEHO_FIRST_LOGIN_PASSWORD and MEHO_NEW_PASSWORD.
The code app's secret goes to the file --code-secret-file (mode 0600), so a
later login can make codes. The script prints no secret.

Exit codes: 0 the login is done; 1 it failed, and the [FAIL] line says why;
2 wrong usage.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import http.cookiejar
import os
import socket
import ssl
import struct
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from html.parser import HTMLParser

# The console's session cookie; see backend/src/meho_backplane/ui/auth/routes.py.
SESSION_COOKIE = "__Host-meho_session"
# The login form, the password change, the code app (two pages), the
# recovery codes, the profile, and some to spare.
MAX_PAGES = 10
# The pages a first login must go through, from the install chapter.
REQUIRED_STEPS = ("login", "new password", "code app", "recovery codes")
CONSOLE_PATH = "/ui/"
CODE_LABEL = "release test"


class LoginError(Exception):
    """The login failed. The text holds no secret."""


@dataclass
class Form:
    action: str
    fields: dict[str, str] = field(default_factory=dict)
    names: set[str] = field(default_factory=set)


@dataclass
class Page:
    """What the script needs of one Keycloak page."""

    url: str
    title: str = ""
    forms: list[Form] = field(default_factory=list)
    manual_link: str = ""
    secret_text: str = ""
    error: str = ""
    settings: list[str] = field(default_factory=list)


class _PageParser(HTMLParser):
    def __init__(self, url: str) -> None:
        super().__init__(convert_charrefs=True)
        self.page = Page(url)
        self._form: Form | None = None
        self._text_of: str | None = None
        self._li: list[str] | None = None
        self._error_alert = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k: v or "" for k, v in attrs}
        classes = a.get("class", "").split()
        if tag == "form":
            self._form = Form(urllib.parse.urljoin(self.page.url, a.get("action", "")))
            self.page.forms.append(self._form)
        elif tag == "input" and self._form is not None and a.get("name"):
            self._form.names.add(a["name"])
            # A browser sends a hidden field as it is, and a checkbox only when
            # it is ticked.
            if a.get("type") == "hidden":
                self._form.fields[a["name"]] = a.get("value", "")
        elif tag == "a" and a.get("id") == "mode-manual":
            self.page.manual_link = urllib.parse.urljoin(self.page.url, a.get("href", ""))
        elif tag == "title":
            self._text_of = "title"
        elif a.get("id") == "kc-totp-secret-key":
            self._text_of = "secret"
        elif "kc-feedback-text" in classes and ("pf-m-error" in classes or self._error_alert):
            # The text under a wrong field, or of a red alert. A yellow or
            # blue alert ("You need to set up ...") is a note, not an error.
            self._text_of = "error"
        elif "pf-v5-c-alert" in classes:
            self._error_alert = "pf-m-danger" in classes
        elif tag == "li":
            self._li = []

    def handle_endtag(self, tag: str) -> None:
        if tag == "form":
            self._form = None
        elif tag == "li" and self._li is not None:
            self.page.settings.append(" ".join("".join(self._li).split()))
            self._li = None
        if tag in ("title", "span", "div", "p"):
            self._text_of = None

    def handle_data(self, data: str) -> None:
        if self._li is not None:
            self._li.append(data)
        if self._text_of == "title":
            self.page.title += data.strip()
        elif self._text_of == "secret":
            self.page.secret_text += data
        elif self._text_of == "error" and data.strip():
            self.page.error = " ".join(f"{self.page.error} {data}".split())


def parse_page(url: str, html: str) -> Page:
    parser = _PageParser(url)
    parser.feed(html)
    return parser.page


def code_key(secret_text: str) -> bytes:
    """The code app's key, from the secret that Keycloak's manual mode
    shows: base32 in groups of four, without padding."""
    text = "".join(secret_text.split()).upper()
    if not text:
        raise LoginError("The manual mode of the code-app page shows no secret.")
    try:
        return base64.b32decode(text + "=" * (-len(text) % 8))
    except ValueError as err:
        raise LoginError("The secret on the code-app page is not base32.") from err


def one_time_code(key: bytes, now: float) -> str:
    """The code an authenticator app shows at *now*: TOTP (RFC 6238) with
    SHA-1, 6 digits and 30 seconds, Keycloak's defaults."""
    digest = hmac.new(key, struct.pack(">Q", int(now) // 30), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    number = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return f"{number % 1_000_000:06d}"


def check_code_settings(page: Page) -> None:
    """Refuse a code app that is not SHA-1, 6 digits and 30 seconds: the
    codes this script makes would be wrong."""
    want = {"Algorithm": "SHA1", "Digits": "6", "Interval": "30"}
    for line in page.settings:
        name, _, value = (part.strip() for part in line.partition(":"))
        if name in want and value != want[name]:
            raise LoginError(f"Keycloak's code app uses {name} {value}; this script makes codes only with {name} {want[name]}.")


@dataclass
class Secrets:
    username: str
    password: str
    new_password: str


def next_post(page: Page, secrets: Secrets, key: bytes | None, now: float) -> tuple[str, str, dict[str, str]]:
    """The form to send on this page: its kind, its address and its fields."""
    for form in page.forms:
        data = dict(form.fields)
        if {"username", "password"} <= form.names:
            data.update(username=secrets.username, password=secrets.password)
            return "login", form.action, data
        if "password-new" in form.names:
            data.update({"password-new": secrets.new_password, "password-confirm": secrets.new_password})
            return "new password", form.action, data
        if {"totp", "totpSecret"} <= form.names:
            if key is None:
                raise LoginError("the code-app page shows no secret: its manual mode did not open.")
            data.update(totp=one_time_code(key, now), userLabel=CODE_LABEL)
            return "code app", form.action, data
        if "generatedRecoveryAuthnCodes" in form.names:
            return "recovery codes", form.action, data
        if {"email", "firstName", "lastName"} <= form.names:
            # Keycloak's default user profile asks for these, and the first
            # admin is made without them. Made-up values, as an admin fills in.
            data.update(email=f"{secrets.username}@example.com", firstName="Release", lastName="Test")
            return "profile", form.action, data
    if page.error:
        raise LoginError(f"Keycloak says: {page.error}")
    raise LoginError(f"Keycloak shows a page this script does not know: '{page.title}' at {urllib.parse.urlsplit(page.url).path}.")


class SameSiteRedirects(urllib.request.HTTPRedirectHandler):
    """Follows a redirect only to the start URL's site, with its scheme:
    a login code in a redirect never goes over plain HTTP."""

    def __init__(self, scheme: str, netloc: str) -> None:
        super().__init__()
        self.site = (scheme, netloc)

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        parts = urllib.parse.urlsplit(newurl)
        if (parts.scheme, parts.netloc) != self.site:
            # The message names no destination: it may hold a private host name or a password.
            raise LoginError("a redirect leaves the appliance site.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def opener_for(start_url: str, address: str | None, ca_file: str | None) -> urllib.request.OpenerDirector:
    """A browser for the start URL's site: it keeps cookies, trusts only the
    CA file, and follows no redirect to another site. With *address*, it
    reaches the site's host there, so the runner needs no DNS entry."""
    start = urllib.parse.urlsplit(start_url)
    host = start.hostname or ""
    if address:
        real = socket.getaddrinfo

        def pinned(name, *args, **kwargs):  # type: ignore[no-untyped-def]
            return real(address if name == host else name, *args, **kwargs)

        # shortcut: replaces name lookup for the whole process; fine for this one-site script.
        socket.getaddrinfo = pinned  # type: ignore[assignment]
    context = ssl.create_default_context(cafile=ca_file)
    return urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()),
        urllib.request.HTTPSHandler(context=context),
        SameSiteRedirects(start.scheme, start.netloc),
    )


def first_login(
    opener: urllib.request.OpenerDirector,
    start_url: str,
    secrets: Secrets,
    clock: Callable[[], float] = time.time,
) -> tuple[str, bytes]:
    """Make the first login. Return the address where it ended, and the
    code app's key. It must end in the console with its session cookie,
    after every step in REQUIRED_STEPS, and never leave the start URL's
    https site."""
    start = urllib.parse.urlsplit(start_url)
    site = start.netloc
    if start.scheme != "https":
        raise LoginError("the start URL must use https.")

    def check_site(url: str, what: str) -> None:
        # Same scheme, host and port: a password never goes over plain HTTP.
        parts = urllib.parse.urlsplit(url)
        if (parts.scheme, parts.netloc) != ("https", site):
            # No destination in the message: the job log is public.
            raise LoginError(f"{what} leaves the appliance site.")

    key: bytes | None = None
    steps: set[str] = set()
    manual_opened = False
    last_kind = ""
    request = urllib.request.Request(start_url)
    for _ in range(MAX_PAGES):
        try:
            with opener.open(request, timeout=60) as reply:
                url, html = reply.geturl(), reply.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as err:
            page = parse_page(err.geturl(), err.read().decode("utf-8", "replace"))
            raise LoginError(f"HTTP {err.code} at {urllib.parse.urlsplit(err.geturl()).path}: {page.error or page.title}") from None
        except urllib.error.URLError as err:
            raise LoginError(f"cannot reach {site}: {err.reason}") from None
        check_site(url, "the login")
        where = urllib.parse.urlsplit(url)
        if not where.path.startswith("/auth/"):
            missing = [step for step in REQUIRED_STEPS if step not in steps]
            if missing or key is None:
                raise LoginError(f"the login ended without these steps: {', '.join(missing)}.")
            if not where.path.startswith(CONSOLE_PATH):
                raise LoginError(f"the login ended at {where.path}, not in the console ({CONSOLE_PATH}).")
            if not session_cookie_set(opener):
                raise LoginError(f"the console answered at {where.path} but set no session cookie.")
            return url, key
        page = parse_page(url, html)
        if page.manual_link and not manual_opened:
            check_code_settings(page)
            manual_opened = True
            check_site(page.manual_link, "the code app's manual-mode link")
            request = urllib.request.Request(page.manual_link)
            continue
        if page.secret_text:
            check_code_settings(page)
            key = code_key(page.secret_text)
        kind, action, data = next_post(page, secrets, key, clock())
        # The profile page shows its errors before the first try; any page
        # that comes back with an error after it was sent is a failure.
        if page.error and kind == last_kind:
            raise LoginError(f"Keycloak refused the {kind} form: {page.error}")
        last_kind = kind
        check_site(action, f"the {kind} form")
        steps.add(kind)
        request = urllib.request.Request(action, data=urllib.parse.urlencode(data).encode())
    raise LoginError(f"the login did not finish after {MAX_PAGES} pages.")


def session_cookie_set(opener: urllib.request.OpenerDirector) -> bool:
    for handler in opener.handlers:
        if isinstance(handler, urllib.request.HTTPCookieProcessor):
            return any(cookie.name == SESSION_COOKIE for cookie in handler.cookiejar)
    return False


def keep_key(path: str, key: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as out:
        out.write(base64.b32encode(key).decode() + "\n")


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="The first login to MEHO's web console, as a browser makes it.")
    parser.add_argument("--start-url", required=True, help="for example https://meho.example.com/ui/auth/login")
    parser.add_argument("--address", help="the IPv4 address of the start URL's host name, when DNS does not have it")
    parser.add_argument("--ca-file", help="the CA that signed the site's certificate (the appliance's console CA)")
    parser.add_argument("--code-secret-file", required=True, help="where to keep the code app's key (base32, mode 0600)")
    args = parser.parse_args(argv)
    missing = [n for n in ("MEHO_FIRST_LOGIN_USERNAME", "MEHO_FIRST_LOGIN_PASSWORD", "MEHO_NEW_PASSWORD") if not os.environ.get(n)]
    if missing:
        parser.error(f"set the environment variable {missing[0]}")
    secrets = Secrets(
        os.environ["MEHO_FIRST_LOGIN_USERNAME"],
        os.environ["MEHO_FIRST_LOGIN_PASSWORD"],
        os.environ["MEHO_NEW_PASSWORD"],
    )
    opener = opener_for(args.start_url, args.address, args.ca_file)
    try:
        url, key = first_login(opener, args.start_url, secrets)
        path = urllib.parse.urlsplit(url).path
    except LoginError as err:
        print(f"[FAIL] The first login to MEHO failed: {err}", file=sys.stderr)
        return 1
    keep_key(args.code_secret_file, key)
    print(f"[ok]   The first login is done: new password, code app, recovery codes. It ended at {path}.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
