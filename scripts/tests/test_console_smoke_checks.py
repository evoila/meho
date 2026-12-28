# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The Web Console checks of ``install-verify.sh`` and ``pr-smoke.sh``.

Each test runs a whole script against a small web server on 127.0.0.1 that
answers like MEHO. The real curl runs, so redirects, status codes and
content types are the ones curl reads. A stand-in ``curl`` in front of it
only sends the script's address to the test server and drops the wait
between retries; ``kubectl`` and ``sleep`` are stand-ins that do nothing.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import unittest
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlencode, urlsplit

ROOT = Path(__file__).resolve().parents[2]
INSTALL_VERIFY = ROOT / "scripts/acceptance/install-verify.sh"
PR_SMOKE = ROOT / "scripts/ci/pr-smoke.sh"
HOST = "meho.example.test"
GIT_SHA = "abcdef123456"

LOGIN = "/ui/auth/login"
TAILWIND = "/ui/static/dist/tailwind.css"
HTMX = "/ui/static/src/vendor/htmx.min.js"

#: One answer: status, headers, body.
Answer = tuple[int, dict[str, str], bytes]

LOGIN_SERVER = "https://login.example.test/realms/meho/protocol/openid-connect/auth"
STATE = "made-up-state-value"
LOGIN_QUERY = {
    "response_type": "code",
    "client_id": "meho-web",
    "redirect_uri": f"https://{HOST}/ui/auth/callback",
    "scope": "openid profile email",
    "state": STATE,
    "code_challenge": "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM",
    "code_challenge_method": "S256",
}


def redirect(location: str) -> Answer:
    return 302, {"Location": location}, b""


def login_redirect(server: str = LOGIN_SERVER, **changes: str | None) -> Answer:
    """A login redirect; a change to ``None`` leaves that parameter out."""
    query = {k: v for k, v in {**LOGIN_QUERY, **changes}.items() if v is not None}
    return redirect(f"{server}?{urlencode(query)}")


def healthy(path: str) -> Answer:
    """What a working install answers on *path*."""
    if path == "/version":
        body = json.dumps({"git_sha": GIT_SHA, "chart_version": "0.53.0"}).encode()
        return 200, {"Content-Type": "application/json"}, body
    if path == "/healthz":
        return 200, {"Content-Type": "application/json"}, b"{}"
    if path == "/api/v1/health":
        return 401, {"X-Request-ID": "r-1"}, b""
    if path == "/ui/":
        return redirect(f"{LOGIN}?return_to=%2Fui%2F")
    if path == LOGIN:
        return login_redirect()
    if path.startswith("/ui/static/") and path.endswith(".css"):
        return 200, {"Content-Type": "text/css; charset=utf-8"}, b"a{}"
    if path.startswith("/ui/static/") and path.endswith(".js"):
        return 200, {"Content-Type": "text/javascript; charset=utf-8"}, b"1;"
    return 404, {}, b""


@contextmanager
def web_server(changes: dict[str, Answer]) -> Iterator[int]:
    """Serve :func:`healthy` with *changes* on top; gives the port."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            path = urlsplit(self.path).path
            status, headers, body = changes.get(path) or healthy(path)
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
    thread.start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


_CURL = """#!/usr/bin/env bash
# Send the script's address to the test server and turn it back in the output.
args=()
for arg in "$@"; do
  case "$arg" in
    "$FAKE_BASE"/*) arg="http://127.0.0.1:$FAKE_PORT${arg#"$FAKE_BASE"}" ;;
  esac
  args+=("$arg")
done
out="$("$REAL_CURL" "${args[@]}" --retry 0; printf 'rc%s' "$?")"
rc="${out##*rc}"
out="${out%rc*}"
printf '%s' "${out//"http://127.0.0.1:$FAKE_PORT"/$FAKE_BASE}"
exit "$rc"
"""


def run_script(
    script: Path, changes: dict[str, Answer] | None = None, *extra: str
) -> subprocess.CompletedProcess[str]:
    real_curl = shutil.which("curl")
    assert real_curl, "these tests need curl"
    if script == PR_SMOKE:
        base, args = "http://127.0.0.1:8000", ["meho-ci-1"]
    else:
        base = f"https://{HOST}"
        args = ["--host", HOST, "--expected-git-sha", GIT_SHA, "--skip-cluster-checks"]
    with tempfile.TemporaryDirectory() as tmp, web_server(changes or {}) as port:
        for name, body in {
            "curl": _CURL,
            "kubectl": "#!/bin/sh\nexit 0\n",
            "sleep": "#!/bin/sh\nexit 0\n",
        }.items():
            exe = Path(tmp) / name
            exe.write_text(body, encoding="utf-8")
            exe.chmod(0o755)
        env = {
            **os.environ,
            "PATH": f"{tmp}:{os.environ['PATH']}",
            "REAL_CURL": real_curl,
            "FAKE_BASE": base,
            "FAKE_PORT": str(port),
            "NO_PROXY": "127.0.0.1",
        }
        env.pop("MEHO_ACCESS_TOKEN", None)
        env.pop("INSTALL_START_TS", None)
        return subprocess.run(
            ["bash", str(script), *args, *extra],
            capture_output=True,
            text=True,
            env=env,
            check=False,
            timeout=60,
        )


class ConsoleSmokeChecksTests(unittest.TestCase):
    def assert_fails(self, changes: dict[str, Answer], *messages: str) -> None:
        """Both scripts exit 1 and say each of *messages*."""
        for script in (INSTALL_VERIFY, PR_SMOKE):
            with self.subTest(script=script.name):
                res = run_script(script, changes)
                output = res.stdout + res.stderr
                self.assertEqual(res.returncode, 1, output)
                for message in messages:
                    self.assertIn(message, output)
                self.assertNotIn("MEHO is up", output)
                self.assertNotIn("PR smoke passed", output)
                # The one-time state and the login server stay out of the log.
                self.assertNotIn(STATE, output)
                self.assertNotIn("login.example.test", output)

    def test_both_scripts_check_the_same_files(self) -> None:
        lists = [
            re.findall(r"^ +(/ui/static/\S+)$", script.read_text("utf-8"), re.MULTILINE)
            for script in (INSTALL_VERIFY, PR_SMOKE)
        ]
        self.assertEqual(len(lists[0]), 6)
        self.assertEqual(lists[0], lists[1])

    def test_a_working_console_passes(self) -> None:
        res = run_script(INSTALL_VERIFY)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("/ui/ redirects to /ui/auth/login", res.stdout)
        self.assertIn("/ui/auth/login redirects to the login server with PKCE", res.stdout)
        self.assertIn("all 6 console CSS and JS files are served", res.stdout)
        res = run_script(PR_SMOKE)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("PR smoke passed", res.stdout)

    def test_a_login_server_on_the_same_host_passes(self) -> None:
        """The built-in Keycloak answers under ``/auth/`` of the MEHO address."""
        for script, base in (
            (INSTALL_VERIFY, f"https://{HOST}"),
            (PR_SMOKE, "http://127.0.0.1:8000"),
        ):
            with self.subTest(script=script.name):
                answer = login_redirect(f"{base}/auth/realms/meho/protocol/openid-connect/auth")
                res = run_script(script, {LOGIN: answer})
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

    def test_a_login_error_fails(self) -> None:
        for status in (500, 502, 503, 404):
            with self.subTest(status=status):
                self.assert_fails({LOGIN: (status, {}, b"")}, LOGIN, "expected 302", str(status))

    def test_a_login_page_instead_of_a_redirect_fails(self) -> None:
        self.assert_fails(
            {LOGIN: (200, {"Content-Type": "text/html"}, b"<html></html>")}, LOGIN, "200"
        )

    def test_a_redirect_that_is_not_to_a_login_server_fails(self) -> None:
        message = "it does not redirect to a login server"
        for name, answer in {
            "no Location": (302, {}, b""),
            "empty Location": redirect(""),
            "back to the console": redirect("/ui/?" + urlencode(LOGIN_QUERY)),
        }.items():
            with self.subTest(name):
                self.assert_fails({LOGIN: answer}, message)

    def test_a_login_redirect_without_a_needed_parameter_fails(self) -> None:
        for name in (
            "client_id",
            "redirect_uri",
            "state",
            "response_type",
            "code_challenge",
            "code_challenge_method",
        ):
            with self.subTest(name):
                self.assert_fails({LOGIN: login_redirect(**{name: None})}, name)

    def test_a_wrong_parameter_value_fails(self) -> None:
        for name, value in {
            "client_id": "",
            "state": "",
            "response_type": "token",
            "code_challenge": "too-short",
            "code_challenge_method": "plain",
        }.items():
            with self.subTest(name):
                self.assert_fails({LOGIN: login_redirect(**{name: value})}, name)

    def test_parameters_after_a_hash_sign_do_not_count(self) -> None:
        self.assert_fails(
            {LOGIN: redirect(f"{LOGIN_SERVER}#x?{urlencode(LOGIN_QUERY)}")}, "client_id"
        )

    def test_a_console_page_that_does_not_go_to_the_login_fails(self) -> None:
        for name, answer in {
            "open without a session": (200, {"Content-Type": "text/html"}, b"<html></html>"),
            "server error": (500, {}, b""),
            "another page": redirect("/ui/auth/login-help"),
            "another host": redirect(f"https://other.example.test{LOGIN}"),
        }.items():
            with self.subTest(name):
                self.assert_fails({"/ui/": answer}, "/ui/", "expected 302 to /ui/auth/login")

    def test_a_missing_asset_fails(self) -> None:
        for asset in (TAILWIND, HTMX):
            with self.subTest(asset):
                self.assert_fails({asset: (404, {}, b"")}, asset, "expected 200, got '404'")

    def test_an_asset_with_the_wrong_content_fails(self) -> None:
        self.assert_fails({TAILWIND: (200, {"Content-Type": "text/css"}, b"")}, "is empty")
        page: Answer = (200, {"Content-Type": "text/html"}, b"<html></html>")
        self.assert_fails({TAILWIND: page}, TAILWIND, "expected a css file")
        self.assert_fails({HTMX: page}, HTMX, "expected a javascript file")
        self.assert_fails({HTMX: (200, {}, b"1;")}, HTMX, "expected a javascript file")

    def test_install_verify_names_every_broken_asset(self) -> None:
        missing: Answer = (404, {}, b"")
        res = run_script(INSTALL_VERIFY, {TAILWIND: missing, HTMX: missing})
        self.assertIn(TAILWIND, res.stderr)
        self.assertIn(HTMX, res.stderr)
        self.assertIn("2 failed", res.stdout)

    def test_install_verify_can_skip_the_console_checks(self) -> None:
        """An install may leave the console off; then the login answers 503."""
        off: dict[str, Answer] = {LOGIN: (503, {}, b"")}
        res = run_script(INSTALL_VERIFY, off, "--skip-console-checks")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("Web Console checks skipped", res.stdout)
        res = run_script(INSTALL_VERIFY, off)
        self.assertEqual(res.returncode, 1)
        self.assertIn("--skip-console-checks", res.stderr)


if __name__ == "__main__":
    unittest.main()
