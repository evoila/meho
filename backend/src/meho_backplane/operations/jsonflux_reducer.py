# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

# code-quality-allow: file-size — pre-existing 1332-line reducer (predates this
# rule); #3214 adds only the JSONFlux reduction-span call. Splitting the reducer
# is a separate refactor, out of scope for this surgical capture-seam change.

"""Real JSONFlux reducer — the production default behind the dispatcher seam.

G0.6.1-T3 (#753) of Initiative #750. Bridges the vendored
:mod:`meho_backplane.jsonflux` package (T2 #752) into the dispatcher's
:class:`~meho_backplane.operations.reducer.Reducer` Protocol contract.

The reducer's job, per CLAUDE.md postulate 6 / v0.1-spec §4 L294-311:
small payloads pass through verbatim with a ``None`` handle; an oversized
payload with no single collection is kept whole as a document record and
read back with a JSON Pointer ``path`` (#3633); a
set-shaped payload above the threshold (50 rows OR 4 KB serialized by
default) is catalogued from captured JSON, summarized as markdown, frozen
into a JSON Schema, and addressed by a
:class:`~meho_backplane.connectors.schemas.ResultHandle` carrying a
bounded sample so no agent ever sees the full set inline.

The inline sample is serialized **exactly once** (#134). It lives only
on :attr:`ResultHandle.sample_rows`; the compact inline ``summary`` the
reducer returns alongside the handle carries the *count* of preview rows
(``sample_rows_returned``) but not a second full copy of them. It is
bounded by *serialized bytes* (``jsonflux_sample_byte_budget`` setting,
default 4 KB), not only by row count -- an object-heavy list op whose
rows are tens of KB each drops preview rows.  A single selected row over the
budget is explicitly omitted rather than changed. The full set is untouched
and stays reachable via the spill + ``result_query``.

Why captured JSON is authoritative
==================================

The reducer bounds the detected payload before it serializes that payload for
threshold checking, then profiles all retained rows when it materializes.
DuckDB remains on the lazy relational
``result_query`` path only: it is not an authoritative source for schema,
summary, or preview rows, because its Arrow projection can be lossy.

Why the reducer detects the collection itself
=============================================

``register(unwrap="auto")`` unwraps a *wrapped collection of objects*
(``{"results": [{...}, ...]}`` → one row per object) but classifies a
*list of scalars* (Vault's ``{"keys": ["a", "b", ...]}``) as metadata,
collapsing it to a single 1-row table. Vendor list ops emit both
shapes, so the reducer locates the primary collection first
(``value`` / ``results`` / ``elements`` / ``keys`` envelopes, a bare
top-level list, or the largest list value) and normalizes a
list-of-scalars to ``[{column: value}, ...]`` rows before registering.
That makes the row count — the threshold input — correct for every
vendor shape, not just the object-collection happy path.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import msgspec
import structlog
from pydantic import ValidationError

from meho_backplane.broadcast.events import resolve_op_class
from meho_backplane.connectors.result_handle_store import (
    SOURCE_KEY_METADATA,
    ResultHandleStore,
    get_result_handle_store,
)
from meho_backplane.connectors.schemas import (
    DrillInUnavailableReason,
    FetchMore,
    FetchMoreDrillIn,
    FetchMoreNativePagination,
    PaginationHint,
    ResultHandle,
)
from meho_backplane.flight_recorder import capture as flight_recorder_capture
from meho_backplane.input_refusal import refusal_entries
from meho_backplane.jsonflux.query.json_pointer import json_type
from meho_backplane.jsonflux.query.result_catalog import (
    AdmissionGuard,
    AdmissionLimitError,
    ResultFieldCatalog,
    _build_catalog_from_admitted,
)
from meho_backplane.op_classes import CREDENTIAL_OP_CLASSES
from meho_backplane.operations.answer_ready import (
    COUNTS_BYTE_BUDGET,
    ITEMS_BYTE_BUDGET,
    column_counts,
    fit_items,
    pick_columns,
    read_more_line,
)
from meho_backplane.operations.reducer import SECRET_REVEAL_CONTEXT_KEY
from meho_backplane.operations.required_fields import REQUIRED_FIELDS_CONTEXT_KEY
from meho_backplane.operations.result_document import (
    DOCUMENT_RECORD,
    document_drill_in_rationale,
    document_outline,
    document_schema,
    document_summary_md,
    example_path,
    json_text_bytes,
)
from meho_backplane.operations.untrusted_fields import untrusted_text_fields_of
from meho_backplane.settings import get_settings

__all__ = ["JsonFluxReducer"]

_log = structlog.get_logger(__name__)

#: MCP meta-tool that reads spilled rows back from a handle. The
#: drill-in rationale + ``mcp_tool`` field name it so an agent reading
#: the envelope can act on more than the inline sample without a
#: discovery dance. Must match the registered tool name in
#: :mod:`meho_backplane.mcp.tools.result_query`. The rationale strings
#: below are module-level constants so the wording stays consistent
#: across every reducing dispatch (the agent / consumer sees the same
#: prose every time) and so the tests can assert against a stable anchor.
_RESULT_QUERY_TOOL = "result_query"

#: REST route that reads the same spilled handle back — the sibling of the
#: ``result_query`` MCP tool (#3179). Named in the drill-in rationale
#: alongside the MCP tool so a REST consumer that received the handle over
#: ``POST /api/v1/operations/call`` (never touching MCP) still learns how to
#: page it. Must match the route mounted in
#: :mod:`meho_backplane.api.v1.operations`.
_RESULT_QUERY_REST_ROUTE = "POST /api/v1/operations/result-query"

#: Shared workaround tail for every no-spill rationale: whatever the
#: cause, the recovery the agent can act on is the same.
_DRILL_IN_WORKAROUND = (
    "To act on more than the sample, re-call the operation with narrower "
    "params (see ``native_pagination`` below)."
)

#: Appended to every available drill-in rationale. The handle holds what the
#: vendor returned for this one call. MEHO does not know whether that was all
#: of the vendor's data (a paged API may have returned only the first page),
#: so the prose never calls the handle complete (#3676).
_SOURCE_COVERAGE_NOTE = " The vendor may hold more rows (see ``native_pagination``)."

#: The same point in plain words for the short answer-ready line. That line
#: may come without a
#: ``native_pagination`` text, so it does not point there.
_SOURCE_COVERAGE_NOTE_SHORT = " The vendor may hold more rows than this call returned."

#: Per-reason rationale for the ``available=False`` drill-in branch
#: (#1629). Keyed by the machine-readable
#: :data:`~meho_backplane.connectors.schemas.DrillInUnavailableReason`
#: that ships alongside it, so the prose and the ``reason`` field can
#: never drift apart. Before #1629 a single ambiguous string named both
#: causes at once and the operator could not tell which one fired.
_DRILL_IN_UNAVAILABLE_RATIONALES: dict[DrillInUnavailableReason, str] = {
    "no_tenant_context": (
        "The rows this call returned were not spilled to the read-back store for "
        "this handle: the reduce ran without a usable tenant context "
        "(``tenant_id`` / ``operator_sub``), so the rows could not be "
        f"keyed to a tenant. {_DRILL_IN_WORKAROUND}"
    ),
    "result_store_unavailable": (
        "The rows this call returned were not spilled to the read-back store for "
        "this handle: the result store did not persist the rows (backend "
        f"unreachable, write rejected, or disabled). {_DRILL_IN_WORKAROUND}"
    ),
    "admission_limit_exceeded": (
        "The captured result exceeded the reducer profiling work limit, so "
        "its rows were not profiled or retained for drill-in. "
        f"{_DRILL_IN_WORKAROUND}"
    ),
}


def _drill_in_available_rationale(
    handle_id: UUID,
    stored_rows: int,
    total_rows: int,
    omitted_fields: int = 0,
    omitted_fields_stored: bool = False,
) -> str:
    """Agent-facing prose for a spilled handle the read-back tool can serve.

    *omitted_fields* (#3633) is the number of top-level scalar fields the
    inline summary left out (``omitted_scalar_count``). When the store kept
    them with the rows (*omitted_fields_stored*) the prose names the
    ``path`` read that returns them; otherwise it says they are not
    retrievable from this handle, so the agent is never sent to a read
    that fails.
    """
    tail_note = (
        ""
        if stored_rows >= total_rows
        else (
            f" Only the first {stored_rows} of {total_rows} rows were "
            "spilled; rows past that are not retrievable."
        )
    )
    omitted_note = _omitted_fields_note(omitted_fields, omitted_fields_stored)
    return (
        f"The {total_rows} rows this call returned are retrievable over MCP "
        f"via the ``{_RESULT_QUERY_TOOL}`` tool or over REST via "
        f"``{_RESULT_QUERY_REST_ROUTE}``. Call either with "
        f"``handle_id={handle_id}`` plus ``offset`` / ``limit`` to page "
        f"beyond the inline sample, or pass a ``query`` (``filter`` / "
        f"``select`` / ``group_by`` / ``aggregate`` / ``order_by`` / "
        f"``limit``) to have the backplane return just the matching rows or "
        f"the per-group counts instead of the whole set.{tail_note}{omitted_note}"
        f"{_SOURCE_COVERAGE_NOTE}"
    )


def _omitted_fields_note(omitted_fields: int, stored: bool) -> str:
    """The drill-in sentence about fields the inline summary left out (#3633)."""
    if omitted_fields <= 0:
        return ""
    if stored:
        return (
            f" {omitted_fields} top-level field(s) did not fit the inline summary "
            "(``omitted_scalar_count``); they are kept with the rows. Read one with "
            '``query={"path": "/<field name>"}`` or all of them with ``query={"path": ""}``.'
        )
    return (
        f" {omitted_fields} top-level field(s) did not fit the inline summary "
        "(``omitted_scalar_count``) and were too large to keep with the rows, so "
        "they are not retrievable from this handle; a ``path`` read fails. "
        "Re-run the operation with params that shrink those fields to see them."
    )


_NATIVE_PAGINATION_UNAVAILABLE_RATIONALE: str = (
    "The underlying op did not register a ``pagination_hint`` in its "
    "metadata; native pagination params for this op are not documented "
    "here. The connector author (or, for an ingested op, an operator) may "
    "add one in the op's ``llm_instructions.pagination_hint`` slot to "
    "surface specific param names + an example next call."
)

#: Envelope keys vendor list ops wrap their collections under, in
#: priority order: vCenter REST (``value``), NSX policy/manager API
#: (``results``), SDDC Manager (``elements``), Vault KV (``keys``).
_ENVELOPE_KEYS = ("value", "results", "elements", "keys", "items", "data")

#: Pagination / HATEOAS metadata keys the largest-list fallback (case 3)
#: must NOT count as a real collection field. Vendors ship these list- or
#: object-valued siblings *alongside* the actual collection: vROps /
#: VCF-operations wraps ``resourceList`` next to a ``links`` HATEOAS array
#: and a ``pageInfo`` cursor block. They are transport metadata, not
#: coordinate fields of a detail object, so excluding them before the
#: single-vs-multi-list decision keeps a paginated collection payload
#: (``{resourceList, pageInfo, links}``) classified as ONE real list field
#: (still reduced) while a genuine dict-of-arrays detail object
#: (``k8s.pod.info``: ``containers`` / ``container_statuses`` / ``volumes`` /
#: ``conditions`` — none of them metadata) still counts >1 real list field
#: and passes through verbatim (#2113 / #2184).
_METADATA_LIST_KEYS = frozenset({"links", "_links", "pageInfo", "page_info"})

#: Column name used when a list-of-scalars is normalized into row dicts.
_SCALAR_COLUMN = "value"

#: ``context`` key carrying the op's result-ordering hint (a plain dict the
#: dispatcher lifts from ``llm_instructions``). Mirrors the
#: ``pagination_hint`` threading: connector authors declare it at op
#: registration, the dispatcher forwards it verbatim, the reducer reads it
#: here. Recognised value: ``{"sample": "tail"}`` -- the op's collection is
#: chronologically ordered oldest-first (k8s/kubectl log line order) and the
#: meaningful inline preview is the *most-recent* rows, not the oldest.
_ORDERING_CONTEXT_KEY = "result_ordering"

#: The one ``sample`` ordering that changes the sample query: take the rows
#: from the tail of the collection (the most-recent N) rather than the head.
#: Any other / absent value keeps the head-first default, which is correct
#: for order-agnostic sets (Vault key lists, topology rows) where neither
#: end is "more recent".
_SAMPLE_TAIL = "tail"

#: ``context`` key carrying the op's preserved-scalar hint (#3084). Mirrors
#: the ``result_ordering`` threading: the connector author registers
#: ``llm_instructions["result_scalars"] = {"keys": [...]}`` on an op whose
#: dict payload carries poll-relevant scalars *next to* the reduced
#: collection (VCF Installer's ``Validation``: ``id`` / ``executionStatus``
#: / ``resultStatus`` beside ``validationChecks[]``); the dispatcher
#: forwards the dict verbatim and :meth:`JsonFluxReducer._assemble` copies
#: the listed keys' scalar values into the inline summary so the reduction
#: never swallows the identity the caller needs for the next call (the
#: submit → poll loop of #3084).
_RESULT_SCALARS_CONTEXT_KEY = "result_scalars"

#: ``context`` key carrying bounded top-level object projections. An op may
#: register ``llm_instructions["result_objects"] = {"objects": {"leaf":
#: ["subject", "san"]}}`` when a reduced collection has one small identity
#: object a caller still needs inline. Unlike ``result_scalars``, this is
#: deliberately narrow: only named direct children are copied (scalars, short
#: scalar lists, and short lists of flat scalar objects such as a question's
#: ``choices``) and a fixed byte budget prevents an op hint from
#: reintroducing a large envelope.
_RESULT_OBJECTS_CONTEXT_KEY = "result_objects"

#: ``context`` key carrying the op's row-digest hint (#3122). Extends the
#: ``result_scalars`` pattern to the *collection* the reduction spills: the
#: connector author registers ``llm_instructions["result_digest"] =
#: {"collection": ..., "status_field": ..., "name_field": ..., "active_states":
#: [...], "failed_states": [...]}`` on an op whose dict payload is a
#: dict-of-arrays where ONE array is THE collection and the sibling arrays are
#: companions (VCF Installer's ``SddcTask``: ``sddcSubTasks[]`` beside a
#: populated ``milestones[]``). The hint does two jobs: (1) it names the
#: collection to reduce, so :func:`_detect_collection` reduces it directly
#: instead of hitting the #2113 multi-list detail-object exemption and passing
#: the whole document through UNREDUCED; (2) it drives the inline digest
#: :func:`_row_digest` writes onto the summary — per-``status_field`` counts,
#: the ``name_field`` of every row in an ``active_states`` state, and every row
#: in a ``failed_states`` state preserved WHOLE (with its nested ``errors[]``)
#: so a failure never requires a drill-in (the #3084 drivability lesson).
_RESULT_DIGEST_CONTEXT_KEY = "result_digest"

#: ``context`` key carrying the op's document hint (a plain dict the dispatcher
#: lifts from ``llm_instructions.result_document``). ``{"always": true}`` keeps
#: the whole payload as a document record whatever its size, so an op whose
#: result other operations load by its handle (a migration inventory) always
#: returns one. Without the hint, a small payload passes through inline.
_RESULT_DOCUMENT_CONTEXT_KEY = "result_document"

#: ``context`` key carrying the op's result-handle hint (#5143). An op whose
#: result other operations take by its handle (an inventory read) registers
#: ``llm_instructions["result_handle"] = {"always": true}``. A result under
#: the limits then comes back whole *and* is stored, so the caller also gets a
#: handle. Over the limits nothing changes. A credential-class op never gets
#: the stored copy.
_RESULT_HANDLE_CONTEXT_KEY = "result_handle"

#: Summary keys the reducer itself owns. A hinted scalar key colliding with
#: one of these is skipped (with a warning) — the reduction bookkeeping is
#: load-bearing for every consumer and must never be shadowed by a vendor
#: field that happens to share a name.
_RESERVED_SUMMARY_KEYS = frozenset(
    {
        "row_count",
        "total",
        "sample_rows_returned",
        "sample_bytes",
        "source_key",
        "result_object_truncations",
        "result_object_note",
        "omitted_scalar_count",
        "result_record",
        "root_type",
        "document_bytes",
        "top_level_fields",
        "top_level_field_count",
        "parts_not_inline",
        "parts_not_inline_count",
        "parts_note",
    }
)

#: JSON scalar types a ``result_scalars`` hint may preserve. ``bool`` is an
#: ``int`` subclass, so listing ``int`` covers it; ``None`` is allowed
#: separately. Anything else (nested dict, list) is skipped with a warning —
#: the hint is named *scalars* because copying an unbounded vendor object
#: into the inline summary would defeat the reduction it rides on.
_SCALAR_VALUE_TYPES = (str, int, float)

#: Sensitivity classes (the ``op_class`` of the context, else the op id's class)
#: whose scalars are NOT kept by default (#3633 / #3549). Their ops keep the
#: explicit ``result_scalars`` opt-in, so an automatic copy never surfaces a
#: secret-shaped value. Same set as ``operations.approval_context``.
_CREDENTIAL_CLASSES = CREDENTIAL_OP_CLASSES

#: Bounds for the default scalar-sibling rule (#3633 / #3549). Without an
#: op hint, the reducer keeps a reduced payload's scalar siblings inline, but
#: only up to this many keys, this many serialized bytes in total, and this
#: many serialized bytes per key. The total stays well under the reduction
#: threshold, so the inline summary is always smaller than the response it
#: replaces. Skipped keys are counted under ``omitted_scalar_count``; the
#: caller reads them from the handle.
_DEFAULT_SCALAR_MAX_KEYS = 32
_DEFAULT_SCALAR_BYTE_BUDGET = 1024
_DEFAULT_SCALAR_VALUE_BYTE_CAP = 512

#: The one byte budget of the whole inline summary (#5139). It covers the
#: reducer's own keys, the plain values next to the rows (hinted or not),
#: the ``result_objects`` projection, the digest, the parts and every note.
#: A part is a top-level object or list next to the reduced rows
#: (``assumptions``, ``totals``, ``unknowns``). Every part is stored with the
#: rows. Whole parts are copied inline while the summary stays under the
#: limit; the rest are named under ``parts_not_inline``. The names list has
#: its own budget, so many long names cannot grow the summary either. When
#: the names and the note still leave no room, the largest values move out
#: to the store (:func:`_fit_inline`): a plain value is counted under
#: ``omitted_scalar_count``, an object or list (a digest list, a hinted
#: object's projection) is named under ``parts_not_inline``. So the limit
#: always holds and nothing moved out is lost.
_INLINE_SUMMARY_BYTE_LIMIT = 4096
_PARTS_NAMES_BYTE_BUDGET = 512

#: Bounds for the opt-in object projection. They constrain descriptor
#: metadata as well as the copied JSON so a malformed or overly broad hint
#: degrades to a smaller summary instead of bypassing JSONFlux.
_MAX_RESULT_OBJECTS = 8
_MAX_RESULT_OBJECT_FIELDS = 8
_RESULT_OBJECT_BYTE_BUDGET = 4096
_RESULT_OBJECT_VALUE_BYTE_BUDGET = 1024
_RESULT_OBJECT_LIST_ITEMS = 16
_RESULT_OBJECT_TRUNCATIONS_KEY = "result_object_truncations"
#: Summary key carrying the plain-language note on how to get a truncated
#: hinted object whole (a ``path`` read on the handle), or that it cannot be.
_RESULT_OBJECT_NOTE_KEY = "result_object_note"


@dataclass(frozen=True, slots=True)
class _MaterializedSet:
    """The artefacts :meth:`JsonFluxReducer._materialize` carries forward.

    ``full_rows`` is the complete normalized row list carried to the
    asynchronous spill.  An admission-limited result intentionally leaves it
    empty: rejected graphs are never copied, serialized, or persisted.
    """

    handle_id: UUID
    total_rows: int
    schema_: dict[str, Any]
    summary_md: str
    sample_rows: list[dict[str, Any]]
    full_rows: list[dict[str, Any]]
    admission_limited: bool = False


@dataclass(frozen=True, slots=True)
class _SpillOutcome:
    """What :meth:`JsonFluxReducer._spill` reports back to the assembler.

    Exactly one of the two fields is set: ``stored_rows`` (the spill
    succeeded; how many rows are retrievable via ``result_query``) or
    ``skip_reason`` (the spill was skipped or failed; the
    machine-readable cause the drill-in branch surfaces, #1629). The
    pre-#1629 shape was a bare ``int | None`` whose ``None`` collapsed
    every distinct skip cause into one indistinguishable state.
    """

    stored_rows: int | None = None
    skip_reason: DrillInUnavailableReason | None = None
    #: The omitted scalar fields (#3633) were kept with the rows, so a
    #: ``path`` read on the handle returns them. Only meaningful when
    #: ``stored_rows`` is set.
    omitted_fields_stored: bool = False


@dataclass(frozen=True, slots=True)
class _InlinePlan:
    """What :meth:`JsonFluxReducer._plan_inline` decided before the spill (#5139).

    ``summary`` is the inline summary without the two notes whose text
    depends on the spill outcome (``parts_note``, ``result_object_note``);
    :meth:`JsonFluxReducer._assemble` writes those. ``sample_rows`` is the
    bounded preview. ``displaced`` holds the values the byte budget moved
    out of the summary; :meth:`JsonFluxReducer.reduce` stores them with the
    rows, like the scalars the default rule left out, so a ``path`` read
    returns them. ``parts_not_inline`` names the parts that did not fit and
    the objects and lists that moved out.
    """

    summary: dict[str, Any]
    sample_rows: list[dict[str, Any]]
    displaced: dict[str, Any]
    parts_not_inline: list[str]
    #: Set by :func:`_answer_ready_plan` (every op but a credential-class
    #: one): the handle gets one read-more line instead of the two long texts.
    answer_ready: bool = False
    #: The columns of the ``items`` table, empty when the summary has none.
    items_columns: tuple[str, ...] = ()
    #: The summary has a ``counts`` block.
    has_counts: bool = False


class JsonFluxReducer:
    """Materialize large set-shaped payloads; pass small ones through.

    Structurally satisfies the
    :class:`~meho_backplane.operations.reducer.Reducer` Protocol (the
    Protocol is :func:`~typing.runtime_checkable`, so no explicit
    inheritance is needed and ``isinstance(reducer, Reducer)`` accepts
    this class).

    Thresholds default to v0.1-spec §4: a payload materializes when its
    detected collection has **more than** ``row_threshold`` rows **or**
    serializes to more than ``byte_threshold`` bytes. ``row_threshold=0``
    forces materialization for every non-empty set (test / force mode).
    """

    def __init__(
        self,
        *,
        row_threshold: int = 50,
        byte_threshold: int = 4096,
        sample_size: int = 5,
        ttl_seconds: int = 3600,
        store: ResultHandleStore | None = None,
        max_spill_rows: int | None = None,
        sample_byte_budget: int | None = None,
        admission_guard: AdmissionGuard | None = None,
    ) -> None:
        self._row_threshold = row_threshold
        self._byte_threshold = byte_threshold
        self._sample_size = sample_size
        self._ttl_seconds = ttl_seconds
        # ``store`` / ``max_spill_rows`` / ``sample_byte_budget`` default
        # to ``None`` so the production singleton (installed via
        # ``set_default_reducer``) resolves them lazily at reduce time --
        # the store from the shared broadcast Valkey client, the row cap
        # and the sample byte budget from settings. Tests inject a fake
        # store + explicit caps to exercise the spill / budget paths
        # in-process.
        self._store = store
        self._max_spill_rows = max_spill_rows
        self._sample_byte_budget = sample_byte_budget
        self._admission_guard = admission_guard

    async def reduce(
        self,
        payload: Any,
        schema: dict[str, Any] | None,
        context: dict[str, Any] | None = None,
    ) -> tuple[Any, ResultHandle | None]:
        """Return ``(payload, None)`` or ``(summary, ResultHandle)``.

        An op with the ``result_handle`` hint gets ``(payload, ResultHandle)``
        for a result under the limits: the whole payload, plus a handle to a
        stored copy of it (#5143).

        See the class docstring for the threshold + collection-detection
        contract. ``schema`` is accepted to satisfy the Protocol; the
        reducer infers the materialized schema from the DuckDB-registered
        table rather than the descriptor schema. ``context`` carries the
        op's :class:`~meho_backplane.connectors.schemas.PaginationHint`
        (under the ``pagination_hint`` key) when the op registered one
        via its ``llm_instructions``; the reducer copies the hint
        verbatim into :attr:`ResultHandle.fetch_more.native_pagination`.

        When the materialized set is spilled to the read-back store
        (G0.20-T7 #1507), the handle's
        :attr:`FetchMore.drill_in` flips to ``available=True`` and names
        the ``result_query`` MCP tool an agent can call to page beyond the
        inline sample. A spill that is skipped or fails (no tenant in
        context, store unreachable) leaves ``drill_in.available=False`` --
        the inline sample still ships, and (#1629) the branch carries a
        machine-readable ``reason`` naming which skip fired so the
        reduced-but-unspilled response is self-explanatory.

        A ``reveal_secret: true`` run (:data:`SECRET_REVEAL_CONTEXT_KEY`)
        gets ``(payload, None)``: nothing is stored.

        The fields a connector always keeps (:func:`_required_values`) come
        first in every summary, whole, outside the summary's size limits.
        """
        del schema  # schema is inferred from captured rows

        result, handle = await self._reduce(payload, context)
        if handle is None or result is payload or not isinstance(result, dict):
            return result, handle
        kept = _required_values(payload, context)
        if not kept:
            return result, handle
        return {**kept, **{k: v for k, v in result.items() if k not in kept}}, handle

    async def _reduce(
        self, payload: Any, context: dict[str, Any] | None
    ) -> tuple[Any, ResultHandle | None]:
        """:meth:`reduce` without the fields a connector always keeps."""
        if context and context.get(SECRET_REVEAL_CONTEXT_KEY) is True:
            return payload, None
        if _always_document(context):
            # The op asked for a stored document whatever the size: no
            # collection detection, no inline pass-through of a small payload.
            return await self._reduce_document(payload, context, always=True)

        # Resolve the digest hint once (#3122) so both the collection detection
        # and the row-digest read the same validated spec — a single warning on
        # a malformed hint, not one per consumer.
        digest_spec = _resolve_digest_hint(context)
        envelope_key, rows = _detect_collection(payload, digest_spec)
        if rows is None:
            # No single collection (scalar root, dict-of-scalars, or a
            # multi-list detail object). Small ones pass through; an
            # oversized one is kept whole as a document record (#3633).
            return await self._reduce_document(payload, context)

        # Bound the entire captured payload before normalizing rows,
        # inspecting hinted siblings, or serializing the enclosing payload for
        # the byte threshold. This keeps deep/wide rejected envelope graphs
        # out of every later reducer path.
        try:
            self._resolve_admission_guard().require(payload)
        except AdmissionLimitError:
            materialized = self._admission_limited_materialized(len(rows))
            summary, handle = self._assemble(
                materialized,
                context,
                _SpillOutcome(skip_reason="admission_limit_exceeded"),
                self._plan_inline(materialized, None, context),
            )
            self._record_flux_span(rows, materialized, summary, context)
            return summary, handle

        if not self._over_threshold(rows, payload):
            return await self._small_result(payload, context)

        materialized = self._materialize(rows, context)
        preserved_scalars, omitted_scalars = _preserved_scalars(payload, envelope_key, context)
        hinted_objects = _hinted_objects(payload, envelope_key, context)
        parts = _sibling_parts(payload, envelope_key, context, skip=frozenset(hinted_objects))
        digest = _row_digest(rows, envelope_key, digest_spec)
        # The inline layout is decided before the spill, so every value the
        # byte budget moves out of the summary is stored with the rows.
        plan = self._plan_inline(
            materialized, envelope_key, context, preserved_scalars, hinted_objects, digest, parts
        )
        if not _is_credential_class(context):
            preferred = (
                (digest_spec.name_field, digest_spec.status_field)
                if digest_spec is not None and digest_spec.collection == envelope_key
                else ()
            )
            plan = _answer_ready_plan(plan, materialized.full_rows, preferred)
        kept_fields = {
            **omitted_scalars,
            **plan.displaced,
            **{key: value for key, (value, _fields) in hinted_objects.items()},
            **parts,
        }
        spill_outcome = await self._spill(materialized, context, kept_fields, envelope_key)
        summary, handle = self._assemble(materialized, context, spill_outcome, plan)
        self._record_flux_span(rows, materialized, summary, context)
        return summary, handle

    async def _reduce_document(
        self, payload: Any, context: dict[str, Any] | None, *, always: bool = False
    ) -> tuple[Any, ResultHandle | None]:
        """Keep an oversized non-collection payload whole under a handle (#3633).

        Small payloads (at or under the byte threshold) pass through
        unchanged, as before, unless *always* is set (the op's
        ``result_document`` hint): then a small payload is stored too, and
        passes through inline only when the store did not keep it.
        Credential-class ops and reduces without an ``op_id`` also pass
        through unchanged: their payload is never copied into the read-back
        store by this path. A payload over the admission work limit gets a
        handle with drill-in unavailable and no copy, the same as an
        over-limit collection.

        Otherwise the whole payload is stored as a document record and the
        caller gets a bounded inline summary: the root type, the serialized
        size, a field outline (names and kinds), and, under the default
        scalar rule, the small top-level scalar values.
        """
        if payload is None or _is_credential_class(context):
            return payload, None
        handle_id = uuid.uuid4()
        root_type = json_type(payload)
        try:
            self._resolve_admission_guard().require(payload)
        except AdmissionLimitError:
            summary: dict[str, Any] = {
                "result_record": DOCUMENT_RECORD,
                "root_type": root_type,
                "status": "unprofiled",
                "reason": "admission_limit_exceeded",
            }
            handle = self._document_handle(
                handle_id,
                document_schema(payload, {}),
                "One result exceeded the admission work limit, so it was not kept.",
                context,
                _SpillOutcome(skip_reason="admission_limit_exceeded"),
                path="",
            )
            return summary, handle

        document_bytes = len(_serialize(payload))
        small = document_bytes <= self._byte_threshold
        if small and not always:
            return await self._small_result(payload, context, document_bytes)

        outline = document_outline(payload)
        field_count = len(payload) if isinstance(payload, dict) else 0
        spill_outcome = await self._spill_document(handle_id, payload, document_bytes, context)
        if small and spill_outcome.skip_reason is not None:
            # The store did not keep it; a small result still reaches the caller whole.
            return payload, None
        summary = {}
        if isinstance(payload, dict):
            kept = frozenset(_required_values(payload, context))
            summary, omitted = _default_scalar_siblings(payload, None, skip=kept)
            if omitted:
                summary["omitted_scalar_count"] = len(omitted)
        summary.update(
            {
                "result_record": DOCUMENT_RECORD,
                "root_type": root_type,
                "document_bytes": document_bytes,
            }
        )
        if isinstance(payload, dict):
            summary["top_level_fields"] = outline
            summary["top_level_field_count"] = field_count
        handle = self._document_handle(
            handle_id,
            document_schema(payload, outline),
            document_summary_md(root_type, document_bytes, outline, field_count),
            context,
            spill_outcome,
            path=example_path(outline),
        )
        return summary, handle

    async def _small_result(
        self, payload: Any, context: dict[str, Any] | None, document_bytes: int | None = None
    ) -> tuple[Any, ResultHandle | None]:
        """Return a result under the limits whole; add a handle when the op asks (#5143).

        Without the ``result_handle`` hint this is the plain pass-through. With
        it, the whole payload is also stored as a document record and the
        handle comes back next to the unchanged payload, so an operation that
        takes handles can use even a small result. A credential-class op, a
        reduce without an ``op_id``, and a ``None`` payload store nothing. When
        the store does not keep the record, the payload still comes back whole,
        with no handle.
        """
        if payload is None or not _always_handle(context) or _is_credential_class(context):
            return payload, None
        handle_id = uuid.uuid4()
        if document_bytes is None:
            document_bytes = len(_serialize(payload))
        spill_outcome = await self._spill_document(handle_id, payload, document_bytes, context)
        if spill_outcome.stored_rows is None:
            return payload, None
        handle = self._document_handle(
            handle_id,
            document_schema(payload, document_outline(payload)),
            (
                f"The whole result ({document_bytes} bytes) is inline. It is also stored "
                "under this handle, so an operation that takes a result handle can use it."
            ),
            context,
            spill_outcome,
            path="",
        )
        return payload, handle

    async def _spill_document(
        self,
        handle_id: UUID,
        payload: Any,
        document_bytes: int,
        context: dict[str, Any] | None,
    ) -> _SpillOutcome:
        """Store *payload* as a document record; report what happened.

        Mirrors :meth:`_spill`: a reduce without a usable tenant context is a
        ``no_tenant_context`` skip, and a store that did not keep the record
        (over the per-record byte cap, or unreachable) is a
        ``result_store_unavailable`` skip. Never raises.
        """
        tenant = _spill_tenant(context)
        op_id = context.get("op_id") if context else None
        if tenant is None:
            _log.warning(
                "result_document_spill_skipped",
                reason="no_tenant_context",
                op_id=op_id,
                handle_id=str(handle_id),
            )
            return _SpillOutcome(skip_reason="no_tenant_context")
        store = self._store if self._store is not None else get_result_handle_store()
        stored = await store.spill_document(
            tenant_id=tenant[0],
            operator_sub=tenant[1],
            handle_id=handle_id,
            op_id=op_id,
            document=payload,
            ttl_seconds=self._ttl_seconds,
            metadata={"root_type": json_type(payload), "document_bytes": document_bytes},
        )
        if not stored:
            _log.warning(
                "result_document_spill_skipped",
                reason="result_store_unavailable",
                op_id=op_id,
                handle_id=str(handle_id),
            )
            return _SpillOutcome(skip_reason="result_store_unavailable")
        # A document has no rows; ``stored_rows`` set (to 0) means "stored".
        return _SpillOutcome(stored_rows=0)

    def _document_handle(
        self,
        handle_id: UUID,
        schema_: dict[str, Any],
        summary_md: str,
        context: dict[str, Any] | None,
        spill_outcome: _SpillOutcome,
        *,
        path: str,
    ) -> ResultHandle:
        """Build the :class:`ResultHandle` for a document record.

        A stored document gets a drill-in that names ``result_query`` with a
        ``path`` example. A skipped one reuses the shared unavailable branch.
        """
        if spill_outcome.stored_rows is None:
            drill_in = _build_drill_in(
                handle_id=handle_id,
                total_rows=0,
                spill_outcome=spill_outcome,
                ttl_seconds=self._ttl_seconds,
            )
        else:
            drill_in = FetchMoreDrillIn(
                available=True,
                rationale=document_drill_in_rationale(
                    handle_id, _RESULT_QUERY_TOOL, _RESULT_QUERY_REST_ROUTE, path
                ),
                mcp_tool=_RESULT_QUERY_TOOL,
                example_call={
                    "tool": _RESULT_QUERY_TOOL,
                    "args": {"handle_id": str(handle_id), "query": {"path": path}},
                },
                expires_at=datetime.now(UTC) + timedelta(seconds=self._ttl_seconds),
            )
        return ResultHandle(
            handle_id=handle_id,
            summary_md=summary_md,
            schema_=schema_,
            total_rows=None,
            sample_rows=None,
            ttl_seconds=self._ttl_seconds,
            fetch_more=FetchMore(
                drill_in=drill_in,
                native_pagination=_native_pagination_from_context(context),
            ),
        )

    @staticmethod
    def _record_flux_span(
        rows: list[Any],
        materialized: _MaterializedSet,
        summary: Any,
        context: dict[str, Any] | None,
    ) -> None:
        """Emit the flight-recorder JSONFlux reduction span (#3214).

        Metadata only (input rows -> kept fields -> output size -> handle id);
        best-effort (F7) and a no-op when capture is off, so a non-dispatch
        reduce or a disabled recorder pays a single contextvar read. The
        kept-field extraction is fully isinstance-guarded so it can NEVER raise
        into :meth:`reduce` (which ``_reduce_or_error`` wraps -- a raise here
        would turn a dispatch success into a connector_error, an F7 violation).
        """
        flight_recorder_capture.record_jsonflux_reduction(
            op_id=context.get("op_id") if context else None,
            input_rows=len(rows),
            total_rows=materialized.total_rows,
            kept_fields=_flux_kept_fields(materialized.schema_),
            summary=summary,
            handle_id=materialized.handle_id,
        )

    def _over_threshold(self, rows: list[Any], payload: Any) -> bool:
        """True when *rows* exceeds the row OR byte threshold.

        ``row_threshold=0`` forces every non-empty collection over the
        bound (force mode). An empty collection never materializes — a
        0-row handle carries no information a pass-through doesn't.
        """
        if not rows:
            return False
        if len(rows) > self._row_threshold:
            return True
        return len(_serialize(payload)) > self._byte_threshold

    def _materialize(
        self,
        rows: list[Any],
        context: dict[str, Any] | None,
    ) -> _MaterializedSet:
        """Build all derived result artifacts from captured JSON rows.

        ``rows`` has passed the admission guard at :meth:`reduce` before
        normalization and threshold serialization. The catalog therefore
        traverses top-level values only; nested values are already admitted.
        DuckDB/Arrow construction is deliberately deferred to ``result_query``.

        ``context`` carries the dispatcher's per-call extras --
        ``op_id``, ``operator_sub``, ``source_kind``, ``target_id``,
        ``tenant_id``, ``pagination_hint`` (when the op registered one).
        The reducer reads ``pagination_hint`` to build
        :attr:`FetchMore.native_pagination` and ``tenant_id`` /
        ``operator_sub`` to spill; the rest is informational.
        """
        table_rows = _normalize_rows(rows)
        catalog = _build_catalog_from_admitted(table_rows)
        sample_from_tail = _sample_from_tail(context)
        total_rows = len(table_rows)
        schema_ = catalog.to_json_schema()
        sample_rows = _sample_from_raw(table_rows, self._sample_size, from_tail=sample_from_tail)
        summary_md = _describe_from_catalog(catalog, total_rows)

        return _MaterializedSet(
            handle_id=uuid.uuid4(),
            total_rows=total_rows,
            schema_=schema_,
            summary_md=summary_md,
            sample_rows=sample_rows,
            full_rows=table_rows,
        )

    @staticmethod
    def _admission_limited_materialized(total_rows: int) -> _MaterializedSet:
        """Return the bounded handle artifacts for a rejected raw graph."""
        return _MaterializedSet(
            handle_id=uuid.uuid4(),
            total_rows=total_rows,
            schema_={
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {},
                    "x-result-reduction-status": "unprofiled",
                    "x-result-reduction-admission-reason": "admission_limit_exceeded",
                },
            },
            summary_md=(
                "Result fields were not profiled because the admission work limit was exceeded."
            ),
            sample_rows=[],
            full_rows=[],
            admission_limited=True,
        )

    async def _spill(
        self,
        materialized: _MaterializedSet,
        context: dict[str, Any] | None,
        kept_fields: dict[str, Any] | None = None,
        envelope_key: str | None = None,
    ) -> _SpillOutcome:
        """Persist the full materialized rows to the read-back store.

        For an op that declares free-text fields, the record's metadata also
        keeps *envelope_key*, the name of the list the rows came from: the
        rows no longer carry it, and the list itself can be declared. The
        rows are stored the same way for every op.

        *kept_fields* are the payload's top-level fields that are stored
        with the rows so ``result_query`` can read them back with a
        ``path``: the scalars the default rule left out of the inline
        summary (#3633), and the whole objects a ``result_objects`` hint
        names (the inline copy of those is a bounded projection, so the
        caller can always get the complete object from the handle). A set
        that leaves no room for the rows under the record cap is dropped
        by the store (logged) and the rows are still kept. The outcome's
        ``omitted_fields_stored`` says which happened, so the drill-in
        prose and the truncation note only advertise the ``path`` read
        when it works.

        Returns a :class:`_SpillOutcome`: ``stored_rows`` when the rows
        were persisted (so :meth:`_assemble` can build the drill-in
        rationale and flag a capped tail), or ``skip_reason`` when the
        spill was skipped or failed -- ``no_tenant_context`` for a reduce
        without a usable ``tenant_id`` / ``operator_sub`` pair (e.g. a
        non-dispatch reduce), ``result_store_unavailable`` when the store
        rejected or could not persist the rows. The reducer never raises
        from here -- the store itself is fail-open, and a missing tenant
        is a skip, not an error. Every skip logs a structured
        ``jsonflux_spill_skipped`` warning (#1629): the tenant-context
        skip used to be fully silent, which left the RDC cycle-8
        ``k8s.logs tail=300`` diagnosis with nothing to grep for.
        """
        if materialized.admission_limited:
            return _SpillOutcome(skip_reason="admission_limit_exceeded")
        tenant_raw = context.get("tenant_id") if context else None
        operator_sub = context.get("operator_sub") if context else None
        if not tenant_raw or not operator_sub:
            return self._skip(
                "no_tenant_context",
                materialized,
                context,
                has_tenant_id=bool(tenant_raw),
                has_operator_sub=bool(operator_sub),
            )
        try:
            tenant_id = UUID(str(tenant_raw))
        except (ValueError, TypeError):
            return self._skip(
                "no_tenant_context",
                materialized,
                context,
                tenant_id_malformed=True,
            )

        store = self._store if self._store is not None else get_result_handle_store()
        max_rows = (
            self._max_spill_rows
            if self._max_spill_rows is not None
            else get_settings().result_handle_max_spill_rows
        )
        spilled = await store.spill(
            tenant_id=tenant_id,
            operator_sub=str(operator_sub),
            handle_id=materialized.handle_id,
            op_id=context.get("op_id") if context else None,
            rows=materialized.full_rows,
            total_rows=materialized.total_rows,
            ttl_seconds=self._ttl_seconds,
            max_rows=max_rows,
            document=kept_fields or None,
            **_source_metadata(context, envelope_key),
        )
        if not spilled.stored_rows:
            return self._skip("result_store_unavailable", materialized, context)
        return _SpillOutcome(
            stored_rows=spilled.stored_rows, omitted_fields_stored=spilled.document_stored
        )

    @staticmethod
    def _skip(
        reason: DrillInUnavailableReason,
        materialized: _MaterializedSet,
        context: dict[str, Any] | None,
        **detail: bool,
    ) -> _SpillOutcome:
        """Log a structured skip and return the no-spill outcome.

        One event name (``jsonflux_spill_skipped``) for every branch so
        operators triaging a reduced-but-unspilled response have a single
        thing to grep; ``reason`` carries the same machine-readable value
        the response's ``drill_in.reason`` ships, and *detail* adds
        boolean breadcrumbs (which context key was absent / malformed)
        without leaking identity values into logs.
        """
        _log.warning(
            "jsonflux_spill_skipped",
            reason=reason,
            op_id=context.get("op_id") if context else None,
            handle_id=str(materialized.handle_id),
            total_rows=materialized.total_rows,
            **detail,
        )
        return _SpillOutcome(skip_reason=reason)

    def _plan_inline(
        self,
        materialized: _MaterializedSet,
        envelope_key: str | None,
        context: dict[str, Any] | None,
        preserved_scalars: dict[str, Any] | None = None,
        hinted_objects: dict[str, tuple[dict[str, Any], list[str]]] | None = None,
        digest: dict[str, Any] | None = None,
        parts: dict[str, Any] | None = None,
    ) -> _InlinePlan:
        """Build the inline summary and fit it to the byte budget, before the spill.

        ``preserved_scalars`` (#3084) carries the payload's scalar siblings
        (:func:`_preserved_scalars`); they seed the summary *before* the
        reduction bookkeeping is written, so a hinted key can never shadow
        ``row_count`` / ``total`` / ``sample_rows_returned`` / ``sample_bytes``
        / ``source_key`` even if the helper's reserved filter is bypassed.

        ``hinted_objects`` (#3425) is the ``result_objects`` hint; its bounded
        projection (:func:`_project_hinted_objects`) follows the scalars.

        ``digest`` (#3122) carries the reduced collection's inline digest
        (:func:`_row_digest`): per-state ``status_counts`` plus, when the op
        configured them, the ``in_progress`` row names and the whole
        ``failed`` rows (errors included). It is merged after the scalars and
        before the bookkeeping, so the reducer-owned keys still win.

        ``parts`` (#5139) carries the payload's top-level objects and lists
        next to the rows (:func:`_sibling_parts`), all stored with the rows.
        :func:`_fit_inline` runs last: it copies whole parts while the summary
        stays under :data:`_INLINE_SUMMARY_BYTE_LIMIT`, names the rest, and
        moves the largest values out when the names and the note leave no
        room: the scalars, the digest lists and the ``result_objects``
        projection alike. The plan returns the moved values under
        ``displaced`` so :meth:`reduce` stores them with the rows before the
        spill; a hinted object is left out of it, because :meth:`reduce`
        already stores the whole object.

        The inline sample is serialized **exactly once** (#134): it lives
        only on :attr:`ResultHandle.sample_rows` -- the audit hoist
        (``sample_rows_returned``) and every connector e2e assertion read
        it there -- and the inline ``summary`` no longer carries a
        byte-identical ``sample`` copy. Before this change the same
        ``sample_rows`` list was placed into *both* the handle and the
        summary, so an object-heavy list op shipped two full copies of a
        large preview and overflowed the MCP token ceiling. The sample is
        additionally shrunk to fit :attr:`_sample_byte_budget` so its
        serialized size is bounded independently of per-row object size.
        """
        total_rows = materialized.total_rows
        sample_rows = _fit_sample_to_budget(
            materialized.sample_rows,
            self._resolve_sample_byte_budget(),
            from_tail=_sample_from_tail(context),
        )
        # The inline summary is the compact reduced view. It deliberately
        # does NOT carry a ``sample`` -- the bounded preview lives once on
        # ``handle.sample_rows`` (#134). ``sample_bytes`` records the
        # serialized size the reducer bounded the preview to, so an agent
        # reading the summary knows a preview exists and where to find it
        # without re-measuring the handle. Hinted scalar siblings (#3084)
        # seed the dict first, then the object projection (#3425) and the
        # collection digest (#3122); the reducer-owned bookkeeping keys are
        # written after all three and therefore always win.
        summary: dict[str, Any] = dict(preserved_scalars or {})
        summary.update(_project_hinted_objects(hinted_objects or {}))
        if digest:
            summary.update(digest)
        # Everything but the reducer's own keys can move out of the summary.
        movable = frozenset(summary) - _RESERVED_SUMMARY_KEYS
        summary.update(
            {
                "row_count": total_rows,
                "total": total_rows,
                "sample_rows_returned": len(sample_rows),
                "sample_bytes": len(_serialize(sample_rows)) if sample_rows else 0,
            }
        )
        if envelope_key is not None:
            summary["source_key"] = envelope_key
        if materialized.admission_limited:
            summary["status"] = "unprofiled"
            summary["reason"] = "admission_limit_exceeded"
        elif materialized.sample_rows and not sample_rows:
            summary["sample_note"] = (
                "Preview omitted because the selected row exceeds the byte budget."
            )
        summary, displaced, parts_not_inline = _fit_inline(summary, parts or {}, movable=movable)
        for key in hinted_objects or {}:
            displaced.pop(key, None)
        return _InlinePlan(
            summary=summary,
            sample_rows=sample_rows,
            displaced=displaced,
            parts_not_inline=parts_not_inline,
        )

    def _assemble(
        self,
        materialized: _MaterializedSet,
        context: dict[str, Any] | None,
        spill_outcome: _SpillOutcome,
        plan: _InlinePlan,
    ) -> tuple[dict[str, Any], ResultHandle]:
        """Finish the planned inline summary and build the :class:`ResultHandle`.

        ``spill_outcome`` carries either the count :meth:`_spill`
        persisted -- the handle's drill-in branch flips to
        ``available=True`` pointing at ``result_query`` -- or the skip
        reason the unavailable branch surfaces verbatim (#1629). It also
        says whether the fields kept with the rows were stored, which
        decides the text of ``result_object_note`` (#4841) and
        ``parts_note`` (#5139): the ``path`` read that returns them, or
        that they cannot be read. :func:`_fit_inline` kept room for the
        longer text of each, so writing them here cannot push the summary
        over :data:`_INLINE_SUMMARY_BYTE_LIMIT`.
        """
        summary = plan.summary
        stored = spill_outcome.omitted_fields_stored
        truncations = summary.get(_RESULT_OBJECT_TRUNCATIONS_KEY)
        if truncations:
            summary[_RESULT_OBJECT_NOTE_KEY] = _result_object_note(truncations, stored)
        parts_note = _parts_note(stored) if plan.parts_not_inline else ""
        if parts_note:
            summary["parts_note"] = parts_note
        total_rows = materialized.total_rows
        omitted_fields = summary.get("omitted_scalar_count", 0)
        read_more = (
            read_more_line(
                handle_id=str(materialized.handle_id),
                total_rows=total_rows,
                items_columns=plan.items_columns,
                sample_rows=len(plan.sample_rows),
                has_counts=plan.has_counts,
                stored_rows=spill_outcome.stored_rows,
                unavailable_reason=spill_outcome.skip_reason,
            )
            if plan.answer_ready
            else None
        )
        handle = ResultHandle(
            handle_id=materialized.handle_id,
            summary_md=(
                f"{total_rows} rows materialized as a JSONFlux handle.\n\n{materialized.summary_md}"
            ),
            schema_=materialized.schema_,
            total_rows=total_rows,
            sample_rows=tuple(plan.sample_rows) if plan.sample_rows else None,
            ttl_seconds=self._ttl_seconds,
            fetch_more=_build_fetch_more(
                context,
                handle_id=materialized.handle_id,
                total_rows=total_rows,
                spill_outcome=spill_outcome,
                ttl_seconds=self._ttl_seconds,
                omitted_fields=omitted_fields if isinstance(omitted_fields, int) else 0,
                parts_note=parts_note,
                read_more=read_more,
            ),
        )
        return summary, handle

    def _resolve_sample_byte_budget(self) -> int:
        """Byte budget for the inline sample, resolved lazily from settings.

        Mirrors the ``_max_spill_rows`` lazy-resolution pattern: an
        explicit constructor value (tests) wins; otherwise the production
        singleton reads ``jsonflux_sample_byte_budget`` from settings once
        per reduce through :func:`get_settings`'s cache.
        """
        if self._sample_byte_budget is not None:
            return self._sample_byte_budget
        return get_settings().jsonflux_sample_byte_budget

    def _resolve_admission_guard(self) -> AdmissionGuard:
        """Read the catalog work limits lazily with the other reducer knobs."""
        if self._admission_guard is not None:
            return self._admission_guard
        settings = get_settings()
        return AdmissionGuard(
            max_decoded_bytes=settings.result_reduction_max_decoded_bytes,
            max_depth=settings.result_reduction_max_depth,
            max_nodes=settings.result_reduction_max_nodes,
        )


def _detect_collection(
    payload: Any, digest_spec: _RowDigestSpec | None = None
) -> tuple[str | None, list[Any] | None]:
    """Locate the primary set-shaped collection in *payload*.

    Returns ``(envelope_key, rows)`` where ``envelope_key`` is the dict
    key the list was found under (``None`` for a bare top-level list)
    and ``rows`` is the list itself, or ``(None, None)`` when *payload*
    carries no *paginable* list-shaped collection.

    Author-named collection (#3122)
    -------------------------------
    When *digest_spec* names a ``collection`` (the op registered a
    ``result_digest`` hint) and *payload* is a dict carrying that key as a
    list, that list is THE collection — returned directly, ahead of every
    heuristic below. This is what lets an op opt a dict-of-arrays payload
    OUT of the multi-list detail-object exemption: the VCF Installer's
    ``SddcTask`` carries ``sddcSubTasks[]`` (~260 rows on a live bring-up)
    beside a populated ``milestones[]``, so without the hint the >1-real-list
    rule below would exempt it and pass the whole document through UNREDUCED.
    A named collection that is absent or not a list falls through to the
    heuristics — the hint is additive, never a hard failure.

    Resolution order:

    1. A bare top-level ``list`` → ``(None, payload)``.
    2. A ``dict`` whose first matching :data:`_ENVELOPE_KEYS` value is a
       list → ``(key, value)``.
    3. A ``dict`` with no known envelope key and **exactly one** *real*
       list-valued field (:data:`_METADATA_LIST_KEYS` excluded) → that
       list (covers vendors — ``k8s.logs``, and other flat-dict list ops —
       that wrap a single collection under a non-standard key next to
       scalar siblings, and paginated shapes like vROps'
       ``{resourceList, pageInfo, links}`` where the only non-metadata
       list is the collection).

    Single-object detail exemption (#2113)
    --------------------------------------
    A ``dict`` with no known envelope key that carries **more than one**
    *real* list-valued field is a *dict-of-arrays detail object*, not a
    paginable collection: the sibling arrays are coordinate fields of one
    object (``k8s.pod.info``'s ``containers`` / ``container_statuses`` /
    ``volumes`` / ``conditions``), not pages of a single set. The
    pre-#2113 largest-list fallback picked whichever array happened to be
    longest (``conditions``, 5 all-``True`` rows) and discarded every
    sibling, silently dropping the operationally critical
    ``container_statuses``. Such payloads return ``(None, None)``: a small
    one passes through verbatim, and one over the byte threshold is kept
    whole as a document record (#3633), never truncated to a single
    arbitrary sub-array. The single-list case (2) is untouched, so real
    flat-dict list ops (``k8s.logs``) still reduce as before.

    HATEOAS / pagination metadata is not a collection field (#2184)
    ---------------------------------------------------------------
    The single-vs-multi-list count in case 3 skips
    :data:`_METADATA_LIST_KEYS` (``links`` / ``_links`` / ``pageInfo`` /
    ``page_info``). Without the exclusion vROps' paginated
    ``{resourceList: [...], pageInfo: {...}, links: [{...}]}`` counted two
    list fields (``resourceList`` + the HATEOAS ``links`` array), fell into
    the multi-list detail exemption, and shipped a genuine large collection
    UNREDUCED with ``handle=None``. Metadata keys never carry the payload's
    rows, so excluding them restores single-real-list detection for
    paginated collections while leaving the pod-info detail object (whose
    arrays are all real coordinate fields) at >1 and still exempt.
    """
    if digest_spec is not None and isinstance(payload, dict):
        named = payload.get(digest_spec.collection)
        if isinstance(named, list):
            return digest_spec.collection, named
        # Named collection absent or not a list — fall through to the
        # heuristics so the op still reduces on the shape it does emit.
    if isinstance(payload, list):
        return None, payload
    if not isinstance(payload, dict):
        return None, None

    for key in _ENVELOPE_KEYS:
        value = payload.get(key)
        if isinstance(value, list):
            return key, value

    # Count only *real* list fields — transport metadata (HATEOAS ``links``,
    # a ``pageInfo`` cursor) is not a collection, so it must not tip a
    # paginated single-collection payload into the multi-list detail
    # exemption (#2184).
    list_fields = [
        (key, value)
        for key, value in payload.items()
        if isinstance(value, list) and key not in _METADATA_LIST_KEYS
    ]
    if len(list_fields) == 1:
        return list_fields[0]
    # Zero lists → no collection. More than one real list → a dict-of-arrays
    # detail object (#2113); pass through verbatim rather than materialize
    # one arbitrary sub-array and drop its siblings.
    return None, None


def _source_metadata(context: dict[str, Any] | None, envelope_key: str | None) -> dict[str, Any]:
    """The extra ``spill`` input that names the list of the rows.

    Empty for an op without declared free text, so its record is stored as before.
    """
    if envelope_key is None or not untrusted_text_fields_of((context or {}).get("op_id")):
        return {}
    return {"metadata": {SOURCE_KEY_METADATA: envelope_key}}


def _normalize_rows(rows: list[Any]) -> list[dict[str, Any]]:
    """Wrap non-object captured rows without changing object rows.

    A dict row is retained by identity. Each non-object JSON value is wrapped
    under :data:`_SCALAR_COLUMN`, including mixed object/scalar collections,
    so every spill and raw preview has a uniform row shape without coercing
    source values.
    """
    return [row if isinstance(row, dict) else {_SCALAR_COLUMN: row} for row in rows]


def _flux_kept_fields(schema: dict[str, Any] | None) -> list[str]:
    """Kept-field names for the flight-recorder JSONFlux span (#3214).

    The catalog schema nests the object's properties under ``items``. Fully
    isinstance-guarded so it can never raise
    into :meth:`JsonFluxReducer.reduce` -- capture must never alter a dispatch
    (F7).
    """
    if not isinstance(schema, dict):
        return []
    items = schema.get("items")
    if not isinstance(items, dict):
        return []
    props = items.get("properties")
    if not isinstance(props, dict):
        return []
    return [str(key) for key in props]


def _sample_from_raw(
    rows: list[dict[str, Any]], sample_size: int, *, from_tail: bool = False
) -> list[dict[str, Any]]:
    """Return a chronological head or tail slice of captured rows unchanged."""
    if sample_size <= 0:
        return []
    if from_tail:
        return rows[-sample_size:]
    return rows[:sample_size]


def _describe_from_catalog(catalog: ResultFieldCatalog, total_rows: int) -> str:
    """Describe fields and kinds without repeating raw preview values."""
    if not catalog.fields:
        return f"{total_rows} rows; no top-level fields observed."
    field_lines = []
    for field in catalog.fields:
        kinds = "/".join(sorted(field.kinds))
        nullable = ", nullable" if field.nullable else ""
        field_lines.append(f"- `{field.name}`: {kinds}{nullable}")
    heading = f"{total_rows} rows; {len(catalog.fields)} top-level fields."
    return f"{heading}\n\n" + "\n".join(field_lines)


def _sample_from_tail(context: dict[str, Any] | None) -> bool:
    """True when the op declared a tail/newest-last result ordering.

    The connector author registers ``llm_instructions["result_ordering"] =
    {"sample": "tail"}`` on a chronologically-ordered op (``k8s.logs``); the
    dispatcher forwards that dict verbatim under
    ``context[_ORDERING_CONTEXT_KEY]``. Absent / malformed / any other value
    keeps the head-first default -- the hint is purely additive, so an op
    without it behaves exactly as before. A non-dict or unexpected value is
    logged once (actionable for the connector author) and treated as "no
    tail ordering" rather than raised, matching the never-raise discipline
    the sibling pagination-hint path follows.
    """
    if not context:
        return False
    raw = context.get(_ORDERING_CONTEXT_KEY)
    if raw is None:
        return False
    if not isinstance(raw, dict):
        _log.warning(
            "jsonflux_result_ordering_invalid_shape",
            op_id=context.get("op_id"),
            received_type=type(raw).__name__,
        )
        return False
    return raw.get("sample") == _SAMPLE_TAIL


def _preserved_scalars(
    payload: Any,
    envelope_key: str | None,
    context: dict[str, Any] | None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Scalar siblings of the reduced collection to keep inline (#3084, #3633).

    Returns ``(preserved, omitted)``: the scalars that ride inline and the
    ones the default budget left out. The omitted ones are stored with the
    rows (see :meth:`JsonFluxReducer._spill`) so they stay readable with a
    ``path``; their number rides inline as ``omitted_scalar_count``.

    Two sources, merged:

    * The default rule (#3633 / #3549): when the collection was found under
      a dict key, the payload's other top-level scalars are kept, bounded by
      :func:`_default_scalar_siblings`. Credential-class ops
      (:data:`_CREDENTIAL_CLASSES`) and reduces without an ``op_id`` get no
      default copy.
    * The op's ``result_scalars`` hint (:func:`_hinted_scalars`): the listed
      keys are always kept, outside the default byte budget. For a
      credential-class op this is the only way a scalar rides inline.
    """
    hinted = _hinted_scalars(payload, envelope_key, context)
    if not isinstance(payload, dict) or envelope_key is None or _is_credential_class(context):
        return hinted, {}
    kept = frozenset({*hinted, *_required_values(payload, context)})
    preserved, omitted = _default_scalar_siblings(payload, envelope_key, skip=kept)
    preserved.update(hinted)
    if omitted:
        preserved["omitted_scalar_count"] = len(omitted)
    return preserved, omitted


def _required_values(payload: Any, context: dict[str, Any] | None) -> dict[str, Any]:
    """The plain values of *payload* that every summary keeps.

    The names come from the connector of the operation
    (:mod:`~meho_backplane.operations.required_fields`). A value that is a
    list or an object is not kept, and neither is one of the reducer's own
    summary keys (:data:`_RESERVED_SUMMARY_KEYS`).
    """
    names = context.get(REQUIRED_FIELDS_CONTEXT_KEY) if context else None
    if not names or not isinstance(payload, dict):
        return {}
    return {
        name: payload[name]
        for name in names
        if name in payload
        and name not in _RESERVED_SUMMARY_KEYS
        and isinstance(payload[name], _SCALAR_VALUE_TYPES)
    }


def _hinted_scalars(
    payload: Any,
    envelope_key: str | None,
    context: dict[str, Any] | None,
) -> dict[str, Any]:
    """Scalar siblings the op asked to keep with a ``result_scalars`` hint (#3084).

    The connector author registers ``llm_instructions["result_scalars"] =
    {"keys": [...]}`` on an op whose dict payload carries poll-relevant
    scalars next to the collection that reduces — the VCF Installer's
    ``Validation`` (``id`` / ``executionStatus`` / ``resultStatus`` beside
    ``validationChecks[]``) and ``SddcTask`` (``id`` / ``status`` beside
    ``sddcSubTasks[]``). Without the hint the reduction replaced the whole
    payload with the bookkeeping summary, swallowing the validation ``id``
    the caller must feed to the status poll — the submit → poll loop could
    not be driven through the governed surface alone.

    Per listed key, the value is copied when it exists on the dict payload
    and is a JSON scalar (:data:`_SCALAR_VALUE_TYPES` or ``None``). Skipped
    (never raised, matching the sibling hint paths' never-raise
    discipline):

    * a malformed hint (non-dict, or ``keys`` not a list of strings) —
      logged once, whole hint ignored;
    * a non-dict payload (a bare top-level list has no scalar siblings);
    * the collection key itself (already represented as ``source_key``);
    * a key absent from the payload (a poll-shape variance, not an error);
    * a reserved reducer bookkeeping key (:data:`_RESERVED_SUMMARY_KEYS`)
      — logged, the reduction contract must never be shadowed;
    * a non-scalar value (nested dict / list) — logged, copying an
      unbounded vendor object inline would defeat the reduction.
    """
    if not context:
        return {}
    raw = context.get(_RESULT_SCALARS_CONTEXT_KEY)
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        _log.warning(
            "jsonflux_result_scalars_invalid_shape",
            op_id=context.get("op_id"),
            received_type=type(raw).__name__,
        )
        return {}
    keys = raw.get("keys")
    if not isinstance(keys, list) or not all(isinstance(key, str) for key in keys):
        _log.warning(
            "jsonflux_result_scalars_invalid_keys",
            op_id=context.get("op_id"),
            received_type=type(keys).__name__,
        )
        return {}
    if not isinstance(payload, dict):
        return {}

    preserved: dict[str, Any] = {}
    for key in keys:
        if key == envelope_key or key not in payload:
            continue
        if key in _RESERVED_SUMMARY_KEYS:
            _log.warning(
                "jsonflux_result_scalars_reserved_key_skipped",
                op_id=context.get("op_id"),
                key=key,
            )
            continue
        value = payload[key]
        if value is not None and not isinstance(value, _SCALAR_VALUE_TYPES):
            _log.warning(
                "jsonflux_result_scalars_non_scalar_skipped",
                op_id=context.get("op_id"),
                key=key,
                received_type=type(value).__name__,
            )
            continue
        preserved[key] = value
    return preserved


def _is_credential_class(context: dict[str, Any] | None) -> bool:
    """True when the op is credential-class, or has no ``op_id`` to classify.

    An unknown op fails closed: the default scalar rule and the document
    record are skipped, which is the behaviour before #3633.
    """
    op_id = context.get("op_id") if context else None
    if not isinstance(op_id, str) or not op_id:
        return True
    # ``op_class`` is the class of the row that runs. A context without it (a
    # test, a caller that has no row) leaves the class to the op id.
    stored = context.get("op_class") if context else None
    return resolve_op_class(op_id, stored if isinstance(stored, str) else None) in (
        _CREDENTIAL_CLASSES
    )


def _default_scalar_siblings(
    payload: dict[str, Any], exclude_key: str | None, *, skip: frozenset[str] = frozenset()
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Copy *payload*'s scalar values, bounded; return them and the ones left out.

    The default rule for a reduced payload's siblings (#3633 / #3549): every
    top-level JSON scalar (:data:`_SCALAR_VALUE_TYPES` or ``None``) is kept,
    except *exclude_key* (the reduced collection) and the reducer's own
    :data:`_RESERVED_SUMMARY_KEYS`. Lists and objects are not handled here;
    they follow the parts rule (:func:`_sibling_parts`, #5139). At most
    :data:`_DEFAULT_SCALAR_MAX_KEYS` keys and
    :data:`_DEFAULT_SCALAR_BYTE_BUDGET` bytes of JSON text are kept, and no
    single key over :data:`_DEFAULT_SCALAR_VALUE_BYTE_CAP` bytes; any scalar
    that does not fit goes into the second dict, so the caller can keep it
    readable elsewhere. Bytes are measured with :func:`json_text_bytes`
    (escaped, like the MCP transport), so an escaped value cannot grow the
    summary past the budget. Keys in *skip* (already kept by an op hint,
    outside this budget) are left out of both dicts.
    """
    preserved: dict[str, Any] = {}
    omitted: dict[str, Any] = {}
    used = 2  # the enclosing braces
    for key, value in payload.items():
        if (
            key == exclude_key
            or key in skip
            or key in _RESERVED_SUMMARY_KEYS
            or not isinstance(key, str)
        ):
            continue
        if value is not None and not isinstance(value, _SCALAR_VALUE_TYPES):
            continue
        cost = json_text_bytes({key: value})
        if (
            cost > _DEFAULT_SCALAR_VALUE_BYTE_CAP
            or len(preserved) >= _DEFAULT_SCALAR_MAX_KEYS
            or used + cost > _DEFAULT_SCALAR_BYTE_BUDGET
        ):
            omitted[key] = value
            continue
        preserved[key] = value
        used += cost
    return preserved, omitted


def _sibling_parts(
    payload: Any,
    envelope_key: str | None,
    context: dict[str, Any] | None,
    *,
    skip: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """The top-level objects and lists next to the reduced rows (#5139).

    These are the parts of an answer that make the rows mean something:
    ``assumptions``, ``inputs``, ``totals``, ``unknowns``, a task's
    ``errors``. They are all stored with the rows, so a ``path`` read on
    the handle returns each one whole. No op hint is needed.

    Nothing is returned for a bare list (it has no siblings), for the rows
    key itself, for keys in *skip* (objects a ``result_objects`` hint already
    keeps), or for a credential-class op or a reduce without an ``op_id``:
    those keep the rule from before, so a secret-shaped value is never
    copied or stored without the op's own hint.
    """
    if not isinstance(payload, dict) or envelope_key is None or _is_credential_class(context):
        return {}
    return {
        key: value
        for key, value in payload.items()
        if isinstance(key, str)
        and key != envelope_key
        and key not in skip
        and isinstance(value, dict | list)
    }


def _fit_inline(
    summary: dict[str, Any], parts: dict[str, Any], *, movable: frozenset[str]
) -> tuple[dict[str, Any], dict[str, Any], list[str]]:
    """Fit *summary* to the one inline byte budget (#5139).

    Returns ``(fitted summary, displaced, parts_not_inline)``. The budget is
    :data:`_INLINE_SUMMARY_BYTE_LIMIT`, always with room kept for the notes
    :meth:`JsonFluxReducer._assemble` writes after the spill (the longer of
    their two texts). :func:`_place_parts` copies whole parts and names the
    rest. When the summary still reaches the limit -- a hinted scalar, a
    digest list of whole failed rows and the ``result_objects`` projection
    are the inline values no earlier budget keeps under it, so the names and
    the note can push it over -- the largest *movable* value is taken out,
    and the parts are placed again in the room it left. A plain value is
    counted under ``omitted_scalar_count``; an object or list is named under
    ``parts_not_inline`` with the parts that did not fit, and a hinted
    object loses its ``result_object_truncations`` entry (the whole object
    is stored, so there is nothing cut to tell about). The values taken out
    come back as ``displaced``; the caller stores them with the rows so a
    ``path`` read returns them. The loop ends when the summary fits, or when
    nothing movable is left (the reducer's own keys never move).
    """
    parts_note_bytes = _longest_entry("parts_note", _parts_note(True), _parts_note(False))
    base = dict(summary)
    displaced: dict[str, Any] = {}
    moved: list[str] = []
    while True:
        notes = _result_object_note_bytes(base)
        fitted, not_inline = _place_parts(base, parts, notes + parts_note_bytes, moved=tuple(moved))
        # A summary that is not plain JSON cannot be measured; it is sent as is.
        measured = _json_bytes_or_none(fitted)
        candidates = [key for key in base if key in movable]
        if (
            measured is None
            or measured + notes + (parts_note_bytes if not_inline else 0)
            < _INLINE_SUMMARY_BYTE_LIMIT
            or not candidates
        ):
            return fitted, displaced, not_inline
        key = max(candidates, key=lambda name: json_text_bytes({name: base[name]}))
        value = base.pop(key)
        displaced[key] = value
        if _is_scalar(value):
            base["omitted_scalar_count"] = base.get("omitted_scalar_count", 0) + 1
            continue
        moved.append(key)
        truncations = base.get(_RESULT_OBJECT_TRUNCATIONS_KEY)
        if isinstance(truncations, dict) and key in truncations:
            truncations = {name: cut for name, cut in truncations.items() if name != key}
            if truncations:
                base[_RESULT_OBJECT_TRUNCATIONS_KEY] = truncations
            else:
                del base[_RESULT_OBJECT_TRUNCATIONS_KEY]


def _answer_ready_plan(
    plan: _InlinePlan, rows: list[dict[str, Any]], preferred: tuple[str, ...]
) -> _InlinePlan:
    """Add ``counts`` and ``items`` to a fitted plan, in the room it has left.

    Runs for every op but a credential-class one. The room is what
    :func:`_fit_inline` left under :data:`_INLINE_SUMMARY_BYTE_LIMIT` after
    the notes :meth:`JsonFluxReducer._assemble` still writes, so the limit
    holds. ``counts`` comes first (it is small and answers "how many"); the
    ``items`` table follows when every row fits in what is left, capped at
    :data:`~meho_backplane.operations.answer_ready.ITEMS_BYTE_BUDGET`. With
    the table inline, the sample rows are dropped (they would repeat rows
    the table already has), so ``sample_rows_returned`` is 0. A key the
    summary already has (a part named ``counts``) is never replaced; that
    block is then left out.
    """
    summary = dict(plan.summary)
    measured = _json_bytes_or_none(summary)
    if measured is None or not rows:
        return replace(plan, answer_ready=True)
    notes = _result_object_note_bytes(summary)
    if plan.parts_not_inline:
        notes += _longest_entry("parts_note", _parts_note(True), _parts_note(False))
    room = _INLINE_SUMMARY_BYTE_LIMIT - 1 - measured - notes
    counts = column_counts(rows, byte_budget=COUNTS_BYTE_BUDGET)
    has_counts = False
    if counts and "counts" not in summary and _entry_bytes("counts", counts) <= room:
        summary["counts"] = counts
        room -= _entry_bytes("counts", counts)
        has_counts = True
    table = None
    if "items" not in summary:
        items_budget = min(ITEMS_BYTE_BUDGET, room - _entry_bytes("items", []) + 2)
        table = fit_items(rows, pick_columns(rows, counts, preferred), byte_budget=items_budget)
    if table is None:
        return replace(plan, summary=summary, answer_ready=True, has_counts=has_counts)
    items, columns = table
    summary["items"] = items
    summary["sample_rows_returned"] = 0
    summary["sample_bytes"] = 0
    summary.pop("sample_note", None)
    return replace(
        plan,
        summary=summary,
        sample_rows=[],
        answer_ready=True,
        items_columns=tuple(columns),
        has_counts=has_counts,
    )


def _result_object_note_bytes(summary: dict[str, Any]) -> int:
    """The most bytes the ``result_object_note`` written after the spill can add."""
    truncations = summary.get(_RESULT_OBJECT_TRUNCATIONS_KEY)
    if not truncations:
        return 0
    return _longest_entry(
        _RESULT_OBJECT_NOTE_KEY,
        _result_object_note(truncations, True),
        _result_object_note(truncations, False),
    )


def _place_parts(
    base: dict[str, Any], parts: dict[str, Any], notes: int, *, moved: tuple[str, ...] = ()
) -> tuple[dict[str, Any], list[str]]:
    """Copy whole *parts* onto a copy of *base* while it fits; name the rest (#5139).

    Parts are copied in payload order, never cut. A part is left out when it
    would push the summary to :data:`_INLINE_SUMMARY_BYTE_LIMIT` bytes or
    more (room is kept for the names list and *notes*, the bytes of the
    notes written later), when its key is a reducer key, or when it would
    replace a key the summary already has or one in *moved*. The names of
    the parts left out go under ``parts_not_inline``, after *moved* (the
    objects and lists :func:`_fit_inline` took out of the summary), cut to
    :data:`_PARTS_NAMES_BYTE_BUDGET` bytes, with ``parts_not_inline_count``
    when cut.
    """
    summary = dict(base)
    not_inline = list(moved)
    if not parts and not not_inline:
        return summary, []
    count = _entry_bytes("parts_not_inline_count", len(parts) + len(not_inline))
    reserve = _PARTS_NAMES_BYTE_BUDGET + notes + count
    used = _json_bytes_or_none(summary) or 0
    for key, value in parts.items():
        cost = _json_bytes_or_none({key: value})
        if (
            key in summary
            or key in _RESERVED_SUMMARY_KEYS
            or cost is None
            or used + cost - 1 + reserve >= _INLINE_SUMMARY_BYTE_LIMIT
        ):
            if key not in not_inline:
                not_inline.append(key)
            continue
        summary[key] = value
        used += cost - 1  # the braces are already counted; add one comma
    if not not_inline:
        return summary, []
    names: list[str] = []
    for name in not_inline:
        if json_text_bytes([*names, name]) > _PARTS_NAMES_BYTE_BUDGET:
            summary["parts_not_inline_count"] = len(not_inline)
            break
        names.append(name)
    summary["parts_not_inline"] = names
    return summary, not_inline


def _entry_bytes(key: str, value: Any) -> int:
    """Bytes one more ``key: value`` entry adds to a non-empty JSON object."""
    return json_text_bytes({key: value}) - 1


def _longest_entry(key: str, *texts: str) -> int:
    """The most bytes an entry under *key* holding one of *texts* can add."""
    return max(_entry_bytes(key, text) for text in texts)


def _parts_note(stored: bool) -> str:
    """Plain-language note on how to read the parts left out of the summary (#5139)."""
    if stored:
        return (
            "The parts named in parts_not_inline did not fit here. They are kept with "
            'the rows: read one with result_query, query={"path": "/<name>"}.'
        )
    return (
        "The parts named in parts_not_inline did not fit here, and they could not be "
        "kept with the rows, so they cannot be read from this handle."
    )


def _json_bytes_or_none(value: Any) -> int | None:
    """:func:`json_text_bytes` of *value*, or ``None`` when it is not plain JSON."""
    try:
        return json_text_bytes(value)
    except (TypeError, ValueError):
        return None


def _spill_tenant(context: dict[str, Any] | None) -> tuple[UUID, str] | None:
    """Return ``(tenant_id, operator_sub)`` from *context*, or ``None`` if unusable."""
    tenant_raw = context.get("tenant_id") if context else None
    operator_sub = context.get("operator_sub") if context else None
    if not tenant_raw or not operator_sub:
        return None
    try:
        return UUID(str(tenant_raw)), str(operator_sub)
    except (ValueError, TypeError):
        return None


def _preserved_objects(
    payload: Any,
    envelope_key: str | None,
    context: dict[str, Any] | None,
    *,
    stored: bool = False,
) -> dict[str, Any]:
    """Copy bounded identity fields from explicitly named top-level objects.

    ``result_objects`` is the object counterpart to ``result_scalars`` for a
    response such as a TLS chain: reducing ``chain[]`` must not discard the
    leaf's subject, SAN, and fingerprint, but copying the full leaf would also
    copy its PEM. The hint is intentionally generic and opt-in, accepts only
    direct object children, and keeps only scalar values, short scalar lists,
    and short lists of flat objects whose values are scalars (a VM question's
    ``choices: [{key, label}]``, which the caller needs to answer it). Nested
    maps, deeper lists, and values outside the fixed byte budget are left out
    (a list is cut and flagged under ``result_object_truncations``). The whole
    object is stored with the rows (see :meth:`JsonFluxReducer._spill`), so a
    ``path`` read on the handle returns everything the projection left out;
    *stored* says whether that copy exists, and the ``result_object_note``
    that rides with a truncation tells the caller how to read it, or that it
    cannot. Invalid hints are logged and ignored; reduction must never turn
    an otherwise successful connector read into an error.
    """
    preserved = _project_hinted_objects(_hinted_objects(payload, envelope_key, context))
    truncations = preserved.get(_RESULT_OBJECT_TRUNCATIONS_KEY)
    if truncations:
        preserved[_RESULT_OBJECT_NOTE_KEY] = _result_object_note(truncations, stored)
    return preserved


def _hinted_objects(
    payload: Any,
    envelope_key: str | None,
    context: dict[str, Any] | None,
) -> dict[str, tuple[dict[str, Any], list[str]]]:
    """``{object key: (the whole object, its listed fields)}`` from the ``result_objects`` hint.

    Validates the hint once for both consumers: the spill stores each object
    whole, the projection copies the listed fields inline. An invalid hint
    logs a warning and yields nothing; keys that are not direct dict children
    of *payload*, alias the reduced collection, or shadow a reducer key are
    skipped.
    """
    if not context:
        return {}
    raw = context.get(_RESULT_OBJECTS_CONTEXT_KEY)
    if raw is None:
        return {}
    if not isinstance(raw, dict) or not isinstance(raw.get("objects"), dict):
        _log.warning(
            "jsonflux_result_objects_invalid_shape",
            op_id=context.get("op_id"),
            received_type=type(raw).__name__,
        )
        return {}
    if not isinstance(payload, dict):
        return {}

    hinted: dict[str, tuple[dict[str, Any], list[str]]] = {}
    for object_key, fields in list(raw["objects"].items())[:_MAX_RESULT_OBJECTS]:
        if (
            not isinstance(object_key, str)
            or object_key == envelope_key
            or object_key in _RESERVED_SUMMARY_KEYS
            or not isinstance(fields, list)
            or not all(isinstance(field, str) for field in fields)
        ):
            continue
        value = payload.get(object_key)
        if isinstance(value, dict):
            hinted[object_key] = (value, fields)
    return hinted


def _project_hinted_objects(
    hinted: dict[str, tuple[dict[str, Any], list[str]]],
) -> dict[str, Any]:
    """The bounded inline projection of :func:`_hinted_objects`, plus its truncations.

    The ``result_object_note`` that goes with a truncation is written after
    the spill (:meth:`JsonFluxReducer._assemble`), because its text depends
    on whether the whole object was stored.
    """
    preserved: dict[str, Any] = {}
    truncations: dict[str, list[str]] = {}
    used_bytes = 0
    for object_key, (value, fields) in hinted.items():
        projected: dict[str, Any] = {}
        for field in fields[:_MAX_RESULT_OBJECT_FIELDS]:
            child = value.get(field)
            if child is None or isinstance(child, _SCALAR_VALUE_TYPES) or _is_flat_list(child):
                candidate = child
            else:
                continue
            candidate, truncated = _bounded_object_value(candidate)
            candidate_bytes = len(_serialize({object_key: {field: candidate}}))
            if used_bytes + candidate_bytes > _RESULT_OBJECT_BYTE_BUDGET:
                continue
            projected[field] = candidate
            used_bytes += candidate_bytes
            if truncated:
                truncations.setdefault(object_key, []).append(field)
        if projected:
            preserved[object_key] = projected
    if truncations:
        preserved[_RESULT_OBJECT_TRUNCATIONS_KEY] = truncations
    return preserved


def _result_object_note(truncations: dict[str, list[str]], stored: bool) -> str:
    """Tell the caller how to get a cut object whole, or that it cannot (#4841)."""
    cut = ", ".join(f"{key}.{field}" for key, fields in truncations.items() for field in fields)
    if stored:
        reads = " or ".join(f'query={{"path": "/{key}"}}' for key in truncations)
        return (
            f"{cut} was cut to fit inline. The whole object is kept with the rows: "
            f"read it with result_query, {reads}."
        )
    return (
        f"{cut} was cut to fit inline, and the whole object could not be kept with the "
        "rows, so it is not retrievable from this handle."
    )


def _is_scalar(value: Any) -> bool:
    return value is None or isinstance(value, _SCALAR_VALUE_TYPES)


def _is_flat_list(value: Any) -> bool:
    """True for a list of scalars, or of flat objects whose values are scalars."""
    if not isinstance(value, list):
        return False
    return all(
        _is_scalar(item)
        or (isinstance(item, dict) and all(_is_scalar(child) for child in item.values()))
        for item in value
    )


def _bounded_object_value(value: Any) -> tuple[Any, bool]:
    """Bound one projected value while making truncation explicit.

    The full value remains in the JSONFlux handle spill.  A summary must never
    silently drop an identity field solely because it is unusually large.
    """
    if isinstance(value, str):
        encoded = value.encode("utf-8")
        if len(encoded) <= _RESULT_OBJECT_VALUE_BYTE_BUDGET:
            return value, False
        return encoded[:_RESULT_OBJECT_VALUE_BYTE_BUDGET].decode("utf-8", "ignore"), True
    if isinstance(value, list):
        truncated = len(value) > _RESULT_OBJECT_LIST_ITEMS
        bounded: list[Any] = []
        used_bytes = 0
        for item in value[:_RESULT_OBJECT_LIST_ITEMS]:
            if isinstance(item, str):
                rendered, item_truncated = _bounded_object_value(item)
                encoded = rendered.encode("utf-8")
                remaining = _RESULT_OBJECT_VALUE_BYTE_BUDGET - used_bytes
                if remaining <= 0:
                    truncated = True
                    break
                if len(encoded) > remaining:
                    rendered = encoded[:remaining].decode("utf-8", "ignore")
                    item_truncated = True
                bounded.append(rendered)
                used_bytes += len(rendered.encode("utf-8"))
                truncated = truncated or item_truncated
            else:
                item_bytes = len(_serialize(item))
                if used_bytes + item_bytes > _RESULT_OBJECT_VALUE_BYTE_BUDGET:
                    truncated = True
                    break
                bounded.append(item)
                used_bytes += item_bytes
        return bounded, truncated
    return value, False


@dataclass(frozen=True, slots=True)
class _RowDigestSpec:
    """A validated ``result_digest`` hint (#3122).

    Built once per reduce by :func:`_resolve_digest_hint` and shared by
    :func:`_detect_collection` (which uses :attr:`collection` to reduce the
    named array directly) and :func:`_row_digest` (which uses the rest to
    build the inline digest). ``active_states`` / ``failed_states`` are
    frozensets for O(1) membership; either may be empty (a counts-only
    digest is valid).
    """

    collection: str
    status_field: str
    name_field: str
    active_states: frozenset[str]
    failed_states: frozenset[str]


def _coerce_state_list(value: Any, context: dict[str, Any] | None, field: str) -> frozenset[str]:
    """Coerce an ``active_states`` / ``failed_states`` hint value to a frozenset.

    ``None`` (unset) → empty. A list of strings → that set. Anything else is a
    malformed extra: logged once and treated as empty, so the digest degrades
    to counts-only rather than raising or silently mis-bucketing — the
    never-raise discipline the sibling hint paths follow.
    """
    if value is None:
        return frozenset()
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return frozenset(value)
    _log.warning(
        "jsonflux_result_digest_invalid_states",
        op_id=context.get("op_id") if context else None,
        field=field,
        received_type=type(value).__name__,
    )
    return frozenset()


def _always_document(context: dict[str, Any] | None) -> bool:
    """True when ``context['result_document']`` asks for a document record at any size.

    The connector author registers ``llm_instructions["result_document"] =
    {"always": true}`` on an op whose whole result other operations load by
    its handle; the dispatcher forwards it verbatim under
    :data:`_RESULT_DOCUMENT_CONTEXT_KEY`. A malformed hint logs once and is
    ignored (the size rule applies), matching the never-raise discipline of
    the other hints.
    """
    if not context:
        return False
    raw = context.get(_RESULT_DOCUMENT_CONTEXT_KEY)
    if raw is None:
        return False
    always = raw.get("always") if isinstance(raw, dict) else None
    if not isinstance(always, bool):
        _log.warning(
            "jsonflux_result_document_invalid_shape",
            op_id=context.get("op_id"),
            received_type=type(raw).__name__,
        )
        return False
    return always


def _always_handle(context: dict[str, Any] | None) -> bool:
    """True when ``context['result_handle']`` is ``{"always": true}`` (#5143).

    A hint of another shape logs once and is ignored, so the size rule
    applies. Never raises, like the other hints.
    """
    raw = context.get(_RESULT_HANDLE_CONTEXT_KEY) if context else None
    if raw is None:
        return False
    always = raw.get("always") if isinstance(raw, dict) else None
    if not isinstance(always, bool):
        _log.warning(
            "jsonflux_result_handle_invalid_shape",
            op_id=context.get("op_id") if context else None,
            received_type=type(raw).__name__,
        )
        return False
    return always


def _resolve_digest_hint(context: dict[str, Any] | None) -> _RowDigestSpec | None:
    """Validate ``context['result_digest']`` into a :class:`_RowDigestSpec` or ``None``.

    The connector author registers ``llm_instructions["result_digest"]`` on an
    op whose dict payload is a dict-of-arrays with one dominant collection (the
    VCF Installer's ``SddcTask``); the dispatcher forwards it verbatim under
    :data:`_RESULT_DIGEST_CONTEXT_KEY`. ``collection`` and ``status_field`` are
    load-bearing (they select the array to reduce and the per-row state field),
    so a missing/non-string value for either disables the hint wholesale
    (``None`` → the reducer falls back to auto-detection). The enrichment
    extras degrade gracefully: ``name_field`` defaults to ``"name"`` and the
    two state lists default to empty via :func:`_coerce_state_list`. Every
    rejection logs once and never raises — matching the ``result_scalars`` /
    ``result_ordering`` / ``pagination_hint`` never-raise discipline.
    """
    if not context:
        return None
    raw = context.get(_RESULT_DIGEST_CONTEXT_KEY)
    if raw is None:
        return None
    op_id = context.get("op_id")
    if not isinstance(raw, dict):
        _log.warning(
            "jsonflux_result_digest_invalid_shape",
            op_id=op_id,
            received_type=type(raw).__name__,
        )
        return None
    collection = raw.get("collection")
    if not isinstance(collection, str) or not collection:
        _log.warning(
            "jsonflux_result_digest_invalid_collection",
            op_id=op_id,
            received_type=type(collection).__name__,
        )
        return None
    status_field = raw.get("status_field")
    if not isinstance(status_field, str) or not status_field:
        _log.warning(
            "jsonflux_result_digest_invalid_status_field",
            op_id=op_id,
            received_type=type(status_field).__name__,
        )
        return None
    name_raw = raw.get("name_field", "name")
    name_field = name_raw if isinstance(name_raw, str) and name_raw else "name"
    return _RowDigestSpec(
        collection=collection,
        status_field=status_field,
        name_field=name_field,
        active_states=_coerce_state_list(raw.get("active_states"), context, "active_states"),
        failed_states=_coerce_state_list(raw.get("failed_states"), context, "failed_states"),
    )


def _row_digest(
    rows: list[Any],
    envelope_key: str | None,
    digest_spec: _RowDigestSpec | None,
) -> dict[str, Any]:
    """Digest the reduced collection into poll-sufficient inline aggregates (#3122).

    Runs only when *digest_spec* is set AND the collection that actually reduced
    is the one it names (``digest_spec.collection == envelope_key``) — so if the
    named array was absent and the reducer fell back to a different collection,
    the digest is skipped rather than computed against the wrong rows.

    Emits, over the FULL collection (not the bounded sample):

    * ``status_counts`` — ``{status: count}`` for every row (a row whose
      ``status_field`` is missing/non-string buckets under ``"UNKNOWN"``, so
      ``sum(status_counts.values()) == total_rows``);
    * ``in_progress`` (only when ``active_states`` is configured) — the
      ``name_field`` of every row in an active state;
    * ``failed`` (only when ``failed_states`` is configured) — every row in a
      failed state, **whole** (nested ``errors[]`` included) so the
      restart-from-failed flow never needs a drill-in.

    The reduced full collection is still reachable via the result handle; this
    digest is the drivable summary that rides inline alongside it.
    """
    if digest_spec is None or digest_spec.collection != envelope_key:
        return {}
    counts: dict[str, int] = {}
    in_progress: list[Any] = []
    failed: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        state = row.get(digest_spec.status_field)
        bucket = state if isinstance(state, str) else "UNKNOWN"
        counts[bucket] = counts.get(bucket, 0) + 1
        if isinstance(state, str):
            if state in digest_spec.active_states:
                in_progress.append(row.get(digest_spec.name_field))
            if state in digest_spec.failed_states:
                failed.append(row)
    digest: dict[str, Any] = {"status_counts": counts}
    if digest_spec.active_states:
        digest["in_progress"] = in_progress
    if digest_spec.failed_states:
        digest["failed"] = failed
    return digest


def _serialize(payload: Any) -> bytes:
    """Serialize *payload* to JSON bytes for the byte-threshold check.

    Uses msgspec (already a jsonflux dependency) for speed; falls back
    to ``str`` bytes for any payload msgspec can't encode so the byte
    check never raises.
    """
    try:
        return msgspec.json.encode(payload)
    except (TypeError, msgspec.EncodeError):
        return str(payload).encode("utf-8", "replace")


def _fit_sample_to_budget(
    sample_rows: list[dict[str, Any]], byte_budget: int, *, from_tail: bool = False
) -> list[dict[str, Any]]:
    """Shrink *sample_rows* so its serialized JSON fits *byte_budget* (#134).

    ``sample_size`` bounds the sample by *row count* only, so a handful of
    object-heavy rows (tens of KB each) still overflow the MCP token
    ceiling. A head preview drops rows from its tail; a chronological tail
    preview drops its oldest rows, retaining the newest selected values. If
    the selected single row remains too large, it is omitted: a preview may be
    absent, but it must never edit a nested captured value.

    An empty input returns empty. The returned list is a shallow selection of
    the captured row dictionaries; the materialized ``full_rows``
    spilled for read-back are untouched, so recovery is byte-for-byte
    unchanged.
    """
    if not sample_rows:
        return []
    budget = max(byte_budget, 1)

    rows = list(sample_rows)
    while len(rows) > 1 and len(_serialize(rows)) > budget:
        rows = rows[1:] if from_tail else rows[:-1]

    if len(_serialize(rows)) <= budget:
        return rows

    return []


def _build_fetch_more(
    context: dict[str, Any] | None,
    *,
    handle_id: UUID,
    total_rows: int,
    spill_outcome: _SpillOutcome,
    ttl_seconds: int,
    omitted_fields: int = 0,
    parts_note: str = "",
    read_more: str | None = None,
) -> FetchMore:
    """Build the :class:`FetchMore` envelope from the reducer's *context*.

    G0.15-T8 (#1219) + G0.20-T7 (#1507). The contract is **always
    shipped** on a reducing-response handle so the agent never has to
    guess whether the envelope teaches it how to fetch more rows. Two
    branches:

    * ``drill_in`` reflects whether the full set was spilled to the
      read-back store. When ``spill_outcome.stored_rows`` is not ``None``
      (the spill succeeded), ``available=True`` and the envelope names
      the ``result_query`` MCP tool, a ready-to-adapt ``example_call``,
      and the handle's ``expires_at`` so an agent can page beyond the
      inline sample without a discovery dance. When the spill was skipped
      or failed, ``available=False`` and the branch carries the
      machine-readable ``reason`` plus a reason-specific rationale ending
      in the narrower-params workaround (#1629).
    * ``native_pagination`` is populated from the op's
      :class:`PaginationHint` (registered under
      ``llm_instructions.pagination_hint`` and threaded through the
      dispatcher as ``context["pagination_hint"]``). When no hint
      exists -- or the hint cannot be validated -- the envelope still
      ships, with ``available=False`` and a curated rationale; the
      response shape is uniform regardless of source.

    Invalid pagination hints (a connector authored a malformed dict)
    do **not** raise here: the reducer logs a structured warning and
    falls back to the unavailable branch. A reduce-time exception
    would otherwise convert into a ``connector_error``
    :class:`~meho_backplane.connectors.OperationResult` via the
    dispatcher's :func:`~meho_backplane.operations._dispatch.reduce_answer._reduce_or_error`
    guard -- failing a real read because an operator-facing metadata
    field had a typo is the wrong fail mode. The validation surfaces
    instead at op-registration time (the connector author writes the
    hint as a :class:`PaginationHint` literal there, not as a free
    dict).

    *read_more* (every op but a credential-class one) replaces both long texts: it
    becomes the drill-in rationale, and a missing pagination hint gets no
    rationale at all.
    """
    drill_in = _build_drill_in(
        handle_id=handle_id,
        total_rows=total_rows,
        spill_outcome=spill_outcome,
        ttl_seconds=ttl_seconds,
        omitted_fields=omitted_fields,
        parts_note=parts_note,
        read_more=read_more,
    )
    native = _native_pagination_from_context(context, quiet=read_more is not None)
    return FetchMore(drill_in=drill_in, native_pagination=native)


def _build_drill_in(
    *,
    handle_id: UUID,
    total_rows: int,
    spill_outcome: _SpillOutcome,
    ttl_seconds: int,
    omitted_fields: int = 0,
    parts_note: str = "",
    read_more: str | None = None,
) -> FetchMoreDrillIn:
    """Build the drill-in branch: available when the set was spilled.

    ``spill_outcome.stored_rows is None`` -> the spill was skipped or
    failed, so the branch is ``available=False`` carrying the outcome's
    machine-readable ``skip_reason`` and the matching reason-specific
    rationale (#1629) -- a reduced result whose rows exceed the inline
    sample now states *why* it cannot be paged instead of silently
    returning an N-of-M sample. Otherwise the branch names the
    ``result_query`` tool, a first-page ``example_call``, and the
    handle's ``expires_at`` (now + the spill TTL).

    *read_more* (every op but a credential-class one) is the rationale in place of
    the long prose; on the stored branch the note on fields left out of the
    summary still follows it, so their ``path`` read stays named, and the
    line ends by saying the vendor may hold more rows (#3676): the handle
    holds one call's rows, never the whole source.
    """
    if spill_outcome.stored_rows is None:
        # ``_spill`` always sets ``skip_reason`` on the no-spill path; the
        # fallback covers a hand-built outcome and picks the value that
        # stays factually true in that state (nothing is retrievable).
        reason: DrillInUnavailableReason = spill_outcome.skip_reason or "result_store_unavailable"
        return FetchMoreDrillIn(
            available=False,
            rationale=read_more or _DRILL_IN_UNAVAILABLE_RATIONALES[reason],
            reason=reason,
        )
    if read_more is not None:
        rationale = (
            read_more
            + _omitted_fields_note(omitted_fields, spill_outcome.omitted_fields_stored)
            + _SOURCE_COVERAGE_NOTE_SHORT
        )
    else:
        rationale = _drill_in_available_rationale(
            handle_id,
            spill_outcome.stored_rows,
            total_rows,
            omitted_fields,
            spill_outcome.omitted_fields_stored,
        ) + (f" {parts_note}" if parts_note else "")
    return FetchMoreDrillIn(
        available=True,
        rationale=rationale,
        mcp_tool=_RESULT_QUERY_TOOL,
        example_call={
            "tool": _RESULT_QUERY_TOOL,
            "args": {"handle_id": str(handle_id), "offset": 0, "limit": 50},
        },
        expires_at=datetime.now(UTC) + timedelta(seconds=ttl_seconds),
        stored_rows=spill_outcome.stored_rows,
    )


def _native_pagination_from_context(
    context: dict[str, Any] | None, *, quiet: bool = False
) -> FetchMoreNativePagination:
    """Return the :class:`FetchMoreNativePagination` branch for *context*.

    Pull order:

    1. ``context["pagination_hint"]`` already-validated
       :class:`PaginationHint` instance -- the reducer copies its
       ``params`` + ``example_next_call`` verbatim.
    2. ``context["pagination_hint"]`` plain dict (the dispatcher reads
       the descriptor's ``llm_instructions`` JSON, which lives as
       primitive Python types) -- validated through
       :class:`PaginationHint` here; the dispatcher does not import
       Pydantic for this codepath.
    3. Absent / invalid -- ``available=False`` with the curated
       rationale, or with no rationale when *quiet* (the answer-ready
       read-more line already says how to read more).
    """
    hint = _resolve_pagination_hint(context)
    if hint is None:
        return FetchMoreNativePagination(
            available=False,
            rationale=None if quiet else _NATIVE_PAGINATION_UNAVAILABLE_RATIONALE,
        )
    return FetchMoreNativePagination(
        available=True,
        params=hint.params,
        example_next_call=hint.example_next_call,
    )


def _resolve_pagination_hint(context: dict[str, Any] | None) -> PaginationHint | None:
    """Coerce ``context['pagination_hint']`` into a :class:`PaginationHint` or ``None``.

    Tolerates three shapes per :func:`_native_pagination_from_context`'s
    pull order. A validation failure on the dict branch is logged at
    warning level and converted to ``None`` -- the reduce path stays
    on the happy path; the connector author sees the warning in
    structured logs and fixes the metadata. The op_id (when carried
    in *context*) names the offender so the warning is actionable.
    """
    if not context:
        return None
    raw = context.get("pagination_hint")
    if raw is None:
        return None
    if isinstance(raw, PaginationHint):
        return raw
    if not isinstance(raw, dict):
        _log.warning(
            "jsonflux_pagination_hint_invalid_shape",
            op_id=context.get("op_id"),
            received_type=type(raw).__name__,
        )
        return None
    try:
        return PaginationHint.model_validate(raw)
    except ValidationError as exc:
        _log.warning(
            "jsonflux_pagination_hint_validation_failed",
            op_id=context.get("op_id"),
            errors=refusal_entries(exc.errors()),
        )
        return None
