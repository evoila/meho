# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The mark that names a request as a login.

The pooled client of a connector picks its redirect rule by the kind of
request (``adapters/http.py``). A read and a login follow a redirect on the
same origin. Every other request gets the change rule. The code names a
login in one of two ways:

* it sends the login inside :func:`login_request`, or
* it sends the login while the core asks the connector for its auth headers
  (``HttpConnector.auth_headers``).

No rule guesses a login from its path or its address.

This module imports nothing of MEHO, so every login helper can import it.
"""

from __future__ import annotations

import contextlib
import contextvars
from collections.abc import Iterator
from typing import Any

__all__ = [
    "in_login_request",
    "is_login",
    "login_request",
    "mark_as_login",
    "mark_operation_sent",
    "track_operation_send",
]

#: The request extension that the pooled client sets on each login it sends.
_LOGIN_EXTENSION = "meho_login"

_login_request: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "meho_login_request", default=False
)

_operation_send_flag: contextvars.ContextVar[list[bool] | None] = contextvars.ContextVar(
    "meho_operation_send_flag", default=None
)


@contextlib.contextmanager
def login_request() -> Iterator[None]:
    """Name the requests sent inside as a login."""
    token = _login_request.set(True)
    try:
        yield
    finally:
        _login_request.reset(token)


def in_login_request() -> bool:
    """Whether the request sent now is named as a login."""
    return _login_request.get()


@contextlib.contextmanager
def track_operation_send() -> Iterator[list[bool]]:
    """Track whether any non-login operation request is sent inside the block."""
    sent = [False]
    token = _operation_send_flag.set(sent)
    try:
        yield sent
    finally:
        _operation_send_flag.reset(token)


def mark_operation_sent() -> None:
    """Note that a non-login operation request went out.

    Callers distinguish operation requests from login requests before calling
    this helper so an explicit operation request nested inside a
    :func:`login_request` block is still recorded.
    """
    flag = _operation_send_flag.get()
    if flag is not None:
        flag[0] = True


def mark_as_login(request: Any) -> None:
    """Mark *request* (an ``httpx.Request``) as a login, for the error handling later."""
    request.extensions[_LOGIN_EXTENSION] = True


def is_login(request: Any) -> bool:
    """Whether the pooled client sent *request* (an ``httpx.Request``) as a login."""
    return request.extensions.get(_LOGIN_EXTENSION) is True
