# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The Slack form of the notice "An approval waits" (Block Kit)."""

from __future__ import annotations

from typing import Any, Final

__all__ = ["NOTICE", "slack_payload"]

#: The whole text of a notice. ``docs/decisions/2026-12-22-chat-channel-disclosure.md``
#: allows these words and the link, nothing else.
NOTICE: Final = "An approval waits"
_LINK_TITLE: Final = "Open the approvals page"


def slack_payload(page: str) -> dict[str, Any]:
    """The notice with the link *page*. It takes nothing about the request.

    The link is text and not a button: a Slack button also sends a click
    back to the Slack app, and MEHO reads nothing from the chat.
    """
    link = page.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("|", "%7C")
    return {
        # Slack shows this text in notifications and to screen readers.
        "text": f"{NOTICE}: {link}",
        "blocks": [
            {"type": "section", "text": {"type": "plain_text", "text": NOTICE}},
            {"type": "section", "text": {"type": "mrkdwn", "text": f"<{link}|{_LINK_TITLE}>"}},
        ],
    }
