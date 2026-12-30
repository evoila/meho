# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Treat an empty or blank optional text argument of a read tool as "not given" (#4110).

Small models fill unused filters with ``""``, and a filter on empty text
silently matches nothing. MCP ``tools/call`` and the hosted agent tools both
use this function before the schema check, so the same call gets the same
answer on both.
"""

from __future__ import annotations

from typing import Any

__all__ = ["drop_empty_optional_text"]


def drop_empty_optional_text(arguments: dict[str, Any], schema: dict[str, Any]) -> dict[str, Any]:
    """Return *arguments* without top-level optional values that are empty or blank text.

    A key the schema lists in its top-level ``required`` stays, so an
    empty required field is still refused by the schema check.
    """
    required = set(schema.get("required", ()))
    return {
        key: value
        for key, value in arguments.items()
        if key in required or not (isinstance(value, str) and not value.strip())
    }
