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

One source has one name: ``a.yaml`` and ``spec:a.yaml`` are the same
source (:func:`~meho_backplane.operations.ingest._upsert.source_identity`),
also for checksum rows stored earlier under both spellings. The import
reads the checksums (:func:`sources_replaced_by`), stores the new ones
(:func:`record_source`) and removes the unused ones
(:func:`forget_unused_sources`) in its own transaction, under the
connector lock it holds while it writes the operations
(:func:`~meho_backplane.operations.ingest.register_ingested.register_ingested_specs`).
So two imports never decide on a checksum the other one is changing.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.auth.operator import Operator, is_human_principal
from meho_backplane.db.models import EndpointDescriptor, SpecProvenance
from meho_backplane.operations.ingest._internals import OP_SOURCE_REPLACED, write_audit_row
from meho_backplane.operations.ingest._llm_grouping_internals import build_connector_id
from meho_backplane.operations.ingest._upsert import source_identity, source_of_tags
from meho_backplane.operations.ingest.api_schemas import SpecSource
from meho_backplane.operations.ingest.exceptions import InvalidSpecError
from meho_backplane.operations.ingest.spec_address import existing_stored_form
from meho_backplane.operations.ingest.spec_provenance import load_spec_provenance

__all__ = [
    "REPLACE_NEEDS_PERSON",
    "ConflictingReplacesError",
    "ConnectorCoordinates",
    "SourceClaim",
    "ensure_one_decision_per_source",
    "ensure_person_may_replace",
    "forget_unused_sources",
    "record_replacement",
    "record_source",
    "sources_by_operation",
    "sources_replaced_by",
    "stored_specs",
]

#: The refusal text when a login that is not a person sets ``replaces``.
REPLACE_NEEDS_PERSON = (
    "Only a person can say which earlier source a spec replaces. "
    "Run the import with your own login: in the web console, or with "
    "'meho connector ingest --replaces <earlier address>'."
)


class ConflictingReplacesError(ValueError):
    """Two specs of one import have the same address and different ``replaces``."""


@dataclass(frozen=True, slots=True)
class ConnectorCoordinates:
    """The connector and scope an import writes to."""

    tenant_id: UUID | None
    product: str
    version: str
    impl_id: str


@dataclass(frozen=True, slots=True)
class SourceClaim:
    """What one file of an import says about its source.

    ``sha256`` and ``origin`` are stored for the file's address
    (:func:`record_source`). ``replaces`` is the earlier source the person
    named for this one file, or ``None``.
    """

    uri: str
    sha256: str
    origin: str
    replaces: str | None = None


def stored_specs(specs: Sequence[SpecSource]) -> list[SpecSource]:
    """Return *specs* with the stored form of each address.

    An address that cannot be read, or a typed ``uri`` that ends with a mark,
    is refused with :class:`InvalidSpecError` (HTTP 400) before anything is
    stored.
    """
    try:
        return [spec.with_stored_address() for spec in specs]
    except ValueError as exc:
        raise InvalidSpecError(str(exc)) from None


def ensure_person_may_replace(operator: Operator, specs: Sequence[SpecSource]) -> None:
    """Refuse a spec with ``replaces`` from an agent, service or runner login.

    Raises :class:`PermissionError` (HTTP 403 at the REST route).
    """
    if any(spec.replaces for spec in specs) and not is_human_principal(operator):
        raise PermissionError(REPLACE_NEEDS_PERSON)


def ensure_one_decision_per_source(specs: Sequence[SpecSource]) -> None:
    """Refuse two specs with the same address and a different ``replaces``.

    The decision belongs to the one file it was given with. Two files under
    one address with different decisions leave it open which one holds, so
    the import is refused before it writes anything.
    """
    decisions: dict[str, str | None] = {}
    for spec in specs:
        address = source_identity(spec.uri)
        decision = None if spec.replaces is None else source_identity(spec.replaces)
        if decisions.setdefault(address, decision) != decision:
            raise ConflictingReplacesError(
                f"Two specs of this import have the address {address!r} and say "
                "different things about the earlier source they replace. Give each "
                "file its own address, or import them one at a time."
            )


async def _current_checksums(
    session: AsyncSession, coords: ConnectorCoordinates
) -> dict[str, tuple[str, str]]:
    """Each stored source's newest checksum, by its one name: ``{identity: (uri, sha256)}``.

    A source stored earlier under two spellings has two rows; the newest
    one holds its current checksum.
    """
    rows = await load_spec_provenance(
        session,
        tenant_id=coords.tenant_id,
        product=coords.product,
        version=coords.version,
        impl_id=coords.impl_id,
    )
    current: dict[str, tuple[str, str]] = {}
    # Every row is written in UTC; SQLite reads it back without the zone.
    for row in sorted(rows, key=lambda r: r.ingested_at.replace(tzinfo=None)):
        current[source_identity(row.uri)] = (row.uri, row.sha256)
    return current


async def sources_replaced_by(
    session: AsyncSession, coords: ConnectorCoordinates, claim: SourceClaim
) -> frozenset[str]:
    """The earlier sources whose operations the file of *claim* updates.

    An earlier source is replaced when its newest stored SHA-256 equals the
    file's, or when the person named it in ``replaces``. Run under the
    connector lock: it sees the checksums the earlier files of the same
    import stored (:func:`record_source`).
    """
    own = source_identity(claim.uri)
    earlier = {
        uri
        for identity, (uri, sha256) in (await _current_checksums(session, coords)).items()
        if sha256 == claim.sha256 and identity != own
    }
    if claim.replaces and source_identity(claim.replaces) != own:
        earlier.add(claim.replaces)
    return frozenset(earlier)


async def sources_by_operation(
    session: AsyncSession, coords: ConnectorCoordinates
) -> dict[str, str]:
    """Each ingested operation of the connector and its source, by the source's one name."""
    return dict(await _operation_sources(session, coords))


async def record_source(
    session: AsyncSession,
    coords: ConnectorCoordinates,
    claim: SourceClaim,
    *,
    operator_sub: str | None,
) -> None:
    """Store the checksum of the file of *claim* under its address, in *session*.

    The rows of other spellings of the same source are removed, so the
    source keeps one checksum.
    """
    own = source_identity(claim.uri)
    rows = await load_spec_provenance(
        session,
        tenant_id=coords.tenant_id,
        product=coords.product,
        version=coords.version,
        impl_id=coords.impl_id,
    )
    mine = None
    for row in rows:
        if row.uri == claim.uri:
            mine = row
        elif source_identity(row.uri) == own:
            await session.delete(row)
    if mine is None:
        mine = SpecProvenance(
            tenant_id=coords.tenant_id,
            product=coords.product,
            version=coords.version,
            impl_id=coords.impl_id,
            uri=claim.uri,
        )
        session.add(mine)
    mine.sha256 = claim.sha256
    mine.origin = claim.origin
    mine.operator_sub = operator_sub
    mine.ingested_at = datetime.now(UTC)
    await session.flush()


async def record_replacement(
    session: AsyncSession,
    coords: ConnectorCoordinates,
    claim: SourceClaim,
    replaced: Iterable[str],
    *,
    operator: Operator | None,
) -> None:
    """Write one audit row when the file of *claim* replaced earlier sources.

    *replaced* holds only sources that lost at least one operation to this
    file (:func:`sources_by_operation`, read before the file was written):
    a ``replaces`` label that names no such source is in no audit row.

    The row names the earlier sources and the new address, each in its stored
    form, and the person or login that ran the import. It is written in
    *session*, so a refused import or a dry run leaves no row. Nothing is
    written when no earlier source was replaced, or when no login ran the
    import.
    """
    earlier = sorted({existing_stored_form(uri) for uri in replaced})
    if not earlier or operator is None:
        return
    await write_audit_row(
        session,
        operator_sub=operator.sub,
        operator_tenant_id=operator.tenant_id,
        op_id=OP_SOURCE_REPLACED,
        payload={
            "connector_id": build_connector_id(coords.product, coords.version, coords.impl_id),
            "tenant_id": None if coords.tenant_id is None else str(coords.tenant_id),
            "replaced_sources": earlier,
            "source": existing_stored_form(claim.uri),
        },
    )


async def _operation_sources(
    session: AsyncSession, coords: ConnectorCoordinates
) -> list[tuple[str, str]]:
    """``(op_id, source)`` of each ingested operation of the connector that has a source."""
    scope = select(EndpointDescriptor.op_id, EndpointDescriptor.tags).where(
        EndpointDescriptor.product == coords.product,
        EndpointDescriptor.version == coords.version,
        EndpointDescriptor.impl_id == coords.impl_id,
        EndpointDescriptor.source_kind == "ingested",
    )
    rows = await session.execute(
        scope.where(EndpointDescriptor.tenant_id.is_(None))
        if coords.tenant_id is None
        else scope.where(EndpointDescriptor.tenant_id == coords.tenant_id)
    )
    return [
        (op_id, source_identity(source))
        for op_id, row_tags in rows
        if (source := source_of_tags(row_tags or [])) is not None
    ]


async def forget_unused_sources(
    session: AsyncSession, coords: ConnectorCoordinates, replaced: Iterable[str]
) -> None:
    """Delete the stored checksum of each replaced source that no operation still uses.

    An earlier source keeps its row while an operation of the connector still
    carries its address, for example an operation the new file no longer has.
    """
    earlier = {source_identity(uri) for uri in replaced}
    if not earlier:
        return
    unused = earlier - {source for _op, source in await _operation_sources(session, coords)}
    rows = await load_spec_provenance(
        session,
        tenant_id=coords.tenant_id,
        product=coords.product,
        version=coords.version,
        impl_id=coords.impl_id,
    )
    gone = [row.id for row in rows if source_identity(row.uri) in unused]
    if gone:
        await session.execute(delete(SpecProvenance).where(SpecProvenance.id.in_(gone)))
