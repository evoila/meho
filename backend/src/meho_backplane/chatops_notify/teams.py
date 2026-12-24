# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The Teams Workflows form of the notice "An approval waits" (Adaptive Card)."""

from __future__ import annotations

from typing import Any

from meho_backplane.chatops.channels import teams_card_message
from meho_backplane.chatops_notify.slack import NOTICE

__all__ = ["teams_payload"]


def teams_payload(page: str) -> dict[str, Any]:
    """The notice with the link *page*. It takes nothing about the request."""
    return teams_card_message(NOTICE, page)
