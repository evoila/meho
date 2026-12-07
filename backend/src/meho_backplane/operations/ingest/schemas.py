# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""In-memory shapes produced by :func:`parse_openapi`.

The parser is pure (no DB writes, no LLM calls). It returns a list of
:class:`EndpointDescriptorProto` values that T2 (#403) consumes via
``register_ingested_operations()`` to upsert
:class:`meho_backplane.db.models.EndpointDescriptor` rows.

Decouples parsing from persistence so the parser stays trivially
testable without an event loop, a DB session, or a tenant context.
"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

__all__ = [
    "EndpointDescriptorProto",
    "SafetyLevel",
]

SafetyLevel = Literal["safe", "caution", "dangerous", "destructive"]


class EndpointDescriptorProto(BaseModel):
    """Intermediate representation between an OpenAPI operation and the ORM row.

    Each field maps 1:1 to a column on
    :class:`meho_backplane.db.models.EndpointDescriptor`. Fields the
    parser cannot populate (``tenant_id``, ``embedding``, ``group_id``,
    ``source_kind``, ``handler_ref``, ``custom_*``) are owned by T2
    (registration) / T3 (LLM grouping) / T4 (operator review). The parser
    leaves ``llm_instructions`` as ``None``; only a connector-owned spec
    correction (:mod:`.spec_corrections`) sets it.

    ``parameter_schema`` is a JSON Schema 2020-12 object with one
    property per OpenAPI parameter. Each property carries an
    ``x-meho-param-loc`` extension keyword (``"path"`` / ``"query"`` /
    ``"header"`` / ``"body"``) so the dispatcher (G0.6-T5 #396) can
    split params back into the correct HTTP slot at call time. The
    flat shape gives the dispatcher one JSON Schema to validate
    against; the extension preserves the per-param routing information
    OpenAPI's nested ``parameters[]`` array would otherwise lose.

    The model is ``frozen=True`` so parser output cannot be mutated
    between parse and persist (defence against in-place edits that
    would silently divert from the upstream spec). Field reassignment
    raises ``ValidationError``; container fields (``tags``,
    ``parameter_schema``, ``response_schema``) remain mutable at the
    container level by Pydantic v2 default — callers treat them as
    read-only.
    """

    model_config = ConfigDict(frozen=True)

    op_id: str
    """Connector-side natural key — ``f"{method.upper()}:{path}"`` for
    ingested OpenAPI rows (e.g. ``"GET:/repos/{owner}/{repo}/issues"``)."""

    method: str
    """Upper-cased HTTP verb (``"GET"`` / ``"POST"`` / ``"PUT"`` /
    ``"PATCH"`` / ``"DELETE"`` / ``"HEAD"`` / ``"OPTIONS"``)."""

    path: str
    """URL path template with ``{var}`` placeholders. Verbatim from the
    spec's ``paths`` key, except that a relative OpenAPI server base
    (``servers:[{url:"/api/v2"}]``) is folded onto the front at ingest
    (``/version`` -> ``/api/v2/version``, #1796) so the dispatcher's
    ``host:port + path`` join honours the Server Object."""

    summary: str | None = None
    description: str | None = None

    tags: list[str] = Field(default_factory=list)
    """Raw OpenAPI ``tags[]`` array plus the synthetic
    ``"spec:<source>"`` tag injected by the parser when
    ``spec_source`` is passed. T3's LLM grouping pass uses these as a
    starting hint but is free to override."""

    parameter_schema: dict[str, object] = Field(default_factory=dict)
    """Flattened JSON Schema 2020-12 object with
    ``x-meho-param-loc`` per property. Empty dict when the operation
    takes no params."""

    response_schema: dict[str, object] | None = None
    """JSON Schema for the operation's success response
    (``2xx``-status ``application/json`` content). ``None`` when the
    spec declares no success-response schema."""

    safety_level: SafetyLevel = "safe"
    """Heuristic from the HTTP verb plus narrow destructive-action hints.

    ``GET`` / ``HEAD`` / ``OPTIONS`` → ``safe``; ``POST`` / ``PUT`` /
    ``PATCH`` → ``caution``; ``DELETE`` → ``dangerous`` with approval
    required. A VIM-style action named ``Destroy``, ``Delete``, ``Remove``,
    or ``Unregister`` raises its tier to ``dangerous`` and requires approval
    even though it is a ``POST``. Operator review can still choose the most-restrictive
    ``destructive`` tier (#3183); the parser never assigns it itself."""

    requires_approval: bool = False
    """False for ordinary parsed operations; a ``DELETE`` (#3827) and the
    semantic destructive-action hints set it to ``True``. Operators can
    also flip it during review (T4) for ops that should pause the
    dispatcher for out-of-band approval."""

    deletes_at_import: bool | None = None
    """The import's own decision that the operation deletes: true when the
    verb is ``DELETE`` or a delete name is in the ``operationId`` or the path
    (the same rule that turns approval on). ``None`` unless the import sets
    it; the import sets it for every operation it parses. Registration
    stores it on the row; the attribute suggestion reads it."""

    op_class: str | None = None
    """The class a connector's safety floor gave to this operation, for
    example ``credential_read``. ``None`` from the parser. Only a floor
    sets it, to ``credential_read``, ``credential_write``, ``credential_mint``
    or ``write``; ingest refuses any other value. Registration stores it on
    the row."""

    llm_instructions: dict[str, object] | None = None
    """Agent guidance for this operation. ``None`` from the parser. A
    connector-owned spec correction may set it; registration then stores
    it on a new row, or on an existing row that has none yet (an
    operator's own edit is never replaced)."""
