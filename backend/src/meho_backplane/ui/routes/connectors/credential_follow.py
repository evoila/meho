# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Where the waiting credential write of the card is now.

After a submit waits for approval, the credential card asks the server every
few seconds (``GET /ui/connectors/target/{name}/credential?approval=<id>&seen=<state>``).
:func:`follow_approval` reads the approval request and its run, the same way
the approvals page does (:func:`live_runs_for`), and names one state:

* ``waiting``   -- nobody decided yet. The card keeps asking.
* ``approved``  -- approved, and the write has not started yet. The card keeps asking.
* ``running``   -- approved, and the write runs now. The card keeps asking.
* ``stored``    -- the approved write ran. The card shows the new version.
* ``failed``    -- the approved write ran and failed.
* ``uncertain`` -- MEHO does not know if the approved write changed the secret.
* ``rejected`` / ``expired`` / ``withdrawn`` -- the write never ran.

The card follows only a request that writes the card's own mount and path.
These come from the preview of the request (``proposed_effect["preview"]``),
which holds no secret. Only the state is read. The params of the request (the
secret value) are never read here and never reach the page. No new table or field is needed.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Final

from meho_backplane.auth.operator import Operator
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import ApprovalRequest, ApprovalRequestStatus
from meho_backplane.operations.approval_queue import ApprovalNotFoundError, get_request
from meho_backplane.ui.routes.approvals.run_watch import live_runs_for

__all__ = ["POLL_STATES", "CardFollow", "follow_approval"]

_OP_PUT: Final[str] = "vault.kv.put"

#: The states in which the card keeps asking.
POLL_STATES: Final[frozenset[str]] = frozenset({"waiting", "approved", "running"})

_ENDED_WITHOUT_RUN: Final[dict[str, str]] = {
    ApprovalRequestStatus.REJECTED.value: "rejected",
    ApprovalRequestStatus.EXPIRED.value: "expired",
    ApprovalRequestStatus.WITHDRAWN.value: "withdrawn",
}
_UNCERTAIN_RUN_STATES: Final[frozenset[str]] = frozenset(
    {"uncertain", "started_no_result", "ended_no_result"}
)


@dataclass(frozen=True)
class CardFollow:
    """The approval request the card follows, and where it is now."""

    approval_id: str
    state: str

    @property
    def polling(self) -> bool:
        """True while the card must ask again."""
        return self.state in POLL_STATES


def _state_of_run(live: dict[str, object] | None) -> str:
    """Name the state of an approved request from its run (see :func:`live_run`)."""
    if live is None:
        return "running"
    result_state = str(live.get("result_state"))
    if result_state == "executed":
        return "stored"
    if result_state in _UNCERTAIN_RUN_STATES:
        return "uncertain"
    if result_state == "not_started":
        return "approved"
    if live.get("polling"):
        return "running"
    return "failed"


def _writes_path(row: ApprovalRequest, mount: str, path: str) -> bool:
    """True when the preview of *row* names the Vault *mount* and *path*."""
    effect = row.proposed_effect if isinstance(row.proposed_effect, dict) else {}
    preview = effect.get("preview")
    if not isinstance(preview, dict) or not mount or not path:
        return False
    row_mount, row_path = preview.get("mount"), preview.get("path")
    if not isinstance(row_mount, str) or not isinstance(row_path, str):
        return False
    return row_mount.strip("/") == mount.strip("/") and row_path.strip("/") == path.strip("/")


async def follow_approval(
    operator: Operator, approval_id: str, *, mount: str, path: str
) -> CardFollow | None:
    """Read the state of the card's approval request, in the operator's tenant.

    Returns ``None`` when *approval_id* is not a request id, is not found in
    the tenant, is not a ``vault.kv.put`` request, or does not write the
    card's *mount* and *path*. Then the card shows its plain state and stops
    asking.
    """
    try:
        request_id = uuid.UUID(approval_id)
    except ValueError:
        return None
    async with get_sessionmaker()() as db_session:
        try:
            row = await get_request(db_session, tenant_id=operator.tenant_id, request_id=request_id)
        except ApprovalNotFoundError:
            return None
    if row.op_id != _OP_PUT or not _writes_path(row, mount, path):
        return None
    if row.status == ApprovalRequestStatus.PENDING.value:
        return CardFollow(approval_id=str(row.id), state="waiting")
    ended = _ENDED_WITHOUT_RUN.get(row.status)
    if ended is not None:
        return CardFollow(approval_id=str(row.id), state=ended)
    live = (await live_runs_for(operator.tenant_id, [row])).get(row.id)
    return CardFollow(approval_id=str(row.id), state=_state_of_run(live))
