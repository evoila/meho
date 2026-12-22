# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Test the step that hides the image proxy's name in CI test reports.

All values are made up: a host under ``example.test`` and addresses from the
ranges kept for documentation. No name is looked up on a real network.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import os
import socket
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
_SPEC = importlib.util.spec_from_file_location(
    "hide_proxy_name", ROOT / "scripts/ci/hide_proxy_name.py"
)
assert _SPEC and _SPEC.loader
hide_proxy_name = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(hide_proxy_name)

HOST = "mirror-one.example.test"
PROJECT = "cache-project-one"
PROXY = f"{HOST}:5443/{PROJECT}"
ADDRESSES = ("192.0.2.17", "2001:db8::17")


def _answer(*addresses: str):
    def getaddrinfo(host: str, port: object) -> list[tuple]:
        if host != HOST:
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, 0)) for a in addresses]

    return getaddrinfo


class HideProxyNameTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.report = Path(tmp.name) / "report.xml"

    def run_step(self, proxy: str) -> tuple[int, str]:
        out = io.StringIO()
        with (
            mock.patch.dict(os.environ, {"CI_IMAGE_PROXY": proxy}),
            mock.patch.object(hide_proxy_name.socket, "getaddrinfo", _answer(*ADDRESSES)),
            contextlib.redirect_stdout(out),
        ):
            code = hide_proxy_name.main(
                [str(self.report), str(self.report.with_name("missing.xml"))]
            )
        return code, out.getvalue()

    def test_every_form_of_the_name_is_hidden(self) -> None:
        lines = [
            f"pull {PROXY}/library/alpine:3.20 failed",
            f"lookup {HOST.upper()}: no such host",
            f"Get https://{HOST}.:5443/v2/: EOF",
            f"dial tcp {ADDRESSES[0]}:5443: connect: connection refused",
            f"dial tcp [{ADDRESSES[1]}]:5443: i/o timeout",
            f"image={PROXY.replace('/', '%2f').replace(':', '%3a')}",
            f"image={PROXY.replace('/', '%2F').upper()}",
            f"project {PROJECT} not found",
            f"project {PROJECT.upper()} not found",
        ]
        self.report.write_text("\n".join(lines))

        code, printed = self.run_step(PROXY)

        self.assertEqual(code, 0)
        text = self.report.read_text()
        for form in (HOST, PROJECT, *ADDRESSES):
            self.assertNotIn(form.lower(), text.lower())
            self.assertNotIn(form.lower(), printed.lower())
        self.assertEqual(text.count("PROXY"), len(lines))
        self.assertIn("pull PROXY/library/alpine:3.20 failed", text)
        self.assertIn("connection refused", text)
        self.assertEqual(printed, "Checked 2 report path(s); changed 1 file(s).\n")

    def test_a_short_project_name_alone_is_not_replaced(self) -> None:
        self.report.write_text(f"pulled {HOST}/library/alpine\npulled library/alpine\n")

        code, _ = self.run_step(f"{HOST}/library")

        self.assertEqual(code, 0)
        self.assertEqual(self.report.read_text(), "pulled PROXY/alpine\npulled library/alpine\n")

    def test_the_value_is_read_as_text_not_as_a_pattern(self) -> None:
        # The dots of the host must not match any character.
        other = HOST.replace(".", "x")
        self.report.write_text(f"{other}\n")

        self.run_step(PROXY)

        self.assertEqual(self.report.read_text(), f"{other}\n")

    def test_a_host_that_does_not_resolve_stops_the_upload(self) -> None:
        self.report.write_text(f"pull {PROXY}/alpine failed\n")

        code, printed = self.run_step(f"other.example.test/{PROJECT}")

        self.assertEqual(code, 1)
        self.assertEqual(self.report.read_text(), f"pull {PROXY}/alpine failed\n")
        self.assertIn("must not be uploaded", printed)
        self.assertNotIn("example.test", printed)
        self.assertNotIn(PROJECT, printed)

    def test_a_value_without_a_host_stops_the_upload(self) -> None:
        for proxy in (f":5443/{PROJECT}", f"/{PROJECT}", "."):
            with self.subTest(proxy=proxy):
                self.report.write_text(f"pull {PROXY}/alpine\n")
                code, printed = self.run_step(proxy)
                self.assertEqual(code, 1)
                self.assertEqual(self.report.read_text(), f"pull {PROXY}/alpine\n")
                self.assertNotIn(PROJECT, printed)

    def test_a_value_with_a_trailing_dot_on_the_host_is_hidden(self) -> None:
        self.report.write_text(f"lookup {HOST}: no such host; dial tcp {ADDRESSES[0]}:5443\n")

        code, _ = self.run_step(f"{HOST}.:5443/{PROJECT}")

        self.assertEqual(code, 0)
        self.assertEqual(self.report.read_text(), "lookup PROXY: no such host; dial tcp PROXY:5443\n")

    def test_an_empty_value_changes_nothing(self) -> None:
        for proxy in ("", "  "):
            with self.subTest(proxy=proxy):
                self.report.write_text(f"pull {PROXY}/alpine\n")
                code, _ = self.run_step(proxy)
                self.assertEqual(code, 0)
                self.assertEqual(self.report.read_text(), f"pull {PROXY}/alpine\n")

    def test_the_zone_of_an_address_is_left_out(self) -> None:
        answer = [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("fe80::17%eth0", 0, 0, 2))]
        with mock.patch.object(hide_proxy_name.socket, "getaddrinfo", return_value=answer):
            self.assertEqual(hide_proxy_name.addresses_of(HOST), {"fe80::17"})


if __name__ == "__main__":
    unittest.main()
