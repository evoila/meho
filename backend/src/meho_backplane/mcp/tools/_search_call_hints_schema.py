# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The call-hint fields in the ``search_operations`` output schema (#4331).

Each ranked hit carries ``required_params`` and ``target_required``
(:mod:`~meho_backplane.operations._search_call_hints`).
"""

from __future__ import annotations

from typing import Any, Final

from meho_backplane.mcp.registry import ToolDefinition

__all__ = [
    "CALL_HINT_PROPERTIES",
    "call_hints_schema_for_settings",
]

#: The two schema properties of a ranked hit.
CALL_HINT_PROPERTIES: Final[dict[str, Any]] = {
    "required_params": {
        "type": "array",
        "items": {"type": "string"},
        "description": "Required `params` names in order; use `op_id` for the full schema.",
    },
    "target_required": {
        "type": "boolean",
        "description": "True when `call_operation` needs a `target` name.",
    },
}


def call_hints_schema_for_settings(definition: ToolDefinition) -> ToolDefinition:
    """Return *definition* unchanged (call hints are always included)."""
    return definition
