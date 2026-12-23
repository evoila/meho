# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The Mattermost form of the notice "An approval waits" (Markdown text)."""

from __future__ import annotations

from typing import Any, Final

from meho_backplane.chatops.channels import LINK_TITLE
from meho_backplane.chatops_notify.slack import NOTICE

__all__ = ["mattermost_payload"]

#: Characters that could end a Markdown link early.
_LINK_ESCAPES: Final = str.maketrans(
    {"(": "%28", ")": "%29", "<": "%3C", ">": "%3E", "\\": "%5C", " ": "%20"}
)


def mattermost_payload(page: str) -> dict[str, Any]:
    """The notice with the link *page*. It takes nothing about the request."""
    return {"text": f"{NOTICE}: [{LINK_TITLE}]({page.translate(_LINK_ESCAPES)})"}
