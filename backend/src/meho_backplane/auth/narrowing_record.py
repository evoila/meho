# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""What ties a caller to the permission restrictions an admin set for it.

A :class:`NarrowingRecord` holds only facts that MEHO checked or made
itself: the sign-in session and the login client of the checked token, the
agent of a hosted run, and the id of that run. No request header and no
tool argument is part of it, so a caller cannot leave one out to lose a
restriction.

The restrictions are in ``permission_narrowing``. The check is
:mod:`meho_backplane.operations.narrowing`.
"""

from __future__ import annotations

from typing import Final, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict

__all__ = ["AGENT_RUN", "CLIENT", "SESSION", "UNRECORDED", "BoundTo", "NarrowingRecord"]

BoundTo = Literal["session", "agent_run", "client"]

#: One sign-in: the hash of the token's ``sid``, as the audit rows show it (``sid_hash``).
SESSION: Final[BoundTo] = "session"
#: One hosted agent run, by its id. It also holds for the runs that run starts.
AGENT_RUN: Final[BoundTo] = "agent_run"
#: One login client (the token's ``azp`` or ``client_id``), for example the login of
#: a gateway, or the agent of a hosted run.
CLIENT: Final[BoundTo] = "client"


class NarrowingRecord(BaseModel):
    """The facts a restriction can be bound to, for one caller.

    *ids* are the restrictions that held when the caller asked for an
    approval; each must still hold when the approved call runs. *recorded*
    is ``False`` for an approval request that does not say what its caller
    was bound to.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    keys: tuple[tuple[BoundTo, str], ...] = ()
    ids: tuple[UUID, ...] = ()
    recorded: bool = True

    def merged(self, other: NarrowingRecord) -> NarrowingRecord:
        """Both records in one: what holds for either holds for the result."""
        return NarrowingRecord(
            keys=tuple(sorted({*self.keys, *other.keys})),
            ids=tuple(sorted({*self.ids, *other.ids})),
            recorded=self.recorded and other.recorded,
        )


#: The record of an approval request that has none, or one MEHO cannot read.
UNRECORDED: Final[NarrowingRecord] = NarrowingRecord(recorded=False)
