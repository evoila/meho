# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Does the browser want a part of a console page, or the whole page?"""

from __future__ import annotations

from fastapi import Request

__all__ = ["wants_fragment"]


def wants_fragment(request: Request) -> bool:
    """True when htmx swaps the answer into the open page.

    When a person goes back and htmx has no copy of that page, it asks again with
    ``HX-History-Restore-Request: true`` and puts the answer in as the whole page. A
    part would then leave a page without its menu and its filters.
    """
    headers = request.headers
    return (
        headers.get("hx-request", "").lower() == "true"
        and headers.get("hx-history-restore-request", "").lower() != "true"
    )
