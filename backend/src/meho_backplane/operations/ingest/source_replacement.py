# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Which earlier source of a connector a spec of an import replaces.

Each imported operation keeps the address of the file it came from (its
``spec:<address>`` tag). A second import that brings the same operation
from another address is refused as a clash (:exc:`OpIdCollision`). An
address goes stale easily: a path on the machine that ran the command line,
a temp folder. So a spec takes over the operations of an earlier source in
two cases:

1. **The same file.** The SHA-256 of the spec equals the one MEHO stored
   for the earlier source (:class:`~meho_backplane.db.models.SpecProvenance`).
2. **A person names it.** :attr:`SpecSource.replaces` holds the earlier
   address. Only a person may do this: a call with an agent, service or
   runner login is refused (:func:`ensure_person_may_replace`).

The import then updates those operations, keeps what people set on them
(the same rules as any second import), and stores the new address. Two
different sources that define the same operation still clash.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from meho_backplane.auth.operator import Operator, is_human_principal
from meho_backplane.db.models import EndpointDescriptor, SpecProvenance
from meho_backplane.operations.ingest._upsert import same_source, source_of_tags
from meho_backplane.operations.ingest.api_schemas import SpecSource
from meho_backplane.operations.ingest.spec_provenance import load_spec_provenance

__all__ = [
    "REPLACE_NEEDS_PERSON",
    "ensure_person_may_replace",
    "forget_replaced_provenance",
    "replaced_sources",
]

#: The refusal text when a login that is not a person sets ``replaces``.
REPLACE_NEEDS_PERSON = (
    "Only a person can say which earlier source a spec replaces. "
    "Run the import with your own login: in the web console, or with "
    "'meho connector ingest --replaces <earlier address>'."
)


def ensure_person_may_replace(operator: Operator, specs: Sequence[SpecSource]) -> None:
    """Refuse a spec with ``replaces`` from an agent, service or runner login.

    Raises :class:`PermissionError` (HTTP 403 at the REST route).
    """
    if any(spec.replaces for spec in specs) and not is_human_principal(operator):
        raise PermissionError(REPLACE_NEEDS_PERSON)


async def replaced_sources(
    session: AsyncSession,
    *,
    tenant_id: UUID | None,
    product: str,
    version: str,
    impl_id: str,
    specs: Sequence[tuple[SpecSource, str]],
) -> dict[str, frozenset[str]]:
    """Map each spec's address to the earlier sources it replaces.

    *specs* holds each spec with the SHA-256 of its bytes. An earlier source
    is replaced when MEHO stored the same SHA-256 for it under another
    address, or when the spec names it in ``replaces``. A spec that replaces
    nothing has no entry.
    """
    stored = await load_spec_provenance(
        session, tenant_id=tenant_id, product=product, version=version, impl_id=impl_id
    )
    result: dict[str, frozenset[str]] = {}
    for spec, sha256 in specs:
        earlier = {
            row.uri for row in stored if row.sha256 == sha256 and not same_source(row.uri, spec.uri)
        }
        if spec.replaces and not same_source(spec.replaces, spec.uri):
            earlier.add(spec.replaces)
        if earlier:
            result[spec.uri] = frozenset(earlier)
    return result


async def forget_replaced_provenance(
    sessionmaker: async_sessionmaker[AsyncSession],
    *,
    tenant_id: UUID | None,
    product: str,
    version: str,
    impl_id: str,
    replaced: Mapping[str, frozenset[str]],
) -> None:
    """Delete the stored checksum of each replaced source that no operation still uses.

    An earlier source keeps its row while an operation of the connector still
    carries its address, for example an operation the new file no longer has.
    Runs after the import committed, in its own transaction, like
    :func:`~meho_backplane.operations.ingest.spec_provenance.upsert_spec_provenance`.
    """
    earlier = set().union(*replaced.values()) if replaced else set()
    if not earlier:
        return
    async with sessionmaker() as session:
        scope = [
            EndpointDescriptor.product == product,
            EndpointDescriptor.version == version,
            EndpointDescriptor.impl_id == impl_id,
            EndpointDescriptor.source_kind == "ingested",
            EndpointDescriptor.tenant_id.is_(None)
            if tenant_id is None
            else EndpointDescriptor.tenant_id == tenant_id,
        ]
        in_use = {
            source
            for (tags,) in (await session.execute(select(EndpointDescriptor.tags).where(*scope)))
            if (source := source_of_tags(tags or [])) is not None
        }
        unused = [uri for uri in earlier if not any(same_source(uri, s) for s in in_use)]
        stored = await load_spec_provenance(
            session, tenant_id=tenant_id, product=product, version=version, impl_id=impl_id
        )
        gone = [row.id for row in stored if any(same_source(row.uri, uri) for uri in unused)]
        if not gone:
            return
        await session.execute(delete(SpecProvenance).where(SpecProvenance.id.in_(gone)))
        await session.commit()
