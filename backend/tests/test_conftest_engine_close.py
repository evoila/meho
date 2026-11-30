# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The teardown of the test database cannot wait forever.

Each test gets its own SQLite database. Its teardown in ``tests/conftest.py``
closes the engines of the test on a new event loop. aiosqlite runs each
connection on a worker thread. After a database call, that thread hands the
answer to the event loop and then writes a DEBUG log line. When the log write
fails and the test's loop is already closed, the thread stops. Closing its
connection then waits forever (a test once ran into its 180-second limit this
way).

- The conftest keeps the ``aiosqlite`` logger at WARNING, so the thread writes
  no DEBUG line, also when a test turns on DEBUG for all loggers.
- If a worker thread stops anyway, the close waits at most a few seconds and
  then warns.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from tests._time_limits import wallclock_limit
from tests.conftest import _close_test_engines

_AIOSQLITE = logging.getLogger("aiosqlite")


@pytest.fixture(autouse=True)
def _aiosqlite_logger_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """Turn the ``aiosqlite`` logger on, as in the CI run that hung.

    The database set-up of the tests runs alembic, which turns off every
    logger that exists then. Whether ``aiosqlite`` is one of them depends on
    what the worker imported before.
    """
    monkeypatch.setattr(_AIOSQLITE, "disabled", False)


class _FailingStreamHandler(logging.Handler):
    """Fails like a handler whose stream pytest closed, on the line after the next rollback."""

    def __init__(self, loop_closed: threading.Event) -> None:
        super().__init__()
        self.armed = False
        self._loop_closed = loop_closed

    def emit(self, record: logging.LogRecord) -> None:
        if self.armed and "completed" in str(record.msg) and "rollback" in str(record.args):
            self.armed = False
            # Fail only after the test's loop is closed, as in the CI run.
            self._loop_closed.wait(5)
            raise ValueError("I/O operation on closed file.")


def _engine_used_by_a_test_that_ended(tmp_path: Path) -> tuple[AsyncEngine, list[threading.Thread]]:
    """An engine whose last call ends while the log write fails and its loop closes.

    Returns the engine and the aiosqlite worker threads it started.
    """
    loop_closed = threading.Event()
    handler = _FailingStreamHandler(loop_closed)
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'test.db'}")
    before = set(threading.enumerate())

    async def _use() -> None:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
            # The connection goes back to the pool with a rollback, the last call.
            handler.armed = True

    _AIOSQLITE.addHandler(handler)
    try:
        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(_use())
        finally:
            loop.close()
            loop_closed.set()
        workers = [t for t in set(threading.enumerate()) - before if t.name.endswith("_thread)")]
        # Give the worker thread the time to write its last line, or to stop.
        for worker in workers:
            worker.join(timeout=0.5)
    finally:
        _AIOSQLITE.removeHandler(handler)
    return engine, workers


def test_debug_for_all_loggers_leaves_aiosqlite_at_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)

    assert logging.getLogger().isEnabledFor(logging.DEBUG)
    assert not _AIOSQLITE.isEnabledFor(logging.DEBUG)


def test_worker_thread_lives_and_engine_closes_when_the_test_ends(
    caplog: pytest.LogCaptureFixture, tmp_path: Path
) -> None:
    caplog.set_level(logging.DEBUG)

    engine, workers = _engine_used_by_a_test_that_ended(tmp_path)

    assert workers and all(worker.is_alive() for worker in workers)
    started = time.monotonic()
    _close_test_engines([engine], limit_s=5)
    assert time.monotonic() - started < wallclock_limit(5)


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
@pytest.mark.filterwarnings("ignore::ResourceWarning")
def test_stopped_worker_thread_gives_a_warning_not_a_hang(tmp_path: Path) -> None:
    # The level the logger had when a test turned on DEBUG for all loggers.
    _AIOSQLITE.setLevel(logging.DEBUG)
    try:
        engine, workers = _engine_used_by_a_test_that_ended(tmp_path)
    finally:
        _AIOSQLITE.setLevel(logging.WARNING)
    assert workers and not any(worker.is_alive() for worker in workers)

    started = time.monotonic()
    with pytest.warns(UserWarning, match=r"did not finish in 0\.5 s: engine\.dispose\(\)"):
        _close_test_engines([engine], limit_s=0.5)
    assert time.monotonic() - started < wallclock_limit(5)


class _BrokenEngine:
    async def dispose(self) -> Any:
        raise RuntimeError("the pool is broken")


def test_failed_close_gives_a_warning() -> None:
    with pytest.warns(UserWarning, match="closing the test database engine .* failed"):
        _close_test_engines([_BrokenEngine()])


class _FakeEngine:
    """An engine whose close waits forever, or closes at once."""

    def __init__(self, url: str, *, hangs: bool) -> None:
        self.url = url
        self.hangs = hangs
        self.closed = False

    async def dispose(self) -> None:
        if self.hangs:
            await asyncio.get_running_loop().create_future()
        self.closed = True


def test_a_hanging_close_does_not_keep_the_next_engine_open() -> None:
    hanging = _FakeEngine("sqlite:///hanging.db", hangs=True)
    healthy = _FakeEngine("sqlite:///healthy.db", hangs=False)

    with pytest.warns(UserWarning) as warned:
        _close_test_engines([hanging, healthy], limit_s=0.2)

    assert healthy.closed
    assert not hanging.closed
    messages = [str(w.message) for w in warned]
    assert len(messages) == 1
    assert "sqlite:///hanging.db did not finish in 0.2 s" in messages[0]
