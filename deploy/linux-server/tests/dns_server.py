# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group
"""Fake DNS servers for the tests of the DNS check of install.sh.

Each server listens with UDP on a loopback address and gives every query to
a function of the test, which returns the bytes of the reply, or None for no
reply. The functions below build the parts of a reply (RFC 1035, section
4.1) and do not use the code of install.sh.
"""

from __future__ import annotations

import ipaddress
import socket
import struct
import threading
import unittest
from collections.abc import Callable

Reply = Callable[[bytes], bytes | None]

TYPE_A = 1
TYPE_CNAME = 5
NOERROR = 0
SERVFAIL = 2
NXDOMAIN = 3
REFUSED = 5
HEADER_BYTES = 12
# A compression pointer to the name of the question, which is at byte 12.
QUESTION_NAME = b"\xc0\x0c"


def name_bytes(name: str) -> bytes:
    """A DNS name without compression: each label after its length, then 0."""
    labels = name.encode("ascii").split(b".")
    return b"".join(bytes([len(label)]) + label for label in labels) + b"\0"


def record(owner: bytes, kind: int, data: bytes, dns_class: int = 1) -> bytes:
    """One resource record with a time to live of 60 seconds."""
    return owner + struct.pack(">HHIH", kind, dns_class, 60, len(data)) + data


def a_record(address: str, owner: bytes = QUESTION_NAME) -> bytes:
    return record(owner, TYPE_A, socket.inet_aton(address))


def reply_to(
    query: bytes,
    *answers: bytes,
    code: int = NOERROR,
    flags: int = 0x8180,
    more_records: bytes = b"",
) -> bytes:
    """A reply with the id and the question of the query. The flags say
    "reply", "recursion desired" and "recursion available"."""
    header = struct.pack(
        ">HHHHHH",
        int.from_bytes(query[:2], "big"),
        flags | code,
        1,
        len(answers),
        1 if more_records else 0,
        0,
    )
    return header + query[HEADER_BYTES:] + b"".join(answers) + more_records


def answers(*addresses: str) -> Reply:
    """A server that has a type A record for each address."""
    return lambda query: reply_to(query, *(a_record(address) for address in addresses))


def error(code: int) -> Reply:
    return lambda query: reply_to(query, code=code)


def silent(_query: bytes) -> None:
    """A server that gets the query and does not reply."""


class FakeDnsServer:
    """One DNS server on a loopback address. queries has every packet that
    came in."""

    def __init__(self, reply: Reply, address: str = "127.0.0.1", port: int = 0) -> None:
        family = socket.AF_INET6 if ":" in address else socket.AF_INET
        self.address = address
        self.queries: list[bytes] = []
        self._reply = reply
        self._socket = socket.socket(family, socket.SOCK_DGRAM)
        try:
            self._socket.bind((address, port))
        except OSError:
            self._socket.close()
            raise
        self.port: int = self._socket.getsockname()[1]
        self._stopping = False
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        while True:
            packet, client = self._socket.recvfrom(4096)
            if self._stopping:
                return
            self.queries.append(packet)
            reply = self._reply(packet)
            if reply is not None:
                self._socket.sendto(reply, client)

    def close(self) -> None:
        self._stopping = True
        with socket.socket(self._socket.family, socket.SOCK_DGRAM) as wake_up:
            wake_up.sendto(b"", (self.address, self.port))
        self._thread.join()
        self._socket.close()


def start_dns_servers(test: unittest.TestCase, *replies: Reply) -> list[FakeDnsServer]:
    """One server for each reply function, on 127.0.0.1, 127.0.0.2 and so on,
    all on the same free port. They stop at the end of the test."""
    servers: list[FakeDnsServer] = []
    for number, reply in enumerate(replies):
        address = str(ipaddress.IPv4Address("127.0.0.1") + number)
        port = servers[0].port if servers else 0
        server = FakeDnsServer(reply, address, port)
        test.addCleanup(server.close)
        servers.append(server)
    return servers
