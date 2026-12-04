# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A deadline after which an answer does not leave MEHO.

A route sets the deadline of its own answer (:func:`set_answer_deadline`).
The audit middleware checks it as the very last step before it sends a
buffered answer (:func:`meho_backplane.audit._send_buffered`). When the
deadline has passed, the middleware sends the stand-in answer of
:attr:`AnswerDeadline.instead` and not the answer of the route. The
deadline sits in a plain context variable of the request: it reaches no
log and no client. The middleware does not know why an answer has a
deadline.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextvars import ContextVar, Token
from dataclasses import dataclass

from starlette.types import Message

__all__ = [
    "AnswerDeadline",
    "AnswerDeadlinePassedError",
    "answer_deadline",
    "close_answer_deadline",
    "open_answer_deadline",
    "set_answer_deadline",
]


@dataclass(frozen=True)
class AnswerDeadline:
    """``passed()`` says whether the deadline has passed; ``instead()`` gives the stand-in."""

    passed: Callable[[], bool]
    instead: Callable[[], Awaitable[list[Message]]]


_deadline_var: ContextVar[AnswerDeadline | None] = ContextVar("answer_deadline", default=None)


class AnswerDeadlinePassedError(RuntimeError):
    """The deadline passed after the headers were sent: the body stays in MEHO."""


def open_answer_deadline() -> Token[AnswerDeadline | None]:
    """Give the current request its own empty deadline; :func:`close_answer_deadline` ends it."""
    return _deadline_var.set(None)


def close_answer_deadline(token: Token[AnswerDeadline | None]) -> None:
    """Drop the deadline of the request that :func:`open_answer_deadline` started."""
    _deadline_var.reset(token)


def set_answer_deadline(deadline: AnswerDeadline | None) -> None:
    """Set the deadline of the answer of the current request."""
    _deadline_var.set(deadline)


def answer_deadline() -> AnswerDeadline | None:
    """The deadline of the answer of the current request, or ``None``."""
    return _deadline_var.get()
