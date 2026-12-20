# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Check Harbor list answers and read a list to its last page.

Harbor list endpoints return a bare JSON array, one page at a time. With no
``page`` in the call Harbor sends only its first page (10 rows by default), so
a list read that sends one request can pass a cut list as the whole list.
:func:`read_all_pages` reads page after page until a page holds fewer rows than
the page size. It stops with an error after :data:`MAX_PAGES` pages rather than
return a list it did not finish.

An answer that is not a list of objects (a proxy page, an error body, another
service) must not read as "no rows", so :func:`checked_rows` raises
:class:`HarborAnswerError`. The error text is fixed: it never holds any part
of the answer.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from meho_backplane.auth.operator import Operator
from meho_backplane.connectors.harbor.session import HarborTargetLike

if TYPE_CHECKING:
    from meho_backplane.connectors.harbor.connector import HarborConnector

__all__ = [
    "MAX_PAGES",
    "MAX_PAGE_SIZE",
    "HarborAnswerError",
    "checked_rows",
    "read_all_pages",
]

#: Harbor's largest ``page_size``; a full read asks for this many rows a page.
MAX_PAGE_SIZE = 100

#: Most pages a full read follows before it stops with an error.
MAX_PAGES = 50


class HarborAnswerError(ValueError):
    """A Harbor answer is not in the shape the read expects; it is not used."""


def checked_rows(payload: Any, read: str) -> list[dict[str, Any]]:
    """Return *payload* when it is a list of objects, else raise."""
    if isinstance(payload, list) and all(isinstance(row, dict) for row in payload):
        return payload
    raise HarborAnswerError(
        f"harbor {read} answer is not a list of objects; the answer is not used"
    )


async def read_all_pages(
    connector: HarborConnector,
    target: HarborTargetLike,
    path: str,
    *,
    operator: Operator,
    query: dict[str, Any] | None,
    read: str,
) -> list[dict[str, Any]]:
    """Return every row of a Harbor list, or one page when the call names ``page``.

    With ``page`` in *query* the caller asked for that page, so one request
    is sent. Without it, pages 1, 2, ... are read with the caller's
    ``page_size`` (default :data:`MAX_PAGE_SIZE`) until a page holds fewer
    rows than that. More than :data:`MAX_PAGES` pages raise
    :class:`HarborAnswerError`.
    """
    base = dict(query or {})
    if base.get("page") is not None:
        raw = await connector._get_json(target, path, operator=operator, params=base)
        return checked_rows(raw, read)
    page_size = int(base.get("page_size") or MAX_PAGE_SIZE)
    rows: list[dict[str, Any]] = []
    for page in range(1, MAX_PAGES + 1):
        params = {**base, "page": page, "page_size": page_size}
        raw = await connector._get_json(target, path, operator=operator, params=params)
        batch = checked_rows(raw, read)
        rows.extend(batch)
        if len(batch) < page_size:
            return rows
    raise HarborAnswerError(
        f"harbor {read} has more than {MAX_PAGES} pages of {page_size} rows; "
        "narrow it with q, or read one page with page"
    )
