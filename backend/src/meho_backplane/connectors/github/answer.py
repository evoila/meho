# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Shape checks for GitHub REST answers that the gh-rest reads count or list.

A 200 answer in the wrong shape is not "nothing there". A proxy page, a
broken backend, or a changed API would otherwise read as no issues, a count
of 0, or a whole tree. Each check here raises :class:`GitHubAnswerError`
instead, so the call ends with an error and no partial answer is used.

The error text is fixed: it names what was read and the shape that was
expected, never the answer body, which can carry values the server put there.
"""

from __future__ import annotations

from typing import Any

__all__ = [
    "GitHubAnswerError",
    "checked_count",
    "checked_flag",
    "checked_object",
    "checked_rows",
    "checked_text",
]


class GitHubAnswerError(ValueError):
    """A 200 answer from GitHub in a shape MEHO cannot use.

    Subclasses :class:`ValueError` so the dispatcher's ``connector_error``
    branch shows the fixed message.
    """


def _wrong_shape(what: str, expected: str) -> GitHubAnswerError:
    return GitHubAnswerError(
        f"GitHub answered {what} in the wrong shape (expected {expected}); the answer is not used"
    )


def checked_object(payload: Any, what: str) -> dict[str, Any]:
    """Return *payload* when it is a JSON object, else raise."""
    if not isinstance(payload, dict):
        raise _wrong_shape(what, "a JSON object")
    return payload


def checked_rows(payload: Any, what: str) -> list[dict[str, Any]]:
    """Return *payload* when it is a list of JSON objects, else raise.

    An item that is not an object fails the whole list: dropping it would
    hide a row and still say the list is whole.
    """
    if not isinstance(payload, list) or not all(isinstance(row, dict) for row in payload):
        raise _wrong_shape(what, "a list of JSON objects")
    return payload


def checked_count(value: Any, what: str) -> int:
    """Return *value* when it is a whole number of 0 or more, else raise.

    ``true`` / ``false`` are refused, though Python counts them as numbers.
    """
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise _wrong_shape(what, "a whole number of 0 or more")
    return value


def checked_flag(value: Any, what: str) -> bool:
    """Return *value* when it is ``true`` or ``false``, else raise."""
    if not isinstance(value, bool):
        raise _wrong_shape(what, "true or false")
    return value


def checked_text(value: Any, what: str) -> str:
    """Return *value* when it is non-empty text, else raise."""
    if not isinstance(value, str) or not value:
        raise _wrong_shape(what, "non-empty text")
    return value
