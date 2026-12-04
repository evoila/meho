# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A sign that a call reached the connector.

The dispatcher marks the watch of the caller right before the connector's
handler starts (:func:`mark_connector_ran`). That is the only place that
marks it. Every end before that point (a rate limit, a policy refusal, a
call that waits for a person, parameters that do not fit the operation, an
unknown operation or target) leaves the watch unmarked, also an end that is
added later.

A check reads the watch to tell a failed call of the target from MEHO's own
refusal (:mod:`meho_backplane.checks.failed_call`). Nothing of this goes
into the answer of the call.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

__all__ = ["ConnectorRunWatch", "mark_connector_ran", "watching_connector_run"]


@dataclass
class ConnectorRunWatch:
    """Whether a call made inside :func:`watching_connector_run` reached the connector."""

    ran: bool = False


_watch_var: ContextVar[ConnectorRunWatch | None] = ContextVar("connector_run_watch", default=None)


@contextmanager
def watching_connector_run() -> Iterator[ConnectorRunWatch]:
    """Give a watch that the dispatcher marks when the connector starts."""
    watch = ConnectorRunWatch()
    token = _watch_var.set(watch)
    try:
        yield watch
    finally:
        _watch_var.reset(token)


def mark_connector_ran() -> None:
    """Mark the caller's watch: the connector's handler starts now."""
    watch = _watch_var.get()
    if watch is not None:
        watch.ran = True
