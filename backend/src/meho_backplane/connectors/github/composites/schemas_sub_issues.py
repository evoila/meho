# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Schemas and guidance of the two sub-issue composites.

* ``gh.composite.sub_issue_add`` links a child that has no parent.
* ``gh.composite.sub_issue_move`` moves a child that has a parent under a
  new parent.

Both wrap ``POST /repos/{owner}/{repo}/issues/{issue_number}/sub_issues``;
the move sends ``replace_parent=true``. The handlers are in
:mod:`._sub_issues`.
"""

from __future__ import annotations

from typing import Any

__all__ = [
    "SUB_ISSUE_ADD_PARAMETER_SCHEMA",
    "SUB_ISSUE_ADD_RESPONSE_SCHEMA",
    "SUB_ISSUE_MOVE_LLM_INSTRUCTIONS",
    "SUB_ISSUE_MOVE_PARAMETER_SCHEMA",
    "SUB_ISSUE_MOVE_RESPONSE_SCHEMA",
]

_PROPERTIES: dict[str, Any] = {
    "owner": {
        "type": "string",
        "minLength": 1,
        "description": (
            "The repository owner (user or org login). Must match the target's repository."
        ),
    },
    "repo": {
        "type": "string",
        "minLength": 1,
        "description": (
            "The repository name, without the owner. Must match the target's repository."
        ),
    },
    "issue_number": {
        "type": "integer",
        "minimum": 1,
        "description": "The parent issue's number (the ``#N`` the sub-issue is linked under).",
    },
    "sub_issue_number": {
        "type": "integer",
        "minimum": 1,
        "description": (
            "The number of the issue to link under the parent. It must be an issue "
            "(not a pull request) of the same repository. MEHO reads its database id."
        ),
    },
}

_REQUIRED: list[str] = ["owner", "repo", "issue_number", "sub_issue_number"]

_MOVE_EXAMPLE: dict[str, Any] = {
    "owner": "<owner>",
    "repo": "<repo>",
    "issue_number": 80,
    "sub_issue_number": 88,
}

SUB_ISSUE_ADD_PARAMETER_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object",
    "additionalProperties": False,
    "required": _REQUIRED,
    "properties": {
        **_PROPERTIES,
        "replace_parent": {
            "type": "boolean",
            "description": (
                "Not taken: any value is refused. To move a sub-issue that already "
                "has a parent, call gh.composite.sub_issue_move."
            ),
        },
    },
    "description": (
        "Parameters for gh.composite.sub_issue_add. Wraps "
        "POST /repos/{owner}/{repo}/issues/{issue_number}/sub_issues."
    ),
}

SUB_ISSUE_MOVE_PARAMETER_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object",
    "additionalProperties": False,
    "required": _REQUIRED,
    "properties": _PROPERTIES,
    "examples": [_MOVE_EXAMPLE],
    "description": (
        "Parameters for gh.composite.sub_issue_move. Wraps "
        "POST /repos/{owner}/{repo}/issues/{issue_number}/sub_issues with "
        "replace_parent=true. The old parent can be in another repository."
    ),
}


def _response_schema(status: str, description: str) -> dict[str, Any]:
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "required": ["parent", "parent_number", "sub_issue_number", "sub_issue_id", "status"],
        "properties": {
            "parent": {
                "description": (
                    "The parent issue payload GitHub returns (201). Surfaced verbatim so "
                    "the caller can read the updated ``sub_issues_summary`` count."
                ),
            },
            "parent_number": {"type": "integer", "description": "Echo of the parent issue number."},
            "sub_issue_number": {
                "type": "integer",
                "description": "Echo of the linked sub-issue number.",
            },
            "sub_issue_id": {
                "type": "integer",
                "description": "The linked sub-issue's database id, as MEHO read it.",
            },
            "status": {
                "type": "string",
                "enum": [status],
                "description": f"Always ``{status}`` on success.",
            },
        },
        "description": description,
    }


SUB_ISSUE_ADD_RESPONSE_SCHEMA: dict[str, Any] = _response_schema(
    "linked", "The parent issue after the sub-issue was linked."
)

SUB_ISSUE_MOVE_RESPONSE_SCHEMA: dict[str, Any] = _response_schema(
    "moved", "The new parent issue after the sub-issue was moved under it."
)

SUB_ISSUE_MOVE_LLM_INSTRUCTIONS: dict[str, Any] = {
    "when_to_call": (
        "Call only when a person asks to move an issue that already has a parent under "
        "another parent. For an issue with no parent, call `gh.composite.sub_issue_add`."
    ),
    "preconditions": (
        "owner and repo must be the target's own repository, and the new parent and the "
        "child must both be issues there. The old parent can be in another repository. "
        "The move takes the child away from its old parent, and MEHO cannot always link "
        "it back, so the move cannot be undone. Read the old parent first with "
        "`gh.composite.issue_view` and report it."
    ),
    "output_shape": "{status: 'moved', parent_number, sub_issue_number, sub_issue_id, parent}.",
    "next_step": "Report the new parent and the old parent the child left.",
}
