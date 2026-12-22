#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group
"""Tests of the DNS check of install.sh for the machine's own host name.

From systemd 256 on, resolvectl finds nothing for that name, so install.sh
asks the DNS servers of the machine itself. The tests use the fake DNS
servers of dns_server.py on 127.0.0.1. test_checks.py has the tests of the
other names and of every other check.
"""

from __future__ import annotations

import os
import shutil
import struct
import subprocess
import unittest

from dns_server import (
    HEADER_BYTES,
    NOERROR,
    NXDOMAIN,
    QUESTION_NAME,
    REFUSED,
    SERVFAIL,
    TYPE_CNAME,
    FakeDnsServer,
    a_record,
    answers,
    error,
    name_bytes,
    record,
    reply_to,
    silent,
    start_dns_servers,
)
from harness import LINUX_SERVER, InstallTestCase
from update_harness import NEW_VERSION, UpdateTestCase


class OwnHostNameTests(InstallTestCase):
    """The console name is the machine's own host name, and resolvectl finds
    nothing for it, as with systemd 256 and newer."""

    NOT_IN_DNS = "meho.example.com does not resolve through DNS."

    def setUp(self) -> None:
        super().setUp()
        self.machine.answer("resolvectl_out", "")
        self.machine.answer("resolvectl_rc", "1")

    def use(self, *servers: FakeDnsServer) -> None:
        self.machine.use_dns_servers(servers[0].port, *(server.address for server in servers))

    def test_the_dns_server_of_the_machine_has_the_record(self) -> None:
        (server,) = start_dns_servers(self, answers("10.0.0.5"))
        self.use(server)

        result = self.machine.run()

        self.assert_succeeds(result)
        self.assertIn("[ok]   meho.example.com resolves through DNS to 10.0.0.5\n", result.stdout)
        self.assertIn("[ok]   10.0.0.5 is an address of this machine", result.stdout)
        (query,) = server.queries
        # Recursion desired, one question: the name, type A, class IN.
        self.assertEqual(
            struct.pack(">HHHHH", 0x0100, 1, 0, 0, 0)
            + name_bytes("meho.example.com")
            + struct.pack(">HH", 1, 1),
            query[2:],
        )

    def test_a_label_with_10_letters_stays_in_one_packet(self) -> None:
        # Its length is byte 10, a line feed. bash writes after each of them.
        name = "meho-linux.example-01.example.com"
        self.machine.answer("hostname_fqdn", name)
        (server,) = start_dns_servers(self, answers("10.0.0.5"))
        self.use(server)

        self.assert_succeeds(self.machine.run())

        (query,) = server.queries
        self.assertEqual(name_bytes(name), query[HEADER_BYTES:-4])

    def test_the_host_name_counts_in_any_case_and_with_a_final_dot(self) -> None:
        self.machine.answer("hostname", "MEHO.Example.com.")
        self.machine.answer("hostname_fqdn", "localhost")
        (server,) = start_dns_servers(self, answers("10.0.0.5"))
        self.use(server)

        self.assert_succeeds(self.machine.run("--hostname", "meho.example.com"))

        self.assertEqual(1, len(server.queries))

    def test_an_address_after_an_alias_and_every_address_count(self) -> None:
        def reply(query: bytes) -> bytes:
            # The alias target is "lb" and a pointer to "example.com" in the
            # question. The two addresses belong to a pointer to that target.
            target = HEADER_BYTES + len(name_bytes("meho.example.com")) + 4 + 12
            example_com = HEADER_BYTES + len(b"\x04meho")
            owner = struct.pack(">H", 0xC000 | target)
            return reply_to(
                query,
                record(QUESTION_NAME, TYPE_CNAME, b"\x02lb" + bytes([0xC0, example_com])),
                a_record("192.0.2.50", owner),
                a_record("10.0.0.5", owner),
            )

        (server,) = start_dns_servers(self, reply)
        self.use(server)

        result = self.machine.run()

        self.assert_succeeds(result)
        self.assertIn("resolves through DNS to 10.0.0.5, 192.0.2.50\n", result.stdout)

    def test_a_server_that_says_there_is_no_record_decides(self) -> None:
        for case, reply in (
            ("the name does not exist", error(NXDOMAIN)),
            ("the name has no A record", error(NOERROR)),
        ):
            with self.subTest(case=case):
                first, second = start_dns_servers(self, reply, answers("10.0.0.5"))
                self.use(first, second)

                self.assert_fails_once(
                    self.machine.run(),
                    self.NOT_IN_DNS,
                    "create a DNS A record for meho.example.com",
                )

                self.assertEqual((1, 0), (len(first.queries), len(second.queries)))
                self.assertEqual([], self.written_files())

    def test_the_first_server_that_answers_decides(self) -> None:
        servers = start_dns_servers(
            self,
            error(SERVFAIL),
            error(REFUSED),
            lambda query: reply_to(b"\xff\xff" + query[2:], a_record("192.0.2.50")),
            answers("10.0.0.5"),
            answers("192.0.2.60"),
        )
        self.use(*servers)

        result = self.machine.run()

        self.assert_succeeds(result)
        self.assertIn("resolves through DNS to 10.0.0.5\n", result.stdout)
        self.assertEqual([1, 1, 1, 1, 0], [len(server.queries) for server in servers])
        ids = {server.queries[0][:2] for server in servers[:4]}
        self.assertGreater(len(ids), 1, "each query has its own random id")

    def short_timeout(self) -> None:
        """Let the first wait of the script end after 0.3 seconds, not 3. The
        next server keeps the full time, so a slow test machine is no problem."""
        real = shutil.which("timeout")
        self.machine.add_stub(
            "timeout",
            f'[ -e "$MEHO_FAKE/waited" ] && exec "{real}" "$@"\n'
            f': > "$MEHO_FAKE/waited"\nshift\nexec "{real}" 0.3 "$@"\n',
        )

    def test_no_answer_in_time_is_no_address(self) -> None:
        self.short_timeout()
        (server,) = start_dns_servers(self, silent)
        self.use(server)

        self.assert_fails_once(self.machine.run(), self.NOT_IN_DNS)

        self.assertEqual(1, len(server.queries))
        self.assertIn("timeout 3 dd ", self.machine.calls())

    def test_after_a_server_that_does_not_answer_the_next_one_is_asked(self) -> None:
        self.short_timeout()
        servers = start_dns_servers(self, silent, answers("10.0.0.5"))
        self.use(*servers)

        self.assert_succeeds(self.machine.run())

        self.assertEqual([1, 1], [len(server.queries) for server in servers])

    def test_a_server_that_cannot_be_reached_is_passed_over(self) -> None:
        (server,) = start_dns_servers(self, answers("10.0.0.5"))
        self.machine.use_dns_servers(server.port, "127.0.0.9", server.address)

        result = self.machine.run()

        self.assert_succeeds(result)
        self.assertNotIn("refused", result.stderr)

    def test_a_dns_server_with_an_ipv6_address(self) -> None:
        try:
            server = FakeDnsServer(answers("10.0.0.5"), "::1")
        except OSError as problem:
            self.skipTest(f"this machine has no IPv6 loopback address: {problem}")
        self.addCleanup(server.close)
        self.use(server)

        self.assert_succeeds(self.machine.run())

        self.assertEqual(1, len(server.queries))

    def test_a_line_without_a_plain_address_is_left_out(self) -> None:
        (server,) = start_dns_servers(self, answers("10.0.0.5"))
        # bash would look up "localhost" and ask 127.0.0.1.
        self.machine.use_dns_servers(
            server.port, "localhost", "127.0.0.1/../127.0.0.1", "127.0.0.1#53", "127.0.0.256", ""
        )

        self.assert_fails_once(self.machine.run(), self.NOT_IN_DNS)

        self.assertEqual([], server.queries)

    def test_another_name_is_asked_only_with_resolvectl(self) -> None:
        (server,) = start_dns_servers(self, answers("10.0.0.5"))
        self.use(server)

        self.assert_fails_once(
            self.machine.run("--hostname", "other.example.com"),
            "other.example.com does not resolve through DNS.",
        )

        self.assertEqual([], server.queries)

    def test_an_answer_of_resolvectl_is_enough(self) -> None:
        # Up to systemd 255 it asks the DNS servers for the own name too.
        self.machine.answer("resolvectl_out", "meho.example.com: 10.0.0.5\n")
        self.machine.answer("resolvectl_rc", "0")
        (server,) = start_dns_servers(self, answers("192.0.2.50"))
        self.use(server)

        self.assert_succeeds(self.machine.run())

        self.assertEqual([], server.queries)

    def test_without_systemd_resolved_only_getent_is_asked(self) -> None:
        self.machine.answer("active_units", "")
        self.machine.answer("getent_out", "")
        self.machine.answer("getent_rc", "2")
        (server,) = start_dns_servers(self, answers("10.0.0.5"))
        self.use(server)

        self.assert_fails_once(self.machine.run(), self.NOT_IN_DNS)

        self.assertEqual([], server.queries)


class OwnHostNameUpdateTests(UpdateTestCase):
    def test_an_update_asks_the_dns_server_too(self) -> None:
        self.machine.answer("resolvectl_out", "")
        self.machine.answer("resolvectl_rc", "1")
        (server,) = start_dns_servers(self, answers("10.0.0.5"))
        self.machine.use_dns_servers(server.port, server.address)

        result = self.machine.run("--confirm-backup")

        self.assert_succeeds(result)
        self.assertIn("[ok]   meho.example.com resolves through DNS to 10.0.0.5\n", result.stdout)
        self.assertIn(NEW_VERSION, self.host_text("/etc/meho/install.json"))
        self.assertEqual(1, len(server.queries))


class DnsFunctionTests(unittest.TestCase):
    """Functions of lib/checks.sh alone, without a run of install.sh."""

    QUERY = (
        b"\x12\x34"
        + struct.pack(">HHHHH", 0x0100, 1, 0, 0, 0)
        + name_bytes("meho.example.com")
        + struct.pack(">HH", 1, 1)
    )

    @staticmethod
    def call(
        function: str, *args: str, stdin: str = "", **variables: str
    ) -> subprocess.CompletedProcess[str]:
        """Source the libraries like install.sh, then call the function. A
        loop without an end stops the test after 10 seconds."""
        script = 'cd "$1"; for f in common net checks; do source "$f.sh"; done; shift; "$@"'
        return subprocess.run(
            [
                "bash",
                "-euo",
                "pipefail",
                "-c",
                script,
                "test",
                LINUX_SERVER / "lib",
                function,
                *args,
            ],
            input=stdin,
            capture_output=True,
            text=True,
            env={"PATH": os.defpath, "LC_ALL": "C", **variables},
            check=False,
            timeout=10,
        )

    @staticmethod
    def decimal(data: bytes) -> str:
        return " ".join(map(str, data))

    def read_reply(self, reply: bytes) -> tuple[int, str]:
        """The exit code and the output of dns_reply_addresses."""
        result = self.call(
            "dns_reply_addresses", self.decimal(self.QUERY), stdin=self.decimal(reply) + "\n"
        )
        self.assertEqual("", result.stderr)
        return result.returncode, result.stdout

    def test_what_counts_as_an_answer(self) -> None:
        good = a_record("10.0.0.5")
        upper = self.QUERY[:HEADER_BYTES] + self.QUERY[HEADER_BYTES:].upper()
        ipv6 = record(QUESTION_NAME, 28, bytes(15) + b"\x01")
        for case, reply, addresses in (
            ("one address", reply_to(self.QUERY, good), "10.0.0.5\n"),
            ("the question in upper case", reply_to(upper, good), "10.0.0.5\n"),
            (
                "a full owner name",
                reply_to(self.QUERY, a_record("10.0.0.5", name_bytes("a.b"))),
                "10.0.0.5\n",
            ),
            ("a record of another type", reply_to(self.QUERY, ipv6, good), "10.0.0.5\n"),
            (
                "a record of another class",
                reply_to(self.QUERY, record(QUESTION_NAME, 1, bytes(4), 3)),
                "",
            ),
            ("an address outside the answers", reply_to(self.QUERY, more_records=good), ""),
            ("the name does not exist", reply_to(self.QUERY, code=NXDOMAIN), ""),
            ("no such name, with a record", reply_to(self.QUERY, good, code=NXDOMAIN), ""),
        ):
            with self.subTest(case=case):
                self.assertEqual((0, addresses), self.read_reply(reply))

    def test_what_is_no_answer(self) -> None:
        good = a_record("10.0.0.5")
        end = len(self.QUERY)
        whole = reply_to(self.QUERY, good)
        other_question = self.QUERY.replace(b"meho", b"mehu")
        long_label = b"\x40" + b"a" * 64 + b"\0"
        for case, reply in (
            ("nothing", b""),
            ("a header only", whole[:HEADER_BYTES]),
            ("another id", b"\x12\x35" + whole[2:]),
            ("the query itself", self.QUERY),
            ("another question", reply_to(other_question, good)),
            ("no question", whole[:4] + b"\0\0" + whole[6:]),
            ("a notify message", reply_to(self.QUERY, good, flags=0xA180)),
            ("a cut reply (TC)", reply_to(self.QUERY, good, flags=0x8380)),
            ("SERVFAIL", reply_to(self.QUERY, good, code=SERVFAIL)),
            ("REFUSED", reply_to(self.QUERY, good, code=REFUSED)),
            ("more records announced", whole[:6] + b"\xff\xff" + whole[8:]),
            ("a pointer to itself", reply_to(self.QUERY, a_record("10.0.0.5", bytes([0xC0, end])))),
            ("a pointer forward", reply_to(self.QUERY, a_record("10.0.0.5", b"\xff\xff"))),
            ("a label of 64 bytes", reply_to(self.QUERY, a_record("10.0.0.5", long_label))),
            ("a label past the end", reply_to(self.QUERY, b"\x3fabc")),
            ("a name without an end", reply_to(self.QUERY, b"\x03abc")),
            ("a length past the end", reply_to(self.QUERY, good[:10] + b"\xff\xff" + good[12:])),
            ("an address of 3 bytes", reply_to(self.QUERY, record(QUESTION_NAME, 1, bytes(3)))),
        ):
            with self.subTest(case=case):
                self.assertEqual((1, ""), self.read_reply(reply))

    def test_every_cut_of_a_reply_is_no_answer(self) -> None:
        whole = reply_to(self.QUERY, a_record("10.0.0.5"))
        for size in range(len(self.QUERY), len(whole)):
            with self.subTest(size=size):
                self.assertEqual((1, ""), self.read_reply(whole[:size]))

    def test_the_port_is_53_on_a_real_machine(self) -> None:
        for variables, port in (
            ({}, "53"),
            ({"MEHO_TEST_DNS_PORT": "5353"}, "53"),
            ({"MEHO_TEST_ROOT": "/nonexistent"}, "53"),
            ({"MEHO_TEST_ROOT": "/nonexistent", "MEHO_TEST_DNS_PORT": "5353"}, "5353"),
        ):
            with self.subTest(variables=variables):
                self.assertEqual(port, self.call("dns_port", **variables).stdout)


if __name__ == "__main__":
    unittest.main()
