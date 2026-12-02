# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests for the shared console app helper (``tests/_console_app.py``)."""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from starlette.middleware.gzip import GZipMiddleware

from tests import _console_app
from tests._console_app import (  # noqa: F401 -- pytest fixtures
    console_app,
    console_app_guard,
    fresh_console_app,
)


def test_console_app_is_shared_between_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(_console_app.FRESH_ENV, raising=False)
    assert console_app() is console_app()


def test_console_app_outside_the_guard_builds_a_new_app_each_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(_console_app.FRESH_ENV, raising=False)
    monkeypatch.setattr(_console_app, "_guard_active", False)
    first = console_app()
    assert first is not console_app()
    assert first is not _console_app._shared


def test_env_switch_builds_a_new_app_each_call(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(_console_app.FRESH_ENV, "1")
    first = console_app()
    assert first is not console_app()
    monkeypatch.delenv(_console_app.FRESH_ENV)
    assert first is not console_app()


@pytest.mark.fresh_console
def test_fresh_console_marker_builds_a_new_app(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(_console_app.FRESH_ENV, raising=False)
    first = console_app()
    assert first is not console_app()
    assert first is not _console_app._shared


def test_fresh_console_app_fixture_is_not_the_shared_app(
    monkeypatch: pytest.MonkeyPatch,
    fresh_console_app: FastAPI,  # noqa: F811 -- the fixture imported above
) -> None:
    monkeypatch.delenv(_console_app.FRESH_ENV, raising=False)
    shared = console_app()
    assert fresh_console_app is not shared
    assert [getattr(r, "path", None) for r in fresh_console_app.routes] == [
        getattr(r, "path", None) for r in shared.routes
    ]


def test_untouched_app_has_no_changes() -> None:
    app = FastAPI()
    assert _console_app._changes(_console_app._snapshot(app), _console_app._snapshot(app)) == []


def test_guard_sees_an_added_route() -> None:
    app = FastAPI()
    before = _console_app._snapshot(app)

    @app.get("/extra")
    def _extra() -> None:
        return None

    assert _console_app._changes(before, _console_app._snapshot(app)) == ["routes"]


def test_guard_sees_added_middleware() -> None:
    app = FastAPI()
    before = _console_app._snapshot(app)
    app.add_middleware(GZipMiddleware)
    assert _console_app._changes(before, _console_app._snapshot(app)) == ["middleware"]


def test_guard_sees_a_dependency_override() -> None:
    app = FastAPI()
    before = _console_app._snapshot(app)
    app.dependency_overrides[FastAPI] = lambda: None
    assert _console_app._changes(before, _console_app._snapshot(app)) == ["dependency_overrides"]


def test_guard_sees_a_changed_app_state() -> None:
    app = FastAPI()
    before = _console_app._snapshot(app)
    app.state.marker = "set"
    assert _console_app._changes(before, _console_app._snapshot(app)) == ["app.state"]


def test_guard_drops_the_shared_app_after_a_change(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(_console_app.FRESH_ENV, raising=False)
    changed_app = FastAPI()
    monkeypatch.setattr(_console_app, "_shared", changed_app)
    before = _console_app._snapshot(changed_app)
    changed_app.dependency_overrides[FastAPI] = lambda: None

    with pytest.raises(pytest.fail.Exception):
        _console_app._check_unchanged(changed_app, before)

    assert _console_app._shared is None
    next_app = console_app()
    assert next_app is not changed_app
    assert next_app.dependency_overrides == {}
