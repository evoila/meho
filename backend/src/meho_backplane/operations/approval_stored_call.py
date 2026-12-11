# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Ask whether the call of a stored approval request can still run.

The row of a request does not always keep the call as the caller sent it:
a call with a secret input keeps its params, and a preview that shows such
an input, in the encrypted one-time store
(:mod:`~meho_backplane.operations.approval_handoff`). The check of an
operation that reads them
(:func:`~meho_backplane.operations.grant_approval.register_nobody_approves`)
must still see the call as it was sent. :func:`stored_call_cannot_run`
reads the store for it and leaves the stored copy in place, so the
approved run still finds it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import structlog

from meho_backplane.operations.approval_handoff import ApprovalHandoffError
from meho_backplane.operations.approval_handoff import read as read_handoff
from meho_backplane.operations.approval_resume_checks import card_of
from meho_backplane.operations.grant_approval import has_cannot_run_check, nobody_approves_reason

if TYPE_CHECKING:
    from meho_backplane.db.models import ApprovalRequest

__all__ = ["stored_call_cannot_run"]

_log = structlog.get_logger(__name__)


async def _kept_in_store(request: ApprovalRequest) -> dict[str, Any] | None:
    """What the encrypted one-time store keeps for *request*; ``None`` when it cannot be read."""
    from meho_backplane.db.engine import get_sessionmaker

    if request.execution_handle is None:
        return None
    try:
        async with get_sessionmaker()() as session:
            return await read_handoff(
                session, request.execution_handle, request.id, request.tenant_id
            )
    except ApprovalHandoffError:
        _log.warning(
            "approval_stored_call_unreadable",
            approval_request_id=str(request.id),
            op_id=request.op_id,
        )
        return None


async def stored_call_cannot_run(request: ApprovalRequest) -> str | None:
    """Why the call of the stored *request* cannot run now, or ``None`` (also with no check).

    The check gets the params and the preview of the call as the caller
    sent them and as MEHO built it: from the row, or from the encrypted
    one-time store when the row does not keep them. The store is only read
    for an operation that has such a check. When the stored copy cannot be
    read, the check gets what the row holds, and refuses a call it cannot
    verify. A card that is not an object counts as an empty one
    (:func:`~meho_backplane.operations.approval_resume_checks.card_of`).
    """
    if not has_cannot_run_check(request.op_id):
        return None
    params: Any = request.params
    card: Any = card_of(request)
    kept = await _kept_in_store(request)
    if kept is not None:
        params = kept.get("params")
        if "preview" in kept:
            card = {**card, "preview": kept["preview"]}
    return await nobody_approves_reason(request.op_id, card, params, request.tenant_id, stored=True)
