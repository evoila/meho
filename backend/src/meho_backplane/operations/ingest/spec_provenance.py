# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Read durable spec-ingest provenance (#2291).

One :class:`~meho_backplane.db.models.SpecProvenance` row (the checksum
row) per accepted spec ingest, keyed on the connector triple + audit
``uri`` within a tenant scope. The register phase writes a row per spec
in the import's own transaction, under the connector lock, right after
the spec's operations
(:func:`~meho_backplane.operations.ingest.source_replacement.record_source`).
So a refused import rolls back its checksum rows with its operations.
A re-import of the same spec updates the row in place (new ``sha256`` +
``ingested_at``); the ``(scope, uri)`` natural key is the dedup axis.
The review service reads the rows back to surface provenance on
:class:`~meho_backplane.operations.ingest.payload.ConnectorReviewPayload`.
"""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.db.models import SpecProvenance

__all__ = [
    "load_spec_provenance",
]


async def load_spec_provenance(
    session: AsyncSession,
    *,
    tenant_id: UUID | None,
    product: str,
    version: str,
    impl_id: str,
) -> list[SpecProvenance]:
    """Return every provenance row for a connector scope, ordered by ``uri``.

    Scoped exactly like the resolved review scope: ``tenant_id IS NULL``
    reads the built-in/global rows, a tenant UUID reads that tenant's
    rows. Deterministic ``uri`` ordering keeps the review payload stable
    across calls. Runs on the caller-owned session so it shares the
    review render's transaction snapshot.
    """
    stmt = select(SpecProvenance).where(
        SpecProvenance.product == product,
        SpecProvenance.version == version,
        SpecProvenance.impl_id == impl_id,
    )
    if tenant_id is None:
        stmt = stmt.where(SpecProvenance.tenant_id.is_(None))
    else:
        stmt = stmt.where(SpecProvenance.tenant_id == tenant_id)
    stmt = stmt.order_by(SpecProvenance.uri)
    return list((await session.execute(stmt)).scalars().all())
