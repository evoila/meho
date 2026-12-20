# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The answer check every Prometheus ``/api/v1`` read goes through.

Prometheus, Thanos Query and Mimir wrap every ``/api/v1`` answer in
``{"status": "success", "data": ...}``. An error comes with a 4xx or 5xx
status and is raised before this check. A 200 answer that is empty, is not a
JSON object, or has another ``status`` is not a Prometheus answer: a proxy
page, a broken backend, or the wrong service on the port. Such an answer is
refused, so no op turns it into an empty list or a zero count.

The error text is fixed. It never holds the answer body, the path, or the
query, which can carry values a caller or the server put there.
"""

from __future__ import annotations

from typing import Any

__all__ = [
    "PrometheusAnswerError",
    "checked_data_list",
    "checked_data_member",
    "checked_query_result",
    "success_envelope",
]

#: PromQL result types whose ``result`` is a list of series objects.
_SERIES_RESULT_TYPES = frozenset({"vector", "matrix"})

#: PromQL result types whose ``result`` is one ``[time, "value"]`` pair.
_PAIR_RESULT_TYPES = frozenset({"scalar", "string"})


class PrometheusAnswerError(ValueError):
    """A 200 answer that is not a Prometheus success envelope.

    Subclasses :class:`ValueError` so the dispatcher's ``connector_error``
    branch shows the fixed message.
    """


def success_envelope(payload: Any) -> dict[str, Any]:
    """Return *payload* when it is a JSON object with ``status == "success"``.

    Raises :class:`PrometheusAnswerError` for anything else. The ``{}`` that
    an empty body parses to fails too: it has no ``status``.
    """
    if not isinstance(payload, dict) or payload.get("status") != "success":
        raise PrometheusAnswerError(
            "prometheus answered with a body that is not a success envelope "
            '(a JSON object with "status": "success"); the answer is not used'
        )
    return payload


def _wrong_shape(read: str, shape: str) -> PrometheusAnswerError:
    """The fixed error for a success answer whose ``data`` has the wrong shape."""
    return PrometheusAnswerError(f"prometheus {read} answer has no {shape}; the answer is not used")


def checked_query_result(payload: dict[str, Any], read: str) -> dict[str, Any]:
    """Return *payload* when its ``data`` is a PromQL result, else raise.

    ``data`` must hold a known ``resultType``. For ``vector`` and ``matrix``
    the ``result`` is a list of objects (an empty list is a real "no
    series"). For ``scalar`` and ``string`` it is one ``[time, value]`` pair.
    """
    data = payload.get("data")
    result_type = data.get("resultType") if isinstance(data, dict) else None
    result = data.get("result") if isinstance(data, dict) else None
    if not isinstance(result_type, str):
        raise _wrong_shape(read, "PromQL result (data.resultType and data.result)")
    if result_type in _SERIES_RESULT_TYPES and isinstance(result, list):
        if all(isinstance(entry, dict) for entry in result):
            return payload
    elif result_type in _PAIR_RESULT_TYPES and isinstance(result, list) and len(result) == 2:
        return payload
    raise _wrong_shape(read, "PromQL result (data.resultType and data.result)")


def checked_data_list(payload: dict[str, Any], read: str, item: type) -> dict[str, Any]:
    """Return *payload* when ``data`` is a list whose items are all of type *item*.

    ``series`` answers a list of label objects and ``labels`` a list of
    names. An empty list is a real "none".
    """
    data = payload.get("data")
    if isinstance(data, list) and all(isinstance(entry, item) for entry in data):
        return payload
    raise _wrong_shape(read, f"data list of {item.__name__} items")


def checked_data_member(payload: dict[str, Any], read: str, member: str) -> dict[str, Any]:
    """Return *payload* when ``data`` holds *member* as ``null`` or a list of objects.

    ``rules`` answers ``data.groups`` and ``alerts`` answers
    ``data.alerts``. Thanos sends ``null`` when there are none, so ``null``
    reads as none. A missing member, or one of another type, raises.
    """
    data = payload.get("data")
    if isinstance(data, dict) and member in data:
        value = data[member]
        if value is None or (
            isinstance(value, list) and all(isinstance(entry, dict) for entry in value)
        ):
            return payload
    raise _wrong_shape(read, f"data.{member} list")
