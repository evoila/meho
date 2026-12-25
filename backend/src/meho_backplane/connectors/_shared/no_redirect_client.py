# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The pooled HTTP client of a connector that follows no redirect at all.

A connector sets it as its ``_client_class`` when its vendor never answers a
call with a redirect. A redirect answer then comes back as it is, the call
fails on it, and MEHO sends no second request.
"""

from __future__ import annotations

from typing import Any

import httpx

from meho_backplane.connectors.adapters.http import _SameOriginRedirectClient

__all__ = ["NoRedirectClient"]


class NoRedirectClient(_SameOriginRedirectClient):
    """The shared pooled client, but it follows no redirect.

    The shared client follows a redirect on the same origin. That is not safe
    where one host serves many tenants or subscriptions, or where MEHO checked
    the path before the call: the redirect could carry the token to a path
    that nobody checked.
    """

    async def send(
        self,
        request: httpx.Request,
        *,
        stream: bool = False,
        auth: Any = httpx.USE_CLIENT_DEFAULT,
        follow_redirects: Any = httpx.USE_CLIENT_DEFAULT,
    ) -> httpx.Response:
        return await httpx.AsyncClient.send(
            self, request, stream=stream, auth=auth, follow_redirects=False
        )
