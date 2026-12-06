# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The copies of one connector id that a person can pick.

One connector id can be stored in more than one copy: the tenant's own
import, an install-wide import, and a tenant copy under a former product
name. The review read of such an id answers ``409`` until the caller names
the copy with ``prefer`` (``tenant``, ``builtin`` or ``legacy``). The
console lists the copies of :func:`find_copies` and sends the ``prefer``
value of the one the person picks.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Literal

from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.operations.ingest._internals import (
    ConnectorScope,
    legacy_tenant_products,
    scope_has_rows,
)

__all__ = ["ConnectorCopy", "CopyName", "find_copies"]

#: The ``prefer`` value that names one copy.
CopyName = Literal["tenant", "builtin", "legacy"]


@dataclass(frozen=True)
class ConnectorCopy:
    """One stored copy of a connector id: its ``prefer`` value and its product name."""

    prefer: CopyName
    product: str


async def find_copies(session: AsyncSession, scope: ConnectorScope) -> list[ConnectorCopy]:
    """The copies of the id of *scope* that hold rows: tenant, install-wide, former name.

    *scope* is the tenant scope of the person (its ``tenant_id`` is the
    person's tenant, or ``None`` for an install-only read). The tenant copy
    and a copy under a former product name are read in that tenant only.
    """
    copies: list[ConnectorCopy] = []
    if scope.tenant_id is not None:
        if await scope_has_rows(session, scope):
            copies.append(ConnectorCopy(prefer="tenant", product=scope.product))
        former = await legacy_tenant_products(session, scope)
        if former:
            copies.append(ConnectorCopy(prefer="legacy", product=former[0]))
    if await scope_has_rows(session, replace(scope, tenant_id=None)):
        copies.append(ConnectorCopy(prefer="builtin", product=scope.product))
    return copies
