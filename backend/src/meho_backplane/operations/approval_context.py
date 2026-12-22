# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Reviewer-context resolution for a parked :class:`ApprovalRequest` (#3353).

The approval row persists machine-truthful coordinates -- ``op_id`` (a
placeholder path for a subject-agnostic composite-child gate),
``connector_id``, a ``target_id`` GUID, ``principal_sub``, a
``params_hash`` -- but nothing a *human* can read at the moment they are
asked to sign off. This module resolves those coordinates into a single
redacted, human-legible summary and is the **one shared contract** both
operator-facing surfaces render from:

* the console "Review approval request" modal
  (:mod:`meho_backplane.ui.routes.approvals`), and
* the CLI ``meho approvals show`` (via the additive
  :attr:`ApprovalRequestView.reviewer_context` field on
  ``GET /api/v1/approvals/{id}``).

Both call :func:`resolve_reviewer_context`, so the two can never drift --
a regression test asserts parity between them.

What it resolves
----------------

* **target** -- the registered target's ``name`` + ``product`` /
  ``version`` alongside the bare ``target_id`` GUID (tenant-scoped;
  never leaks a cross-tenant name).
* **subject** -- for a path-variable op (e.g.
  ``DELETE:/api/v2.0/projects/{project_name_or_id}``) the concrete entity
  the write touches, recovered from the *identity* fields the caller
  supplied on the gate params (a ``name`` and/or the value bound to the
  path variable), so the reviewer reads ``team-a (42)`` instead of an
  unresolved ``{project_name_or_id}``. When the params name no subject,
  a ``subject`` string the op's preview builder stored under
  ``proposed_effect.preview`` is used (``k8s.apply`` names its objects
  there, #3877). Fail-open to ``None`` (the surface keeps the
  placeholder).
* **parent composite** -- for a composite *child* park, the op id of the
  composite that fanned it out, walked off the ``request_audit_id`` ->
  ``parent_audit_id`` lineage the #3348 fix now records on the direct
  seam.
* **run context** -- the ``work_ref`` change-ticket the automation stamps
  and the originating ``run_id``.
* **blast radius** -- the preview's blast-radius block when one was
  produced (destructive tier / #3312 preview parity), lifted from
  ``proposed_effect`` so both surfaces render it identically.
* **summary** -- a redacted plain-language "what will happen" sentence
  built from the operation's catalog summary + the resolved subject +
  target. Never carries a raw param / body / secret value.

Secret hygiene (the hard constraint)
------------------------------------

Params stay hidden by design. This resolver reads **identity fields
only** -- the path-variable moids in the op path and a caller-supplied
``name`` -- never the request body, arguments, or env values. A
credential-class op (:func:`~meho_backplane.operations.op_class_of.request_op_class`)
gets **no** subject echo at all. Every candidate identity value is run
through the same connector-boundary redaction engine the response path
uses; anything the engine flags as secret-shaped is dropped rather than
surfaced. See the tests under
``tests/test_approval_context.py`` that assert no secret-shaped value
reaches the summary.

Fail-open metadata, fail-closed composite risk
----------------------------------------------

Display metadata (target name, descriptor summary, subject, blast radius)
degrades to the raw id / ``None`` on a resolution error. Looking up the
parent composite operation and its risk level in force fails closed
(:class:`CompositeRiskLookupError`): a database or policy lookup error is
never returned as ``None``, which is reserved for a successful lookup with
no matching row.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

import sqlalchemy as sa
import structlog

from meho_backplane.db.models import (
    ApprovalRequest,
    AuditLog,
    EndpointDescriptor,
    Target,
)
from meho_backplane.op_classes import CREDENTIAL_OP_CLASSES
from meho_backplane.operations.op_class_of import request_op_class
from meho_backplane.operations.op_policy import (
    SAFETY_RANK,
    OpKey,
    load_overrides,
    policy_in_force,
)
from meho_backplane.redaction import apply_connector_boundary_redaction

if TYPE_CHECKING:
    from collections.abc import Iterable

    from sqlalchemy.ext.asyncio import AsyncSession

__all__ = [
    "CompositeRiskLookupError",
    "ReviewerContext",
    "resolve_composite_context",
    "resolve_reviewer_context",
    "resolve_target_names",
]


class CompositeRiskLookupError(Exception):
    """MEHO could not check the risk level of the composite operation."""


_log = structlog.get_logger(__name__)

#: Sensitivity classes whose subject must never be echoed -- a
#: credential-class op gets no identity echo at all (mirrors the
#: ``_SENSITIVE_CLASSES`` set the preview builder suppresses on).
_CREDENTIAL_CLASSES: Final[frozenset[str]] = CREDENTIAL_OP_CLASSES

#: Non-path-variable param keys that name the *human* subject the caller
#: supplied for a governed write. Deliberately narrow: an identity label,
#: never a body field. Path-variable names (parsed from the op id) are
#: added to the read set per-op on top of these.
_SUBJECT_NAME_KEYS: Final[tuple[str, ...]] = ("name", "vm_name", "display_name")

#: ``{token}`` path variables in an op id, e.g. ``{vm}`` / ``{moId}``.
_PATH_VAR = re.compile(r"\{([^}/]+)\}")


@dataclass(frozen=True)
class ReviewerContext:
    """A parked request resolved into redacted, human-legible substance.

    The single shared contract the console modal and ``meho approvals
    show`` both render (#3353). Every field is optional and fails open to
    ``None`` -- a surface renders the raw id it already had when a field
    is absent. Carries **no** raw param / body / secret value: identity
    fields only.
    """

    #: Resolved target display name, or ``None`` (surface keeps the GUID).
    target_name: str | None
    #: Target product family (e.g. ``vmware``), when the name resolved.
    target_product: str | None
    #: Operator-asserted target version (e.g. ``9.0``), when recorded.
    target_version: str | None
    #: Resolved subject for a path-variable op, e.g. ``web-01 (vm-1042)``.
    #: ``None`` when no identity field was supplied (keep the placeholder).
    subject: str | None
    #: Op id of the composite that fanned out this child park, or ``None``.
    parent_composite_op_id: str | None
    #: External change-ticket ref (``work_ref``), or ``None``.
    work_ref: str | None
    #: Originating run id (stringified), or ``None``.
    run_id: str | None
    #: The preview's blast-radius block, when one was produced.
    blast_radius: dict[str, Any] | None
    #: Redacted plain-language "what will happen" sentence.
    summary: str | None
    #: Risk level in force of that composite, or ``None`` when MEHO has no
    #: row for it. The level of the request is the level of the step only.
    parent_composite_level: str | None = None

    @property
    def is_empty(self) -> bool:
        """True when nothing resolved -- the surface adds no context block."""
        return not any(
            (
                self.target_name,
                self.subject,
                self.parent_composite_op_id,
                self.work_ref,
                self.run_id,
                self.blast_radius,
                self.summary,
            )
        )


async def resolve_composite_context(
    session: AsyncSession,
    request: ApprovalRequest,
) -> tuple[str | None, str | None]:
    """Resolve the parent composite op id and its risk level in force.

    Returns ``(None, None)`` for a top-level request and ``(op_id, None)``
    when MEHO has no matching descriptor row for that composite in this
    tenant. Raises :class:`CompositeRiskLookupError` on any database or
    policy lookup error so a failure is never treated as ``None``.
    """
    try:
        parent_op = await _resolve_parent_composite_op(session, request)
        parent_level = await _resolve_op_level(session, request.tenant_id, parent_op)
    except Exception as exc:
        _log.warning(
            "composite_risk_lookup_failed",
            request_id=str(request.id),
            op_id=request.op_id,
            exc_info=True,
        )
        raise CompositeRiskLookupError(
            "MEHO could not check the risk level of this operation just now. Try again in a moment."
        ) from exc
    return parent_op, parent_level


async def resolve_reviewer_context(
    session: AsyncSession,
    request: ApprovalRequest,
) -> ReviewerContext:
    """Resolve *request* into a redacted :class:`ReviewerContext`.

    Tenant-scoped off ``request.tenant_id``. Display metadata fails open to
    ``None``, while the composite risk lookup fails closed by raising
    :class:`CompositeRiskLookupError` on lookup errors (reserving ``None``
    for a successful lookup with no matching row). Reads identity fields
    only -- never the hidden ``params`` body -- so no secret-shaped value
    can reach the reviewer (see module docstring).
    """
    parent_op, parent_level = await resolve_composite_context(session, request)
    try:
        target_name, target_product, target_version = await _resolve_target(session, request)
        op_summary = await _resolve_op_summary(session, request)
        subject = _resolve_subject(request) or _preview_subject(request)
        blast = _resolve_blast_radius(request)
        summary = _build_summary(
            op_summary=op_summary,
            op_id=request.op_id,
            subject=subject,
            target_name=target_name,
            target_product=target_product,
            target_version=target_version,
        )
        return ReviewerContext(
            target_name=target_name,
            target_product=target_product,
            target_version=target_version,
            subject=subject,
            parent_composite_op_id=parent_op,
            work_ref=request.work_ref,
            run_id=str(request.run_id) if request.run_id is not None else None,
            blast_radius=blast,
            summary=summary,
            parent_composite_level=parent_level,
        )
    except Exception:  # pragma: no cover - defensive; display metadata stays fail-open
        _log.warning(
            "reviewer_context_resolution_failed",
            request_id=str(request.id),
            op_id=request.op_id,
            exc_info=True,
        )
        return ReviewerContext(
            target_name=None,
            target_product=None,
            target_version=None,
            subject=None,
            parent_composite_op_id=parent_op,
            work_ref=request.work_ref,
            run_id=str(request.run_id) if request.run_id is not None else None,
            blast_radius=None,
            summary=None,
            parent_composite_level=parent_level,
        )


async def resolve_target_names(
    session: AsyncSession, *, tenant_id: uuid.UUID, requests: Iterable[ApprovalRequest]
) -> dict[uuid.UUID, str]:
    """Resolve the ``target_id`` of each request to the target's name (#5026).

    One query for a page of rows, tenant-scoped like :func:`_resolve_target`:
    a target of another tenant is left out, so its name is never shown. A
    request with no target, or a target id that does not resolve, has no
    entry; the list view then shows the bare id. Fails open to an empty map.
    """
    target_ids = {request.target_id for request in requests if request.target_id is not None}
    if not target_ids:
        return {}
    try:
        rows = await session.execute(
            sa.select(Target.id, Target.name).where(
                Target.id.in_(target_ids), Target.tenant_id == tenant_id
            )
        )
    except Exception:
        _log.warning("approval_target_names_failed", tenant_id=str(tenant_id), exc_info=True)
        return {}
    return {row.id: row.name for row in rows}


async def _resolve_target(
    session: AsyncSession, request: ApprovalRequest
) -> tuple[str | None, str | None, str | None]:
    """Resolve ``target_id`` -> ``(name, product, version)``, tenant-scoped.

    A ``target_id`` that belongs to another tenant resolves to all-``None``
    rather than leaking the other tenant's name (the row keeps no FK on the
    column). No target on the row -> all ``None``.
    """
    if request.target_id is None or request.tenant_id is None:
        return None, None, None
    row = (
        await session.execute(
            sa.select(Target.name, Target.product, Target.version).where(
                Target.id == request.target_id,
                Target.tenant_id == request.tenant_id,
            )
        )
    ).first()
    if row is None:
        return None, None, None
    return row.name, row.product, row.version


async def _resolve_op_summary(session: AsyncSession, request: ApprovalRequest) -> str | None:
    """Resolve the op's human summary from a matching descriptor, or ``None``.

    Matches an ``endpoint_descriptor`` by ``op_id`` (tenant-scoped or
    global), preferring a row that carries prose. A composite-child gate's
    placeholder op id has no persisted descriptor and degrades to ``None``
    (the summary then falls back to the raw op id).
    """
    stmt = (
        sa.select(EndpointDescriptor.summary, EndpointDescriptor.custom_description)
        .where(EndpointDescriptor.op_id == request.op_id)
        .where(
            sa.or_(
                EndpointDescriptor.tenant_id == request.tenant_id,
                EndpointDescriptor.tenant_id.is_(None),
            )
        )
        .order_by(
            EndpointDescriptor.custom_description.is_(None),
            EndpointDescriptor.summary.is_(None),
        )
        .limit(1)
    )
    match = (await session.execute(stmt)).first()
    if match is None:
        return None
    summary: str | None = match.custom_description or match.summary
    return summary


def _resolve_subject(request: ApprovalRequest) -> str | None:
    """Resolve the concrete subject of a path-variable op from identity params.

    Recovers the entity the write touches from the *identity* fields the
    caller supplied -- a human ``name`` and/or the moid bound to a path
    variable in the op id -- so a reviewer reads ``web-01 (vm-1042)``
    rather than an unresolved ``{vm}``. Reads **only** those allowlisted
    identity keys, never the request body, and returns ``None`` for a
    credential-class op or when no identity field was supplied (the surface
    then keeps the placeholder). Every candidate value is run through the
    connector-boundary redaction engine; a secret-shaped value is dropped.
    """
    params = request.params if isinstance(request.params, dict) else {}
    if not params:
        return None
    # A credential-class op gets no identity echo at all -- the whole point
    # of the credential suppression is that nothing rides the durable row.
    if request_op_class(request.op_id, request.proposed_effect) in _CREDENTIAL_CLASSES:
        return None

    path_vars = tuple(_PATH_VAR.findall(request.op_id))
    tenant = str(request.tenant_id) if request.tenant_id is not None else None

    # The human name the caller supplied (an identity label), then the moid
    # bound to the op's own path variable(s). Read keys in a fixed order so
    # the label is deterministic; a path-var key duplicated in the name set
    # is read once.
    name_value = _first_identity_value(
        params, _SUBJECT_NAME_KEYS, op_id=request.op_id, tenant=tenant
    )
    moid_value = _first_identity_value(params, path_vars, op_id=request.op_id, tenant=tenant)

    if name_value and moid_value and name_value != moid_value:
        return f"{name_value} ({moid_value})"
    return name_value or moid_value or None


def _preview_subject(request: ApprovalRequest) -> str | None:
    """The subject a preview builder named, when the params name none.

    Some ops carry their subject inside a body, not in an identity field.
    ``k8s.apply`` is one: the objects are inside the manifest. Its preview
    builder names them under ``proposed_effect.preview.subject``
    (e.g. ``Deployment/prod/web``, #3877). The same rules apply as for
    params: no subject for a credential-class op, and a value the
    redaction engine flags is dropped.
    """
    if request_op_class(request.op_id, request.proposed_effect) in _CREDENTIAL_CLASSES:
        return None
    effect = request.proposed_effect if isinstance(request.proposed_effect, dict) else {}
    preview = effect.get("preview")
    value = preview.get("subject") if isinstance(preview, dict) else None
    if not isinstance(value, str) or not value.strip():
        return None
    tenant = str(request.tenant_id) if request.tenant_id is not None else None
    if _looks_secret(value, op_id=request.op_id, tenant=tenant):
        return None
    return value.strip()


def _first_identity_value(
    params: dict[str, Any],
    keys: tuple[str, ...],
    *,
    op_id: str,
    tenant: str | None,
) -> str | None:
    """Return the first redaction-clean scalar identity value among *keys*.

    Skips non-scalar values (an identity field is a name / id, never a
    nested body) and any value the connector-boundary redaction engine
    flags as secret-shaped (defence-in-depth over the allowlist).
    """
    for key in keys:
        if key not in params:
            continue
        value = params[key]
        if not isinstance(value, (str, int)) or isinstance(value, bool):
            continue
        text = str(value).strip()
        if not text:
            continue
        if _looks_secret(text, op_id=op_id, tenant=tenant):
            continue
        return text
    return None


def _looks_secret(value: str, *, op_id: str, tenant: str | None) -> bool:
    """True when the connector-boundary redaction engine flags *value*.

    The same engine the response path and the generic params-echo run.
    A non-empty manifest means the engine recognised a secret shape (a
    JWT, a bearer token, a labelled ``key=value`` secret) in the value,
    so it must not reach the reviewer summary.
    """
    try:
        result = apply_connector_boundary_redaction(
            value, connector_id=None, tenant=tenant, op=op_id
        )
    except Exception:  # pragma: no cover - defensive; treat an engine fault as unsafe
        return True
    return len(result.manifest) > 0


async def _resolve_parent_composite_op(
    session: AsyncSession, request: ApprovalRequest
) -> str | None:
    """Resolve the parent composite's op id for a child park, or ``None``.

    Walks the ``request_audit_id`` -> ``parent_audit_id`` lineage the
    #3348 direct-seam fix records: a composite child's ``approval.request``
    audit row carries the composite dispatch's ``audit_id`` as its parent.
    A top-level (non-composite) park has no parent audit row and resolves
    to ``None``. Tenant-scoped; a cross-tenant / missing parent degrades to
    ``None``.
    """
    if request.request_audit_id is None or request.tenant_id is None:
        return None
    child = (
        await session.execute(
            sa.select(AuditLog.parent_audit_id).where(
                AuditLog.id == request.request_audit_id,
                AuditLog.tenant_id == request.tenant_id,
            )
        )
    ).first()
    if child is None or child.parent_audit_id is None:
        return None
    parent = await session.get(AuditLog, child.parent_audit_id)
    if parent is None or parent.tenant_id != request.tenant_id:
        return None
    return _audit_op_id(parent)


async def _resolve_op_level(
    session: AsyncSession, tenant_id: uuid.UUID | None, op_id: str | None
) -> str | None:
    """The risk level in force of *op_id* for *tenant_id*, or ``None`` with no row for it.

    Reads the rows of the tenant and the install-wide ones, never those of
    another tenant, with the policy overrides on top. With more than one
    row (more versions of a connector) the highest level counts.
    """
    if op_id is None or tenant_id is None:
        return None
    rows = (
        await session.scalars(
            sa.select(EndpointDescriptor).where(
                EndpointDescriptor.op_id == op_id,
                sa.or_(
                    EndpointDescriptor.tenant_id == tenant_id,
                    EndpointDescriptor.tenant_id.is_(None),
                ),
            )
        )
    ).all()
    overrides = await load_overrides(session, tenant_id=tenant_id, keys=map(OpKey.of, rows))
    levels = [policy_in_force(row, overrides.get(OpKey.of(row), [])).safety_level for row in rows]
    return max(levels, key=lambda level: SAFETY_RANK.get(level, 0), default=None)


def _audit_op_id(row: AuditLog) -> str:
    """Recover an audit row's op id (payload ``op_id`` else the HTTP form).

    Mirrors the shared ``resolve_op_id`` shape locally (the same fallback
    the audit middleware / broadcast publisher use) to avoid a cross-layer
    import.
    """
    payload = row.payload if isinstance(row.payload, dict) else {}
    op_id = payload.get("op_id")
    if isinstance(op_id, str) and op_id:
        return op_id
    return f"http.{row.method.lower()}:{row.path}"


def _resolve_blast_radius(request: ApprovalRequest) -> dict[str, Any] | None:
    """Lift the preview's blast-radius block off ``proposed_effect``.

    The dispatcher promotes a destructive op's blast-radius block to the
    top level of the envelope (#3197); #3312 extended preview coverage to
    approval-requiring typed ops. Surface it in the shared context so both
    the console and the CLI render the same block. ``None`` when no preview
    produced one (e.g. a composite-child gate whose envelope is the bare
    op-identity default).
    """
    effect = request.proposed_effect if isinstance(request.proposed_effect, dict) else {}
    blast = effect.get("blast_radius")
    return blast if isinstance(blast, dict) and blast else None


def _build_summary(
    *,
    op_summary: str | None,
    op_id: str,
    subject: str | None,
    target_name: str | None,
    target_product: str | None,
    target_version: str | None,
) -> str | None:
    """Compose the redacted "what will happen" sentence.

    Built from the operation's catalog summary (or the raw op id when no
    descriptor resolved), the resolved subject, and the target name +
    product/version. Carries only resolved identity substance -- never a
    raw param value -- so it is redaction-safe by construction.
    """
    op_label = op_summary or op_id
    parts = [op_label]
    if subject:
        parts.append(f"on {subject}")
    if target_name:
        target_clause = f"target {target_name}"
        if target_product:
            version = f" {target_version}" if target_version else ""
            target_clause += f" ({target_product}{version})"
        parts.append(f"@ {target_clause}")
    if len(parts) == 1 and op_summary is None:
        # Nothing beyond the raw op id resolved -- no legibility to add.
        return None
    return " ".join(parts)
