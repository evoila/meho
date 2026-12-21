# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Legacy registry for ops that previously waited on a preview switch."""

from __future__ import annotations

__all__ = ["preview_needs_switch", "register_preview_needs_switch"]

_OPS: set[str] = set()


def register_preview_needs_switch(op_id: str) -> None:
    """Record *op_id* in the legacy preview-switch registry."""
    _OPS.add(op_id)


def preview_needs_switch(op_id: str) -> bool:
    """True when *op_id* is recorded in the legacy preview-switch registry."""
    return op_id in _OPS
