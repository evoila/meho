# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A stand-in Docker daemon on a loopback port, for tests of a failed container start.

The daemon answers the Docker API calls that a testcontainers start makes
before the image pull. It knows no image, and every pull fails with the text
a real daemon gives for a registry it cannot reach. The text names the
image's registry, so a test can check that this name stays out of the test's
message and out of the log.

Usage::

    def test_x(stand_in_docker_daemon: None) -> None:
        start_test_container(lambda: DockerContainer(IMAGE), image=IMAGE, what="x")
"""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args: object) -> None:
        return None

    def _answer(self, status: int, body: object) -> None:
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        path = urlsplit(self.path).path
        if path.endswith("/version"):
            self._answer(200, {"ApiVersion": "1.43", "Version": "24.0.0", "Os": "linux"})
        elif path.endswith("/json") and "/images/" in path:
            self._answer(404, {"message": "No such image"})
        else:
            self._answer(404, {"message": "page not found"})

    def do_POST(self) -> None:
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        url = urlsplit(self.path)
        if url.path.endswith("/images/create"):
            image = parse_qs(url.query).get("fromImage", [""])[0]
            registry = image.split("/", 1)[0]
            self._answer(
                500,
                {
                    "message": f'Get "https://{registry}/v2/": dial tcp: '
                    f"lookup {registry}: no such host"
                },
            )
        else:
            self._answer(404, {"message": "page not found"})


@pytest.fixture
def stand_in_docker_daemon(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Point testcontainers at the stand-in daemon, with no reaper container."""
    from testcontainers.core.config import testcontainers_config

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("DOCKER_HOST", f"tcp://127.0.0.1:{server.server_address[1]}")
    monkeypatch.setattr(testcontainers_config, "ryuk_disabled", True)
    try:
        yield
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
