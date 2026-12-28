# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Display and grouping helpers for the approvals review UI.

Pure presentation helpers separated from :mod:`render` so templates never
render raw unbounded warning loops, raw Python ``None``/microseconds, or
unbroken 40-character commit hashes.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from meho_backplane.operations.approval_chain_blocks import (
    CHAIN_BLOCK_REASON_TEXT,
    ChainBlock,
    ChainBlockReason,
    chain_block_message,
)

__all__ = [
    "format_release_label",
    "format_utc_timestamp",
    "group_chain_blocks",
]

_LEADING_FULL_SHA_RE = re.compile(r"^([0-9a-f]{40})(?=\s|$)")


def group_chain_blocks(blocks: Sequence[ChainBlock]) -> list[dict[str, Any]]:
    """Collapse repeated earlier blocked steps by ``(op_id, reason, waits_for)``.

    Preserves oldest-first order of first appearance. Two rows with the
    same ``op_id`` but different reasons or different ``waits_for`` request
    ids stay separate so no distinct warning is lost.
    """
    grouped: dict[tuple[str, ChainBlockReason, str | None], dict[str, Any]] = {}
    for block in blocks:
        waits_for = str(block.waits_for) if block.waits_for is not None else None
        key = (block.op_id, block.reason, waits_for)
        existing = grouped.get(key)
        if existing is not None:
            existing["count"] += 1
            continue
        grouped[key] = {
            "id": str(block.request_id),
            "op_id": block.op_id,
            "reason": block.reason.value,
            "reason_text": CHAIN_BLOCK_REASON_TEXT[block.reason],
            "waits_for": waits_for,
            "count": 1,
            "message": chain_block_message(block),
        }
    return list(grouped.values())


def format_release_label(release_id: str | None) -> str | None:
    """Shorten a leading 40-char git SHA in *release_id* to 12 chars for display.

    The full ``release_id`` stays on the ``title`` attribute so operators and
    audit scripts can still read the complete SHA on hover or in HTML.
    """
    if not release_id:
        return None
    return _LEADING_FULL_SHA_RE.sub(lambda m: m.group(1)[:12], release_id)


def format_utc_timestamp(value: datetime | None) -> str | None:
    """Format *value* as ``YYYY-MM-DD HH:MM:SS UTC`` (seconds precision)."""
    if value is None:
        return None
    utc_value = value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    return utc_value.strftime("%Y-%m-%d %H:%M:%S UTC")
