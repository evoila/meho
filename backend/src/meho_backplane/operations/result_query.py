# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Transport-neutral core for the ``result_query`` JSONFlux read-back surface.

The windowed spill read that both operator fronts share (#3179). When
``call_operation`` reduces a large set-shaped response, the caller gets an
inline sample plus a
:class:`~meho_backplane.connectors.schemas.ResultHandle`; the full set is
spilled to the
:class:`~meho_backplane.connectors.result_handle_store.ResultHandleStore`
(Valkey) keyed by ``(tenant_id, handle_id)`` with a bounded TTL. This module
owns the read over that store — the same logic the MCP ``result_query`` tool
(:mod:`meho_backplane.mcp.tools.result_query`) and the REST route
``POST /api/v1/operations/result-query``
(:mod:`meho_backplane.api.v1.operations`) both wrap, so the two surfaces
cannot drift on scoping or not-found semantics.

Isolation
=========

The tenant is taken from the operator's authenticated identity (each
transport resolves it from the JWT), **never** from the arguments — a
cross-tenant probe cannot read another tenant's handle. The store
additionally checks the spilling operator's ``sub`` so another operator in
the same tenant gets the same not-found miss as a stranger, leaking no
existence signal across the operator boundary.

An operation can also say who may read its stored answer
(:func:`~meho_backplane.operations.role_floors.register_stored_result_check`,
for example ``policy.read``). The check runs at every read, with the login
and the hosted agent run of that read. A refused caller gets the same miss.

Not-found is recoverable
========================

A handle that is unknown, expired (TTL elapsed), or belongs to a different
operator raises :class:`ResultHandleNotFoundError`. Each transport maps it to
its own recoverable-error shape (MCP: a typed ``-32602`` with
``data.reason=handle_not_found``; REST: a ``404`` with a structured
``detail``). The caller learns the handle is gone (re-run the operation)
rather than getting an opaque internal error.

Bounded work
============

Every read (paging, query, and a ``path`` read) goes through
:func:`_run_admitted_read`. It passes
:func:`~meho_backplane.operations.result_read_admission.admit_result_read`
before it touches the store, so a read that is over the rate cap or finds
every worker slot busy is refused with a recoverable
:class:`ResultReadRejectedError` and no Valkey ``GET`` is made. The ``GET``
then runs on the event loop and everything after it — decoding the record,
the operator check, the CPU-heavy shaping (for a query: catalog, compile,
register, ``SELECT``, encode), and the wire-size check on the finished
response — runs as one job on the dedicated worker pool. One deadline
(``answer_limits.QUERY_SECONDS``) covers the ``GET`` and the job, so no
step can hold the event loop or a worker slot past the budget without the
caller hearing about it.
"""

from __future__ import annotations

import asyncio
import contextlib
import threading
from collections.abc import Callable
from contextvars import copy_context
from typing import Any
from uuid import UUID

import duckdb
import msgspec
import pyarrow as pa
import structlog

from meho_backplane import answer_limits
from meho_backplane.auth.operator import Operator
from meho_backplane.connectors.result_handle_store import (
    ResultHandleStore,
    SpilledRowSet,
    get_result_handle_store,
    record_connector_scope,
    record_op_id,
    result_profile_scope,
)
from meho_backplane.jsonflux.query.contract import (
    RESULT_TABLE,
    ROW_ORDINAL,
    CompiledQuery,
    QueryContractError,
    ResultQuerySpec,
    aggregate_output_name,
    compile_query,
)
from meho_backplane.jsonflux.query.engine import QueryEngine
from meho_backplane.jsonflux.query.json_pointer import (
    JsonPointerError,
    json_type,
    parse_json_pointer,
    resolve_json_pointer,
)
from meho_backplane.jsonflux.query.result_catalog import (
    ResultFieldCatalog,
    _build_catalog_from_admitted,
)
from meho_backplane.operations._target_connector_limit import (
    allowed_connectors_var,
    stored_result_within_limit,
)
from meho_backplane.operations.delivery_budget import measure_delivered_wire_bytes
from meho_backplane.operations.result_query_no_match import no_match_hint, returns_one_row_always
from meho_backplane.operations.result_read_admission import (
    ResultReadCapacityError,
    ResultReadRateLimitError,
    ResultReadRejectedError,
    admit_result_read,
    run_on_result_read_executor,
)
from meho_backplane.operations.role_floors import stored_result_denial
from meho_backplane.operations.untrusted_fields import StoredText
from meho_backplane.untrusted_text import with_data_notice

__all__ = [
    "DEFAULT_LIMIT",
    "MAX_LIMIT",
    "QueryContractError",
    "ResultHandleNotFoundError",
    "ResultQueryOutputTooLargeError",
    "ResultQuerySpec",
    "ResultQueryTimeoutError",
    "ResultReadCapacityError",
    "ResultReadRateLimitError",
    "ResultReadRejectedError",
    "read_result_window",
    "run_result_query",
]

_log = structlog.get_logger(__name__)

#: Upper bound on a single read-back page: one call returns at most this many
#: rows (or items of an array value read by ``path``) so a reader can't pull
#: an unbounded slice in one request. Matches the ``search_operations`` /
#: ``list_targets`` max-page convention. The cap is checked here, in the
#: core, so the MCP tool and the REST route share one ceiling; their
#: ``limit`` argument has no static maximum because a text value read by
#: ``path`` counts characters, and one part may hold many more than 500
#: (#4994).
MAX_LIMIT = 500

#: Page size when the caller gives no ``limit``: rows and array items.
DEFAULT_LIMIT = 50


def _page_limit(limit: int | None) -> int:
    """Resolve the row page size: the default when absent, capped at ``MAX_LIMIT``."""
    if limit is None:
        return DEFAULT_LIMIT
    if limit > MAX_LIMIT:
        raise QueryContractError(
            f"limit {limit} is over the {MAX_LIMIT}-row page cap. Read a smaller "
            f"window: set `limit` to at most {MAX_LIMIT} and page with `offset`."
        )
    return limit


class ResultHandleNotFoundError(Exception):
    """A handle is not readable: unknown, expired, or another operator's.

    Transport-neutral: the MCP tool maps it to a typed ``-32602``
    (``data.reason=handle_not_found``) and the REST route to a ``404`` with
    a structured ``detail``. Carries the ``handle_id`` so each mapper can
    echo it back in its own error shape.
    """

    def __init__(self, handle_id: UUID) -> None:
        self.handle_id = handle_id
        super().__init__(
            f"handle {handle_id} is not readable: it does not exist, has "
            "expired, or belongs to a different operator. Re-run the "
            "operation to get a fresh handle."
        )


async def read_result_window(
    operator: Operator,
    handle_id: UUID,
    offset: int = 0,
    limit: int | None = None,
    *,
    for_agent: bool = False,
) -> dict[str, Any]:
    """Return the ``[offset : offset+limit]`` window of a spilled handle.

    The tenant + principal come from *operator* (JWT-resolved), never from
    the request — the arguments carry no tenant, by design. Each transport's
    own edge (the MCP ``inputSchema``; the REST body's Pydantic bounds)
    checks that *offset* and *limit* are not negative; the row cap is checked
    here. A missing *limit* is :data:`DEFAULT_LIMIT`; one over
    :data:`MAX_LIMIT` is a :class:`QueryContractError`, raised before the
    store is read.

    Raises :class:`ResultHandleNotFoundError` when the operator has no tenant
    (it can never own a spilled handle — the reducer keys the spill on
    ``tenant_id``) or when the store returns no window (unknown, expired, or
    cross-operator handle). The two causes are deliberately indistinguishable
    so the store leaks no existence signal.

    Raises :class:`ResultQueryOutputTooLargeError` (#3387) when the window
    serializes past ``answer_limits.QUERY_BYTES`` — the same ceiling the
    query path applies, so no agent receives an over-budget page — with a
    paging-specific remediation (read a smaller ``limit``, since paging has no
    ``select`` / ``filter``).

    Raises :class:`ResultReadRejectedError` (rate or capacity) before the
    store is read when the read is not admitted, and
    :class:`ResultQueryTimeoutError` when the fetch and decode run past the
    time budget (#3640).

    *for_agent* is set by the MCP tool: the declared free-text fields of the
    rows then come back in their envelope
    (:mod:`~meho_backplane.operations.untrusted_fields`). The stored rows and
    the REST answer keep the plain value.
    """
    page_limit = _page_limit(limit)
    store = get_result_handle_store()
    max_bytes = answer_limits.QUERY_BYTES

    def work(raw: bytes, guard: _WorkerGuard) -> dict[str, Any]:
        window = store.decode_window(
            raw,
            operator_sub=operator.sub,
            handle_id=handle_id,
            offset=offset,
            limit=page_limit,
            mcp_profile=result_profile_scope(operator.mcp_tool_profile),
        )
        if window is None:
            raise ResultHandleNotFoundError(handle_id)
        guard.check()
        # Byte ceiling shared with the query path (#3387): even a window
        # within the row cap can serialize past the output budget when rows
        # are wide or deeply nested, and no agent may receive an over-budget
        # page (CLAUDE.md postulate 6). Encoding is for the size check only.
        output_bytes = len(msgspec.json.encode(window.rows))
        if output_bytes > max_bytes:
            raise ResultQueryOutputTooLargeError(
                handle_id,
                output_bytes,
                max_bytes,
                remediation=_paging_remediation(window.rows, offset, max_bytes),
            )
        rows = window.rows
        if for_agent:
            rows = StoredText(window.op_id, window.source_key).rows(rows)
        payload = {
            "handle_id": str(handle_id),
            "rows": rows,
            "offset": offset,
            "limit": page_limit,
            "returned_rows": len(window.rows),
            "total_rows": window.total_rows,
            "stored_rows": window.stored_rows,
            "truncated": window.truncated,
        }
        _check_wire_ceiling(payload, handle_id, ResultQueryOutputTooLargeError.PAGING_REMEDIATION)
        return payload

    return await _run_admitted_read(
        operator,
        handle_id,
        store,
        work,
        timeout_remediation=ResultQueryTimeoutError.PAGING_REMEDIATION,
    )


#: How many top-level field names a paging refusal lists as ``select`` hints.
_SELECT_HINT_FIELDS = 5
#: Largest JSON-encoded size of one listed field name. Field names come from
#: the stored rows (vendor data), so a refusal must not copy a huge name into
#: its own message; names over this budget are left out of the list.
_SELECT_HINT_NAME_BYTES = 64


def _select_hint_names(row: dict[str, Any]) -> list[str]:
    """The first few top-level field names of *row* that fit the name budget."""
    names: list[str] = []
    for name in row:
        if len(msgspec.json.encode(name)) > _SELECT_HINT_NAME_BYTES:
            continue
        names.append(name)
        if len(names) == _SELECT_HINT_FIELDS:
            break
    return names


def _paging_remediation(rows: list[Any], offset: int, max_bytes: int) -> str:
    """Say how to read an over-budget paging window (#3704).

    Rows that are large nested objects (for example one full Kubernetes or
    ArgoCD object per row) can push even the default page past the byte
    budget. A bare "lower `limit`" leaves the caller guessing, so this names
    the row size, the largest ``limit`` that fits from *offset*, and the
    top-level fields a ``select`` query can return instead of whole rows.
    Only runs on the refusal path, so encoding each row again is cheap
    enough.
    """
    sizes = [len(msgspec.json.encode(row)) for row in rows]
    fit = 0
    used = 2  # the enclosing "[" and "]"
    for size in sizes:
        used += size + (1 if fit else 0)  # a "," between rows
        if used > max_bytes:
            break
        fit += 1
    first = rows[0] if rows else None
    nested = isinstance(first, dict) and any(
        isinstance(value, dict | list) for value in first.values()
    )
    shape = "large nested objects" if nested else "large"
    if fit:
        hint = (
            f"The rows in this window are {shape} (about {sum(sizes) // len(sizes)} bytes "
            f"each). The first {fit} rows fit: set `limit` to {fit}, then continue "
            f"with `offset` {offset + fit}."
        )
    else:
        hint = (
            f"The rows in this window are {shape}: the row at `offset` {offset} alone "
            f"is {sizes[0] if sizes else 0} bytes, so no `limit` fits."
        )
    if isinstance(first, dict):
        hint += (
            " To get fewer fields per row, run a query with `select` set to some top-level fields"
        )
        names = _select_hint_names(first)
        if names:
            hint += f" (this handle has: {', '.join(names)})"
        hint += "."
    return hint


class ResultQueryTimeoutError(Exception):
    """A result read exceeded its wall-time budget.

    The ``answer_limits.QUERY_SECONDS`` budget covers the whole read on
    every path (paging, query, ``path``): the store fetch, the decode, the
    shaping steps on the worker thread (for a query: catalog, compile,
    ``SELECT``, encode), and the wire-size check on the finished response.
    DuckDB has no native Python query timeout, so on
    expiry the core calls ``conn.interrupt()``; a worker that is still busy
    keeps its slot until it finishes, but the caller gets this error at
    once. Recoverable: the remediation names the way out for the caller's
    surface. Each transport maps it to its own recoverable-error shape.
    """

    #: Remediation for the query surface (it has ``select`` / ``filter``).
    QUERY_REMEDIATION = (
        "Narrow the query (a tighter filter, fewer group_by keys, or a lower limit) and retry."
    )
    #: Remediation for the paging surface (no projection/filter — only ``limit``).
    PAGING_REMEDIATION = "Read a smaller window: lower `limit` and retry."

    def __init__(
        self, handle_id: UUID, timeout_seconds: int, remediation: str | None = None
    ) -> None:
        self.handle_id = handle_id
        self.timeout_seconds = timeout_seconds
        self.remediation = remediation or self.QUERY_REMEDIATION
        super().__init__(
            f"read of handle {handle_id} exceeded the {timeout_seconds}s time "
            f"budget and was aborted. {self.remediation}"
        )


class ResultQueryOutputTooLargeError(Exception):
    """A handle read exceeded the serialized-output byte budget.

    Applied **after** the row cap: even ≤ ``MAX_LIMIT`` rows can overflow the
    ``answer_limits.QUERY_BYTES`` budget when they are wide or deeply
    nested. Raised from both read paths that share the ceiling — the query
    core (:func:`run_result_query`) and the paging core
    (:func:`read_result_window`, #3387) — so no agent ever receives an
    over-budget payload. Recoverable, and the remediation is tailored to the
    caller's surface: the query path can project fewer columns or filter
    harder; the paging path has neither and can only read a smaller window.
    Each transport maps this to its own recoverable shape with
    ``reason="output_too_large"``.
    """

    #: Remediation for the query surface (it has ``select`` / ``filter``).
    QUERY_REMEDIATION = (
        "Narrow the result: project fewer columns with `select`, add a `filter`, or lower `limit`."
    )
    #: Remediation for the paging surface (no projection/filter — only ``limit``).
    PAGING_REMEDIATION = "Read a smaller window: lower `limit` and retry."

    def __init__(
        self,
        handle_id: UUID,
        output_bytes: int,
        max_bytes: int,
        remediation: str | None = None,
        *,
        wire: bool = False,
    ) -> None:
        self.handle_id = handle_id
        self.output_bytes = output_bytes
        self.max_bytes = max_bytes
        self.remediation = remediation or self.QUERY_REMEDIATION
        if wire:
            detail = (
                f"the response for handle {handle_id} is {output_bytes} bytes on the "
                f"wire, over the {max_bytes}-byte delivery limit, so it was not "
                "delivered (delivery unavailable)."
            )
        else:
            detail = (
                f"result for handle {handle_id} is {output_bytes} serialized bytes, "
                f"over the {max_bytes}-byte output budget."
            )
        super().__init__(f"{detail} {self.remediation}")


def _check_wire_ceiling(payload: dict[str, Any], handle_id: UUID, remediation: str) -> None:
    """Refuse a read-back response that is too large on the wire (#3641).

    The terminal check, after the pre-encode row-bytes check: it measures
    the whole response as the MCP ``tools/call`` wire carries it (text block
    plus ``structuredContent``, with the ``data_notice`` field the MCP tool
    adds after this check) against ``answer_limits.QUERY_WIRE_BYTES``.
    The REST twin shares the bound; it sends the payload once and without
    the notice, so it is always smaller than this measurement.
    """
    max_bytes = answer_limits.QUERY_WIRE_BYTES
    size = measure_delivered_wire_bytes(with_data_notice(dict(payload)))
    if size > max_bytes:
        raise ResultQueryOutputTooLargeError(
            handle_id, size, max_bytes, remediation=remediation, wire=True
        )


#: Arrow type for each catalog scalar family in the explicit projection.
_FAMILY_ARROW_TYPES: dict[str, pa.DataType] = {
    "boolean": pa.bool_(),
    "integer": pa.int64(),
    "number": pa.float64(),
    "string": pa.string(),
}


def _project_rows(rows: list[dict[str, Any]], catalog: ResultFieldCatalog) -> pa.Table:
    """Build the relational table the compiled ``SELECT`` runs over.

    One typed column per queryable catalog field, named by its generated
    internal identifier, plus the hidden row ordinal. Fields that cannot be
    queried are left out: they are only ever returned raw, by ordinal.
    """
    columns: dict[str, pa.Array] = {ROW_ORDINAL: pa.array(range(len(rows)), type=pa.int64())}
    for entry in catalog.fields:
        if entry.queryable and entry.scalar_family is not None:
            arrow_type = _FAMILY_ARROW_TYPES[entry.scalar_family]
            columns[entry.column] = pa.array([row.get(entry.name) for row in rows], type=arrow_type)
    return pa.table(columns)


def _execute_sync(engine: QueryEngine, compiled: CompiledQuery) -> tuple[list[str], list[Any]]:
    """Run the compiled SELECT on the engine's connection (worker thread).

    Returns the result column names and the raw fetched rows. Runs on a
    worker thread so :func:`_run_admitted_read` can call
    ``engine.conn.interrupt()`` from the event loop on timeout.
    """
    cursor = engine.conn.execute(compiled.sql, compiled.params)
    columns = [desc[0] for desc in cursor.description]
    return columns, cursor.fetchall()


class _QueryAbandonedError(Exception):
    """The caller gave up; the worker stops at its next step."""


class _WorkerGuard:
    """Lets the event loop stop a worker job safely.

    The worker calls :meth:`check` between its steps and opens and closes
    its engine (query mode only) through the guard; the event loop may call
    :meth:`abandon` at any time. A lock keeps ``interrupt()`` and
    ``close()`` from running at the same time, and an abandoned guard stops
    the worker before its next step.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._engine: QueryEngine | None = None
        self._abandoned = False

    def check(self) -> None:
        if self._abandoned:
            raise _QueryAbandonedError

    def open(self) -> QueryEngine:
        engine = QueryEngine()
        with self._lock:
            if self._abandoned:
                engine.close()
                raise _QueryAbandonedError
            self._engine = engine
        return engine

    def close(self) -> None:
        with self._lock:
            engine, self._engine = self._engine, None
        if engine is not None:
            engine.close()

    def abandon(self) -> None:
        with self._lock:
            self._abandoned = True
            if self._engine is not None:
                with contextlib.suppress(duckdb.Error):
                    self._engine.conn.interrupt()


def _query_pipeline_sync(
    guard: _WorkerGuard,
    rows: list[dict[str, Any]],
    spec: ResultQuerySpec,
    max_output_rows: int,
    *,
    small_form: bool = False,
) -> tuple[list[dict[str, Any]], bool, int, bytes, dict[str, Any] | None]:
    """Catalog, compile, register, SELECT, rehydrate, encode (worker thread).

    The field catalog is built from every stored row (the rows passed the
    reducer's admission guard before they were spilled). The result is
    capped to ``max_output_rows``; ``truncated`` is ``True`` when the
    underlying result had more rows. Output rows come from the compiled
    output plan: flat queries copy the raw stored rows. Returns the rows,
    the flag, the effective limit, the rows encoded as JSON bytes, and the
    ``no_match`` block: ``None`` unless *small_form* is set and the filter
    matched no stored row (:mod:`~meho_backplane.operations.result_query_no_match`).
    """
    catalog = _build_catalog_from_admitted(rows)
    compiled = compile_query(spec, catalog, max_limit=max_output_rows)
    table = _project_rows(rows, catalog)
    engine = guard.open()
    try:
        engine.conn.register(RESULT_TABLE, table)
        _, fetched = _execute_sync(engine, compiled)
        no_match = (
            small_form and bool(spec.filter) and not _filter_matches(engine, spec, catalog, fetched)
        )
    finally:
        guard.close()
    guard.check()

    truncated = len(fetched) > compiled.effective_limit
    capped = fetched[: compiled.effective_limit]
    result_rows = compiled.output_plan.rehydrate(capped, raw_rows=rows)
    guard.check()
    hint = no_match_hint(rows, spec) if no_match else None
    encoded = msgspec.json.encode(result_rows)
    return result_rows, truncated, compiled.effective_limit, encoded, hint


def _filter_matches(
    engine: QueryEngine,
    spec: ResultQuerySpec,
    catalog: ResultFieldCatalog,
    fetched: list[Any],
) -> bool:
    """True when the filter of *spec* matches at least one stored row.

    An empty answer means no row matched. An aggregate without ``group_by``
    answers one row anyway, so then the filter alone runs once more, for at
    most one row, on the table that is already registered.
    """
    if not returns_one_row_always(spec):
        return bool(fetched)
    probe = spec.model_copy(
        update={"select": [], "group_by": [], "aggregate": [], "order_by": [], "limit": 1}
    )
    _, found = _execute_sync(engine, compile_query(probe, catalog, max_limit=1))
    return bool(found)


def _reader_refused(raw: bytes, operator: Operator, handle_id: UUID) -> bool:
    """True when the operation of the raw record refuses *operator* as its reader.

    Runs in the context of the request, so that the check sees a hosted
    agent run (:func:`~meho_backplane.auth.delegation.resolve_actor_sub`).
    """
    op_id = record_op_id(raw)
    if stored_result_denial(op_id, operator) is None:
        return False
    _log.info(
        "result_query_reader_refused",
        handle_id=str(handle_id),
        op_id=op_id,
        operator_sub=operator.sub,
        principal_kind=operator.principal_kind.value,
        tenant_id=str(operator.tenant_id),
    )
    return True


async def _run_admitted_read[T](
    operator: Operator,
    handle_id: UUID,
    store: ResultHandleStore,
    work: Callable[[bytes, _WorkerGuard], T],
    *,
    timeout_remediation: str | None = None,
) -> T:
    """Admit, fetch the raw record, and run *work* on the pool — one deadline.

    The order is fixed: admission first (no store access on a refusal),
    then the Valkey ``GET`` on the event loop, then ``work(raw, guard)`` as
    one job on the dedicated worker pool. *work* decodes the record (the
    operator check included), shapes the answer, and checks its wire size;
    it calls
    ``guard.check()`` between its steps so an abandoned job stops early.
    ``answer_limits.QUERY_SECONDS`` covers the ``GET`` and the job
    together. On expiry — or when the caller is cancelled — the job is
    abandoned (a running DuckDB query is interrupted), the caller returns
    at once, and the worker keeps the lease until it finishes.

    Raises :class:`ResultHandleNotFoundError` when the operator has no
    tenant, the store holds no record, a hosted agent with a connector
    list reads a record not stored under a list inside its own
    (:func:`~._target_connector_limit.stored_result_within_limit`), or the
    operation of the record refuses this reader (:func:`_reader_refused`),
    :class:`ResultReadRejectedError` from admission, :class:`ResultQueryTimeoutError` on expiry, and
    whatever *work* raises.
    """
    if operator.tenant_id is None:
        raise ResultHandleNotFoundError(handle_id)
    timeout_seconds = answer_limits.QUERY_SECONDS
    guard = _WorkerGuard()
    allowed = allowed_connectors_var.get()
    # The worker thread does not get the context of the request by itself.
    context = copy_context()

    def limited_work(raw: bytes, guard: _WorkerGuard) -> T:
        # A hosted agent with a connector list reads only results stored
        # under a list inside its own; any other result is a miss.
        if allowed is not None and not stored_result_within_limit(
            record_connector_scope(raw), allowed
        ):
            raise ResultHandleNotFoundError(handle_id)
        if context.run(_reader_refused, raw, operator, handle_id):
            raise ResultHandleNotFoundError(handle_id)
        return work(raw, guard)

    async with admit_result_read(operator) as lease:
        try:
            async with asyncio.timeout(timeout_seconds):
                raw = await store.fetch_record(tenant_id=operator.tenant_id, handle_id=handle_id)
                if raw is None:
                    raise ResultHandleNotFoundError(handle_id)
                return await run_on_result_read_executor(
                    lease, limited_work, raw, guard, on_abandon=guard.abandon
                )
        except TimeoutError as exc:
            raise ResultQueryTimeoutError(
                handle_id, timeout_seconds, remediation=timeout_remediation
            ) from exc


async def run_result_query(
    operator: Operator,
    handle_id: UUID,
    spec: ResultQuerySpec,
    *,
    offset: int = 0,
    limit: int | None = None,
    small_form: bool = False,
    for_agent: bool = False,
) -> dict[str, Any]:
    """Run a bounded, validated structured query over a spilled handle (#3366).

    Loads the full authorized row set (same tenant + ``operator_sub``
    isolation and None-on-miss non-disclosure as the paging read), registers
    it in a fresh hardened :class:`QueryEngine`, compiles *spec* into one
    parameterized read-only ``SELECT`` (:func:`compile_query`), and runs it
    under the output-row / output-byte / wall-time bounds of
    :mod:`~meho_backplane.answer_limits`.

    The result carries coverage metadata: when the spill was capped
    (``stored_rows < total_rows``) the query ran over the stored subset only,
    so it is labelled ``coverage="partial"`` and an aggregate over it is
    never presented as a whole-inventory total.

    Raises :class:`ResultHandleNotFoundError` (unknown / expired /
    cross-operator handle, or no tenant), :class:`ResultReadRejectedError`
    (rate or capacity, raised before the store is read),
    :class:`QueryContractError` (a field-vs-schema or value-shape violation),
    :class:`ResultQueryTimeoutError` (time budget exceeded), or
    :class:`ResultQueryOutputTooLargeError` (byte budget exceeded). Each
    transport maps these to its own recoverable-error shape.

    A spec with ``path`` is a document read, not a query: it branches to
    :func:`_read_document_path`, which uses *offset* / *limit* to page an
    array value or to read a text value in parts. *offset* / *limit* are
    ignored for a relational query.

    *small_form* is set by the MCP tool (the REST route keeps its own body):
    a filter that matched no stored row then adds a ``no_match`` block with
    values the filter fields really have.

    *for_agent* is set by the MCP tool. The query itself always runs on the
    plain stored values; only the rows of the answer get the envelope around
    declared free text, also a ``MIN`` / ``MAX`` of such a field.
    """
    if spec.path is not None:
        return await _read_document_path(
            operator, handle_id, spec.path, offset, limit, for_agent=for_agent
        )

    store = get_result_handle_store()
    max_output_rows = answer_limits.QUERY_ROWS
    max_bytes = answer_limits.QUERY_BYTES

    def work(raw: bytes, guard: _WorkerGuard) -> dict[str, Any]:
        row_set = store.decode_rows(
            raw,
            operator_sub=operator.sub,
            handle_id=handle_id,
            mcp_profile=result_profile_scope(operator.mcp_tool_profile),
        )
        if row_set is None:
            raise ResultHandleNotFoundError(handle_id)
        guard.check()
        _, truncated, effective_limit, encoded_rows, no_match = _query_pipeline_sync(
            guard, row_set.rows, spec, max_output_rows, small_form=small_form
        )
        # Byte cap applied AFTER the row cap: wide/nested rows can overflow
        # the token budget even under the row ceiling. The encode also
        # normalizes any non-JSON-native value (datetime, Decimal) to a
        # JSON-safe form for the transport layer, in one pass.
        if len(encoded_rows) > max_bytes:
            raise ResultQueryOutputTooLargeError(handle_id, len(encoded_rows), max_bytes)
        json_safe_rows: list[dict[str, Any]] = msgspec.json.decode(encoded_rows)
        guard.check()
        if for_agent:
            stored_text = StoredText(row_set.op_id, row_set.source_key)
            renamed = {aggregate_output_name(agg): agg.field for agg in spec.aggregate if agg.field}
            json_safe_rows = stored_text.rows(json_safe_rows, renamed=renamed)
            no_match = stored_text.no_match(no_match) if no_match is not None else None
        payload = _query_payload(handle_id, row_set, json_safe_rows, truncated, effective_limit)
        if no_match is not None:
            payload["no_match"] = no_match
        # The wire check encodes the whole response again, so it is worker
        # work under the same deadline, like the paging and ``path`` reads.
        _check_wire_ceiling(payload, handle_id, ResultQueryOutputTooLargeError.QUERY_REMEDIATION)
        return payload

    return await _run_admitted_read(operator, handle_id, store, work)


def _query_payload(
    handle_id: UUID,
    row_set: SpilledRowSet,
    rows: list[dict[str, Any]],
    truncated: bool,
    effective_limit: int,
) -> dict[str, Any]:
    """Shape the query response with its coverage metadata (worker thread)."""
    partial = row_set.stored_rows < row_set.total_rows
    coverage_note = (
        (
            f"This query ran over the {row_set.stored_rows} stored rows only; the "
            f"full result had {row_set.total_rows} rows (the spill was capped). "
            "Counts and aggregates cover the stored subset, not the whole inventory."
        )
        if partial
        else None
    )
    return {
        "handle_id": str(handle_id),
        "rows": rows,
        "offset": 0,
        "limit": effective_limit,
        "returned_rows": len(rows),
        "total_rows": row_set.total_rows,
        "stored_rows": row_set.stored_rows,
        "truncated": truncated,
        "coverage": "partial" if partial else "complete",
        "coverage_note": coverage_note,
    }


#: Remediation for an over-budget or timed-out ``path`` read.
_PATH_REMEDIATION = (
    "Point `path` at a smaller part of the document, or page an array value with a smaller `limit`."
)


async def _read_document_path(
    operator: Operator,
    handle_id: UUID,
    path: str,
    offset: int,
    limit: int | None,
    *,
    for_agent: bool = False,
) -> dict[str, Any]:
    """Resolve the RFC 6901 *path* against a handle's document (#3633).

    For a document handle that is the whole retained payload. For a rows
    handle it is the dict of top-level fields the reducer left out of the
    inline summary (``omitted_scalar_count``), so ``/stderr`` reads a value
    that was too big to ride inline. An array value pages: ``rows`` holds
    ``[offset : offset+limit]`` of its items, a non-object item wrapped as
    ``{"value": item}`` (the same shape the reducer gives a list of scalars).
    A text value comes back in parts (#4994): *offset* and *limit* count
    characters, and ``value`` holds the part (see :func:`_text_part`).
    Any other value comes back whole in ``value``. A pointer that does not
    resolve, or a rows handle with nothing kept beside its rows, is a
    :class:`QueryContractError`. The output byte budget is the same as for
    paging and queries, and so are admission and the deadline (#3640).
    With *for_agent* the envelope goes around declared free text last, so
    ``returned_chars`` and ``offset`` count the characters of the plain text.
    """
    try:
        tokens = parse_json_pointer(path)
    except JsonPointerError as exc:  # already checked by the spec; kept for direct callers
        raise QueryContractError(str(exc), loc="path") from exc
    store = get_result_handle_store()
    max_bytes = answer_limits.QUERY_BYTES

    def work(raw: bytes, guard: _WorkerGuard) -> dict[str, Any]:
        stored = store.decode_document(
            raw,
            operator_sub=operator.sub,
            handle_id=handle_id,
            mcp_profile=result_profile_scope(operator.mcp_tool_profile),
        )
        if stored is None:
            raise ResultHandleNotFoundError(handle_id)
        try:
            node = resolve_json_pointer(stored.document, tokens)
        except JsonPointerError as exc:
            raise QueryContractError(str(exc), loc="path") from exc
        guard.check()

        result: dict[str, Any] = {
            "handle_id": str(handle_id),
            "path": path,
            "value_type": json_type(node),
            "offset": offset,
            "truncated": False,
            "coverage": "complete",
            "coverage_note": None,
        }
        if isinstance(node, list):
            page_limit = _page_limit(limit)
            window = node[offset : offset + page_limit]
            rows = [item if isinstance(item, dict) else {"value": item} for item in window]
            result.update(
                limit=page_limit,
                rows=rows,
                returned_rows=len(rows),
                total_rows=len(node),
                stored_rows=len(node),
            )
            _check_output_budget(rows, handle_id, max_bytes)
        elif isinstance(node, str):
            result.update(_text_part(node, offset, limit, max_bytes, handle_id))
        else:
            result.update(
                limit=limit if limit is not None else DEFAULT_LIMIT,
                rows=[],
                value=node,
                returned_rows=1,
                total_rows=1,
                stored_rows=1,
            )
            _check_output_budget(node, handle_id, max_bytes)
        if for_agent:
            stored_text = StoredText(stored.op_id)
            for key in ("rows", "value"):
                if key in result:
                    result[key] = stored_text.at_path(result[key], tokens, stored.document)
        _check_wire_ceiling(result, handle_id, _PATH_REMEDIATION)
        return result

    return await _run_admitted_read(
        operator, handle_id, store, work, timeout_remediation=_PATH_REMEDIATION
    )


def _check_output_budget(value: Any, handle_id: UUID, max_bytes: int) -> None:
    """Refuse a ``path`` read whose JSON text is over the output budget."""
    output_bytes = len(msgspec.json.encode(value))
    if output_bytes > max_bytes:
        raise ResultQueryOutputTooLargeError(
            handle_id, output_bytes, max_bytes, remediation=_PATH_REMEDIATION
        )


def _text_part(
    text: str, offset: int, limit: int | None, max_bytes: int, handle_id: UUID
) -> dict[str, Any]:
    """The part of a text value that one ``path`` read returns (#4994).

    *offset* and *limit* count characters (Unicode code points), the way
    they count items for an array value. The part starts *offset*
    characters in and holds at most *limit* characters. Without a *limit*
    the cap is *max_bytes*: a character is at least one byte of JSON text,
    so no bigger part can fit the budget anyway. A part whose JSON text is
    over the budget is cut shorter until it fits (a binary search over the
    prefix length, so a few encodes at most), so a read never fails for
    size alone; ``returned_chars`` says how much came back and
    ``truncated`` whether more follows after ``offset + returned_chars``.
    Only a budget too small for even one character is refused.
    """
    cap = max_bytes if limit is None else limit
    part = text[offset : offset + cap]
    encoded_bytes = len(msgspec.json.encode(part))
    if encoded_bytes > max_bytes:
        fits, over = 0, len(part)  # the prefix of length ``fits`` is in budget
        while fits < over:
            probe = (fits + over + 1) // 2
            if len(msgspec.json.encode(part[:probe])) <= max_bytes:
                fits = probe
            else:
                over = probe - 1
        if fits == 0:
            raise ResultQueryOutputTooLargeError(
                handle_id, encoded_bytes, max_bytes, remediation=_PATH_REMEDIATION
            )
        part = part[:fits]
    return {
        "limit": cap,
        "rows": [],
        "value": part,
        "returned_rows": 1,
        "total_rows": 1,
        "stored_rows": 1,
        "returned_chars": len(part),
        "total_chars": len(text),
        "truncated": offset + len(part) < len(text),
    }
