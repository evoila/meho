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
    "CAPABILITY_LABELS_PROPERTY",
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


#: The schema property of a ranked hit and of the call contract.
CAPABILITY_LABELS_PROPERTY: Final[dict[str, Any]] = {
    "capability_labels": {
        "type": "array",
        "items": {"type": "string"},
        "description": (
            "Labels that equal operations of other connectors share. Search with one as the "
            "`query`. A label grants no access. Left out when there is none."
        ),
    },
}


def call_hints_schema_for_settings(definition: ToolDefinition) -> ToolDefinition:
    """Return *definition* unchanged (call hints are always included)."""
    return definition
