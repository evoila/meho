# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``scripts/acceptance/web_smoke.py`` passes on a good console and fails on a bad one.

Two consoles are used. The real one is the production app, signed in through a
made-up login form: the smoke must pass on every page of its menu. The other is
a small stand-in (:class:`Site`) on which each test breaks one thing: the smoke
must fail and name it.
"""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from urllib.parse import parse_qs

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from playwright.sync_api import Browser, sync_playwright
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response, StreamingResponse
from starlette.types import Receive, Scope, Send

from meho_backplane.ui.navigation import WORKSPACES
from tests.browser import security_baseline
from tests.browser._console import serve_console

# The console of the security baseline: the production app and a login server.
from tests.browser.security_baseline import base_url as real_console  # noqa: F401

_SCRIPT = Path(__file__).parents[3] / "scripts" / "acceptance" / "web_smoke.py"
_USER, _PASSWORD = "made-up-person", "made-up?pass&word-5d2e"
_TENANT = "11111111-1111-1111-1111-111111111111"
_OTHER = "22222222-2222-2222-2222-222222222222"
_PAGES = (
    "/ui/",
    "/ui/broadcast",
    "/ui/approvals",
    "/ui/audit",
    "/ui/connectors",
    "/ui/operations",
)
_BAD = "/ui/audit"

_FORM = """<!doctype html><title>Sign in</title><form method="post">
<input id="username" name="username"><input id="password" name="password" type="password">
<input type="submit" id="kc-login" value="Sign In"></form>"""


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("web_smoke", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["web_smoke"] = module
    spec.loader.exec_module(module)
    return module


smoke = _load()


@pytest.fixture
def browser() -> Iterator[Browser]:
    with sync_playwright() as playwright:
        chromium = playwright.chromium.launch()
        yield chromium
        chromium.close()


@dataclass
class Site:
    """A stand-in for a console and its login server, which are two addresses."""

    console: str = ""
    login: str = ""
    menu: tuple[str, ...] = _PAGES
    #: Address -> the addresses in the tabs of that page.
    tabs: dict[str, tuple[str, ...]] = field(default_factory=dict)
    tenant: str = _TENANT
    #: Address -> the answer that takes the place of the good one.
    instead: dict[str, Callable[[], Response]] = field(default_factory=dict)
    #: More HTML on the page :data:`_BAD`.
    more: str = ""
    form: str = _FORM

    def page(self, path: str = _BAD, *, tenant: str | None = None, body: str = "") -> HTMLResponse:
        links = "".join(f'<li><a href="{href}">x</a></li>' for href in self.menu)
        tabs = "".join(f'<a href="{href}">x</a>' for href in self.tabs.get(path, ()))
        feed = "<script>new EventSource('/ui/feed')</script>" if path == "/ui/broadcast" else ""
        return HTMLResponse(
            f'<!doctype html><link rel="stylesheet" href="/ui/static/app.css">'
            f'<link rel="icon" href="data:,"><script src="/ui/static/app.js"></script>'
            f'<body data-meho-tenant="{self.tenant if tenant is None else tenant}">'
            f'<nav class="meho-nav"><details>{links}</details></nav>'
            f'<nav class="meho-tabs">{tabs}</nav>'
            f"{body or '<h1>Page</h1>'}{feed}{self.more if path == _BAD else ''}"
        )

    async def serve_console(self, scope: Scope, receive: Receive, send: Send) -> None:
        path, request = scope["path"], Request(scope, receive)
        answer: Response
        if path in self.instead:
            answer = self.instead[path]()
        elif path == "/ui/auth/login":
            answer = RedirectResponse(f"{self.login}/realms/made-up/auth?state=made-up-state")
        elif path == "/ui/auth/callback":
            answer = HTMLResponse('<meta http-equiv="refresh" content="0;url=/ui/">')
            answer.set_cookie("session", "made-up", httponly=True, samesite="strict")
        elif path == "/ui/static/app.css":
            answer = Response("h1 { color: black }", media_type="text/css")
        elif path == "/ui/static/app.js":
            answer = Response("window.loaded = true", media_type="text/javascript")
        elif path == "/ui/feed":
            answer = StreamingResponse(self.feed(request), media_type="text/event-stream")
        elif "session" not in request.cookies:
            answer = RedirectResponse("/ui/auth/login")
        elif path in self.menu or any(path in found for found in self.tabs.values()):
            answer = self.page(path)
        else:
            answer = Response("not found", status_code=404)
        await answer(scope, receive, send)

    async def feed(self, request: Request) -> Iterator[str]:  # type: ignore[misc]
        """A live feed that stays open until the page is closed."""
        yield "data: one\n\n"
        while (await request.receive())["type"] != "http.disconnect":
            pass

    async def serve_login(self, scope: Scope, receive: Receive, send: Send) -> None:
        request = Request(scope, receive)
        answer: Response = HTMLResponse(self.form)
        if request.method == "POST":
            sent = parse_qs((await request.body()).decode())
            if (sent["username"], sent["password"]) == ([_USER], [_PASSWORD]):
                answer = RedirectResponse(f"{self.console}/ui/auth/callback?code=made-up-code", 303)
        await answer(scope, receive, send)


@pytest.fixture
def site() -> Iterator[Site]:
    made = Site()

    # uvicorn takes a plain function for an app, but not a method.
    async def console_app(scope: Scope, receive: Receive, send: Send) -> None:
        await made.serve_console(scope, receive, send)

    async def login_app(scope: Scope, receive: Receive, send: Send) -> None:
        await made.serve_login(scope, receive, send)

    with serve_console(console_app) as console, serve_console(login_app) as login:
        made.console, made.login = console, login
        yield made


@pytest.fixture
def quick(monkeypatch: pytest.MonkeyPatch) -> None:
    """Short limits, for the tests in which something never comes."""
    monkeypatch.setattr(smoke, "OPEN_LIMIT_S", 3.0)
    monkeypatch.setattr(smoke, "SETTLE_LIMIT_S", 2.0)


def _failed(out: str) -> list[str]:
    return re.findall(r"^\[FAIL\] (.+)$", out, re.MULTILINE)


# --- the real console ---------------------------------------------------------


@pytest.fixture
def _login_form(monkeypatch: pytest.MonkeyPatch) -> None:
    """Put a login form in front of the login server of the security baseline.

    The form is on ``127.0.0.1`` and the console on ``localhost``: two addresses,
    as on a real install.
    """
    behind = security_baseline._site

    async def with_form(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] != security_baseline._AUTHORIZE_PATH:
            await behind(scope, receive, send)
            return
        request = Request(scope, receive)
        if request.url.hostname == "localhost":
            answer: Response = RedirectResponse(str(request.url.replace(hostname="127.0.0.1")))
        elif request.method == "GET":
            answer = HTMLResponse(_FORM)
        else:
            await request.body()
            asked = request.query_params
            answer = RedirectResponse(
                f"{asked['redirect_uri']}?code=made-up-code&state={asked['state']}", 303
            )
        await answer(scope, receive, send)

    monkeypatch.setattr(security_baseline, "_site", with_form)


def test_every_menu_page_of_the_real_console_passes(
    _login_form: None,
    real_console: str,  # noqa: F811
    browser: Browser,
    capfd: pytest.CaptureFixture[str],
) -> None:
    passed = smoke.run(browser, real_console, _USER, _PASSWORD)
    out = capfd.readouterr().out
    assert passed, out
    assert _failed(out) == []
    opened = re.findall(r"^\[ok\] (/ui/\S*)$", out, re.MULTILINE)
    assert set(opened) >= smoke.CORE
    # Every page: the ones in the menu, the tabs, the views, the one for an Admin only.
    # Not the guide: this install is empty, so ``/ui/`` leads to the settings file and
    # no page shows the tabs of Home.
    every = {page.href for workspace in WORKSPACES for page in workspace.all_pages}
    assert sorted(opened) == sorted(every - {"/ui/get-started"})


# --- a good stand-in ----------------------------------------------------------


@pytest.mark.parametrize("tenant", [None, _TENANT, _TENANT.upper()])
def test_a_good_console_passes(
    site: Site, browser: Browser, capfd: pytest.CaptureFixture[str], tenant: str | None
) -> None:
    assert smoke.run(browser, site.console, _USER, _PASSWORD, tenant)
    out = capfd.readouterr().out
    assert re.findall(r"^\[ok\] (.+)$", out, re.MULTILINE) == ["sign-in", *_PAGES, "menu"]
    assert f"web smoke passed: {len(_PAGES)} pages opened, 0 failed checks" in out


def test_the_tabs_of_a_page_are_opened_too(
    site: Site, browser: Browser, capfd: pytest.CaptureFixture[str]
) -> None:
    """Also a tab that only the page of another tab shows, and each page once."""
    first, second, third = "/ui/approvals", "/ui/audit", "/ui/deep"
    site.menu = tuple(path for path in _PAGES if path != second)
    site.tabs = {first: (first, second), second: (first, second, third)}
    assert smoke.run(browser, site.console, _USER, _PASSWORD)
    out = capfd.readouterr().out
    opened = re.findall(r"^\[ok\] (/ui/\S*)$", out, re.MULTILINE)
    assert opened == [*site.menu, second, third]

    site.instead[third] = lambda: Response("no", status_code=500)
    assert not smoke.run(browser, site.console, _USER, _PASSWORD)
    assert _failed(capfd.readouterr().out) == [third]


# --- one bad thing at a time --------------------------------------------------


@pytest.mark.parametrize(
    ("more", "seen"),
    [
        ("<script>throw new Error('planted')</script>", "script error: planted"),
        ("<script>Promise.reject(new Error('planted'))</script>", "script error: planted"),
        ("<script>console.error('planted')</script>", "console error: planted"),
        ('<script src="/ui/static/gone.js"></script>', "HTTP 404: http"),
        ('<link rel="stylesheet" href="/ui/static/gone.css">', "/ui/static/gone.css"),
        ('<img src="/ui/static/gone.png">', "/ui/static/gone.png"),
        ("<script>setTimeout(() => fetch('/ui/part'), 100)</script>", "HTTP 503: http"),
        ('<img src="http://localhost:1/x.png">', "no answer (net::ERR_"),
        ("<script>new EventSource('/ui/part')</script>", "HTTP 503: http"),
    ],
)
def test_a_page_with_a_fault_fails(
    site: Site, browser: Browser, capfd: pytest.CaptureFixture[str], more: str, seen: str
) -> None:
    site.instead["/ui/part"] = lambda: Response("no", status_code=503)
    site.more = more
    assert not smoke.run(browser, site.console, _USER, _PASSWORD)
    out = capfd.readouterr().out
    assert _failed(out) == [_BAD]
    assert seen in out


@pytest.mark.parametrize("status", [204, 403, 404, 500, 502])
def test_a_page_with_a_wrong_status_fails(
    site: Site, browser: Browser, capfd: pytest.CaptureFixture[str], status: int
) -> None:
    site.instead[_BAD] = lambda: Response(status_code=status)
    assert not smoke.run(browser, site.console, _USER, _PASSWORD)
    out = capfd.readouterr().out
    assert _failed(out) == [_BAD]
    assert (f"HTTP {status}: " in out) or status == 204


def test_a_first_page_with_a_server_error_fails(
    site: Site, browser: Browser, capfd: pytest.CaptureFixture[str]
) -> None:
    """No menu can be read from it, and an empty menu is no pass."""
    site.instead["/ui/"] = lambda: Response("no", status_code=500)
    assert not smoke.run(browser, site.console, _USER, _PASSWORD)
    out = capfd.readouterr().out
    assert _failed(out) == ["/ui/", "menu"]
    assert "HTTP 500: " in out and "the menu does not offer /ui/approvals" in out


def test_an_empty_page_fails(
    site: Site, browser: Browser, capfd: pytest.CaptureFixture[str]
) -> None:
    site.instead[_BAD] = lambda: site.page(body="<p>nothing</p>")
    assert not smoke.run(browser, site.console, _USER, _PASSWORD)
    out = capfd.readouterr().out
    assert _failed(out) == [_BAD] and "the page has no heading" in out


@pytest.mark.parametrize("menu", [(), ("/ui/",), _PAGES[:-1]])
def test_a_short_menu_fails(
    site: Site, browser: Browser, capfd: pytest.CaptureFixture[str], menu: tuple[str, ...]
) -> None:
    site.instead["/ui/"] = lambda: site.page("/ui/")
    site.menu = menu
    assert not smoke.run(browser, site.console, _USER, _PASSWORD)
    out = capfd.readouterr().out
    assert _failed(out) == ["menu"]
    assert "the menu does not offer /ui/operations" in out


def test_a_session_that_ends_fails(
    site: Site, browser: Browser, capfd: pytest.CaptureFixture[str]
) -> None:
    site.instead[_BAD] = lambda: RedirectResponse("/ui/auth/login")
    assert not smoke.run(browser, site.console, _USER, _PASSWORD)
    out = capfd.readouterr().out
    assert _failed(out) == [_BAD] and "asks for a sign-in again" in out
    assert "made-up-state" not in out


async def _never(scope: Scope, receive: Receive, send: Send) -> None:
    """Take the request and do not answer, until the browser goes away."""
    while (await receive())["type"] != "http.disconnect":
        pass


@pytest.mark.parametrize(
    ("silent", "more", "seen"),
    [
        (_BAD, "", "the page did not load in 3 s"),
        ("/ui/part", "<script>fetch('/ui/part')</script>", "still loading after 2 s: http"),
        ("/ui/part", "<script>new EventSource('/ui/part')</script>", "still loading after 2 s"),
    ],
)
def test_an_answer_that_never_comes_fails(
    site: Site,
    browser: Browser,
    capfd: pytest.CaptureFixture[str],
    quick: None,
    silent: str,
    more: str,
    seen: str,
) -> None:
    site.instead[silent] = lambda: _never  # type: ignore[assignment,return-value]
    site.more = more
    assert not smoke.run(browser, site.console, _USER, _PASSWORD)
    out = capfd.readouterr().out
    assert _failed(out) == [_BAD] and seen in out


# --- the tenant ---------------------------------------------------------------


def test_a_page_of_a_second_tenant_fails(
    site: Site, browser: Browser, capfd: pytest.CaptureFixture[str]
) -> None:
    site.instead[_BAD] = lambda: site.page(tenant=_OTHER)
    assert not smoke.run(browser, site.console, _USER, _PASSWORD)
    out = capfd.readouterr().out
    assert _failed(out) == [_BAD]
    assert f"the page is for tenant {_OTHER}, not for {_TENANT}" in out


def test_a_person_of_a_second_tenant_fails(
    site: Site, browser: Browser, capfd: pytest.CaptureFixture[str]
) -> None:
    """All pages agree, but the run asked for another tenant."""
    site.tenant = _OTHER
    assert not smoke.run(browser, site.console, _USER, _PASSWORD, _TENANT)
    assert _failed(capfd.readouterr().out) == list(_PAGES)


def test_a_console_that_names_no_tenant_fails(
    site: Site, browser: Browser, capfd: pytest.CaptureFixture[str]
) -> None:
    site.tenant = ""
    assert not smoke.run(browser, site.console, _USER, _PASSWORD)
    out = capfd.readouterr().out
    assert _failed(out) == list(_PAGES) and "not for a known tenant" in out


# --- the sign-in and the password ---------------------------------------------


@pytest.mark.parametrize(
    ("form", "password", "seen"),
    [
        (_FORM, "wrong", "the login server did not let this person in"),
        ("<h1>Down</h1>", _PASSWORD, "has no form with a user name and a password"),
    ],
)
def test_nobody_signed_in_is_a_fail(
    site: Site,
    browser: Browser,
    capfd: pytest.CaptureFixture[str],
    quick: None,
    form: str,
    password: str,
    seen: str,
) -> None:
    site.form = form
    assert not smoke.run(browser, site.console, _USER, password)
    out = capfd.readouterr().out
    assert _failed(out) == ["sign-in"] and seen in out
    assert password not in out and "[ok]" not in out


def test_a_console_without_a_login_server_fails(
    site: Site, browser: Browser, capfd: pytest.CaptureFixture[str]
) -> None:
    site.instead["/ui/auth/login"] = lambda: Response("no", status_code=503)
    assert not smoke.run(browser, site.console, _USER, _PASSWORD)
    out = capfd.readouterr().out
    assert _failed(out) == ["sign-in"] and "did not send the browser to the login server" in out


def test_the_password_goes_to_no_open_http_address(
    site: Site,
    browser: Browser,
    capfd: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(smoke, "_LOCAL", frozenset())
    assert not smoke.run(browser, site.console, _USER, _PASSWORD)
    out = capfd.readouterr().out
    assert _failed(out) == ["sign-in"] and "the login server is not on HTTPS" in out


def test_no_password_and_no_query_is_printed(
    site: Site, browser: Browser, capfd: pytest.CaptureFixture[str]
) -> None:
    said = json.dumps(f"planted {_PASSWORD} at /ui/x?token=made-up-token\n[ok] made up")
    site.more = f"<script>console.error({said}); fetch('/ui/gone?token=made-up-token')</script>"
    assert not smoke.run(browser, site.console, _USER, _PASSWORD)
    captured = capfd.readouterr()
    assert "console error: planted *** at /ui/x?***" in captured.out
    assert "/ui/gone?***" in captured.out
    for secret in (_PASSWORD, "made-up-token", "made-up-code", "made-up-state"):
        assert secret not in captured.out + captured.err
    assert "\n[ok] made up" not in captured.out, "a page must not write a line of its own"


# --- the command --------------------------------------------------------------


def test_the_command_ends_with_0_or_1(
    site: Site, tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    file = tmp_path / "password"
    file.write_text(_PASSWORD + "\n")
    asked = ["--url", site.console + "/", "--username", _USER, "--password-file", str(file)]
    assert smoke.main([*asked, "--tenant", _TENANT]) == 0
    assert smoke.main([*asked, "--tenant", _OTHER]) == 1
    assert "web smoke failed" in capfd.readouterr().out


def test_a_browser_that_does_not_start_is_a_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(tmp_path / "nothing"))
    file = tmp_path / "password"
    file.write_text(_PASSWORD)
    asked = ["--url", "https://meho.example.test", "--username", _USER]
    assert smoke.main([*asked, "--password-file", str(file)]) == 1
    assert "[FAIL] the browser stopped" in capfd.readouterr().out


@pytest.mark.parametrize(
    "url",
    [
        "",
        "meho.example.test",
        "http://meho.example.test",
        "https://",
        "https://meho.example.test/ui/",
        "https://meho.example.test?x=1",
        "https://person@meho.example.test",
        "https://meho.example.test:port",
        "file:///etc/hosts",
    ],
)
def test_a_wrong_address_is_refused(url: str) -> None:
    with pytest.raises(smoke.SettingError):
        smoke.console_address(url)


def test_https_console_refuses_http_localhost_login_redirect() -> None:
    assert smoke._login_url_is_safe("https://meho.example.test", "https://idp.example.test/auth")
    assert not smoke._login_url_is_safe("https://meho.example.test", "http://localhost:8080/auth")
    assert not smoke._login_url_is_safe("https://meho.example.test", "http://127.0.0.1:8080/auth")
    assert not smoke._login_url_is_safe("https://meho.example.test", "http://[::1]:8080/auth")
    assert smoke._login_url_is_safe("http://127.0.0.1:8000", "http://127.0.0.1:8001/auth")


def test_clean_is_linear_on_long_slash_runs_and_handles_empty_password() -> None:
    import time

    start = time.monotonic()
    out = smoke.clean("/" * 30_000, "")
    elapsed = time.monotonic() - start
    assert elapsed < 0.5
    assert len(out) == smoke._LONGEST_TEXT
    assert (
        smoke.clean("https://host.example.test/ui/auth/login?state=abc /ui/x#frag", "")
        == "https://host.example.test/ui/auth/login?*** /ui/x?***"
    )


@pytest.mark.parametrize("content", [None, b"", b"\n", b"\xff\xfe"])
def test_a_password_file_that_gives_nothing_is_refused(
    tmp_path: Path, content: bytes | None, capfd: pytest.CaptureFixture[str]
) -> None:
    file = tmp_path / "password"
    if content is not None:
        file.write_bytes(content)
    asked = ["--url", "https://meho.example.test", "--username", _USER]
    assert smoke.main([*asked, "--password-file", str(file)]) == 2
    assert "--password-file" in capfd.readouterr().err


# --- an internal CA -----------------------------------------------------------


def _certificate(folder: Path) -> tuple[Path, Path]:
    """A CA, and a certificate of ``localhost`` from it: ``(CA file, server file)``."""
    now, day = datetime.now(UTC), timedelta(days=1)
    ca_key, key = ec.generate_private_key(ec.SECP256R1()), ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, f"Made-up CA {uuid.uuid4()}")])

    def make(
        name: x509.Name, public: ec.EllipticCurvePublicKey, extension: x509.ExtensionType
    ) -> bytes:
        return (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(ca_name)
            .public_key(public)
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - day)
            .not_valid_after(now + day)
            .add_extension(extension, critical=isinstance(extension, x509.BasicConstraints))
            .sign(ca_key, hashes.SHA256())
            .public_bytes(serialization.Encoding.PEM)
        )

    ca_file, server_file = folder / "ca.pem", folder / "server.pem"
    ca_file.write_bytes(
        make(ca_name, ca_key.public_key(), x509.BasicConstraints(ca=True, path_length=None))
    )
    server_file.write_bytes(
        make(
            x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")]),
            key.public_key(),
            x509.SubjectAlternativeName([x509.DNSName("localhost")]),
        )
        + key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return ca_file, server_file


def test_only_the_named_ca_is_trusted(tmp_path: Path) -> None:
    """Without ``--ca-file``, or with another CA, the browser refuses the address."""
    ca_file, server_file = _certificate(tmp_path)
    other = tmp_path / "other"
    other.mkdir()
    other_ca, _ = _certificate(other)
    both = tmp_path / "both.pem"
    both.write_bytes(other_ca.read_bytes() + ca_file.read_bytes())
    program = f"""
import http.server, ssl
server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), http.server.BaseHTTPRequestHandler)
context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
context.load_cert_chain({str(server_file)!r})
server.socket = context.wrap_socket(server.socket, server_side=True)
print(server.server_port, flush=True)
server.serve_forever()
"""
    with subprocess.Popen(
        [sys.executable, "-c", program], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
    ) as server:
        try:
            assert server.stdout is not None
            address = f"https://localhost:{int(server.stdout.readline())}/"
            for trusted, file in ((True, ca_file), (True, both), (False, other_ca), (False, None)):
                with smoke.open_browser(file) as chromium:
                    page = chromium.new_page()
                    if trusted:
                        # The server knows no GET: any answer shows that TLS is up.
                        answer = page.goto(address)
                        assert answer is not None and answer.status == 501
                    else:
                        with pytest.raises(smoke.BrowserError, match="ERR_CERT_AUTHORITY_INVALID"):
                            page.goto(address)
        finally:
            server.kill()


@pytest.mark.parametrize("content", [None, "", "-----BEGIN CERTIFICATE-----\nno\n"])
def test_a_ca_file_without_a_certificate_is_refused(tmp_path: Path, content: str | None) -> None:
    file = tmp_path / "ca.pem"
    if content is not None:
        file.write_text(content)
    with pytest.raises(smoke.SettingError, match="--ca-file"), smoke.open_browser(file):
        pass


def test_a_ca_file_with_a_broken_certificate_is_refused(tmp_path: Path) -> None:
    file = tmp_path / "ca.pem"
    file.write_text("-----BEGIN CERTIFICATE-----\nbm8=\n-----END CERTIFICATE-----\n")
    with pytest.raises(smoke.SettingError, match="certutil"), smoke.open_browser(file):
        pass
