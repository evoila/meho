# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The security baseline of the console, measured in a real browser.

One person signs in to the production app (:data:`meho_backplane.main.app`, with
all of its middleware) in Chromium. Three things are measured: the settings of
every cookie, the answer to a form without a CSRF token, and the security
headers. The result is a list with one PASS or FAIL line for each check.

The list on file is ``docs/codebase/ui-security-baseline.md``. The test fails
when the measured list is another one, so a change of the console that changes a
line is seen. To write the new list, run
``MEHO_UPDATE_SECURITY_BASELINE=1 ./scripts/browser-tests.sh -k security_baseline``.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterator
from pathlib import Path

import httpx
import httpx2
import pytest
import respx
from cryptography.fernet import Fernet
from playwright.sync_api import BrowserContext, Page, Response, Route, sync_playwright
from starlette.requests import Request
from starlette.responses import RedirectResponse
from starlette.types import Receive, Scope, Send

from meho_backplane.auth.jwt import clear_jwks_cache
from meho_backplane.main import app
from meho_backplane.settings import get_settings
from meho_backplane.ui.auth import SESSION_COOKIE_NAME
from meho_backplane.ui.auth import flow as oauth_flow
from meho_backplane.ui.auth.flow import clear_discovery_cache, reset_verifier_store_for_testing
from meho_backplane.ui.auth.routes import LOGIN_BINDING_COOKIE_PREFIX
from meho_backplane.ui.auth.session_store import reset_fernet_cache_for_testing
from meho_backplane.ui.csrf import CSRF_COOKIE_NAME, CSRF_FORM_FIELD
from tests._oidc_jwt_helpers import AUDIENCE, ISSUER, make_rsa_keypair, mint_token, public_jwks
from tests.browser._console import serve_console

REPORT = Path(__file__).parents[3] / "docs" / "codebase" / "ui-security-baseline.md"
_UPDATE_ENV = "MEHO_UPDATE_SECURITY_BASELINE"

_PAGE = "/ui/blocked-people"
_SCRIPT = "/ui/static/src/app/csrf-token.js"
_AUTHORIZE_PATH = "/made-up-login-server/auth"
_TOKEN = f"{ISSUER}/protocol/openid-connect/token"
_CERTS = f"{ISSUER}/protocol/openid-connect/certs"

_HEAD = """# Security baseline of the console

<!-- Made by backend/tests/browser/security_baseline.py. Do not edit by hand. -->

One person signs in to the console in a real browser. Each line below is one
check of what the browser got. The check only measures; it changes nothing.

Run it with `./scripts/browser-tests.sh -k security_baseline`. It fails when a
line changes. `MEHO_UPDATE_SECURITY_BASELINE=1` in front of the command writes
the new list to this file.

"""


async def _site(scope: Scope, receive: Receive, send: Send) -> None:
    """The production app, and a login server that sends the person straight back."""
    if scope["type"] == "http" and scope["path"] == _AUTHORIZE_PATH:
        asked = Request(scope).query_params
        back = f"{asked['redirect_uri']}?code=made-up-code&state={asked['state']}"
        await RedirectResponse(back, status_code=302)(scope, receive, send)
        return
    await app(scope, receive, send)


@pytest.fixture
def base_url(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """The production app on this computer, with a made-up login server."""
    key = make_rsa_keypair("browser-baseline")
    for name, value in {
        "KEYCLOAK_ISSUER_URL": ISSUER,
        "KEYCLOAK_AUDIENCE": AUDIENCE,
        "VAULT_ADDR": "https://vault.test",
        "UI_SESSION_ENCRYPTION_KEY": Fernet.generate_key().decode(),
        "UI_KEYCLOAK_CLIENT_ID": "meho-web",
        "UI_KEYCLOAK_CLIENT_SECRET": "test-client-secret",
    }.items():
        monkeypatch.setenv(name, value)

    def reset() -> None:
        get_settings.cache_clear()
        reset_fernet_cache_for_testing()
        reset_verifier_store_for_testing()
        clear_discovery_cache()
        clear_jwks_cache()

    async def give_tokens(request: httpx2.Request) -> httpx2.Response:
        assert str(request.url) == _TOKEN
        return httpx2.Response(
            200,
            json={
                "access_token": mint_token(key, sub="test-person", tenant_role="tenant_admin"),
                "refresh_token": "made-up-refresh-token",
                "expires_in": 3600,
                "token_type": "Bearer",
            },
        )

    class _Client(oauth_flow.AsyncOAuth2Client):  # type: ignore[misc]
        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, **kwargs, transport=httpx2.MockTransport(give_tokens))

    monkeypatch.setattr(oauth_flow, "AsyncOAuth2Client", _Client)
    reset()
    with respx.mock(assert_all_called=False) as router, serve_console(_site) as url:
        monkeypatch.setenv("BACKPLANE_URL", url)
        get_settings.cache_clear()
        router.get(f"{ISSUER}/.well-known/openid-configuration").mock(
            return_value=httpx.Response(
                200,
                json={
                    "issuer": ISSUER,
                    "authorization_endpoint": url + _AUTHORIZE_PATH,
                    "token_endpoint": _TOKEN,
                    "jwks_uri": _CERTS,
                },
            )
        )
        router.get(_CERTS).mock(return_value=httpx.Response(200, json=public_jwks(key)))
        yield url
    reset()


@pytest.fixture
def context(base_url: str) -> Iterator[BrowserContext]:
    """A browser that reaches the console only."""

    def nowhere_else(route: Route) -> None:
        if route.request.url.startswith(base_url + "/"):
            route.continue_()
        else:
            route.abort()

    with sync_playwright() as playwright:
        chromium = playwright.chromium.launch()
        opened = chromium.new_context(service_workers="block")
        opened.route("**/*", nowhere_else)
        try:
            yield opened
        finally:
            chromium.close()


def _line(passed: bool, check: str, found: str) -> str:
    return f"| {'PASS' if passed else 'FAIL'} | {check} | {found} |"


def _cookie_lines(set_cookies: list[str]) -> list[str]:
    """One line for each cookie, from the ``Set-Cookie`` lines the browser got.

    A cookie that is set again with other settings gets a line for each, so a
    good one never hides a bad one.
    """
    lines: set[tuple[str, str]] = set()
    for header in set_cookies:
        pair, *attributes = [part.strip() for part in header.split(";")]
        name, _, value = pair.partition("=")
        if value.strip('"') == "":  # the cookie is taken away, not set
            continue
        if name.startswith(LOGIN_BINDING_COOKIE_PREFIX):
            name = f"{LOGIN_BINDING_COOKIE_PREFIX}<sign-in id>"
        settings = {
            key.lower(): val for key, _, val in (part.partition("=") for part in attributes)
        }
        same_site = settings.get("samesite", "").capitalize() or "not set"
        http_only = "httponly" in settings
        by_design = name == CSRF_COOKIE_NAME and not http_only
        # A cookie with a domain also goes to every host below that domain.
        passed = (
            "secure" in settings
            and same_site in ("Strict", "Lax")
            and (http_only or by_design)
            and "domain" not in settings
        )
        note = " (a script of the page must read it)" if by_design else ""
        domain = f", domain: `{settings['domain']}`" if "domain" in settings else ""
        line = _line(
            passed,
            f"Cookie `{name}`",
            f"Secure: {'yes' if 'secure' in settings else 'no'}, "
            f"HttpOnly: {'yes' if http_only else 'no'}{note}, SameSite: {same_site}, "
            f"path: `{settings.get('path', 'not set')}`{domain}",
        )
        lines.add((name, line))
    return [line for _, line in sorted(lines)]


def _post_form(page: Page, fields: dict[str, str]) -> Response:
    """Send a real form with *fields* from the open console page."""
    with page.expect_navigation() as sent:
        page.evaluate(
            """([action, fields]) => {
              const form = document.createElement("form");
              form.method = "post";
              form.action = action;
              for (const [name, value] of Object.entries(fields)) {
                const input = document.createElement("input");
                input.name = name;
                input.value = value;
                form.append(input);
              }
              document.body.append(form);
              form.submit();
            }""",
            [_PAGE, fields],
        )
    assert sent.value is not None
    return sent.value


def _form_line(what: str, status: int, reason: str | None, *, refuse: bool) -> str:
    """The line of one form. *refuse*: the CSRF check must refuse it.

    A form that must get past the check fails here on any refusal and on a
    server error: such an answer does not show that the check let it through.
    """
    if refuse:
        passed = status == 403 and reason is not None
    else:
        passed = status not in (401, 403) and status < 500 and reason is None
    return _line(passed, what, f"HTTP {status}, reason {f'`{reason}`' if reason else 'not sent'}")


def _form_lines(page: Page, csrf_token: str) -> list[str]:
    lines = []
    for what, fields, refuse in (
        ("A form without a CSRF token is refused", {}, True),
        ("A form with a wrong CSRF token is refused", {CSRF_FORM_FIELD: "made-up"}, True),
        (
            "A form with the right CSRF token gets past this check",
            {CSRF_FORM_FIELD: csrf_token},
            False,
        ),
    ):
        page.goto(page.url.split("/ui/")[0] + _PAGE)
        answer = _post_form(page, fields)
        reason = answer.headers.get("x-csrf-rejection-reason")
        lines.append(_form_line(what, answer.status, reason, refuse=refuse))
    return lines


def _header_lines(answers: dict[str, dict[str, str]]) -> list[str]:
    lines = []
    for place, headers in answers.items():
        policy = headers.get("content-security-policy", "")
        frames = re.search(r"(?:^|;)\s*frame-ancestors\s+([^;]+)", policy, re.IGNORECASE)
        old = headers.get("x-frame-options")
        lines.append(
            _line(
                frames is not None and frames[1].strip() == "'none'" and old == "DENY",
                f"Framing, {place}",
                f"`frame-ancestors`: {f'`{frames[1].strip()}`' if frames else 'not sent'}, "
                f"`X-Frame-Options`: {f'`{old}`' if old else 'not sent'}",
            )
        )
        for title, name, good in (
            ("Content-type guessing", "x-content-type-options", {"nosniff"}),
            (
                "Referrer policy",
                "referrer-policy",
                {"no-referrer", "same-origin", "strict-origin", "strict-origin-when-cross-origin"},
            ),
        ):
            value = headers.get(name)
            shown = "-".join(word.capitalize() for word in name.split("-"))
            lines.append(
                _line(
                    value in good,
                    f"{title}, {place}",
                    f"`{shown}`: {f'`{value}`' if value else 'not sent'}",
                )
            )
    return lines


def _measure(context: BrowserContext, base_url: str) -> str:
    """Sign in, measure, and return the text of the report."""
    set_cookies: list[str] = []
    page = context.new_page()

    def keep_cookies(response: Response) -> None:
        if response.url.startswith(base_url + "/"):
            set_cookies.extend(
                entry["value"]
                for entry in response.headers_array()
                if entry["name"].lower() == "set-cookie"
            )

    answered: list[Response] = []
    page.on("response", answered.append)
    page.goto(f"{base_url}/ui/auth/login?return_to={_PAGE}")
    page.wait_for_url(f"{base_url}{_PAGE}")
    opened = page.goto(base_url + _PAGE)
    assert opened is not None and opened.status == 200
    for response in answered:
        keep_cookies(response)
    kept = {cookie["name"]: cookie for cookie in context.cookies(base_url + _PAGE)}
    assert {SESSION_COOKIE_NAME, CSRF_COOKIE_NAME} <= set(kept), "the person is not signed in"

    script = context.request.get(base_url + _SCRIPT)
    assert script.status == 200
    sign_in = context.request.get(base_url + "/ui/auth/login", max_redirects=0)
    assert sign_in.status == 302
    answers = {
        "a page": opened.headers,
        "the sign-in answer": sign_in.headers,
        "a script file": script.headers,
    }
    rows = [
        *_cookie_lines(set_cookies),
        *_form_lines(page, kept[CSRF_COOKIE_NAME]["value"]),
        *_header_lines(answers),
    ]
    return (
        _HEAD
        + "\n".join(["| Result | Check | What the browser got |", "|---|---|---|", *rows])
        + "\n"
    )


def test_security_baseline_is_the_one_on_file(context: BrowserContext, base_url: str) -> None:
    measured = _measure(context, base_url)
    if os.environ.get(_UPDATE_ENV) == "1":
        REPORT.write_text(measured, encoding="utf-8")
    assert measured == REPORT.read_text(encoding="utf-8")


def test_a_bad_cookie_or_header_is_a_fail() -> None:
    """The check can fail: each missing setting gives a FAIL line."""
    good = "a=1; Secure; HttpOnly; SameSite=Strict; Path=/"
    assert _cookie_lines([good])[0].startswith("| PASS")
    for bad in (
        "a=1; HttpOnly; SameSite=Strict; Path=/",
        "a=1; Secure; SameSite=Strict; Path=/",
        "a=1; Secure; HttpOnly; Path=/",
        "a=1; Secure; HttpOnly; SameSite=None; Path=/",
        "a=1; Secure; HttpOnly; SameSite=Strict; Path=/; Domain=example.com",
        f"{CSRF_COOKIE_NAME}=1; SameSite=Strict; Path=/ui",
        f"{CSRF_COOKIE_NAME}=1; Secure; SameSite=Strict; Path=/ui; Domain=example.com",
    ):
        assert _cookie_lines([bad])[0].startswith("| FAIL"), bad
    assert _cookie_lines(['a=""; Max-Age=0']) == []
    assert "domain: `example.com`" in _cookie_lines([f"{good}; Domain=example.com"])[0]

    good_headers = {
        "content-security-policy": "default-src 'self'; frame-ancestors 'none'",
        "x-frame-options": "DENY",
        "x-content-type-options": "nosniff",
        "referrer-policy": "same-origin",
    }
    assert [line[:6] for line in _header_lines({"a page": good_headers})] == ["| PASS"] * 3
    assert [line[:6] for line in _header_lines({"a page": {}})] == ["| FAIL"] * 3
    for place, name, value in (
        (0, "content-security-policy", "frame-ancestors *"),
        (0, "content-security-policy", "x-frame-ancestors 'none'"),
        (0, "x-frame-options", "SAMEORIGIN"),
        (1, "x-content-type-options", "sniff"),
        (2, "referrer-policy", "unsafe-url"),
    ):
        lines = _header_lines({"a page": good_headers | {name: value}})
        assert lines[place].startswith("| FAIL"), (name, value)


def test_a_good_cookie_does_not_hide_a_bad_one_of_the_same_name() -> None:
    good = f"{CSRF_COOKIE_NAME}=1; Secure; SameSite=Strict; Path=/ui"
    bad = f"{CSRF_COOKIE_NAME}=2; SameSite=Strict; Path=/ui"
    for order in ([bad, good], [good, bad]):
        assert sorted(line[:6] for line in _cookie_lines(order)) == ["| FAIL", "| PASS"]
    assert len(_cookie_lines([good, good])) == 1


@pytest.mark.parametrize(
    ("status", "reason", "refuse", "result"),
    [
        (403, "missing_token", True, "PASS"),
        (403, None, True, "FAIL"),
        (200, None, True, "FAIL"),
        (500, None, True, "FAIL"),
        (200, None, False, "PASS"),
        (422, None, False, "PASS"),
        (403, "value_mismatch", False, "FAIL"),
        (403, None, False, "FAIL"),
        (401, None, False, "FAIL"),
        (500, None, False, "FAIL"),
        (503, None, False, "FAIL"),
    ],
)
def test_only_the_wanted_answer_to_a_form_is_a_pass(
    status: int, reason: str | None, refuse: bool, result: str
) -> None:
    line = _form_line("A form", status, reason, refuse=refuse)
    assert line.startswith(f"| {result} | A form | HTTP {status}, ")
