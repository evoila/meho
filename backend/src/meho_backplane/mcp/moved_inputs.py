# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The next step for a call that sends an input which moved to another tool.

``call_operation`` had ``run_id`` and ``wait_seconds`` before
``check_operation_run`` was a tool of its own.
"""

from __future__ import annotations

from typing import Any, Final

__all__ = ["moved_inputs_hint"]

_MOVED_INPUTS: Final[frozenset[str]] = frozenset({"run_id", "wait_seconds"})


def moved_inputs_hint(tool: str, arguments: dict[str, Any]) -> str:
    """The next step for a ``call_operation`` call that tries to check a run, or ``""``.

    A client can still hold the tool list from before the split. The refusal
    then names the tool that does the job. It repeats no value of the call.
    """
    if tool != "call_operation" or _MOVED_INPUTS.isdisjoint(arguments):
        return ""
    return (
        ". Nothing ran. To check a call that runs in the background, call "
        "`check_operation_run` with only `run_id` and, if you want to wait, `wait_seconds`"
    )
