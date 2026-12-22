# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The operation lines of ``list_operation_groups`` (#4713).

The tool is registered with the ``group`` input, the ``operations`` and
``operations_more`` fields of each group, the ``note`` field of the answer,
and one line in the description
(:data:`~meho_backplane.operations._group_listing_operations.GROUP_OPERATIONS_LINE`).
"""

from __future__ import annotations

from typing import Any, Final

from meho_backplane.mcp.registry import ToolDefinition
from meho_backplane.operations._group_listing_operations import GROUP_OPERATIONS_LINE

__all__ = [
    "GROUP_INPUT_PROPERTY",
    "GROUP_NOTE_OUTPUT_PROPERTY",
    "GROUP_OPERATIONS_OUTPUT_PROPERTIES",
    "group_operations_for_settings",
]

_GROUP: Final = "group"
_NOTE: Final = "note"
_OPERATIONS: Final = "operations"
_OPERATIONS_MORE: Final = "operations_more"

#: The ``group`` input.
GROUP_INPUT_PROPERTY: Final[dict[str, Any]] = {
    _GROUP: {
        "type": ["string", "null"],
        "maxLength": 256,
        "description": "A `group_key`: list only this group.",
    },
}

#: The two fields each group gets.
GROUP_OPERATIONS_OUTPUT_PROPERTIES: Final[dict[str, Any]] = {
    _OPERATIONS: {
        "type": "array",
        "description": "Typed/multi-step ops in this group; use `op_id` for the contract.",
        "items": {
            "type": "object",
            "properties": {
                "op_id": {"type": "string"},
                "summary": {
                    "type": ["string", "null"],
                    "description": "Short summary line.",
                },
                "safety_level": {
                    "type": "string",
                    "enum": ["safe", "caution", "dangerous", "destructive"],
                },
                "requires_approval": {"type": "boolean"},
            },
            "required": ["op_id", "summary", "safety_level", "requires_approval"],
        },
    },
    _OPERATIONS_MORE: {
        "type": "integer",
        "minimum": 1,
        "description": "Omitted ops; find them with `search_operations` and `group`.",
    },
}

#: The ``note`` field of the answer.
GROUP_NOTE_OUTPUT_PROPERTY: Final[dict[str, Any]] = {
    _NOTE: {
        "type": "string",
        "description": "Set when `group` matches no shown group.",
    },
}


def group_operations_for_settings(definition: ToolDefinition) -> ToolDefinition:
    """Return ``list_operation_groups`` with :data:`GROUP_OPERATIONS_LINE` at the end."""
    description = definition.description.replace(GROUP_OPERATIONS_LINE, "")
    return definition.model_copy(update={"description": description + GROUP_OPERATIONS_LINE})
