# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Phase 2 of a dispatch: decide if the call runs, waits for a person, or is refused."""

from __future__ import annotations

from typing import Any

from meho_backplane.auth.operator import Operator
from meho_backplane.db.models import EndpointDescriptor
from meho_backplane.operations._preview_steps import agent_acts as _agent_acts
from meho_backplane.operations._preview_steps import agent_step_refusal
from meho_backplane.operations.composite import COMPOSITE_DEPTH_TOP_LEVEL, composite_depth_var
from meho_backplane.operations.secondary_target_policy import approved_requester_sub


async def _agent_step_refusal(
    *, operator: Operator, descriptor: EndpointDescriptor, connector_id: str, target: Any
) -> str | None:
    """Refuse a multi-step call up front when the agent may not run a write step.

    A write step with no grant (#6189), or with a ``deny`` grant (#6285),
    or a multi-step operation that changes something and declares no
    steps (#6298). Run before the call waits for approval. An approved
    call is checked again by :func:`approved_step_refusal` (#6314).

    Only for an agent and only at the top level: the steps of the call are
    checked here, with the same list the preview checks, so the call never
    stops half-way at a step the agent's grants refuse.
    """
    if not _agent_acts(operator) or composite_depth_var.get() != COMPOSITE_DEPTH_TOP_LEVEL:
        return None
    return await agent_step_refusal(
        operator=operator, descriptor=descriptor, connector_id=connector_id, target=target
    )


def _requester_runs_approved_call(operator: Operator) -> bool:
    """True when the requester of an approved call runs it, not a reviewer.

    The agent's own resume and a hosted agent run (:func:`_agent_acts`), and
    the requester's re-run of a failed approved call, which binds the
    requester of the row (:func:`approved_requester_sub`). A reviewer who
    runs the call from an approvals surface is not the requester.
    """
    return _agent_acts(operator) or approved_requester_sub() == operator.sub
