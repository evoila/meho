# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The answer checks the Argo CD list and diff reads go through.

``argocd-server`` answers a list read (applications, projects, repositories,
clusters) with a Kubernetes list object: ``{"metadata": {...}, "items": ...}``.
The Go type has no ``omitempty`` on ``items``, so the key is always there:
``null`` when the list is empty, else a list of objects. The managed-resources
answer behind ``argocd.app.diff`` is a protobuf message whose ``items`` is
left out when nothing is managed.

A 200 answer in another shape is not a list: a gRPC-gateway error body
(``{"error": ..., "code": ..., "message": ...}``) that a proxy passed with a
200 status, a proxy page, or the wrong service on the port. Such an answer is
refused, so no op turns it into "no applications" or "nothing differs".

The error text is fixed. It never holds the answer body or the path, which
can carry values a caller or the server put there.
"""

from __future__ import annotations

from typing import Any

__all__ = ["ArgoCdAnswerError", "checked_diff", "checked_list"]

#: The fields of a gRPC-gateway error body. A real diff answer has neither.
_ERROR_KEYS = ("error", "code")


class ArgoCdAnswerError(ValueError):
    """A 200 answer that is not the list or diff shape Argo CD sends.

    Subclasses :class:`ValueError` so the dispatcher's ``connector_error``
    branch shows the fixed message.
    """


def _items_ok(items: Any) -> bool:
    """``None`` (no items) or a list whose every entry is a JSON object."""
    return items is None or (
        isinstance(items, list) and all(isinstance(item, dict) for item in items)
    )


def checked_list(payload: Any, op_id: str) -> dict[str, Any]:
    """Return *payload* when it is an Argo CD list answer, else raise.

    The answer must be a JSON object that holds ``items``, and ``items``
    must be ``null`` or a list of objects. ``{}`` (an empty body) fails: a
    real list answer always holds ``items``. A body with a gRPC-gateway error
    field (``error`` or ``code``) fails too, even when it holds ``items``.
    """
    if (
        not isinstance(payload, dict)
        or "items" not in payload
        or not _items_ok(payload["items"])
        or any(key in payload for key in _ERROR_KEYS)
    ):
        raise ArgoCdAnswerError(
            f"{op_id}: argocd answered with a body that is not a list "
            '(a JSON object with "items": null or a list of objects); the answer is not used'
        )
    return payload


def checked_diff(payload: Any, op_id: str) -> dict[str, Any]:
    """Return *payload* when it is a managed-resources answer, else raise.

    ``{}`` is a real answer (nothing managed). Any other answer must hold
    ``items``, and ``items`` must be ``null`` or a list of objects: the
    message has no other field, so ``{"message": ...}`` from a sign-in proxy
    is refused. A body with a gRPC-gateway error field (``error`` or
    ``code``) is refused too.
    """
    if (
        not isinstance(payload, dict)
        or (payload and "items" not in payload)
        or any(key in payload for key in _ERROR_KEYS)
        or not _items_ok(payload.get("items"))
    ):
        raise ArgoCdAnswerError(
            f"{op_id}: argocd answered with a body that is not a managed-resources list "
            "(a JSON object whose items are objects); the answer is not used"
        )
    return payload
