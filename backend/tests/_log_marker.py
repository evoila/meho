# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Check each log record for a made-up text, at the moment it is logged.

:func:`marker_check` turns on MEHO's own log setup
(:func:`~meho_backplane.logging.configure_logging` at ``INFO``, as in
production) and checks every record as it is written:

* a structlog event: its fields, the full text of an attached exception
  with its cause and context chain, and the rendered JSON line;
* a standard-library record (uvicorn, Starlette, a client library): the
  message and the full text of an attached exception with its chain.

Each record that holds the text is kept in the list that the context
manager yields, so a test can assert that the list is empty. The log
setup of the test process is put back afterwards.

:func:`system_text_error` is an error of a target that carries
:data:`SYSTEM_TEXT` in its message, headers, body and cause, and
:func:`as_uvicorn_serves` logs an error that leaves the app the way
uvicorn does.
"""

from __future__ import annotations

import logging
import sys
import traceback
from collections.abc import Awaitable, Callable, Iterator, MutableMapping
from contextlib import contextmanager
from typing import Any

import structlog
from kubernetes_asyncio.client.exceptions import ApiException
from multidict import CIMultiDict, CIMultiDictProxy

from meho_backplane.logging import configure_logging


def _exception_text(exc_info: Any) -> str:
    if exc_info is None or exc_info is False:
        return ""
    if exc_info is True:
        # ``log.exception(...)``: the exception being handled right now.
        exc_info = sys.exc_info()
    exc = exc_info if isinstance(exc_info, BaseException) else exc_info[1]
    if exc is None:
        return ""
    return "".join(traceback.format_exception(exc, chain=True))


class _StdlibCheck(logging.Handler):
    def __init__(self, marker: str, hits: list[str]) -> None:
        super().__init__(level=logging.NOTSET)
        self._marker = marker
        self._hits = hits

    def emit(self, record: logging.LogRecord) -> None:
        text = record.getMessage() + _exception_text(record.exc_info)
        if self._marker in text:
            self._hits.append(f"stdlib {record.name}: {text}")


class _CheckingLogger:
    """The last step of structlog: checks the rendered line instead of printing it."""

    def __init__(self, marker: str, hits: list[str]) -> None:
        self._marker = marker
        self._hits = hits

    def msg(self, message: str) -> None:
        if self._marker in message:
            self._hits.append(f"structlog line: {message}")

    log = debug = info = warn = warning = error = err = critical = exception = fatal = msg


@contextmanager
def marker_check(marker: str) -> Iterator[list[str]]:
    """Run MEHO's log setup; collect each record that holds *marker*."""
    hits: list[str] = []
    root = logging.getLogger()
    saved_root = (root.level, list(root.handlers))
    saved_loggers = {
        name: (lg.level, list(lg.handlers), lg.propagate, list(lg.filters), lg.disabled)
        for name, lg in logging.root.manager.loggerDict.items()
        if isinstance(lg, logging.Logger)
    }
    saved_factory = logging.getLogRecordFactory()

    def _check_event(
        _logger: Any, _method: str, event_dict: MutableMapping[str, Any]
    ) -> MutableMapping[str, Any]:
        text = repr(dict(event_dict)) + _exception_text(event_dict.get("exc_info"))
        if marker in text:
            hits.append(f"structlog event: {text}")
        return event_dict

    structlog.reset_defaults()
    configure_logging(level=logging.INFO)
    config = structlog.get_config()
    processors = list(config["processors"])
    structlog.configure(
        # The check runs first, while the exception is still attached.
        processors=[_check_event, *processors],
        wrapper_class=config["wrapper_class"],
        logger_factory=lambda *_args: _CheckingLogger(marker, hits),
        cache_logger_on_first_use=False,
    )
    handler = _StdlibCheck(marker, hits)
    root.addHandler(handler)
    try:
        yield hits
    finally:
        root.removeHandler(handler)
        structlog.reset_defaults()
        logging.setLogRecordFactory(saved_factory)
        root.setLevel(saved_root[0])
        root.handlers[:] = saved_root[1]
        for name, (level, handlers, propagate, filters, disabled) in saved_loggers.items():
            lg = logging.getLogger(name)
            lg.setLevel(level)
            lg.handlers[:] = handlers
            lg.propagate = propagate
            lg.filters[:] = filters
            lg.disabled = disabled


#: A made-up text that the fake system puts in its error message, headers and body.
SYSTEM_TEXT = "made-up-system-text-7643"


def system_text_error() -> Exception:
    """A Kubernetes client 403 whose text holds the answer's reason, headers and body."""
    error = ApiException(status=403, reason=f"Forbidden {SYSTEM_TEXT}")
    error.headers = CIMultiDictProxy(
        CIMultiDict({"Audit-Id": SYSTEM_TEXT, "Authorization": f"Bearer {SYSTEM_TEXT}"})
    )
    error.body = f'{{"message": "user {SYSTEM_TEXT} cannot get"}}'.encode()
    error.__cause__ = ValueError(SYSTEM_TEXT)
    return error


_Asgi = Callable[[Any, Any, Any], Awaitable[None]]


def as_uvicorn_serves(app: _Asgi) -> _Asgi:
    """*app*, with an error that leaves it logged as uvicorn logs it."""

    async def served(scope: Any, receive: Any, send: Any) -> None:
        try:
            await app(scope, receive, send)
        except Exception as exc:
            logging.getLogger("uvicorn.error").error(
                "Exception in ASGI application\n", exc_info=exc
            )
            raise

    return served
