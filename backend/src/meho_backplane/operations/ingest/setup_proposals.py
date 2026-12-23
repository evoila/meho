# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Read and delete the proposals of imported operations.

A proposal (:class:`~meho_backplane.db.models.OperationSetupProposal`) is a
set of answers for one imported operation that nobody on this install has
confirmed. No decision reads it: it only shows a person what another install
answered. An import with a setup file writes them
(:mod:`~meho_backplane.operations.ingest.setup_file_import`).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.db.models import EndpointDescriptor, OperationSetupProposal
from meho_backplane.operations.ingest._internals import ConnectorScope
from meho_backplane.operations.ingest.payload import ConnectorReviewProposal

__all__ = ["drop_proposal", "load_proposals"]


async def drop_proposal(session: AsyncSession, descriptor_id: UUID) -> None:
    """Delete the proposal of one operation: an import changed the operation."""
    await session.execute(
        delete(OperationSetupProposal).where(OperationSetupProposal.descriptor_id == descriptor_id)
    )


async def load_proposals(
    session: AsyncSession, scope: ConnectorScope, *, with_agent_instructions: bool
) -> Mapping[UUID, ConnectorReviewProposal]:
    """The proposals of the operations of exactly *scope*, by descriptor id.

    The agent instructions are left out unless *with_agent_instructions*:
    only a tenant Admin may read those of an operation.
    """
    stmt = (
        select(OperationSetupProposal)
        .join(EndpointDescriptor, EndpointDescriptor.id == OperationSetupProposal.descriptor_id)
        .where(
            EndpointDescriptor.product == scope.product,
            EndpointDescriptor.version == scope.version,
            EndpointDescriptor.impl_id == scope.impl_id,
            EndpointDescriptor.tenant_id.is_(None)
            if scope.tenant_id is None
            else EndpointDescriptor.tenant_id == scope.tenant_id,
        )
    )
    return {
        row.descriptor_id: _shown(row, with_agent_instructions=with_agent_instructions)
        for row in (await session.execute(stmt)).scalars()
    }


def _shown(
    row: OperationSetupProposal, *, with_agent_instructions: bool
) -> ConnectorReviewProposal:
    answers: dict[str, Any] = dict(row.answers)
    if not with_agent_instructions:
        answers["llm_instructions"] = None
    return ConnectorReviewProposal(
        source=row.source,
        created_at=row.created_at,
        enabled_at_source=row.enabled_at_source,
        **answers,
    )
