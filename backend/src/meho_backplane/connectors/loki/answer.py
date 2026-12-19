# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Check the shape of a Loki answer before it is used.

A typed Loki read gets ``{"status": "success", "data": ...}`` on a good
answer. An answer in another shape (a proxy page, another service, a
``status: error`` body) must not read as "no logs" or "no labels", so these
checks raise :class:`LokiAnswerError`. The error text is fixed: it never
holds any part of the answer, which can carry log lines or tokens.

A log query (``resultType: streams``) returns at most ``limit`` lines. When
the lines returned reach the limit, more lines may exist, so the answer gets
``complete: false``. Every other answer of a query gets ``complete: true``.
"""

from __future__ import annotations

from typing import Any

__all__ = ["LokiAnswerError", "checked_labels", "checked_query", "checked_series"]

#: Result types whose ``result`` is a list of objects.
_LIST_RESULT_TYPES = frozenset({"streams", "vector", "matrix"})


class LokiAnswerError(ValueError):
    """A Loki answer is not in the shape the read expects; it is not used."""


def _wrong_shape(read: str, shape: str) -> LokiAnswerError:
    """The fixed error for an answer in the wrong shape."""
    return LokiAnswerError(f"loki {read} answer has no {shape}; the answer is not used")


def _success(payload: Any, read: str) -> dict[str, Any]:
    """Return *payload* when it is an object with ``status: success``, else raise."""
    if isinstance(payload, dict) and payload.get("status") == "success":
        return payload
    raise _wrong_shape(read, 'success status (a JSON object with "status": "success")')


def checked_query(payload: Any, read: str, limit: int) -> dict[str, Any]:
    """Return a query answer with ``complete`` set, or raise.

    ``data.result`` must be a list of objects for ``streams``, ``vector`` and
    ``matrix``, and one ``[time, value]`` pair for ``scalar``. Each stream
    must hold a ``values`` list. ``complete`` is false when the log lines of
    all streams reach *limit*.
    """
    answer = _success(payload, read)
    data = answer.get("data")
    result_type = data.get("resultType") if isinstance(data, dict) else None
    result = data.get("result") if isinstance(data, dict) else None
    if not isinstance(result_type, str) or not isinstance(result, list):
        raise _wrong_shape(read, "query result (data.resultType and data.result)")
    if result_type == "scalar" and len(result) == 2:
        return {**answer, "complete": True}
    if result_type not in _LIST_RESULT_TYPES or not all(isinstance(e, dict) for e in result):
        raise _wrong_shape(read, "query result (data.resultType and data.result)")
    if result_type != "streams":
        return {**answer, "complete": True}
    lines = 0
    for stream in result:
        values = stream.get("values")
        if not isinstance(values, list):
            raise _wrong_shape(read, "log lines (a values list on every stream)")
        lines += len(values)
    return {**answer, "complete": lines < limit}


def checked_labels(payload: Any, read: str) -> dict[str, Any]:
    """Return a labels or label-values answer, or raise.

    Loki leaves ``data`` out when there are no labels, so a missing or
    ``null`` ``data`` reads as none. Any other ``data`` must be a list of
    strings.
    """
    answer = _success(payload, read)
    data = answer.get("data")
    if data is None or (isinstance(data, list) and all(isinstance(e, str) for e in data)):
        return answer
    raise _wrong_shape(read, "data list of label names")


def checked_series(payload: Any, read: str) -> dict[str, Any]:
    """Return a series answer, or raise.

    A missing or ``null`` ``data`` reads as no streams. Any other ``data``
    must be a list of label objects.
    """
    answer = _success(payload, read)
    data = answer.get("data")
    if data is None or (isinstance(data, list) and all(isinstance(e, dict) for e in data)):
        return answer
    raise _wrong_shape(read, "data list of label sets")
