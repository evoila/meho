# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The ``include_raw`` input of the two discovery tools (#4712).

``search_operations`` and ``list_operation_groups`` are registered with the
``include_raw`` input, the ``raw_operations`` output field and one line in
the description that names the flag
(:data:`~meho_backplane.operations._search_typed_first.INCLUDE_RAW_LINE`).
:func:`include_raw_for_settings` ensures that line stays at the end of the
description even when a short tool text replaced the description.
"""

from __future__ import annotations

from typing import Any, Final

from meho_backplane.mcp.registry import ToolDefinition
from meho_backplane.operations._search_typed_first import INCLUDE_RAW_LINE

__all__ = [
    "GROUPS_RAW_OUTPUT_PROPERTY",
    "INCLUDE_RAW_INPUT_PROPERTY",
    "SEARCH_RAW_OUTPUT_PROPERTY",
    "include_raw_for_settings",
]

_INCLUDE_RAW: Final = "include_raw"
_RAW_OPERATIONS: Final = "raw_operations"

#: The input property, the same on both tools.
INCLUDE_RAW_INPUT_PROPERTY: Final[dict[str, Any]] = {
    _INCLUDE_RAW: {
        "type": "boolean",
        "default": False,
        "description": "Also show raw vendor API ops (default: typed/multi-step).",
    },
}


def _raw_output(count_field: str, count_text: str) -> dict[str, Any]:
    return {
        _RAW_OPERATIONS: {
            "type": "object",
            "description": "Whether raw ops are shown and why.",
            "properties": {
                "included": {"type": "boolean"},
                count_field: {"type": "integer", "minimum": 0, "description": count_text},
                "note": {"type": ["string", "null"]},
            },
            "required": ["included", count_field, "note"],
        },
    }


#: The ``raw_operations`` output field of a ranked search.
SEARCH_RAW_OUTPUT_PROPERTY: Final[dict[str, Any]] = _raw_output(
    "hidden_matches", "Hidden raw ops matching query."
)

#: The ``raw_operations`` output field of a group listing.
GROUPS_RAW_OUTPUT_PROPERTY: Final[dict[str, Any]] = _raw_output(
    "hidden_groups", "Hidden raw-only groups."
)


def include_raw_for_settings(definition: ToolDefinition) -> ToolDefinition:
    """Return *definition* with :data:`INCLUDE_RAW_LINE` at the end of its description."""
    description = definition.description.replace(INCLUDE_RAW_LINE, "")
    return definition.model_copy(update={"description": description + INCLUDE_RAW_LINE})
