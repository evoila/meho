# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Shared constants + coercion helpers for the connector admin MCP tools.

The connector admin surface is split across two tool modules by
responsibility:

* :mod:`meho_backplane.mcp.tools.connector_ingest` — the ingest
  pipeline tools (``meho_connector_ingest`` + ``meho_connector_ingest_status``)
  that wrap :class:`IngestionPipelineService` + the in-memory job registry.
* :mod:`meho_backplane.mcp.tools.connector_admin` — the review /
  edit / state-machine tools (``list`` / ``review`` / ``edit_group`` /
  ``edit_op`` / ``enable`` / ``disable``) that wrap :class:`ReviewService`
  and :func:`list_ingested_connectors`.

Both modules share the ``connector_id`` / ``tenant_id`` schema snippets,
the op-class taxonomy strings, and the JSON-safe serialiser; they live
here so a future convention tweak edits one string instead of two
modules — the single-source discipline #407 called out for the
``connector_id`` description.
"""

from __future__ import annotations

import json
from typing import Any, Final, Literal, NoReturn, cast
from uuid import UUID

from meho_backplane.mcp.server import McpInvalidParamsError, McpPermissionDeniedError
from meho_backplane.operations.ingest import (
    AmbiguousConnectorScopeError,
    BuiltinConnectorWriteForbiddenError,
    ConnectorInUseError,
    ConnectorNotFoundError,
    ImplIdEndsInDigitsError,
    InvalidSchemaError,
    InvalidSpecError,
    LegacyTenantConnectorCopyError,
    LlmOutputInvalid,
    OpIdCollision,
    ProductImplIdMismatch,
    UncoveredVersionLabel,
    UnsupportedSpecError,
    UpstreamNotSpecError,
    VersionMismatchError,
    build_connector_legacy_tenant_copy_detail,
    build_connector_name_detail,
    build_connector_scope_ambiguous_detail,
    build_invalid_schema_detail,
    build_invalid_spec_detail,
    build_llm_output_invalid_detail,
    build_op_id_collision_detail,
    build_uncovered_version_label_detail,
    build_unsupported_spec_detail,
    build_upstream_not_spec_detail,
    build_version_mismatch_detail,
)
from meho_backplane.operations.ingest.error_envelopes import build_attributes_not_confirmable_detail
from meho_backplane.operations.ingest.group_attributes import AttributesNotConfirmableError
from meho_backplane.operations.switch_on_rule import SwitchOnNeedsPersonError

# Op-class strings keep parity with the audit table conventions used
# by :mod:`meho_backplane.broadcast.classify` for the credential /
# audit / read / write taxonomy. List + review + ingest_status are
# read; the ingest + mutators are write.
_OP_CLASS_READ: Final[str] = "read"
_OP_CLASS_WRITE: Final[str] = "write"


# Shared snippet documenting the connector_id format on every tool
# that accepts one. Authored once so a future convention tweak edits
# one string instead of six.
_CONNECTOR_ID_DESCRIPTION: Final[str] = (
    "Operator-facing connector identifier — '<impl_id>-<version>' "
    "(e.g. 'k8s-1.x', 'vault-1.x'). Split into the parsed "
    "(product, version, impl_id) triple by the same rule the CLI "
    "uses."
)

#: Optional tenant scope shared across every tool. Omit (or pass
#: ``null``) for the built-in / global connector pool — that scope is
#: ``tenant_admin``-only. Pass the operator's own tenant UUID to
#: operate on tenant-curated rows.
_TENANT_ID_PROPERTY: Final[dict[str, Any]] = {
    "type": ["string", "null"],
    "format": "uuid",
    "description": (
        "Tenant scope for this operation. Omit or pass null for "
        "built-in / global connectors (tenant_admin only). Pass the "
        "operator's own tenant UUID for tenant-curated rows; cross-"
        "tenant requests are rejected."
    ),
}


#: Optional closed-set scope selector of the one scope-resolving tool
#: (``review``); the retired "switch on all reads" tool still declares it in
#: its input schema and does not use it. Disambiguates a
#: ``connector_id`` that maps to BOTH a tenant-curated row and a built-in
#: row (G0.26-T? #2029): ``"tenant"`` targets the operator's tenant row,
#: ``"builtin"`` the built-in scope, ``"legacy"`` the tenant's old copy
#: under a former product name (#4889). Omitted → the #1801 fail-loud
#: ``-32602`` ambiguity error. The built-in scope keeps its
#: ``tenant_admin`` gate, re-checked in the service resolver.
_PREFER_PROPERTY: Final[dict[str, Any]] = {
    "type": ["string", "null"],
    "enum": ["tenant", "builtin", "legacy", None],
    "description": (
        "Disambiguate a connector_id that resolves to BOTH a "
        "tenant-curated row and a built-in (tenant_id IS NULL) row. "
        "'tenant' targets the operator's tenant row; 'builtin' the "
        "built-in scope (tenant_admin only); 'legacy' the tenant's old "
        "copy stored under a former product name (the copy a delete "
        "removes first). Omit for the default fail-loud ambiguous-scope "
        "error carrying the candidate list."
    ),
}


def _coerce_prefer(raw: Any) -> Literal["tenant", "builtin", "legacy"] | None:
    """Narrow the ``prefer`` selector from JSON-RPC to the service Literal.

    The JSON-Schema-validated value is always ``"tenant"`` /
    ``"builtin"`` / ``"legacy"`` / ``None`` (the ``enum`` in :data:`_PREFER_PROPERTY`
    constrains it before this handler runs), so the :func:`cast` is
    sound — it documents that the schema validator, not this helper,
    owns the value-space check, the same trust ``_list_handler`` places
    in its validated ``status`` literal. Keeps the handler symmetric
    with :func:`_coerce_tenant_id`.
    """
    return cast("Literal['tenant', 'builtin', 'legacy'] | None", raw)


def _coerce_tenant_id(raw: Any) -> UUID | None:
    """Convert the ``tenant_id`` argument from JSON-RPC into ``UUID | None``.

    The JSON-Schema-validated value is always either a UUID string or
    ``None``; the helper preserves ``None`` and parses the string. A
    malformed UUID is rejected at JSON-Schema validation time as a
    ``-32602`` — the ``tools/call`` gate in
    :mod:`meho_backplane.mcp.handlers` passes
    ``format_checker=jsonschema.Draft202012Validator.FORMAT_CHECKER``,
    which asserts the ``format: uuid`` keyword rather than treating it
    as an annotation. The ``UUID(raw)`` re-parse below stays as
    defense-in-depth for any path that reaches this helper without the
    schema gate.
    """
    if raw is None:
        return None
    return UUID(raw)


def _model_dump_json_safe(model: Any) -> dict[str, Any]:
    """Serialise a Pydantic model to a JSON-safe dict.

    Uses ``mode="json"`` so UUIDs and datetimes serialise as strings
    rather than native Python objects (the dispatcher's
    :func:`json.dumps` over the response would otherwise raise
    :class:`TypeError`). Mirrors the meho_status reference tool's
    serialisation discipline.
    """
    raw = model.model_dump(mode="json")
    # Round-trip via ``json`` to surface any latent non-serialisable
    # field at registration time rather than at the dispatcher's
    # ``json.dumps`` call. The cost is one extra encode/decode per
    # tool call; the benefit is that a Pydantic field shape that
    # ``mode="json"`` can't handle (e.g. a future ``set[UUID]``) is
    # rejected here with the offending field named in the traceback
    # rather than as a generic dispatcher error.
    rehydrated: dict[str, Any] = json.loads(json.dumps(raw))
    return rehydrated


#: The typed ``SpecError`` siblings the inline ingest path maps onto a
#: JSON-RPC ``-32602`` caller-input error. Kept as a tuple next to
#: :func:`raise_invalid_params_for_spec_error` so the ``except`` target in
#: :mod:`meho_backplane.mcp.tools.connector_ingest` and the dispatch table
#: can't fall out of sync — adding a sibling means touching both.
#: ``VersionMismatchError`` / ``UncoveredVersionLabel`` are the #777
#: originals; the next six complete the pattern (#1534);
#: ``ProductImplIdMismatch`` joins them (#1817) — when the round-trip
#: guard moved into ``IngestionPipelineService.ingest`` so the MCP path
#: fails closed too, surfacing the divergence as a structured ``-32602``
#: rather than a silent persist (it never reached this tool before).
SPEC_ERROR_TYPES: Final = (
    VersionMismatchError,
    UncoveredVersionLabel,
    UpstreamNotSpecError,
    UnsupportedSpecError,
    InvalidSchemaError,
    InvalidSpecError,
    OpIdCollision,
    LlmOutputInvalid,
    ProductImplIdMismatch,
    ImplIdEndsInDigitsError,
    AttributesNotConfirmableError,
)


def raise_invalid_params_for_spec_error(exc: Exception) -> None:
    """Map a typed ingest ``SpecError`` onto :class:`McpInvalidParamsError`.

    Every sibling is a caller-input mistake — wrong OpenAPI flavour, an
    invalid spec, an HTML upstream, an op-id collision, a bad grouping-LLM
    response — so it surfaces as JSON-RPC ``-32602`` carrying the rendered
    message plus the shared structured ``data`` envelope from
    :mod:`operations/ingest/error_envelopes` (the #777 pattern, completed
    for the sibling set in #1534). The builders are the single source of
    truth shared with the REST route, so the two surfaces can't drift.

    Lives in the shared module (rather than ``connector_ingest``) so the
    error-mapping table and the exception tuple have one grep-friendly
    home, and so ``connector_ingest`` stays under the code-quality
    file-size budget.

    Always raises when *exc* is one of :data:`SPEC_ERROR_TYPES` (the only
    types the caller funnels in); the trailing ``raise`` is a defensive
    re-raise that keeps the function total for a type that slips past the
    dispatch table.
    """
    if isinstance(exc, VersionMismatchError):
        data = build_version_mismatch_detail(exc)
    elif isinstance(exc, UncoveredVersionLabel):
        data = build_uncovered_version_label_detail(exc)
    elif isinstance(exc, UpstreamNotSpecError):
        data = build_upstream_not_spec_detail(
            upstream_url=exc.upstream_url,
            content_type=exc.content_type,
        )
    elif isinstance(exc, UnsupportedSpecError):
        data = build_unsupported_spec_detail(exc)
    elif isinstance(exc, InvalidSchemaError):
        # InvalidSchemaError before InvalidSpecError — a broken $ref is the
        # narrower domain than a structurally invalid root document.
        data = build_invalid_schema_detail(exc)
    elif isinstance(exc, InvalidSpecError):
        data = build_invalid_spec_detail(exc)
    elif isinstance(exc, OpIdCollision):
        data = build_op_id_collision_detail(exc)
    elif isinstance(exc, LlmOutputInvalid):
        data = build_llm_output_invalid_detail(exc)
    elif isinstance(exc, ProductImplIdMismatch | ImplIdEndsInDigitsError):
        data = build_connector_name_detail(exc)
    elif isinstance(exc, AttributesNotConfirmableError):
        data = build_attributes_not_confirmable_detail(exc)
    else:  # pragma: no cover — defensive; caller funnels only SPEC_ERROR_TYPES
        raise exc
    raise McpInvalidParamsError(str(exc), data=data) from exc


def raise_invalid_params_for_ambiguous_scope(
    exc: AmbiguousConnectorScopeError,
) -> NoReturn:
    """Map :class:`AmbiguousConnectorScopeError` onto :class:`McpInvalidParamsError`.

    Only ``meho_connector_review`` raises this, when one ``connector_id``
    maps to **both** a tenant-curated row and a built-in row, so the
    shared resolver cannot pick one without guessing (G0.26-T1 #1801).
    The REST siblings already render it as a structured ``409 Conflict``
    via :func:`build_connector_scope_ambiguous_detail`; without this the
    MCP path falls through the dispatcher's generic ``except Exception``
    and surfaces as a bare ``-32603 "internal error:
    AmbiguousConnectorScopeError"`` with the candidate list discarded —
    the same MCP↔REST asymmetry the spec-error siblings closed (#777 /
    #1534). MCP's only structured handler-error channel is
    ``-32602``/:class:`McpInvalidParamsError`, so the wire code differs
    from REST's 409 while the ``data`` envelope is identical (one builder,
    shared with the route), letting an agent read ``error.data.candidates``
    and re-issue with the disambiguating ``tenant_id`` (the operator's own
    UUID, or ``null`` for the built-in scope).
    """
    raise McpInvalidParamsError(
        str(exc),
        data=build_connector_scope_ambiguous_detail(exc),
    ) from exc


def raise_invalid_params_for_legacy_tenant_copy(
    exc: LegacyTenantConnectorCopyError,
) -> NoReturn:
    """Map :class:`LegacyTenantConnectorCopyError` onto :class:`McpInvalidParamsError`.

    The review / enable / disable / edit tools raise this
    when the operator's tenant holds rows for the ``connector_id`` only
    under a former product name (#4889). The REST siblings render it as a
    structured ``409``; MCP's only structured handler-error channel is
    ``-32602``, so the wire code differs while the ``data`` envelope is
    identical (one builder, shared with the route). The message is
    load-bearing — it names the old copy and how to review or delete it —
    so it is forwarded verbatim.
    """
    raise McpInvalidParamsError(
        str(exc),
        data=build_connector_legacy_tenant_copy_detail(exc),
    ) from exc


def raise_invalid_params_for_connector_in_use(exc: ConnectorInUseError) -> NoReturn:
    """Map :class:`ConnectorInUseError` onto :class:`McpInvalidParamsError` (#5027).

    ``meho_connector_delete`` raises it when a sensor, runbook template,
    hosted agent, schedule, waiting approval or queued operation run still
    uses the connector. The REST sibling answers ``409``; MCP's structured
    handler-error channel is ``-32602``, with the same ``connector_in_use``
    envelope as ``data``. The message lists each user, so it is forwarded
    verbatim.
    """
    raise McpInvalidParamsError(str(exc), data=dict(exc.detail)) from exc


def raise_invalid_params_for_edit_value_error(exc: ValueError) -> NoReturn:
    """Map an ``edit_op`` / ``edit_group`` caller-input ``ValueError`` onto -32602.

    Both edit tools raise a plain :class:`ValueError` for well-formed
    requests that ask for nothing editable (no PATCH field supplied) or
    name a bad ``safety_level`` enum — mistakes the REST siblings already
    render as a structured ``400`` (``connectors_ingest`` edit_op /
    edit_group routes). Without a handler-level ``except`` arm the same
    ValueError falls through the dispatcher's generic ``except Exception``
    and surfaces as ``-32603 "internal error: ValueError"`` — the wrong
    JSON-RPC class (``-32603`` signals a server-side bug, not a caller
    mistake) *and* a leak of the Python class name into the stable wire
    contract (#2488), the same genus #2481 closed for
    :class:`ConnectorNotFoundError`.

    A caller-input mistake maps onto MCP's only structured
    handler-error channel — ``-32602`` / :class:`McpInvalidParamsError`.
    Unlike the ``connector_not_found`` code, the service's message is
    load-bearing here (it names which fields the operator may set), so it
    is forwarded verbatim as the error message; it never contains the
    class name, so the ``ValueError`` string does not reach the wire. No
    ``data`` envelope is attached — the message alone is the contract,
    matching the REST route's bare 400 ``detail``.
    """
    raise McpInvalidParamsError(str(exc)) from exc


def raise_invalid_params_for_connector_not_found(
    exc: ConnectorNotFoundError,
) -> NoReturn:
    """Map :class:`ConnectorNotFoundError` onto :class:`McpInvalidParamsError`.

    Every ``meho_connector_*`` tool that takes a ``connector_id``
    and resolves a scope (``review`` / ``edit_group`` / ``edit_op`` /
    ``enable`` / ``disable`` / ``delete``) resolves the label to a
    row-scope before acting; an unknown or cross-tenant label raises
    :class:`ConnectorNotFoundError` from the shared resolver. Without a
    handler-level ``except`` arm it falls through the dispatcher's
    generic ``except Exception`` and surfaces as a bare
    ``-32603 "internal error: ConnectorNotFoundError"`` — the wrong
    JSON-RPC class (``-32603`` signals a server-side bug, not a
    well-formed request against a nonexistent name) *and* a leak of the
    Python exception class name into the stable wire contract (#2481).

    "Not found" is a caller-input problem, so it maps onto the only
    structured handler-error channel MCP offers — ``-32602`` /
    :class:`McpInvalidParamsError` — carrying the domain string
    ``connector_not_found``. That matches the family-wide
    ``-32602 <thing>_not_found`` convention the sibling tools already
    follow (``agent_not_found``, ``approval_request_not_found``,
    ``ingest_job_not_found``): a stable domain code, never the Python
    class name. Existence is deliberately not leaked beyond the code, so
    no ``data`` envelope is attached — a cross-tenant label and an
    entirely absent one return the identical error, mirroring the REST
    404 which renders the same three failure modes indistinguishably.

    Shared here (rather than inline in ``connector_admin``) so all seven
    handlers — and the ``edit_op`` / ``edit_group`` not-found paths
    #2488 builds on — map through one grep-friendly home.
    """
    raise McpInvalidParamsError("connector_not_found") from exc


def raise_invalid_params_for_builtin_write_forbidden(
    exc: BuiltinConnectorWriteForbiddenError,
) -> NoReturn:
    """Map :class:`BuiltinConnectorWriteForbiddenError` onto -32602.

    The mutating curation tools (``meho_connector_enable`` /
    ``disable`` / ``edit_group`` / ``edit_op`` / ``delete``) resolve
    ``connector_id`` to a row-scope before acting; when that scope is a
    built-in (``tenant_id IS NULL``) row and the caller is a
    ``tenant_admin`` without ``platform_admin``, the service refuses with
    this exception. The REST siblings render it as a structured ``403``
    (:attr:`BuiltinConnectorWriteForbiddenError.detail`); without a
    handler-level ``except`` arm the MCP path falls through the
    dispatcher's generic ``except Exception`` and surfaces as a bare
    ``-32603 "internal error: BuiltinConnectorWriteForbiddenError"`` — the
    wrong JSON-RPC class and a Python-class-name leak into the stable
    wire contract, the same genus #2481 / #2488 closed for the not-found
    and edit-value arms.

    A permission refusal is a caller-context problem, so it maps onto
    MCP's only structured handler-error channel — ``-32602`` /
    :class:`McpInvalidParamsError` — carrying the same structured
    ``builtin_connector_write_forbidden`` ``data`` envelope the REST 403
    ships (one builder, shared with the route), the identical mechanism
    :func:`~meho_backplane.mcp.tools.doc_collections_update` uses for the
    global doc-collection seat (#3616). The message names the platform
    requirement so an agent can escalate rather than retry blindly.
    It raises :class:`McpPermissionDeniedError` so the refusal keeps its
    decision row once the wrapper rows are retired (#3757).
    """
    raise McpPermissionDeniedError(str(exc), data=exc.detail) from exc


def raise_invalid_params_for_switch_on(exc: SwitchOnNeedsPersonError, tool: str) -> NoReturn:
    """Map a refused switch-on onto ``-32602`` ``switch_on_needs_person``.

    An MCP call always comes with a token, so it never comes from a person
    in the web console: a switch-on from ``meho_connector_edit_op`` or
    ``meho_connector_enable`` is refused, with the same code and text as the
    REST routes give.
    """
    raise McpInvalidParamsError(f"{tool}: {exc}", data={"error_code": exc.code}) from exc
