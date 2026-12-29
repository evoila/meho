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
    "AGENT_GUIDE_OUTPUT_PROPERTY",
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

#: The ``agent_guide`` field of the answer
#: (:mod:`meho_backplane.operations._connector_guides`).
AGENT_GUIDE_OUTPUT_PROPERTY: Final[dict[str, Any]] = {
    "agent_guide": {
        "type": "object",
        "description": "How-to guides of this connector; first page only, when one fits.",
        "properties": {
            "uri": {"type": "string", "description": "MCP resource with every `body` whole."},
            "guides": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
                        "title": {"type": "string"},
                        "when_to_use": {"type": "string"},
                        "applies_to": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "connector": {"type": "string"},
                                    "versions": {"type": "string"},
                                },
                                "required": ["connector", "versions"],
                            },
                        },
                        "body": {
                            "type": ["string", "null"],
                            "description": "Null when too long for this answer: read `uri`.",
                        },
                    },
                    "required": ["id", "title", "when_to_use", "applies_to", "body"],
                },
            },
            "guides_more": {
                "type": "integer",
                "minimum": 1,
                "description": "Guides left out here: read `uri`.",
            },
            "error": {
                "type": "string",
                "description": "Set when MEHO could not read the guides.",
            },
        },
        "required": ["uri"],
    },
}


def group_operations_for_settings(definition: ToolDefinition) -> ToolDefinition:
    """Return ``list_operation_groups`` with :data:`GROUP_OPERATIONS_LINE` at the end."""
    description = definition.description.replace(GROUP_OPERATIONS_LINE, "")
    return definition.model_copy(update={"description": description + GROUP_OPERATIONS_LINE})
