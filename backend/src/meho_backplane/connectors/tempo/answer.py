# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Check the shape of a Tempo answer before it is used.

A typed Tempo read gets a JSON object. Tempo leaves an empty list out of
its answers, so a missing list reads as none. A list that is there must hold
the right items, and a search answer must carry its ``metrics`` object
(Tempo always sends it). An answer in another shape (a proxy page, another
service) raises :class:`TempoAnswerError` and must not read as "no traces".
The error text is fixed: it never holds any part of the answer.

A search returns at most ``limit`` traces. When the traces returned reach
the limit, or Tempo says not all of its search jobs finished
(``completedJobs < totalJobs``), more traces may exist, so the answer gets
``complete: false``.
"""

from __future__ import annotations

from typing import Any

__all__ = ["TempoAnswerError", "checked_member_list", "checked_search", "checked_trace"]


class TempoAnswerError(ValueError):
    """A Tempo answer is not in the shape the read expects; it is not used."""


def _wrong_shape(read: str, shape: str) -> TempoAnswerError:
    """The fixed error for an answer in the wrong shape."""
    return TempoAnswerError(f"tempo {read} answer has no {shape}; the answer is not used")


def _object(payload: Any, read: str) -> dict[str, Any]:
    """Return *payload* when it is a JSON object, else raise."""
    if isinstance(payload, dict):
        return payload
    raise _wrong_shape(read, "JSON object")


def _list_of(value: Any, item: type) -> bool:
    """True when *value* is missing (``None``) or a list of *item*."""
    return value is None or (isinstance(value, list) and all(isinstance(e, item) for e in value))


def checked_member_list(payload: Any, read: str, member: str, item: type) -> dict[str, Any]:
    """Return *payload* when its *member* is missing, ``null`` or a list of *item*."""
    answer = _object(payload, read)
    if _list_of(answer.get(member), item):
        return answer
    raise _wrong_shape(read, f"{member} list of {item.__name__} items")


def checked_search(payload: Any, limit: int) -> dict[str, Any]:
    """Return a search answer with ``complete`` set, or raise."""
    answer = _object(payload, "search")
    traces = answer.get("traces")
    metrics = answer.get("metrics")
    if not _list_of(traces, dict) or not isinstance(metrics, dict):
        raise _wrong_shape(read="search", shape="traces list and metrics object")
    # Tempo leaves a zero count out of the answer. A count that is not a
    # number cannot show all jobs finished, so it reads as not complete.
    done, total = metrics.get("completedJobs", 0), metrics.get("totalJobs", 0)
    counts_ok = all(isinstance(n, int) and not isinstance(n, bool) for n in (done, total))
    complete = len(traces or []) < limit and counts_ok and done >= total
    return {**answer, "complete": complete}


def checked_trace(payload: Any) -> dict[str, Any]:
    """Return a trace answer, or raise.

    A found trace holds its spans in ``batches`` (``resourceSpans`` in the
    OTLP spelling) as a list of objects. Tempo answers 404 for a trace it
    does not have, so an answer with neither list is not a trace.
    """
    answer = _object(payload, "trace")
    for member in ("batches", "resourceSpans"):
        spans = answer.get(member)
        if isinstance(spans, list) and all(isinstance(e, dict) for e in spans):
            return answer
    raise _wrong_shape("trace", "batches list")
