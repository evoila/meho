# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The copies of one connector id that a person can pick.

One connector id can be stored in more than one copy: the tenant's own
import, an install-wide import, and a tenant copy under a former product
name. The console lists the copies of :func:`find_copies` when there are
two or more, and sends the ``prefer`` value (``tenant``, ``builtin`` or
``legacy``) of the one the person picks. :func:`loaded_copy` names the copy
a read resolved to, so the drawer labels what it loaded, not what was asked.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.operations.ingest._internals import (
    ConnectorScope,
    legacy_tenant_products,
    scope_has_rows,
)
from meho_backplane.operations.ingest.parser import parse_connector_id

__all__ = [
    "ConnectorCopy",
    "CopyName",
    "find_copies",
    "loaded_copy",
    "op_policy_is_shared",
    "tenant_holds_copy",
]

#: The ``prefer`` value that names one copy.
CopyName = Literal["tenant", "builtin", "legacy"]


@dataclass(frozen=True)
class ConnectorCopy:
    """One stored copy of a connector id: its ``prefer`` value and its product name."""

    prefer: CopyName
    product: str


async def tenant_holds_copy(session: AsyncSession, scope: ConnectorScope) -> bool:
    """Whether the tenant of *scope* holds its own copy of the connector.

    A group or an operation of the connector with the tenant's id counts.
    The console review drawer (through :func:`find_copies`) and its write of
    a tenant setting
    (:meth:`~meho_backplane.operations.ingest.service.ReviewService.set_shown_tenant_setting`)
    both ask this function, so the write refuses exactly where the page
    shows no tenant switch.
    """
    return scope.tenant_id is not None and await scope_has_rows(session, scope)


async def find_copies(session: AsyncSession, scope: ConnectorScope) -> list[ConnectorCopy]:
    """The copies of the id of *scope* that hold rows: tenant, install-wide, former name.

    *scope* is the tenant scope of the person (its ``tenant_id`` is the
    person's tenant, or ``None`` for an install-only read). The tenant copy
    and a copy under a former product name are read in that tenant only.
    """
    copies: list[ConnectorCopy] = []
    if scope.tenant_id is not None:
        if await tenant_holds_copy(session, scope):
            copies.append(ConnectorCopy(prefer="tenant", product=scope.product))
        former = await legacy_tenant_products(session, scope)
        if former:
            copies.append(ConnectorCopy(prefer="legacy", product=former[0]))
    if await scope_has_rows(session, replace(scope, tenant_id=None)):
        copies.append(ConnectorCopy(prefer="builtin", product=scope.product))
    return copies


def op_policy_is_shared(copies: list[ConnectorCopy]) -> bool:
    """Whether a stored risk level or approval setting holds for more than one of *copies*.

    The rule is stored for the product, version, implementation and
    operation in the tenant, so it holds for the tenant copy and the
    install-wide copy alike. A copy under a former product name has a
    product name of its own, so a rule stored for the other copies does not
    hold for it.
    """
    return sum(1 for copy in copies if copy.prefer != "legacy") > 1


def loaded_copy(connector_id: str, tenant_id: UUID | None, product: str) -> CopyName:
    """The ``prefer`` value of the copy a read of *connector_id* loaded.

    *tenant_id* and *product* are those of the loaded rows. ``prefer=tenant``
    loads a copy under a former product name when the tenant has no current
    copy, so the name comes from the rows, not from the request.
    """
    if tenant_id is None:
        return "builtin"
    return "tenant" if product == parse_connector_id(connector_id)[0] else "legacy"
