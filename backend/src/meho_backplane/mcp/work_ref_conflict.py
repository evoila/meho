# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Refuse a ``tools/call`` whose ``work_ref`` differs from the request header.

A gateway in front of MEHO sends the ticket id of the run it admitted in the
``Meho-Work-Ref`` header. A run approval covers the calls of one ticket id
(:mod:`meho_backplane.operations.run_approval_gate`). The ``work_ref``
argument is written by the model. If it could replace the header, a call of
one run could use the approval of another run.

So the header and the argument must name the same ticket id. The check runs in
:func:`meho_backplane.mcp.handlers.handle_tools_call`, before the tool, for
every tool that is not a read. A read tool uses ``work_ref`` as a search
filter: it binds nothing, so a search for another ticket stays allowed.
"""

from __future__ import annotations

from typing import Any, Final

from meho_backplane.operations._audit import work_ref_var
from meho_backplane.work_ref import WorkRefError, normalize_work_ref

__all__ = ["WORK_REF_CONFLICT_REASON", "WORK_REF_CONFLICT_TEXT", "work_ref_conflicts"]

WORK_REF_CONFLICT_REASON: Final[str] = "work_ref_conflict"

#: Names neither ticket id: the caller may not know the one in the header.
WORK_REF_CONFLICT_TEXT: Final[str] = (
    "work_ref is not the ticket id in the Meho-Work-Ref header of this request. "
    "Leave work_ref out to use the ticket id of the header, or send the same id."
)


def work_ref_conflicts(op_class: str, arguments: dict[str, Any]) -> bool:
    """True when a tool that is not a read names another ticket id than the header.

    Both ids are compared after cleaning, so white space at the ends or
    another Unicode form is no conflict. An argument that breaks the ticket id
    rule is left to the tool, which refuses it and names the rule.
    """
    header = work_ref_var.get()
    argument = arguments.get("work_ref")
    if op_class == "read" or header is None or not isinstance(argument, str):
        return False
    try:
        return normalize_work_ref(argument) != header
    except WorkRefError:
        return False
