# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The next step of a call that the one who asked runs once after its approval.

An operation whose answer has a field that only the caller gets (for example
the handoff of ``secret.handoff.export``) waits for a second person's
approval, and the approval runs nothing. The one who asked then runs it
once (:func:`~meho_backplane.operations.approved_reveal.run_approved_call_for_requester`).

Each caller gets a next step that names only a way this caller has:

* REST and the command line: :func:`rest_cli_step` names the body field
  ``run_approved_request`` of ``POST /api/v1/operations/call`` and the flag
  ``meho operation call ... --approval <id>``.
* MCP ``call_operation``: :func:`mcp_step` names the input
  ``run_approved_request`` only while ``MCP_RUN_APPROVED_REQUEST`` is on.
  With it off, the text says that this tool cannot collect the answer.
* A hosted agent run gets the answer inside its wait. When the wait ended
  first, :data:`HOSTED_WAIT_ENDED_STEP` says to ask again with a new call.
* The approving person: :func:`approved_step`.

The answer of a call that waits for such an approval carries
``extras["requester_runs_once"] = True`` (:data:`REQUESTER_RUNS_ONCE`), so a
client can show its own step. On MCP the field is there only while
``MCP_RUN_APPROVED_REQUEST`` is on (:func:`with_mcp_step`).
"""

from __future__ import annotations

import uuid
from typing import Any, Final

from meho_backplane.settings import get_settings

__all__ = [
    "HOSTED_WAIT_ENDED_STEP",
    "REQUESTER_RUNS_ONCE",
    "RUN_APPROVED_REQUEST",
    "approved_step",
    "mcp_step",
    "rest_cli_step",
    "with_mcp_step",
]

#: The input that runs the caller's approved request once.
RUN_APPROVED_REQUEST: Final[str] = "run_approved_request"

#: The ``extras`` key of a waiting call that the one who asked runs once.
REQUESTER_RUNS_ONCE: Final[str] = "requester_runs_once"

#: The next step of a hosted agent whose wait ended before the approval.
HOSTED_WAIT_ENDED_STEP: Final[str] = (
    "The wait ended before the call ran, so its answer was not collected. "
    "This tool cannot collect it later. To run the operation, ask again "
    "with a new call."
)


def _minutes() -> int:
    return max(1, get_settings().approval_reveal_fetch_window_seconds // 60)


def rest_cli_step(request_id: uuid.UUID | str) -> str:
    """The next step on REST and on the command line."""
    return (
        f"After the approval the operation does not run by itself. Send the "
        f"same call once more with `{RUN_APPROVED_REQUEST}: {request_id}` in "
        f"`POST /api/v1/operations/call` (on the command line: "
        f"`meho operation call <connector> <op> --approval {request_id}`), "
        f"within {_minutes()} minutes of the approval. It runs once, and only "
        f"you get the answer."
    )


def mcp_step(request_id: uuid.UUID | str) -> str:
    """The next step on MCP ``call_operation``, by the ``MCP_RUN_APPROVED_REQUEST`` switch."""
    if get_settings().mcp_run_approved_request:
        return (
            f"After the approval the operation does not run by itself. Send "
            f"the same `connector_id` and `op_id` once more with "
            f"`{RUN_APPROVED_REQUEST}: {request_id}`, within {_minutes()} "
            f"minutes of the approval. It runs once, and only you get the answer."
        )
    return (
        "After the approval the operation does not run by itself, and this "
        "tool cannot collect its answer. The one who asked can send the call "
        f"again on the command line (`meho operation call <connector> <op> "
        f"--approval {request_id}`) or over REST (`{RUN_APPROVED_REQUEST}: "
        f"{request_id}` in `POST /api/v1/operations/call`)."
    )


def approved_step(request_id: uuid.UUID | str) -> str:
    """What the approving person reads: approved, nothing ran, who runs it and how."""
    mcp_way = (
        f", or MCP `call_operation` with `{RUN_APPROVED_REQUEST}: {request_id}`"
        if get_settings().mcp_run_approved_request
        else ""
    )
    return (
        f"Approved. The operation did not run. When a hosted agent run asked "
        f"and still waits, it runs in that wait. Else the one who asked runs "
        f"it once, within {_minutes()} minutes: the same call with "
        f"`{RUN_APPROVED_REQUEST}: {request_id}` in `POST /api/v1/operations/call`, "
        f"`meho operation call <connector> <op> --approval {request_id}`{mcp_way}. "
        f"Only the one who asked gets the answer."
    )


def with_mcp_step(answer: dict[str, Any]) -> dict[str, Any]:
    """*answer* with the MCP next step when it is a call that the one who asked runs once.

    ``extras["requester_runs_once"]`` stays on the MCP answer only while
    ``MCP_RUN_APPROVED_REQUEST`` is on: with it off, the MCP tool has no
    input that this field points to.
    """
    extras = answer.get("extras")
    if not isinstance(extras, dict) or not extras.get(REQUESTER_RUNS_ONCE):
        return answer
    request_id = extras.get("approval_request_id")
    if not request_id:
        return answer
    shown = {**extras, "next_step": mcp_step(str(request_id))}
    if not get_settings().mcp_run_approved_request:
        del shown[REQUESTER_RUNS_ONCE]
    return {**answer, "extras": shown}
