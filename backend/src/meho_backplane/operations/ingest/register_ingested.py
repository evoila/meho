# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

# code-quality-allow: file-size — the cohesive bulk-upsert helper for parsed
# specs (batch orchestration + result projection + safety-change join);
# already over the line-count limit on origin/main. This change only adds the
# op-allowlist filter call + the dropped-op result fields (security review
# T3-F01); the per-op upsert already lives in _upsert.py.

"""``register_ingested_operations()`` -- bulk upsert helper for parsed specs.

G0.7-T2 (#403) of Initiative #389. Takes the
:class:`~meho_backplane.operations.ingest.schemas.EndpointDescriptorProto`
output of :func:`~meho_backplane.operations.ingest.openapi.parse_openapi`
(T1 #401) and persists it as
:class:`~meho_backplane.db.models.EndpointDescriptor` rows with
``source_kind='ingested'``.

The helper is the spec-ingested twin of
:func:`~meho_backplane.operations.typed_register.register_typed_operation`
(G0.6-T4 #395). Both write to the same ``endpoint_descriptor`` table
through the same body-hash skip-re-embed path; what differs is:

* ``source_kind='ingested'`` vs ``source_kind='typed'``.
* ``handler_ref`` is NULL on ingested rows (the dispatcher uses
  ``method`` + ``path`` for HTTP calls).
* Ingested rows land ``is_enabled=False`` so the agent's
  ``search_operations`` meta-tool (G0.6-T8 #399) hides them until the
  operator vets the connector via T4's review state machine. Typed
  rows land ``is_enabled=True`` because typed-connector authors vouch
  for them at code-review time.
* Auto-registered groups land ``review_status='staged'`` (T4 flips to
  ``'enabled'`` after operator review). Typed groups land
  ``review_status='enabled'``.
* The helper auto-registers a :class:`GenericRestConnector` shim
  against the v2 registry (G0.6-T2 #393) on the first ingest of a
  ``(product, version, impl_id)`` triple. Typed connectors register
  their own subclass at module-import time.

Multi-spec merge
----------------

A product whose API is split across two spec files ingests both under
one ``connector_id`` (for example ``'gh-rest-3'``). The CLI / API caller invokes
:func:`register_ingested_operations` twice -- once per spec -- with
distinct ``spec_source`` arguments. Each call tags every row's
``tags`` with ``f"spec:{spec_source}"`` so the operator-facing
review payload distinguishes "this op came from vcenter.yaml" vs
"this op came from vi-json.yaml". The natural key
``(product, version, impl_id, op_id)`` is unique by partial index,
so two specs that happen to expose the same ``op_id`` would
silently UPDATE the first row with the second's payload -- the
helper rejects this with :exc:`OpIdCollision` before any DB write.

Idempotency
-----------

Re-running with identical args is a true no-op for the embedding
pipeline. The body-hash skip path inherits from
:mod:`meho_backplane.operations.typed_register`: the helper
recomputes the embedding text + SHA-256 hash from the persisted
row's ``summary`` / ``description`` / ``custom_description`` /
``tags``; if it matches the incoming hash, the embedding is reused
verbatim. The expensive ONNX inference is skipped on every
unchanged row.

Re-ingesting with changed operations triggers a re-embed for
changed rows only. Obsolete operations (in DB but absent from the
new ingestion) are NOT auto-deleted in v0.2 -- the operator uses
T4's disable verb to hide them. Auto-deletion lands in v0.2.next
once the review-queue ergonomics around "this op disappeared from
the upstream spec" are calibrated.

Behavioural contract
--------------------

* **First call** for a given ``(product, version, impl_id)`` triple
  -- auto-registers a :class:`GenericRestConnector` shim against
  the v2 registry, creates an :class:`OperationGroup` row per
  distinct group_key referenced (``review_status='staged'``),
  inserts every operation as a new
  :class:`EndpointDescriptor` row with ``source_kind='ingested'``,
  ``is_enabled=False``, embedding computed once per row.
* **Subsequent call** with a different ``spec_source`` against the
  same connector_id -- the shim is left in place, new operations
  are inserted under the existing connector, and rows tagged
  ``"spec:<new-source>"`` so the operator can distinguish them
  during review.
* **Re-call with unchanged operations** -- one row per op in the
  table; embedding service called zero times across the re-call
  (skip-re-embed path).
* **Re-call with changed operations** -- changed rows re-embed,
  unchanged rows skip-re-embed.

The helper opens its own transaction (or uses a caller-supplied
:class:`AsyncSession`) and commits **once per register call** -- the
whole spec is a single unit of work. An exception mid-batch rolls the
helper-owned session back on context exit, so a crashed ingest leaves
**zero** descriptor rows for the crashing spec rather than stranding
the already-upserted ops as retry-blocking debris (#2273). The
per-op branches only ``flush()``; the sole ``commit()`` runs after
the loop.

Two consequences of the single-commit boundary, both deliberate:

* The embedding (ONNX) inference runs **inside** the loop, so one
  write transaction stays open across the whole batch's embed pass --
  tens of seconds for a large spec such as vSphere. Correctness (an
  all-or-nothing spec, no retry-blocking debris) is worth the
  longer-held transaction; ingest is an operator-driven, low-
  concurrency path, not a hot request.
* The process-local :class:`GenericRestConnector` auto-shim is
  registered **before** the loop and is not part of the DB
  transaction, so it survives a rollback. It is a zero-op stub and
  idempotent on re-register, so a retried ingest simply re-registers
  it harmlessly.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

import structlog
from sqlalchemy import ColumnElement, select
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.auth.operator import Operator
from meho_backplane.connectors._shared.log_host import spec_source_for_log
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import EndpointDescriptor, Sensor
from meho_backplane.operations.ingest._llm_grouping_internals import build_connector_id
from meho_backplane.operations.ingest._upsert import (
    SafetyLevelChange,
    build_upsert_context,
    op_class_after_import,
    upsert_one_operation,
)
from meho_backplane.operations.ingest.api_schemas import LoginSetupOutcome
from meho_backplane.operations.ingest.catalog import attributes_overlay_for
from meho_backplane.operations.ingest.connector_op_classes import lock_connector_op_classes
from meho_backplane.operations.ingest.connector_registration import (
    check_version_covered_by_registered_class,
    ensure_connector_class_registered,
)
from meho_backplane.operations.ingest.exceptions import OpIdCollision
from meho_backplane.operations.ingest.group_attributes import (
    AnswerChange,
    apply_overlay,
    clear_marks_of_changed_answers,
    lock_connector_groups,
    pack_confirmer,
    person_marks,
)
from meho_backplane.operations.ingest.op_allowlist import DroppedOp, apply_op_allowlist
from meho_backplane.operations.ingest.safety_floors import apply_safety_floor
from meho_backplane.operations.ingest.schemas import EndpointDescriptorProto
from meho_backplane.operations.ingest.spec_corrections import apply_spec_corrections
from meho_backplane.retrieval.embedding import EmbeddingService

_log = structlog.get_logger(__name__)

__all__ = [
    "AffectedSensor",
    "DroppedOp",
    "IngestionResult",
    "RefusedOp",
    "SafetyChange",
    "check_declared_attributes",
    "register_ingested_operations",
]


@dataclass(frozen=True, slots=True)
class AffectedSensor:
    """A Sensor row pinning an op whose ``safety_level`` changed (#2702).

    Identity-only projection (id / name / tenant_id) of
    :class:`~meho_backplane.db.models.Sensor` -- enough for the
    operator to find and re-audit the sensor, without dragging the
    full ORM row into the frozen result.
    """

    id: UUID
    name: str
    tenant_id: UUID


@dataclass(frozen=True, slots=True)
class SafetyChange:
    """One op whose persisted ``safety_level`` changed on re-ingest (#2702).

    The sensor-enriched twin of
    :class:`~meho_backplane.operations.ingest._upsert.SafetyLevelChange`:
    carries the raw ``(op_id, old, new)`` diff plus every Sensor row --
    any tenant -- pinning ``(connector_id, op_id)``. Those sensors keep
    auto-executing the op on schedule under the stale create-time
    ``safe`` assumption (the documented create-time-only trade-off in
    ``checks/runner.py``), so surfacing them is the report-only half of
    that platform-level concern.
    """

    op_id: str
    old_safety_level: str
    new_safety_level: str
    affected_sensors: tuple[AffectedSensor, ...]


@dataclass(frozen=True, slots=True)
class RefusedOp:
    """An imported operation that was not written, because a typed row has its id.

    The natural key ``(product, version, impl_id, op_id)`` already belongs
    to a row that no import made (a typed or composite operation). The
    import writes nothing for this operation and leaves that row as it is.
    """

    op_id: str
    reason: str


def _refusal_reason(op_id: str) -> str:
    return (
        f"The operation {op_id} was not imported: a typed operation of this "
        "connector already has this id."
    )


@dataclass(frozen=True, slots=True)
class IngestionResult:
    """Counts + flags from one :func:`register_ingested_operations` call.

    Attributes
    ----------
    inserted_count:
        Number of brand-new :class:`EndpointDescriptor` rows
        inserted -- the natural key ``(product, version, impl_id,
        op_id)`` did not previously exist.
    updated_count:
        Number of rows whose embedding text changed and so were
        re-embedded + UPDATEd.
    skipped_count:
        Number of rows whose embedding text was unchanged -- the
        body-hash skip path. ``updated_at`` is still advanced on
        these rows (so operators can grep "when did this op last
        get reregistered") but the embedding compute is skipped.
    connector_registered:
        ``True`` when the helper auto-registered a new
        :class:`GenericRestConnector` shim against the v2 registry
        for the ``(product, version, impl_id)`` triple. ``False``
        when an entry already existed (subsequent ingests of
        additional specs under the same connector_id).
    operations_grouped:
        Always ``False`` in v0.2 -- the T3 LLM-grouping pass runs
        as a separate step after T2. Present on the result type so
        T3 + T5 can flip it without a schema change.
    safety_changes:
        One :class:`SafetyChange` per existing row whose
        ``safety_level`` was overwritten with a different value by
        this call (#2702), each carrying the Sensors pinning the
        reclassified op. Empty on first ingests, dry runs, and
        re-ingests that leave every op's safety class unchanged.
    dropped_count:
        Number of parsed operations the product's declared ingest op
        allowlist dropped before persistence (security review T3-F01).
        ``0`` for products that declare no allowlist (the common case).
    dropped_ops:
        The ``(method, path)`` of each dropped operation, so the
        operator sees exactly what the allowlist excluded. Empty when
        ``dropped_count`` is ``0``.
    login_setup:
        What happened to the login setup of an ingest with a login type
        (a :data:`~meho_backplane.operations.ingest.login_setup.LoginSetupOutcome`
        value). ``None`` for an ingest without a login type.
    refused_ops:
        The operations that were not written because a typed row already
        has their id, each with a sentence that names the id. The other
        operations of the spec are imported as usual. Empty in the common
        case.
    """

    inserted_count: int
    updated_count: int
    skipped_count: int
    connector_registered: bool
    operations_grouped: bool
    safety_changes: tuple[SafetyChange, ...] = ()
    dropped_count: int = 0
    dropped_ops: tuple[DroppedOp, ...] = ()
    login_setup: LoginSetupOutcome | None = None
    refused_ops: tuple[RefusedOp, ...] = ()


def _detect_op_id_collisions(
    operations: Sequence[EndpointDescriptorProto],
    *,
    product: str,
    version: str,
    impl_id: str,
) -> None:
    """Raise :exc:`OpIdCollision` when two ops in the batch share an ``op_id``.

    Runs before any DB write so a colliding pair is caught at the
    Python boundary rather than after half the batch has been
    persisted. The partial unique index on the natural key would
    eventually catch the collision at flush time, but as an
    :class:`IntegrityError` whose message names the index, not the
    colliding values; the operator-facing CLI / API needs the
    structured exception shape to render a usable error.
    """
    seen: set[str] = set()
    duplicates: set[str] = set()
    for op in operations:
        if op.op_id in seen:
            duplicates.add(op.op_id)
        else:
            seen.add(op.op_id)
    if duplicates:
        raise OpIdCollision(
            op_ids=list(duplicates),
            product=product,
            version=version,
            impl_id=impl_id,
        )


def _prepare_ingested_operations(
    operations: Sequence[EndpointDescriptorProto],
    *,
    product: str,
    version: str,
    impl_id: str,
) -> tuple[EndpointDescriptorProto, ...]:
    """Apply connector corrections and floors, then reject duplicate natural keys."""
    corrected = apply_spec_corrections(
        product=product, version=version, impl_id=impl_id, protos=operations
    )
    floored_operations = tuple(
        apply_safety_floor(product=product, version=version, impl_id=impl_id, proto=operation)
        for operation in corrected
    )
    _detect_op_id_collisions(
        floored_operations,
        product=product,
        version=version,
        impl_id=impl_id,
    )
    return floored_operations


def _build_ingestion_result(
    counts: dict[str, int],
    *,
    connector_registered: bool,
    safety_changes: tuple[SafetyChange, ...],
    dropped: tuple[DroppedOp, ...] = (),
    refused: tuple[RefusedOp, ...] = (),
) -> IngestionResult:
    """Project batch counters into the public registration result."""
    return IngestionResult(
        inserted_count=counts["inserted"],
        updated_count=counts["updated"],
        skipped_count=counts["skipped"],
        connector_registered=connector_registered,
        operations_grouped=False,
        safety_changes=safety_changes,
        dropped_count=len(dropped),
        dropped_ops=dropped,
        refused_ops=refused,
    )


# Per-op upsert helpers live in
# :mod:`meho_backplane.operations.ingest._upsert`; this module owns
# the batch-level orchestration only.


@dataclass(frozen=True, slots=True)
class _BatchCoordinates:
    """Connector coordinates + spec source threaded through the batch loop."""

    tenant_id: UUID | None
    product: str
    version: str
    impl_id: str
    spec_source: str


async def _run_upsert_loop(
    *,
    session: AsyncSession | None,
    coords: _BatchCoordinates,
    operations: Sequence[EndpointDescriptorProto],
    embedding_service: EmbeddingService | None,
    operator: Operator | None,
) -> tuple[dict[str, int], tuple[SafetyChange, ...], tuple[RefusedOp, ...]]:
    """Dispatch to :func:`_register_in_session` with the right session ownership.

    When *session* is provided, run the loop against it and defer
    commit decisions to the caller. When *session* is ``None``, open
    a helper-owned session via :func:`get_sessionmaker`, run the loop,
    commit **once** after the whole batch, and close on context exit
    (an exception mid-batch rolls back, leaving zero rows).
    """
    if session is not None:
        return await _register_in_session(
            session,
            coords=coords,
            operations=operations,
            embedding_service=embedding_service,
            operator=operator,
            commit=False,
        )

    sessionmaker = get_sessionmaker()
    async with sessionmaker() as owned_session:
        return await _register_in_session(
            owned_session,
            coords=coords,
            operations=operations,
            embedding_service=embedding_service,
            operator=operator,
            commit=True,
        )


async def register_ingested_operations(
    *,
    product: str,
    version: str,
    impl_id: str,
    spec_source: str,
    operations: Sequence[EndpointDescriptorProto],
    base_url: str | None = None,
    tenant_id: UUID | None = None,
    session: AsyncSession | None = None,
    embedding_service: EmbeddingService | None = None,
    register_shim: bool = True,
    operator: Operator | None = None,
) -> IngestionResult:
    """Bulk-upsert parsed operations into ``endpoint_descriptor``.

    See the module docstring for the full behavioural contract
    (multi-spec merge, idempotency invariant, connector auto-shim
    semantics, transaction-boundary discipline).

    Persisted rows carry the supplied ``product`` directly. The ingest
    pipeline service (G0.27 / T3 #1817) rejects a supplied product that
    does not round-trip its connector_id at the one chokepoint every
    entry point (REST / MCP / CLI) traverses, so the supplied product
    always equals the dispatch-canonical (parser-derived) spelling here —
    no long↔short row reconciliation is needed or performed.

    Args:
        product, version, impl_id: Connector triple. The persisted row's
            natural key is ``(product, version, impl_id, op_id)`` with
            ``tenant_id IS NULL`` for built-in rows.
        spec_source: Logical-source tag (e.g. ``"vcenter.yaml"``)
            appended as ``f"spec:{spec_source}"`` to every row's
            ``tags`` so multi-spec ingests stay distinguishable.
        operations: Parser output from
            :func:`~meho_backplane.operations.ingest.openapi.parse_openapi`.
        base_url: Optional default base URL for the auto-registered
            :class:`GenericRestConnector` shim.
        tenant_id: ``None`` (default) → built-in / global rows.
        session: Optional caller-owned :class:`AsyncSession` (defers
            commit to the caller). ``None`` opens a helper-owned
            session that commits once after the whole batch (a crash
            mid-batch rolls back to zero rows).
        embedding_service: Test seam; production callers leave
            ``None`` to resolve the process-wide singleton.
        register_shim: ``True`` (default) auto-registers a bare
            :class:`GenericRestConnector` shim for the triple on first
            ingest. ``False`` (#2289) skips it because the caller will
            stamp a dispatchable ``ProfiledRestConnector`` under the same
            triple from an operator-selected ``auth_scheme``; a bare shim
            would occupy the triple and make that stamp a no-op.
        operator: The person or login that runs the import. When the
            import changes a stored answer or an operation of a group a
            person confirmed, the group loses its mark, and the audit row
            of that change names this operator. Without an operator such
            an import stops with an error and writes nothing. The ingest
            pipeline always passes it.

    Returns:
        :class:`IngestionResult` with per-action counts +
        ``connector_registered`` flag (was a new shim registered?) +
        ``operations_grouped`` flag (always ``False`` in v0.2; T3
        runs grouping next) + ``safety_changes`` (#2702 — one entry
        per existing row whose ``safety_level`` this call overwrote
        with a different value, each naming the Sensors pinning it).

    Raises:
        OpIdCollision: Either (a) two operations in *operations* share an
            ``op_id`` (raised before any DB write by the within-batch
            scan), or (b) a prior call under the same triple persisted
            this ``op_id`` from a different ``spec_source`` (raised
            per-row in :func:`_upsert.upsert_one_operation`); the
            exception names both colliding specs.
        ImportNeedsOperatorError: The import would clear the mark of a
            group a person confirmed, and *operator* is ``None``. A
            helper-owned session is rolled back; a caller-owned session
            must be rolled back by the caller.
    """
    # Security floor (T3-F01): drop any parsed op outside the product's
    # declared ingest allowlist BEFORE persistence, so it is never staged and
    # a later ``enable_connector`` cascade cannot reach it. Absence of an
    # allowlist keeps every op (the common case). Runs on every register call,
    # so a re-ingest with a wider spec is bounded the same way.
    allowlist_result = apply_op_allowlist(product=product, version=version, operations=operations)
    if allowlist_result.dropped:
        _log.info(
            "ingest_op_allowlist_dropped",
            product=product,
            version=version,
            impl_id=impl_id,
            spec_source=spec_source_for_log(spec_source),
            dropped_count=len(allowlist_result.dropped),
            dropped_ops=[f"{op.method} {op.path}" for op in allowlist_result.dropped],
        )
    floored_operations = _prepare_ingested_operations(
        allowlist_result.kept,
        product=product,
        version=version,
        impl_id=impl_id,
    )
    connector_registered = _preflight_and_register_class(
        product=product,
        version=version,
        impl_id=impl_id,
        base_url=base_url,
        register_shim=register_shim,
    )
    coords = _BatchCoordinates(
        tenant_id=tenant_id,
        product=product,
        version=version,
        impl_id=impl_id,
        spec_source=spec_source,
    )
    counts, safety_changes, refused = await _run_upsert_loop(
        session=session,
        coords=coords,
        operations=floored_operations,
        embedding_service=embedding_service,
        operator=operator,
    )
    return _build_ingestion_result(
        counts,
        connector_registered=connector_registered,
        safety_changes=safety_changes,
        dropped=allowlist_result.dropped,
        refused=refused,
    )


async def check_declared_attributes(
    session: AsyncSession,
    *,
    product: str,
    version: str,
    impl_id: str,
    tenant_id: UUID | None,
    operations: Sequence[EndpointDescriptorProto],
) -> None:
    """Check the pack's declared attributes of *operations* and write nothing.

    Each operation the import would store and the pack's ``attributes_overlay``
    names gets the check that :func:`register_ingested_operations` runs when it
    writes the row: the declared credential class and caller-address mark must
    be what the floors set. The check reads the op class of each stored row, so
    it sees the class the row holds after the import. The pipeline runs it for
    every file of an import before the first file writes anything.

    Raises :class:`~.group_attributes.AttributesNotConfirmableError` with the
    op id of the first entry that does not fit.
    """
    overlay = attributes_overlay_for(product, version)
    if not overlay:
        return
    kept = apply_op_allowlist(product=product, version=version, operations=operations).kept
    protos = _prepare_ingested_operations(kept, product=product, version=version, impl_id=impl_id)
    named = [p for p in protos if (p.method.upper(), p.path) in overlay]
    if not named:
        return
    stmt = select(
        EndpointDescriptor.op_id, EndpointDescriptor.source_kind, EndpointDescriptor.op_class
    ).where(
        EndpointDescriptor.product == product,
        EndpointDescriptor.version == version,
        EndpointDescriptor.impl_id == impl_id,
        EndpointDescriptor.op_id.in_([proto.op_id for proto in named]),
        EndpointDescriptor.tenant_id.is_(None)
        if tenant_id is None
        else EndpointDescriptor.tenant_id == tenant_id,
    )
    stored = {op_id: (kind, op_class) for op_id, kind, op_class in (await session.execute(stmt))}
    for proto in named:
        op_class = proto.op_class
        if proto.op_id in stored:
            kind, stored_class = stored[proto.op_id]
            if kind != "ingested":
                continue
            op_class = op_class_after_import(stored_class, proto.op_class)
        probe = EndpointDescriptor(
            op_id=proto.op_id,
            method=proto.method,
            path=proto.path,
            parameter_schema=proto.parameter_schema,
            op_class=op_class,
        )
        apply_overlay(probe, overlay)


def _preflight_and_register_class(
    *,
    product: str,
    version: str,
    impl_id: str,
    base_url: str | None,
    register_shim: bool = True,
) -> bool:
    """Run the version-coverage pre-flight, then ensure the v2 class exists.

    G0.9-T9 (#741). The pre-flight confirms the operator's ``version``
    label is dispatchable against at least one already-registered class
    for ``(product, impl_id)`` — it must run **before** the auto-shim is
    synthesised, because the shim's ``supported_version_range`` is
    derived from the operator's own ``version`` and would make a
    post-shim check pass vacuously. Raises :exc:`UncoveredVersionLabel`
    (HTTP 422 at the router) when a class is registered but none accepts
    the label; logs ``connector_ingest_orphaned_class`` and proceeds when
    no class is registered yet (the v0.4-staging path).

    Both calls take the supplied ``product``, which — since the ingest
    pipeline service rejects a non-round-tripping product (G0.27 / T3
    #1817) upstream of every entry point — is the dispatch-canonical
    spelling the rows persist under and the connector class registers
    under. So the coverage check finds the real registered class and the
    auto-shim, when synthesised, lands in the dispatchable namespace.

    ``register_shim`` is ``False`` for a profiled ingest (#2289): the
    operator selected a named ``auth_scheme``, so the pipeline stamps a
    dispatchable
    :class:`~meho_backplane.connectors.profiled.ProfiledRestConnector`
    under the triple *after* this register phase. Synthesising a bare shim
    here would occupy the triple and make that stamp a no-op, leaving the
    connector non-dispatchable — so the shim is skipped and this returns
    ``False`` (the profiled stamp is the registration). The version-coverage
    pre-flight still runs (a divergent label is caught regardless of tier).

    Returns the ``connector_registered`` flag (``True`` when a fresh
    auto-shim was registered).
    """
    check_version_covered_by_registered_class(
        product=product,
        version=version,
        impl_id=impl_id,
    )
    if not register_shim:
        return False
    return ensure_connector_class_registered(
        product=product,
        version=version,
        impl_id=impl_id,
        base_url=base_url,
    )


async def _collect_safety_changes(
    session: AsyncSession,
    *,
    coords: _BatchCoordinates,
    shifts: Sequence[SafetyLevelChange],
    log: structlog.stdlib.BoundLogger,
) -> tuple[SafetyChange, ...]:
    """Join per-op safety diffs against pinned Sensors + warn per change (#2702).

    One batched ``IN`` query for every reclassified ``op_id`` under the
    operator-facing ``connector_id`` (the inverse of
    :func:`~meho_backplane.operations.ingest.parser.parse_connector_id`,
    rendered by :func:`build_connector_id`). Tenant scoping follows the
    ingest's own scope: a tenant-scoped ingest (``coords.tenant_id``
    set) overwrote only that tenant's descriptor rows, so the join
    filters ``Sensor.tenant_id`` to match -- other tenants' sensors
    resolve their own or the built-in rows (tenant-wins,
    ``operations/_lookup.py``) and are unaffected; listing them would
    leak foreign sensor identities over REST / job report / MCP. Only a
    built-in / global ingest (``coords.tenant_id is None``) stays
    unfiltered: the built-in rows serve every tenant's Sensors, so any
    tenant's pinning row is affected -- each entry carries its own
    ``tenant_id`` for triage. Runs inside the register call's open
    transaction; it's a pure read, so it costs no extra session and
    sees the just-flushed descriptor state.
    """
    if not shifts:
        return ()
    connector_id = build_connector_id(coords.product, coords.version, coords.impl_id)
    conditions: list[ColumnElement[bool]] = [
        Sensor.connector_id == connector_id,
        Sensor.op_id.in_([shift.op_id for shift in shifts]),
    ]
    if coords.tenant_id is not None:
        conditions.append(Sensor.tenant_id == coords.tenant_id)
    stmt = (
        select(Sensor.id, Sensor.name, Sensor.tenant_id, Sensor.op_id)
        .where(*conditions)
        .order_by(Sensor.name, Sensor.id)
    )
    sensors_by_op: dict[str, list[AffectedSensor]] = {}
    for sensor_id, name, tenant_id, op_id in (await session.execute(stmt)).all():
        sensors_by_op.setdefault(op_id, []).append(
            AffectedSensor(id=sensor_id, name=name, tenant_id=tenant_id)
        )

    changes: list[SafetyChange] = []
    for shift in shifts:
        affected = tuple(sensors_by_op.get(shift.op_id, ()))
        changes.append(
            SafetyChange(
                op_id=shift.op_id,
                old_safety_level=shift.old_safety_level,
                new_safety_level=shift.new_safety_level,
                affected_sensors=affected,
            )
        )
        log.warning(
            "ingest_safety_class_changed",
            connector_id=connector_id,
            op_id=shift.op_id,
            old_safety_level=shift.old_safety_level,
            new_safety_level=shift.new_safety_level,
            affected_sensor_count=len(affected),
        )
    return tuple(changes)


async def _register_in_session(
    session: AsyncSession,
    *,
    coords: _BatchCoordinates,
    operations: Sequence[EndpointDescriptorProto],
    embedding_service: EmbeddingService | None,
    operator: Operator | None,
    commit: bool,
) -> tuple[dict[str, int], tuple[SafetyChange, ...], tuple[RefusedOp, ...]]:
    """Upsert every op in *operations* against *session*.

    Returns ``(action_counts, safety_changes, refused)``: the per-action
    tally, the sensor-enriched ``safety_level`` diffs the batch produced
    (#2702), and the operations not written because a typed row has
    their id. Split out from :func:`register_ingested_operations` so the
    public function can branch on caller-owned-vs-helper-owned session
    without duplicating the loop body. ``commit=True`` commits **once
    after the whole batch**, so a mid-batch crash rolls the session
    back and leaves zero descriptor rows for the spec (#2273);
    ``commit=False`` defers transaction boundaries to the caller.
    """
    log = structlog.get_logger(__name__)
    now = datetime.now(UTC)
    counts: dict[str, int] = {"inserted": 0, "updated": 0, "skipped": 0}
    shifts: list[SafetyLevelChange] = []
    refused: list[RefusedOp] = []
    answer_changes: list[AnswerChange] = []
    marks_cleared: dict[UUID, str] = {}
    # The start step stores marked classes under this lock, so the two
    # never run at the same time (one lock, taken before any other).
    await lock_connector_op_classes(session, product=coords.product, impl_id=coords.impl_id)
    await lock_connector_groups(
        session,
        product=coords.product,
        version=coords.version,
        impl_id=coords.impl_id,
        tenant_id=coords.tenant_id,
    )
    marks_before = await person_marks(
        session,
        product=coords.product,
        version=coords.version,
        impl_id=coords.impl_id,
        tenant_id=coords.tenant_id,
    )

    for proto in operations:
        ctx = build_upsert_context(
            tenant_id=coords.tenant_id,
            product=coords.product,
            version=coords.version,
            impl_id=coords.impl_id,
            spec_source=coords.spec_source,
            proto=proto,
            now=now,
        )
        action, safety_shift, changed, cleared_mark = await upsert_one_operation(
            session,
            ctx,
            embedding_service=embedding_service,
        )
        answer_changes.extend(changed)
        if cleared_mark is not None:
            marks_cleared.setdefault(*cleared_mark)
        if action == "refused":
            refused.append(RefusedOp(op_id=proto.op_id, reason=_refusal_reason(proto.op_id)))
            log.warning(
                "ingested_operation_refused_typed_row",
                product=coords.product,
                version=coords.version,
                impl_id=coords.impl_id,
                op_id=proto.op_id,
                spec_source=spec_source_for_log(coords.spec_source),
            )
            continue
        counts[action] += 1
        if safety_shift is not None:
            shifts.append(safety_shift)
        log.debug(
            "ingested_operation_upserted",
            action=action,
            product=coords.product,
            version=coords.version,
            impl_id=coords.impl_id,
            op_id=proto.op_id,
            spec_source=spec_source_for_log(coords.spec_source),
        )

    safety_changes = await _collect_safety_changes(
        session,
        coords=coords,
        shifts=shifts,
        log=log,
    )
    await clear_marks_of_changed_answers(
        session,
        answer_changes,
        marks_before=marks_before,
        marks_cleared=marks_cleared,
        pack_confirmer_id=pack_confirmer(coords.product, coords.version),
        connector_id=build_connector_id(coords.product, coords.version, coords.impl_id),
        operator_sub=None if operator is None else operator.sub,
        operator_tenant_id=None if operator is None else operator.tenant_id,
    )
    await session.flush()

    if commit:
        # One commit per register call (= per spec): the batch is a single
        # unit of work. A crash mid-loop rolls the helper-owned session back
        # on context exit, so a failed ingest leaves zero descriptor rows for
        # the spec instead of stranding the already-upserted ops as
        # retry-blocking debris (#2273). The per-op upserts above only flush.
        await session.commit()

    log.info(
        "ingested_operations_registered",
        product=coords.product,
        version=coords.version,
        impl_id=coords.impl_id,
        spec_source=spec_source_for_log(coords.spec_source),
        safety_change_count=len(safety_changes),
        refused_count=len(refused),
        **counts,
    )
    return counts, safety_changes, tuple(refused)


# Public surface intentionally limited to register_ingested_operations
# + IngestionResult (declared in __all__ at the top of the module). The
# LLM-grouping pass that assigns ops to operation_group rows is T3's
# job (#404) and runs as a separate step after this helper's bulk
# upsert; group_id stays NULL on every persisted row until then.
