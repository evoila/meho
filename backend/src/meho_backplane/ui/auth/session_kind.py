# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Is this console session one of the installed MEHO app on a phone?

The start page of the installed app has the mark ``app=1`` (``start_url``
in ``manifest.webmanifest``). A sign-in that starts from that page makes a
session of the kind ``installed_app``; every other sign-in makes a
``browser`` session. The kind is stored at the sign-in, so opening the
marked page later does not change a session.

The app can also be installed on a laptop, so :func:`on_phone` asks for a
phone browser too. Both facts come from the browser. They keep an honest
person on the phone; they do not prove a device. The passkey touch is the
proof that a person approved.
"""

from __future__ import annotations

import re
from typing import Final
from urllib.parse import parse_qs, urlsplit

__all__ = ["BROWSER", "INSTALLED_APP", "kind_of_sign_in", "on_phone"]

INSTALLED_APP: Final[str] = "installed_app"
BROWSER: Final[str] = "browser"

_START_PATH: Final[str] = "/ui/approvals"
_PHONE = re.compile(r"\biPhone\b|\bAndroid\b.*\bMobile\b")


def kind_of_sign_in(return_to: str | None) -> str:
    """The session kind of a sign-in that goes back to *return_to*."""
    try:
        page = urlsplit(return_to or "")
    except ValueError:
        return BROWSER
    if page.scheme or page.netloc:
        return BROWSER
    if page.path == _START_PATH and parse_qs(page.query).get("app") == ["1"]:
        return INSTALLED_APP
    return BROWSER


def on_phone(session_kind: str, user_agent: str | None) -> bool:
    """Whether a session of *session_kind* is the installed app on a phone."""
    return session_kind == INSTALLED_APP and _PHONE.search(user_agent or "") is not None
