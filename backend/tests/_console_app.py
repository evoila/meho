# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""One shared console app per test process, for the console (``/ui``) tests.

Building the console app is slow: about 2 s, almost all of it in
``build_router()`` and FastAPI ``include_router``. Most console tests do
not change the app, so they can share one build. This module builds it
once per test process and hands it out.

How a test file uses it:

* Call :func:`console_app` where the file used to call its own
  ``_build_app()``.
* Import :func:`console_app_guard` into the test module (with
  ``# noqa: F401``). It is an autouse fixture. It fails a test that
  changed the shared app: its routes, its middleware list,
  ``dependency_overrides`` or ``app.state``.

Only a test that runs :func:`console_app_guard` gets the shared app.
Outside the guard, :func:`console_app` builds a new app on each call, so
a test file that does not import the guard never shares an app.

A test that changes process-wide state before the build gets its own
build. It asks for it by name:

* the marker ``@pytest.mark.fresh_console`` makes :func:`console_app`
  build a new app for that test, or
* the fixture :func:`fresh_console_app` hands out a new app.

The env switch ``MEHO_TEST_FRESH_CONSOLE=1`` makes :func:`console_app`
build a new app for every test. A file that passes both with and without
the switch has no test that needs its own build.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from meho_backplane.middleware import RequestContextMiddleware
from meho_backplane.ui.auth import UISessionMiddleware
from meho_backplane.ui.auth import build_router as build_ui_auth_router
from meho_backplane.ui.csrf import CSRFMiddleware
from meho_backplane.ui.paths import static_mounts
from meho_backplane.ui.routes import build_router as build_ui_router

#: Set to ``1`` to build a new console app for every test.
FRESH_ENV = "MEHO_TEST_FRESH_CONSOLE"

#: The marker a test sets to get its own build from :func:`console_app`.
FRESH_MARKER = "fresh_console"

_shared: FastAPI | None = None
_fresh_for_current_test = False
_guard_active = False


def build_console_app() -> FastAPI:
    """Build a new console app, wired like production.

    The static file mounts, the BFF auth router, the console
    router, ``UISessionMiddleware`` outermost, then ``CSRFMiddleware``,
    then ``RequestContextMiddleware``.
    """
    app = FastAPI()
    app.add_middleware(RequestContextMiddleware)
    app.add_middleware(CSRFMiddleware)
    app.add_middleware(UISessionMiddleware)
    for prefix, directory in static_mounts():
        app.mount(
            prefix,
            StaticFiles(directory=str(directory), check_dir=False),
            name=prefix.strip("/").replace("/", "_"),
        )
    app.include_router(build_ui_auth_router())
    app.include_router(build_ui_router())
    return app


def _fresh_requested() -> bool:
    return _fresh_for_current_test or os.environ.get(FRESH_ENV) == "1"


def console_app() -> FastAPI:
    """Return the shared console app, or a new one when a fresh build is asked for.

    The shared app goes only to a test that runs :func:`console_app_guard`.
    Any other caller gets a new app.
    """
    global _shared
    if not _guard_active or _fresh_requested():
        return build_console_app()
    if _shared is None:
        _shared = build_console_app()
    return _shared


@dataclass(frozen=True)
class _AppSnapshot:
    routes: tuple[int, ...]
    middleware: tuple[int, ...]
    dependency_overrides: dict[Any, Any]
    state: dict[str, Any]


def _snapshot(app: FastAPI) -> _AppSnapshot:
    return _AppSnapshot(
        routes=tuple(id(route) for route in app.router.routes),
        middleware=tuple(id(entry) for entry in app.user_middleware),
        dependency_overrides=dict(app.dependency_overrides),
        state=dict(app.state._state),
    )


def _changes(before: _AppSnapshot, after: _AppSnapshot) -> list[str]:
    changed = []
    if before.routes != after.routes:
        changed.append("routes")
    if before.middleware != after.middleware:
        changed.append("middleware")
    if before.dependency_overrides != after.dependency_overrides:
        changed.append("dependency_overrides")
    if before.state != after.state:
        changed.append("app.state")
    return changed


def _check_unchanged(app: FastAPI, before: _AppSnapshot) -> None:
    """Fail when the shared app changed, and drop it so the next test gets a clean build."""
    global _shared
    changed = _changes(before, _snapshot(app))
    if changed:
        _shared = None
        pytest.fail(
            "The test changed the shared console app ("
            + ", ".join(changed)
            + "). Mark it @pytest.mark.fresh_console or use the "
            "fresh_console_app fixture.",
            pytrace=False,
        )


@pytest.fixture(autouse=True)
def console_app_guard(request: pytest.FixtureRequest) -> Iterator[None]:
    """Fail a test that changed the shared console app.

    Also turns on a fresh build for a test marked ``fresh_console``.
    """
    global _fresh_for_current_test, _guard_active
    _fresh_for_current_test = request.node.get_closest_marker(FRESH_MARKER) is not None
    _guard_active = True
    try:
        app = None if _fresh_requested() else console_app()
        before = None if app is None else _snapshot(app)
        yield
    finally:
        _fresh_for_current_test = False
        _guard_active = False
    if app is not None and before is not None:
        _check_unchanged(app, before)


@pytest.fixture
def fresh_console_app() -> FastAPI:
    """A new console app that only this test uses."""
    return build_console_app()
