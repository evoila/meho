# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Serve the real console app on this computer and open it in Chromium.

:func:`serve_console` runs the app of :mod:`tests._console_app` on a free
port. :class:`Console` opens its pages as one signed-in person, in one of
the :data:`THEMES`. The browser reaches that address only: any other
request is stopped and fails the test, and so does a script error or an
answer with an error status (:meth:`Console.assert_clean`).
"""

from __future__ import annotations

import socket
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Literal

import uvicorn
from fastapi import FastAPI
from playwright.sync_api import Browser, Page, Route
from starlette.types import ASGIApp

from meho_backplane.ui.auth import SESSION_COOKIE_NAME
from meho_backplane.ui.paths import static_root_dir

#: Name -> (saved choice in the user menu, ``data-theme``, computer setting).
#: ``evoila-system`` follows the computer, so it has a light and a dark case.
#: Light and Dark run on a computer with the opposite setting: the person's
#: choice must win.
THEMES: dict[str, tuple[str | None, str, Literal["light", "dark"]]] = {
    "light": ("light", "evoila", "dark"),
    "dark": ("dark", "evoila-dark", "light"),
    "system-light": (None, "evoila-system", "light"),
    "system-dark": (None, "evoila-system", "dark"),
}

_START_LIMIT_S = 20.0
_WAIT_MS = 30_000


@contextmanager
def serve_console(app: FastAPI | ASGIApp) -> Iterator[str]:
    """Run *app* in a thread; yield its address."""
    css = static_root_dir() / "dist" / "tailwind.css"
    if not css.is_file():
        raise RuntimeError(f"{css} is missing: run the tests with scripts/browser-tests.sh")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="off"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + _START_LIMIT_S
            while not server.started:
                if not thread.is_alive() or time.monotonic() > deadline:
                    raise RuntimeError("the console app did not start")
                time.sleep(0.02)
            # "localhost", not the number: the session cookie is Secure, and
            # Chromium takes such a cookie over http only for localhost.
            yield f"http://localhost:{sock.getsockname()[1]}"
        finally:
            server.should_exit = True
            thread.join(_START_LIMIT_S)


@dataclass
class Console:
    """One signed-in person's browser window."""

    page: Page
    base_url: str
    theme: str
    problems: list[str] = field(default_factory=list)

    def open(self, path: str) -> None:
        response = self.page.goto(self.base_url + path, wait_until="load")
        assert response is not None and response.ok, f"{path}: {response and response.status}"
        assert "/ui/auth/" not in self.page.url, "the person is not signed in"

    def open_graph(self, query: str = "") -> dict[str, Any]:
        """Open the graph view; return what the page drew on its canvas."""
        self.open(f"/ui/topology?view=graph{query}")
        self.page.wait_for_function("window.__mehoCy && window.__mehoCy.width() > 0")
        drawn: dict[str, Any] = self.page.evaluate(_READ_GRAPH)
        return drawn

    def assert_clean(self) -> None:
        assert not self.problems, "\n".join(self.problems)


#: ``sent`` is what the server put in the page. ``nodes`` and ``edges`` are
#: what is on the canvas; a collapsed target stands there as one node.
_READ_GRAPH = """() => {
  const cy = window.__mehoCy;
  const sent = JSON.parse(document.getElementById("topology-graph-data").textContent);
  const box = cy.elements().renderedBoundingBox();
  return {
    sent: sent.map(e => e.data),
    nodes: cy.nodes().map(n => ({...n.data(), x: n.position("x"), y: n.position("y")})),
    edges: cy.edges().map(e => e.data()),
    inView: box.x1 >= -1 && box.y1 >= -1 && box.x2 <= cy.width() + 1 && box.y2 <= cy.height() + 1,
  };
}"""


@contextmanager
def open_console(
    browser: Browser, base_url: str, session_id: object, theme: str = "system-light"
) -> Iterator[Console]:
    """Open a fresh browser window, signed in with *session_id*, in *theme*."""
    choice, _, computer = THEMES[theme]
    context = browser.new_context(
        viewport={"width": 1440, "height": 1400},
        color_scheme=computer,
        reduced_motion="reduce",
        locale="en-US",
        timezone_id="UTC",
        service_workers="block",
    )
    try:
        context.set_default_timeout(_WAIT_MS)
        if choice is not None:
            context.add_init_script(f"localStorage.setItem('meho-theme', '{choice}')")
        page = context.new_page()
        # Playwright's own cookie call adds a domain, and a browser refuses a
        # ``__Host-`` cookie with one.
        context.new_cdp_session(page).send(
            "Network.setCookie",
            {
                "name": SESSION_COOKIE_NAME,
                "value": str(session_id),
                "url": base_url + "/",
                "path": "/",
                "secure": True,
                "httpOnly": True,
                "sameSite": "Strict",
            },
        )
        console = Console(page, base_url, theme)

        def only_the_console(route: Route) -> None:
            url = route.request.url
            if url.startswith(base_url + "/"):
                route.continue_()
            else:
                console.problems.append(f"request to another address: {url}")
                route.abort()

        context.route("**/*", only_the_console)
        page.on("pageerror", lambda error: console.problems.append(f"script error: {error}"))
        page.on(
            "response",
            lambda r: (
                console.problems.append(f"HTTP {r.status}: {r.url}") if r.status >= 400 else None
            ),
        )
        yield console
    finally:
        context.close()
