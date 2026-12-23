# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Domain exceptions for the G0.7 spec-ingestion pipeline.

Four unrelated families of failure modes share this module so T1
(OpenAPI parser, #401), T2 (registration helper, #403), T4
(review-queue state machine, #402), and the G0.9-T8 spec-vs-label
cross-check agree on an import path:

Parser failures (T1 #401) — raised from
:func:`~meho_backplane.operations.ingest.parse_openapi`:

* :class:`InvalidSpecError` — the document is not a structurally
  valid OpenAPI spec or the local file referenced cannot be read.
* :class:`UnsupportedSpecError` — the document is valid OpenAPI but
  ships a flavour the parser doesn't ingest (Swagger 2.0, OpenAPI
  4.x, cross-document ``$ref``).
* :class:`InvalidSchemaError` — a referenced JSON Schema is
  structurally broken (dangling ``$ref``, component-path drill-down,
  non-list parameters).

Registration failures (T2 #403) — raised from
:func:`~meho_backplane.operations.ingest.register_ingested_operations`:

* :class:`OpIdCollision` — two operations under the same
  ``(product, version, impl_id)`` triple carry the same ``op_id``,
  raised in two distinct branches:

  * **Within-batch** — two ops in a single ingest call collide.
    Caught up-front by a set scan before any DB write.
  * **Cross-call** — a second ingest call under the same triple
    submits an ``op_id`` already persisted from a prior call with
    a different ``spec_source``. Caught per-row after the natural-
    key lookup, before the embedding hash comparison.

  Both branches raise the same exception type so callers can write
  one ``except OpIdCollision`` and handle both. The natural key
  ``(product, version, impl_id, op_id)`` is unique by partial index
  on ``endpoint_descriptor``; merging two specs that happen to
  expose the same ``op_id`` would silently UPDATE the first row
  with the second's payload, which is never what the operator
  wants. The exception names every colliding ``op_id`` so the
  operator can decide whether to rename one (out-of-scope for v0.2)
  or skip the offending spec pair; for cross-call collisions it
  also names both ``spec_source`` values to disambiguate.

Review-queue failures (T4 #402) — raised from
:class:`~meho_backplane.operations.ingest.ReviewService`:

* :class:`InvalidStateTransitionError` — the caller asked for a
  state transition the machine forbids (e.g. ``enabled → staged``).
  This is a programming bug at the call site, not an operator-
  recoverable condition, but the message is kept structured so the
  CLI / API layers (T5 / T6) can map it onto a 400 with a clear
  detail field.
* :class:`ConnectorNotFoundError` — the
  ``(product, version, impl_id)`` triple the caller targeted has no
  matching rows visible to the operator. Returned uniformly for
  three failure modes: (a) the connector genuinely does not exist,
  (b) the connector exists but belongs to a different tenant, or
  (c) the connector is built-in (``tenant_id IS NULL``) and the
  operator lacks the ``tenant_admin`` role required to manage
  built-ins. Conflating cross-tenant access denial with "not
  found" matches the v0.2 tenant-isolation discipline used
  elsewhere in the backplane: an operator must not be able to
  enumerate another tenant's connectors by probing for ``HTTP 404``
  vs ``HTTP 403`` boundaries.
* :class:`AmbiguousConnectorScopeError` — the operator-facing
  ``connector_id`` resolves to **more than one** distinct scope
  visible to the operator: a tenant-curated row (``tenant_id =
  operator.tenant_id``) *and* a built-in row (``tenant_id IS NULL``)
  exist for the same ``(product, version, impl_id)`` triple. The
  shared scope resolver
  (:meth:`~meho_backplane.operations.ingest.service.ReviewService._resolve_existing_scope`)
  raises this instead of silently picking one, so the read
  (``/review``) and write (``/enable-reads``) paths can't diverge on
  which row they act on (G0.26-T1 #1801). Distinct from
  :class:`~meho_backplane.connectors.resolver.AmbiguousConnectorResolution`,
  which is a *dispatch-time* tie between two connector **classes** for
  the same ``(product, version)`` (#1750 / #1752) — this one is a
  *row-scope* tie between a tenant row and a built-in row.
* :class:`BuiltinConnectorWriteForbiddenError` — a mutating action
  (enable / disable / enable-reads / edit-group / edit-op) resolved to
  a built-in (``tenant_id IS NULL``) row, but the caller is a
  ``tenant_admin`` without ``platform_admin``. A built-in row is shared
  by every tenant, so mutating it is a platform action; the fronts map
  this onto REST ``403`` / MCP ``-32602`` (not the ``404`` conflation),
  mirroring the doc-collection global-row seat (#3616).
* :class:`LegacyTenantConnectorCopyError` — the operator's tenant has
  rows for the ``connector_id`` only under a **former product name**
  (rows saved before a product rename). Dispatch looks the product up from the id, so that copy
  can never be called, and a plain product-scoped probe does not see
  it. The review service raises this instead of falling back to the
  built-in row or answering a misleading 404; the fronts map it to
  REST ``409`` / MCP ``-32602`` with a structured
  ``connector_legacy_tenant_copy`` detail that names the old copy and
  how to delete it (#4889).

Ingest-pipeline failures (G0.9-T8) — raised from
:meth:`~meho_backplane.operations.ingest.IngestionPipelineService.ingest`:

* :class:`VersionMismatchError` — the operator-supplied ``version``
  label is incompatible with at least one supplied spec's
  ``info.version``, or two specs in the same bundle declare
  incompatible ``info.version`` strings. Mapped onto HTTP 422 at the
  route layer to distinguish it from generic ``400`` parser failures.
* :class:`ProductImplIdMismatch` — the operator-supplied ``product``
  does not round-trip the ``connector_id`` rendered from
  ``impl_id`` / ``version`` (the dispatch / discovery surface recovers
  the product from that string), so rows ingested under it would be
  invisible to every dispatch probe. Raised at the service-layer
  chokepoint :meth:`IngestionPipelineService.ingest` before any DB
  write, so every entry point (REST / MCP / CLI) fails closed
  identically (G0.27 / T3 #1817). Mapped onto HTTP 422 at the REST
  route and JSON-RPC ``-32602`` at the MCP tool, both via the shared
  :func:`~meho_backplane.operations.ingest.error_envelopes.build_product_impl_id_mismatch_detail`
  envelope.

The parser, registration, and ingest-pipeline classes inherit from
:class:`ValueError` so callers that already catch parsing errors via
``except ValueError`` keep working; the review-queue classes inherit
from :class:`Exception` directly so callers can ``except`` them
precisely without catching unrelated runtime faults.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING
from uuid import UUID

from meho_backplane.operations._cli_hint import format_meho_command
from meho_backplane.operations.ingest.spec_address import existing_stored_form

if TYPE_CHECKING:
    from meho_backplane.operations.ingest.pipeline import IngestionPipelineResult

__all__ = [
    "AmbiguousConnectorScopeError",
    "BuiltinConnectorWriteForbiddenError",
    "ConnectorInUseError",
    "ConnectorNotFoundError",
    "ConnectorScopeCandidate",
    "ConnectorUser",
    "ImplIdEndsInDigitsError",
    "InvalidOpClassError",
    "InvalidSchemaError",
    "InvalidSpecError",
    "InvalidStateTransitionError",
    "LegacyTenantConnectorCopyError",
    "LlmOutputInvalid",
    "OpIdCollision",
    "ProductImplIdMismatch",
    "ReadsByVerbRetiredError",
    "UncoveredVersionLabel",
    "UnsupportedSpecError",
    "VersionMismatchError",
]


class InvalidSpecError(ValueError):
    """The document is not a structurally valid OpenAPI spec.

    Raised when the root document lacks the ``paths`` key, isn't a
    mapping, or otherwise fails structural validation that does NOT
    depend on the OpenAPI version (those raise
    :exc:`UnsupportedSpecError`).
    """


class UnsupportedSpecError(ValueError):
    """The document is structurally valid but ships a flavour the parser doesn't ingest.

    Raised for Swagger 2.0, OpenAPI 4.x, cross-document ``$ref``, the
    CLI-side ``docs:`` spec-source shorthand reaching the backend
    unexpanded, and similar known-unsupported cases. The exception
    message always names the offending shape so the operator can decide
    whether to file a v0.2.next request or pre-process the spec. For
    Swagger 2.0 specifically the message also names the conversion path
    (pass the file to ``meho connector ingest`` as ``file://`` so the CLI
    converts it locally, or convert it with ``swagger2openapi``) so the operator can
    self-serve a 2.0-only vendor surface such as Harbor 2.x (#1532). For
    the ``docs:`` shorthand the message names ``$CLAUDE_RDC_DOCS`` as
    the CLI-side resolution path (#1535).
    """


class UpstreamNotSpecError(ValueError):
    """The upstream URL served non-spec content (HTML developer portal, etc.).

    Raised by :func:`~meho_backplane.operations.ingest.openapi.parse_openapi`'s
    HTTP fetch path (and the lightweight :func:`read_spec_info_version`
    sibling) when the response's ``Content-Type`` declares a media type
    that is not OpenAPI-spec-shaped (e.g. ``text/html``,
    ``application/octet-stream`` with HTML body). Before this exception,
    that case fell through to ``_decode_spec`` and surfaced as an opaque
    ``yaml.YAMLError`` -- "could not decode spec: while scanning for the
    next token found character that cannot start any token in '<file>',
    line 33, column 1" -- which is a true statement about the bytes but
    a useless one for the operator looking at the symptom.

    Concrete trigger: the catalog's ``vmware/9.0`` and ``sddc-manager/9.0``
    upstream URLs point at the Broadcom Developer Portal landing pages
    (``https://developer.broadcom.com/xapis/...``), which return HTML
    documentation, not raw OpenAPI YAML/JSON. The route layer maps this
    exception onto HTTP 422 (not 400) with a structured
    ``catalog_entry_upstream_not_spec`` envelope so an operator/agent
    can branch on the diagnostic without re-parsing the message.

    Attributes
    ----------
    upstream_url:
        The URL that was fetched. Surfaced on the exception so the
        operator-facing CLI / API can render a complete diagnostic
        without re-threading the URL from the call site.
    content_type:
        The verbatim ``Content-Type`` header value the server returned
        (e.g. ``"text/html; charset=utf-8"``). ``None`` when the response
        omitted the header entirely -- still treated as non-spec because
        every legitimate spec host serves the header.

    Inherits from :class:`ValueError` so callers that already catch
    parser-shaped errors via ``except ValueError`` keep working. The
    REST router catches this specifically before the generic
    ``InvalidSpecError`` → 400 mapping so the 422 wins.
    """

    def __init__(
        self,
        *,
        upstream_url: str,
        content_type: str | None,
    ) -> None:
        self.upstream_url = upstream_url
        self.content_type = content_type
        rendered_ct = content_type if content_type is not None else "<missing>"
        super().__init__(
            f"upstream {upstream_url!r} returned non-spec content "
            f"(Content-Type={rendered_ct!r}); expected OpenAPI YAML or JSON"
        )


class InvalidSchemaError(ValueError):
    """A referenced JSON Schema is structurally broken.

    Raised when a ``$ref`` points at a component that doesn't exist,
    when a path's parameter list isn't a list, or when the spec uses
    a structurally unsupported shape (component-path drill-down
    refs, for example).
    """


class InvalidOpClassError(InvalidSchemaError):
    """A connector's safety floor set an op class that is not allowed.

    Only the classes in
    :data:`~meho_backplane.operations.ingest.safety_floors.FLOOR_OP_CLASSES`
    (``credential_read``, ``credential_write``, ``credential_mint`` and
    ``write``) may be set. The message names the
    operation and the allowed classes.

    The ingest also stops with it when the connector's floor and a class
    the package declared for the connector set two different secret
    classes for one operation. That message names the operation, the
    connector and both classes.
    """


class OpIdCollision(ValueError):  # noqa: N818 -- Task #403 API contract pins this name verbatim
    """An ``op_id`` collides with another op under the same connector triple.

    Two raise sites, one exception type:

    * **Within-batch collision** — two operations in a single
      :func:`register_ingested_operations` call share an ``op_id``.
      Caught up-front by ``_detect_op_id_collisions`` (a set scan)
      before any DB write. ``existing_spec_source`` /
      ``incoming_spec_source`` are ``None`` here — both colliding ops
      came from the same ingest call, so the spec-source dimension
      doesn't apply.

    * **Cross-call collision** — a second
      :func:`register_ingested_operations` call under the same
      ``(product, version, impl_id)`` triple submits an ``op_id``
      that's already persisted from a prior call with a different
      ``spec_source``. Caught in ``upsert_one_operation`` (per-row)
      after the natural-key lookup, before the embedding hash
      comparison. Both ``existing_spec_source`` (read off the
      persisted row's ``spec:<src>`` tag) and ``incoming_spec_source``
      (the current call's argument) are set so the operator can see
      which two specs are fighting over the ``op_id``.

    Attributes
    ----------
    op_ids:
        The colliding ``op_id`` values, sorted for stable error
        messages and diff-friendly test assertions. Within-batch
        collisions list every distinct duplicate; cross-call
        collisions list a single ``op_id`` (the row the second
        upsert would clobber).
    product, version, impl_id:
        The connector coordinates being ingested. Surfaced on the
        exception so the operator-facing CLI / API can render a
        complete "couldn't ingest spec X into connector Y because Z"
        message without re-threading the connector identity from
        the call site.
    existing_spec_source:
        For cross-call collisions, the ``spec_source`` of the
        already-persisted row (the prior call's spec). ``None`` for
        within-batch collisions.
    incoming_spec_source:
        For cross-call collisions, the ``spec_source`` of the
        in-flight call (the call that just hit the collision).
        ``None`` for within-batch collisions.
    remediation:
        The operator-facing way out, branched on which raise site
        fired (see :func:`_replace_remediation`). Folded into the
        rendered message and surfaced as a structured field in
        :func:`~meho_backplane.operations.ingest.error_envelopes.build_op_id_collision_detail`
        so every transport names the fix, not just the fault (#2273).

    Inherits from :class:`ValueError` so callers that already catch
    parser-shaped errors via ``except ValueError`` keep working
    without a targeted ``except OpIdCollision``. The targeted class
    still exists so tests can assert on the precise shape and so the
    CLI layer can map it onto a structured 400 detail field.
    """

    def __init__(
        self,
        *,
        op_ids: list[str],
        product: str,
        version: str,
        impl_id: str,
        existing_spec_source: str | None = None,
        incoming_spec_source: str | None = None,
        same_import: bool = False,
    ) -> None:
        # An address shows in its stored form, also one on a row from an
        # older import.
        if existing_spec_source is not None:
            existing_spec_source = existing_stored_form(existing_spec_source)
        if incoming_spec_source is not None:
            incoming_spec_source = existing_stored_form(incoming_spec_source)
        self.op_ids = sorted(op_ids)
        self.product = product
        self.version = version
        self.impl_id = impl_id
        self.existing_spec_source = existing_spec_source
        self.incoming_spec_source = incoming_spec_source
        is_cross_call = existing_spec_source is not None or incoming_spec_source is not None
        spec_suffix = ""
        if is_cross_call:
            spec_suffix = (
                f" between spec_source={existing_spec_source!r} (persisted) "
                f"and spec_source={incoming_spec_source!r} (incoming)"
            )
        self.same_import = same_import
        if same_import:
            self.remediation = _same_import_remediation(existing_spec_source, incoming_spec_source)
        elif is_cross_call:
            self.remediation = _replace_remediation(existing_spec_source, incoming_spec_source)
        else:
            self.remediation = _RENAME_OR_SPLIT
        fault = (
            f"op_id collision while ingesting into "
            f"({product!r}, {version!r}, {impl_id!r}): {self.op_ids!r}{spec_suffix}."
        )
        # The way out comes first: a background job keeps only the start of
        # a long message, and the earlier address can be long.
        super().__init__(
            f"{self.remediation}\n{fault} See docs/codebase/error-message-shape.md."
            if is_cross_call and not same_import
            else f"{fault} {self.remediation} See docs/codebase/error-message-shape.md."
        )


#: The way out of a clash within one spec (#2273): the spec itself changes.
_RENAME_OR_SPLIT = (
    "Two operations in this spec share an op_id; rename one or split "
    "the spec so every op_id is unique within a single ingest."
)

_RERUN_OR_CLEAR = (
    "Re-run the ingest with the original spec URI -- a same-URI "
    "re-ingest updates the persisted rows in place instead of "
    "colliding. If the rows are debris from a crashed ingest, "
    "clear them first with the meho_connector_delete MCP tool "
    "(omit tenant_id for the built-in/global scope), then retry."
)

#: The address prefix of a file that comes with MEHO (a catalog import).
_CATALOG_PREFIX = "spec:"


def _one_line(address: str) -> str:
    """*address* on one line: a line break or other control character shows as an escape."""
    return "".join(
        char if char.isprintable() else char.encode("unicode_escape").decode("ascii")
        for char in address
    )


def _replace_remediation(existing_spec_source: str | None, incoming_spec_source: str | None) -> str:
    """The way out of a clash with an earlier import: a person names the earlier source.

    A short lead comes first and the earlier address follows on a line of
    its own, so a cut of a long message keeps both. The refusal holds no command
    to paste: the person adds ``--replaces`` to their own command, so its
    scope and options stay. The address shows each control character as an
    escape, so a stored label cannot start a line of its own
    (:mod:`~meho_backplane.operations.ingest.source_replacement`).
    """
    earlier = "<unknown>" if existing_spec_source is None else _one_line(existing_spec_source)
    if incoming_spec_source is not None and incoming_spec_source.startswith(_CATALOG_PREFIX):
        lead = (
            "A catalog import cannot name an earlier source. A person can import "
            "the API file in manual mode with --replaces and this earlier address"
        )
        details = (
            "--replaces works only in manual mode: --product, --version, --impl and "
            "one --spec with a file:// or https:// address of the file."
        )
    else:
        lead = (
            "A person can import this file in place of the earlier source, "
            "with --replaces and this earlier address"
        )
        details = (
            "With the CLI: add --replaces and the address to your original import "
            "command, and keep all its other options. For an inline upload (the "
            "file's content in the request): send the same content once more with "
            "'replaces' set to the address. In the web console: the field 'Replaces "
            "an earlier source'."
        )
    return (
        f"{lead} (a control character shows as an escape):\n{earlier}\n"
        f"{details} Other ways out: {_RERUN_OR_CLEAR}"
    )


def _same_import_remediation(first_file: str | None, second_file: str | None) -> str:
    """The way out of a clash between two files of one import."""
    return (
        f"The files {first_file!r} and {second_file!r} of this import bring the "
        "same operations. Remove the overlap from one of the files, or import "
        "only the file that is meant."
    )


class InvalidStateTransitionError(Exception):
    """Raised when a requested state transition is forbidden by the machine.

    Attributes
    ----------
    current_status:
        The ``review_status`` the row currently holds.
    requested_status:
        The ``review_status`` the caller asked to move to.
    group_key:
        The ``operation_group.group_key`` whose transition was
        rejected; ``None`` when the rejection covers the whole
        connector rather than a single group (e.g. an
        ``enable_connector`` attempt where at least one child group
        was already in an unsupported state).

    The exception message renders as
    ``"cannot transition '<current>' -> '<requested>' (group=<key>)"``
    so the CLI / API layers can surface a clear operator-facing
    detail without doing their own string assembly.
    """

    def __init__(
        self,
        *,
        current_status: str,
        requested_status: str,
        group_key: str | None = None,
    ) -> None:
        self.current_status = current_status
        self.requested_status = requested_status
        self.group_key = group_key
        suffix = f" (group={group_key})" if group_key is not None else ""
        super().__init__(
            f"cannot transition {current_status!r} -> {requested_status!r}{suffix}",
        )


class LlmOutputInvalid(Exception):  # noqa: N818 -- Task #404 API contract pins this name
    """Raised when an LLM grouping-pass response fails schema validation.

    The chassis LLM client is prompted to emit a tightly-shaped JSON
    payload (an array of group proposals for Pass 1, an op_id-to-
    group_key map for Pass 2). When the model returns prose around the
    JSON, malformed JSON, or a JSON value that fails its Pydantic
    schema, T3 surfaces this exception so the operator-facing CLI / API
    layer can log the raw output and prompt for a retry rather than
    persisting half-baked taxonomy.

    Attributes
    ----------
    pass_name:
        Which of the two passes produced the bad output --
        ``"propose_groups"`` (Pass 1) or ``"assign_ops"`` (Pass 2). Used
        by the CLI's retry prompt and by analytics that bucket prompt
        failures per pass.
    raw_output:
        The verbatim string the LLM returned, before any parsing or
        normalisation. Truncated to 8 KiB in the message to keep the
        exception printable; the full value is preserved on the
        attribute for debug logging.
    parse_error:
        The underlying parser / validator exception, attached as the
        cause for ``raise ... from ...`` chains. Lifted onto a named
        attribute so callers can inspect the structured pydantic
        ``ValidationError`` shape without crawling ``__cause__``.

    Distinct from :class:`InvalidSpecError` and :class:`InvalidSchemaError`
    (which describe upstream OpenAPI breakage) -- this exception is
    specifically about LLM output quality, an operational concern that
    deserves its own retry path.
    """

    _MESSAGE_PREVIEW_LIMIT = 8 * 1024
    committed_result: IngestionPipelineResult | None = None

    def __init__(
        self,
        *,
        pass_name: str,
        raw_output: str,
        parse_error: Exception,
    ) -> None:
        self.pass_name = pass_name
        self.raw_output = raw_output
        self.parse_error = parse_error
        preview = raw_output
        if len(preview) > self._MESSAGE_PREVIEW_LIMIT:
            preview = preview[: self._MESSAGE_PREVIEW_LIMIT] + "...<truncated>"
        super().__init__(
            f"LLM output failed validation in pass {pass_name!r}: "
            f"{parse_error!r}; raw_output={preview!r}",
        )


class UncoveredVersionLabel(ValueError):  # noqa: N818 -- Task #741 names this verbatim
    """The operator's ``version`` label is outside every registered class's range.

    Raised by the ingest pre-flight check (G0.9-T9, #741) before any
    DB write when at least one connector class for the
    ``(product, impl_id)`` pair is already registered against the v2
    registry but none advertises a ``supported_version_range`` that
    accepts the operator-supplied ``version``. Dispatch would later
    raise :exc:`~meho_backplane.connectors.resolver.NoMatchingConnector`
    on the first ``call_operation`` against the orphan rows — the
    pre-flight catches the misconfiguration at the ingest call site
    where the operator can correct it immediately.

    Conditions for raising:

    * **At least one** class with matching ``(product, impl_id)`` is
      registered against the v2 registry.
    * **None** of those classes accepts the operator's ``version``
      label per its PEP 440 ``supported_version_range``.

    The "no class registered for ``(product, impl_id)``" case is the
    v0.4-staging path (ops land before the class exists); the pre-
    flight logs ``connector_ingest_orphaned_class`` and proceeds
    rather than raising — the dispatcher will surface the orphan
    clearly later, and the warning is the upstream signal.

    Attributes
    ----------
    product, version, impl_id:
        The connector triple the operator submitted; surfaced on the
        exception so the CLI / REST layer can render a complete
        operator-facing error without re-threading them from the
        call site.
    candidates:
        Sorted list of ``(version, impl_id, class_name, supported_version_range)``
        tuples — one per existing registered class for the
        ``(product, impl_id)`` pair. Surfaces in the exception
        message so the operator sees exactly which advertised ranges
        the label fell outside of.

    Inherits from :class:`ValueError` so callers that already catch
    ingest-shaped errors via ``except ValueError`` keep working. The
    REST router maps this exception onto HTTP 422 Unprocessable
    Entity — the request body is structurally valid (Pydantic
    accepted it) but semantically rejected at the service layer.
    """

    def __init__(
        self,
        *,
        product: str,
        version: str,
        impl_id: str,
        candidates: list[tuple[str, str, str, str]],
    ) -> None:
        self.product = product
        self.version = version
        self.impl_id = impl_id
        self.candidates = sorted(candidates)
        rendered_candidates = ", ".join(
            f"{cls_name} (version={cand_version!r}, impl_id={cand_impl_id!r}, "
            f"supported_version_range={spec!r})"
            for cand_version, cand_impl_id, cls_name, spec in self.candidates
        )
        super().__init__(
            f"version={version!r} is not covered by any registered "
            f"connector class for product={product!r}, impl_id={impl_id!r}; "
            f"registered: [{rendered_candidates}]. Either register a class "
            f"with a compatible supported_version_range or pick a version "
            f"inside an existing class's range."
        )


class ConnectorNotFoundError(Exception):
    """Raised when the requested connector has no rows visible to the operator.

    Attributes
    ----------
    connector_id:
        The operator-facing connector identifier (e.g.
        ``"k8s-1.x"``).
    tenant_id:
        The tenant scope the caller asked for. ``None`` indicates a
        built-in scope; a UUID indicates a tenant-curated scope.

    See the module docstring for the three failure modes this
    exception covers; the caller cannot tell them apart from the
    exception alone, which is intentional.
    """

    def __init__(
        self,
        *,
        connector_id: str,
        tenant_id: UUID | None,
    ) -> None:
        self.connector_id = connector_id
        self.tenant_id = tenant_id
        scope = "built-in" if tenant_id is None else f"tenant={tenant_id}"
        super().__init__(f"connector {connector_id!r} not found ({scope})")


@dataclass(frozen=True, slots=True)
class ConnectorScopeCandidate:
    """One candidate row-scope a ``connector_id`` resolved to.

    Surfaced on :class:`AmbiguousConnectorScope` so the operator-facing
    REST / MCP layer can enumerate exactly which rows a label maps to.
    ``tenant_id`` is the discriminating field: a built-in candidate
    carries ``None``, a tenant-curated candidate carries the operator's
    tenant UUID. ``product`` / ``version`` / ``impl_id`` are echoed too
    (they are identical across candidates for a single literal
    ``connector_id``, since :func:`parse_connector_id` is deterministic,
    but the resolver emits the full triple so the wire shape stays
    self-describing).
    """

    product: str
    version: str
    impl_id: str
    tenant_id: UUID | None


class AmbiguousConnectorScopeError(Exception):
    """Raised when a ``connector_id`` resolves to more than one visible scope.

    A tenant-curated row (``tenant_id = operator.tenant_id``) and a
    built-in row (``tenant_id IS NULL``) both exist for the same
    ``(product, version, impl_id)`` triple, so neither ``/review`` (read)
    nor ``/enable-reads`` (write) can pick one without guessing. The
    shared scope resolver raises this instead of silently selecting the
    tenant row, the built-in row, or returning a bare 404 — the operator
    must disambiguate (G0.26-T1 #1801).

    Attributes
    ----------
    connector_id:
        The operator-facing identifier that resolved ambiguously (e.g.
        ``"harbor-rest-2.x"``).
    candidates:
        The distinct :class:`ConnectorScopeCandidate` row-scopes the
        label maps to, sorted built-in-first then by ``tenant_id`` so
        the rendered message + structured detail are deterministic
        across calls.

    Inherits from :class:`Exception` directly (not :class:`ValueError`)
    so callers can ``except AmbiguousConnectorScope`` precisely without
    catching unrelated runtime faults — the same posture
    :class:`ConnectorNotFoundError` and
    :class:`InvalidStateTransitionError` take in this module. The route
    layer maps it onto ``HTTP 409 Conflict`` (the request is well-formed
    but the target is ambiguous), carrying a structured
    ``connector_scope_ambiguous`` detail.
    """

    def __init__(
        self,
        *,
        connector_id: str,
        candidates: Sequence[ConnectorScopeCandidate],
    ) -> None:
        self.connector_id = connector_id
        # built-in (tenant_id is None) first, then tenant rows by UUID
        # string — a stable order for the message + structured detail.
        self.candidates = sorted(
            candidates,
            key=lambda c: (c.tenant_id is not None, str(c.tenant_id)),
        )
        rendered = ", ".join(
            "built-in (tenant_id=None)" if c.tenant_id is None else f"tenant_id={c.tenant_id}"
            for c in self.candidates
        )
        super().__init__(
            f"connector {connector_id!r} is ambiguous: it resolves to "
            f"{len(self.candidates)} rows [{rendered}]. Disambiguate by "
            f"retry with prefer=tenant or prefer=builtin (the tenant-curated "
            f"row resp. the built-in scope, tenant_admin, tenant_id=None). "
            f"See docs/codebase/error-message-shape.md."
        )


class BuiltinConnectorWriteForbiddenError(Exception):
    """Raised when a mutating action targets a built-in row without ``platform_admin``.

    A built-in connector row (``tenant_id IS NULL``) is a shared,
    global-catalogue entry every tenant sees, so enabling / disabling
    it, bulk-enabling its reads, editing one of its groups / ops, or
    deleting it is a platform action, not a tenant one. The write surfaces
    (``POST /{id}/enable``, ``/enable-reads``, ``/disable``; ``PATCH
    /{id}/groups/{key}``, ``/operations/{op_id}``; the MCP tool
    ``meho_connector_delete`` with ``tenant_id`` omitted) carry a
    ``tenant_admin`` floor that authorises a tenant to mutate *its own*
    curated rows; crossing into the built-in catalogue is the orthogonal
    ``platform_admin`` capability -- the same seat
    :func:`~meho_backplane.docs_collections.service.update_doc_collection`
    gates its global-row repoint on (#3616). A ``tenant_admin`` without
    ``platform_admin`` is refused here with a typed error the fronts map
    to a REST ``403`` / MCP ``-32602`` rather than the historical ``404``
    conflation, so a built-in-only connector is enable-able by a
    ``platform_admin`` instead of un-enable-able by anyone.

    Inherits from :class:`Exception` directly (not :class:`ValueError`)
    so callers can ``except BuiltinConnectorWriteForbiddenError``
    precisely, the same posture :class:`ConnectorNotFoundError` and
    :class:`AmbiguousConnectorScopeError` take. Carries a structured
    ``detail`` mapping (a stable ``builtin_connector_write_forbidden``
    classifier + ``connector_id`` + the rendered ``message``) the route
    and MCP layers ship verbatim; it echoes no tenant identity, so it is
    not a cross-tenant oracle.

    Attributes
    ----------
    connector_id:
        The operator-facing identifier whose built-in row was refused.
    """

    def __init__(self, *, connector_id: str) -> None:
        self.connector_id = connector_id
        self.detail: dict[str, object] = {
            "error": "builtin_connector_write_forbidden",
            "connector_id": connector_id,
            "message": (
                f"connector {connector_id!r} is a built-in (global) connector; "
                f"enabling, disabling, editing, or deleting it requires the "
                f"platform_admin capability, not tenant_admin alone. A "
                f"tenant-curated connector is editable by its tenant_admin."
            ),
        }
        super().__init__(self.detail["message"])


class LegacyTenantConnectorCopyError(Exception):
    """Raised when the tenant's only copy of a connector sits under a former product name.

    A ``connector_id`` such as ``harbor-rest-2.x`` names the product by its
    first segment (``harbor``). A tenant copy ingested before a product
    was renamed (#1814) still carries the old name on its
    ``endpoint_descriptor`` / ``operation_group`` rows. Dispatch resolves
    the product from the id, so that copy is never used; the usual
    product-scoped resolver does not see it either, so it fell back to
    the built-in row (enable / disable / edits) or answered a 404 that
    told the operator to ingest (review with ``prefer=tenant``) (#4889).

    The service raises this instead. It is a refusal, not a miss: the
    old copy exists, the operator can review it with ``prefer=legacy``
    and remove it with ``connector delete`` in the tenant scope. The
    fronts map it to REST ``409`` / MCP ``-32602`` with the structured
    :attr:`detail` (code ``connector_legacy_tenant_copy``). The tenant
    id echoed is the operator's own, so this is not a cross-tenant
    oracle.

    Attributes
    ----------
    connector_id:
        The operator-facing identifier (``"harbor-rest-2.x"``).
    legacy_product:
        The former product name the tenant rows are stored under.
    product:
        The product name the id resolves to today.
    tenant_id:
        The operator's tenant that owns the old copy.
    """

    def __init__(
        self,
        *,
        connector_id: str,
        legacy_product: str,
        product: str,
        tenant_id: UUID,
    ) -> None:
        self.connector_id = connector_id
        self.legacy_product = legacy_product
        self.product = product
        self.tenant_id = tenant_id
        own_line, cmd = format_meho_command(
            "connector delete",
            value_label="connector id",
            value=connector_id,
        )
        if cmd is not None:
            delete_part = f"Review it with prefer=legacy, or delete it with {cmd} and retry. "
        else:
            delete_part = (
                f"Review it with prefer=legacy, or delete it in the console and retry.{own_line}"
            )
        self.message = (
            f"connector {connector_id!r} has an old copy in your tenant stored under "
            f"the former product name {legacy_product!r}. Calls use the product name "
            f"{product!r}, so this old copy is never used and cannot be enabled. "
            f"{delete_part}"
            f"See docs/codebase/spec-ingestion.md."
        )
        self.detail: dict[str, object] = {
            "detail": "connector_legacy_tenant_copy",
            "connector_id": connector_id,
            "legacy_product": legacy_product,
            "product": product,
            "tenant_id": str(tenant_id),
            "message": self.message,
        }
        super().__init__(self.message)


@dataclass(frozen=True, slots=True)
class ConnectorUser:
    """One thing that still uses a connector a delete wants to remove (#5027).

    ``kind`` is one of ``sensor``, ``runbook_template``, ``hosted_agent``,
    ``schedule``, ``approval_request`` or ``operation_run``. ``id`` is the
    row id; ``name`` is the name an operator knows it by (``None`` when the
    row has none); ``op_id`` is the operation it calls (``None`` for a
    hosted agent or schedule, which name the whole connector).
    """

    kind: str
    id: str
    name: str | None
    op_id: str | None
    tenant_id: UUID

    def as_dict(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "id": self.id,
            "name": self.name,
            "op_id": self.op_id,
            "tenant_id": str(self.tenant_id),
        }

    def label(self) -> str:
        text = f"{self.kind} {self.name!r}" if self.name else f"{self.kind} {self.id}"
        if self.op_id:
            text += f" (operation {self.op_id})"
        return text


class ConnectorInUseError(Exception):
    """Raised when a connector delete is refused because something still uses it (#5027).

    The delete checks sensors, runbook templates, hosted agents, schedules,
    waiting approvals and queued or running operation runs first. When any
    exist, nothing is deleted and this error lists them, so the operator
    can remove or change each one and try again. The fronts map it to REST
    ``409`` / MCP ``-32602`` with the structured :attr:`detail` (code
    ``connector_in_use``).

    ``users`` holds only the users the caller may see (their own tenant, or
    every tenant for a platform admin). ``other_tenant_user_count`` counts
    the rest, with no names, so a built-in delete never shows another
    tenant's data.
    """

    def __init__(
        self,
        *,
        connector_id: str,
        users: Sequence[ConnectorUser],
        other_tenant_user_count: int = 0,
    ) -> None:
        self.connector_id = connector_id
        self.users = tuple(users)
        self.other_tenant_user_count = other_tenant_user_count
        total = len(self.users) + other_tenant_user_count
        lines = [f"- {user.label()}" for user in self.users]
        if other_tenant_user_count:
            lines.append(f"- {other_tenant_user_count} more in other tenants")
        self.message = (
            f"connector {connector_id!r} is still used by {total} item(s), so it was "
            f"not deleted. Remove or change each one, then try again:\n" + "\n".join(lines)
        )
        self.detail: dict[str, object] = {
            "detail": "connector_in_use",
            "connector_id": connector_id,
            "users": [user.as_dict() for user in self.users],
            "other_tenant_user_count": other_tenant_user_count,
            "message": self.message,
        }
        super().__init__(self.message)


class VersionMismatchError(ValueError):
    """Raised when ingest specs disagree with the operator-supplied version label.

    Two raise sites under one exception type so the route layer maps
    both onto a single ``HTTP 422 Unprocessable Entity`` response with
    a structured detail an operator can act on:

    * **Spec/label mismatch** — the operator labelled the ingest
      ``version=X`` but at least one supplied spec declares
      ``info.version=Y`` whose major component disagrees with ``X``.
      Per the G0.9-T8 contract the resolver's tie-break math
      (``packaging.version.Version`` parsed as ``>=N.0,<N+1.0``) is
      the source of truth for "compatible"; cross-major drift always
      fails. Inexact-but-compatible drift (same major, different
      minor) is logged via the ``connector_ingest_version_drift``
      structured event and ingests through — *not* raised — so this
      exception only covers the hard-fail case.

    * **Multi-spec inconsistency** — two or more specs in the same
      ingest declare ``info.version`` strings that don't share a
      major version. The bundle is internally inconsistent; the
      operator either supplied the wrong specs together or labelled
      them wrong, and no single connector triple can house them
      faithfully.

    The exception's ``kind`` attribute distinguishes the two raise
    sites for tests / structured logs / operator-facing messaging.

    Attributes
    ----------
    kind:
        ``"spec_label_mismatch"`` or ``"multi_spec_inconsistent"``.
    requested_version:
        The operator-supplied ``IngestRequest.version`` label.
    spec_info_versions:
        Sorted list of ``(spec_uri, info_version)`` pairs for the
        specs participating in the failure. For ``spec_label_mismatch``
        only the mismatching specs are listed; for
        ``multi_spec_inconsistent`` every spec in the bundle is
        listed so the operator can see the conflict at a glance.

    Inherits from :class:`ValueError` so callers that already catch
    parser-shaped errors via ``except ValueError`` keep working. The
    targeted class still exists so the route layer can map it onto
    ``422`` specifically (validation-shaped client error) rather than
    the ``400`` other ValueError children land on.
    """

    def __init__(
        self,
        *,
        kind: str,
        requested_version: str,
        spec_info_versions: Sequence[tuple[str, str | None]],
        suggestion: str | None = None,
    ) -> None:
        self.kind = kind
        self.requested_version = requested_version
        self.spec_info_versions = sorted(spec_info_versions, key=lambda pair: pair[0])
        self.suggestion = suggestion
        rendered_specs = ", ".join(
            f"{uri!r} -> info.version={version!r}" for uri, version in self.spec_info_versions
        )
        if kind == "spec_label_mismatch":
            base = (
                f"spec/label version mismatch: requested_version={requested_version!r} "
                f"is incompatible with [{rendered_specs}]"
            )
        elif kind == "multi_spec_inconsistent":
            base = (
                f"multi-spec ingest is internally inconsistent under "
                f"requested_version={requested_version!r}: [{rendered_specs}]"
            )
        else:  # pragma: no cover -- defensive; constructor is called with a fixed kind set
            base = (
                f"version mismatch ({kind}): requested_version={requested_version!r}, "
                f"specs=[{rendered_specs}]"
            )
        if suggestion is not None:
            base = f"{base}; {suggestion}"
        super().__init__(base)


class ImplIdEndsInDigitsError(ValueError):
    """The ``impl_id`` ends in a dash and digits, so its connector_id splits wrongly.

    The connector_id is ``<impl_id>-<version>``. MEHO splits it back at the
    first dash that is followed by a digit
    (:func:`~meho_backplane.operations.ingest.parser.parse_connector_id`). An
    ``impl_id`` such as ``networker-rest-1912`` has such a dash, so its
    digits would be read as the start of the version. Raised by
    :meth:`~meho_backplane.operations.ingest.IngestionPipelineService.ingest`
    before any spec fetch or DB write (#4728).
    """

    def __init__(self, *, product: str, version: str, impl_id: str) -> None:
        self.product = product
        self.version = version
        self.impl_id = impl_id
        super().__init__(
            f"impl_id={impl_id!r} has a dash followed by a digit, so MEHO would read "
            f"the end of it as the start of the version. Use a name where no "
            f"dash is followed by a digit (for example 'networker-rest'), and "
            f"give the version with --version."
        )


class ProductImplIdMismatch(ValueError):  # noqa: N818 -- the mismatch *is* the condition; "Error" reads redundant
    """The supplied ``product`` does not round-trip its ``connector_id``.

    G0.27 / T3 (#1817). The ingest write path persists rows and
    scaffolds the auto-shim under the operator-supplied ``product``.
    The dispatch / discovery surface, however, never sees that triple
    directly — it recovers the product from the rendered ``connector_id``
    via :func:`~meho_backplane.operations._lookup.parse_connector_id`
    (the first hyphen-segment of ``impl_id``). When the two diverge —
    ``--product registry --impl-id harbor-rest`` renders ``harbor-rest-2.x``,
    which parses to product ``harbor`` — rows land in a namespace no
    dispatch probe queries: the silent non-dispatchable-shadow the
    Initiative #1810 exists to eliminate.

    Raised at the single service-layer chokepoint
    :meth:`~meho_backplane.operations.ingest.IngestionPipelineService.ingest`
    **before any DB write or spec fetch**, so every ingest entry point —
    the REST route, the ``meho_connector_ingest`` MCP tool, and the CLI
    verb — fails closed identically rather than only the REST boundary
    (the gap that #1816's registration hard-fail missed on the
    hand-coded-deferral path). The REST route maps it onto HTTP 422 and
    the MCP tool onto JSON-RPC ``-32602``, both through the shared
    :func:`~meho_backplane.operations.ingest.error_envelopes.build_product_impl_id_mismatch_detail`
    envelope so the two surfaces can't drift.

    Reuses the parse rule of
    :func:`~meho_backplane.connectors.registry.product_impl_id_round_trips`,
    so the check is a no-op when ``version`` / ``impl_id`` is empty or the
    parse is lossy (non-digit-leading version) and fires only on a
    lossless parse whose recovered product disagrees — the same shape
    :func:`~meho_backplane.connectors.registry.register_connector_v2`'s
    hard-fail (#1816) rejects at registration.

    Attributes
    ----------
    product, version, impl_id:
        The connector triple the operator submitted.
    derived_product:
        The dispatch-canonical product token the ``connector_id`` parses
        to — the spelling the rows would need to carry to be dispatchable.

    Inherits from :class:`ValueError` so callers that already catch
    ingest-shaped errors via ``except ValueError`` keep working; the
    targeted class lets the REST router map it onto ``422`` (validation-
    shaped client error) specifically rather than the ``400`` other
    ValueError children land on.
    """

    def __init__(
        self,
        *,
        product: str,
        version: str,
        impl_id: str,
        derived_product: str,
    ) -> None:
        self.product = product
        self.version = version
        self.impl_id = impl_id
        self.derived_product = derived_product
        connector_id = f"{impl_id}-{version}"
        super().__init__(
            f"product={product!r} does not round-trip: connector_id "
            f"{connector_id!r} derives product "
            f"{derived_product!r}, the dispatch-canonical token the "
            f"connector listing emits and every dispatch probe keys "
            f"on. Rows ingested under {product!r} would be invisible "
            f"to dispatch. Use product={derived_product!r}, or rename "
            f"impl_id so it derives {product!r}. "
            f"See docs/codebase/error-message-shape.md for the "
            f"convention."
        )


#: The refusal of "switch on all reads by verb", on every path.
READS_BY_VERB_REFUSAL = (
    "MEHO no longer decides by the HTTP verb. Confirm the attributes of the group "
    "first (`meho connector confirm-group`)."
)


class ReadsByVerbRetiredError(Exception):
    """ "Switch on all reads by verb" is refused: a person confirms each group instead.

    The REST route answers ``410``, the MCP tool and the CLI show the same
    text (:data:`READS_BY_VERB_REFUSAL`).
    """

    def __init__(self) -> None:
        super().__init__(READS_BY_VERB_REFUSAL)
