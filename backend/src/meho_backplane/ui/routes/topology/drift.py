# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Reads the ``?drift=`` value of the estate page: since when to show changes.

The value is ``1h``, ``24h``, ``7d``, ``30d``, or an ISO-8601 timestamp clamped to
30 days. :mod:`meho_backplane.topology.drift` works out what changed.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Final

__all__ = [
    "DRIFT_PRESET_LABELS",
    "DRIFT_PRESET_WINDOWS",
    "MAX_DRIFT_LOOKBACK",
    "parse_drift_window",
]

DRIFT_PRESET_WINDOWS: Final[dict[str, timedelta]] = {
    "1h": timedelta(hours=1),
    "24h": timedelta(hours=24),
    "7d": timedelta(days=7),
    "30d": timedelta(days=30),
}

DRIFT_PRESET_LABELS: Final[dict[str, str]] = {
    "1h": "Last 1 hour",
    "24h": "Last 24 hours",
    "7d": "Last 7 days",
    "30d": "Last 30 days",
}

MAX_DRIFT_LOOKBACK: Final[timedelta] = timedelta(days=30)


def _as_utc(dt: datetime) -> datetime:
    """Normalize a naive or offset-aware datetime to UTC."""
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def parse_drift_window(
    raw: str | None,
    *,
    now: datetime | None = None,
) -> tuple[str, datetime | None]:
    """Parse a ``?drift=`` query value into ``(canonical_label, cutoff_utc)``.

    Accepts preset keys (``1h``, ``24h``, ``7d``, ``30d``) or an ISO-8601
    timestamp. Unknown, empty, future, or present timestamps return
    ``("", None)`` so the caller can tell that there is no window. ISO-8601
    timestamps older than :data:`MAX_DRIFT_LOOKBACK` (30 days) are clamped to
    that ceiling.
    """
    if not raw or not raw.strip():
        return "", None
    token = raw.strip()
    if "T" in token:
        # The "+" of "+00:00" is a space when a person types it in an address.
        token = token.replace(" ", "+")
    ref_now = _as_utc(now) if now is not None else datetime.now(UTC)
    if token in DRIFT_PRESET_WINDOWS:
        return token, ref_now - DRIFT_PRESET_WINDOWS[token]
    try:
        parsed = datetime.fromisoformat(token.replace("Z", "+00:00"))
        parsed = _as_utc(parsed)
    except (ValueError, OverflowError):
        return "", None
    if parsed >= ref_now:
        return "", None
    min_since = ref_now - MAX_DRIFT_LOOKBACK
    if parsed < min_since:
        parsed = min_since
    return parsed.isoformat(), parsed
