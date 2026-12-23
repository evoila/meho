# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""What the person who approves a waiting call sees: the approval card.

The preview of the change, the risk levels, and the refusals that need the
preview: a destructive call with no matching preview hash, and a write that
the target already says it will deny.
"""

from __future__ import annotations

import uuid
from typing import Any, Final

import structlog

from meho_backplane.auth.operator import Operator
from meho_backplane.connectors import OperationResult
from meho_backplane.db.models import EndpointDescriptor
from meho_backplane.operations._dispatch.connector_step import _resolve_connector_instance
from meho_backplane.operations._errors import (
    result_blast_radius_required,
    result_preview_binding_required,
    result_preview_hash_mismatch,
    result_write_capability_denied,
)
from meho_backplane.operations._preview import (
    BLAST_RADIUS_KEY,
    PreviewContext,
    blast_radius_missing_reason,
    build_card_warnings,
    build_permission_preflight,
    build_proposed_effect,
    describe_preview_provenance,
    has_blast_radius_preview,
    preview_failure_reason,
)
from meho_backplane.operations._request_preview import preview_dispatch
from meho_backplane.operations._validate import TOKEN_CALL_WAIT, waits_only_for_token_call
from meho_backplane.operations.op_class_of import descriptor_op_class
from meho_backplane.operations.service_grants import (
    descriptor_credential_card_line,
    descriptor_credential_waits,
)
from meho_backplane.targets.keycloak_realm_warnings import target_managed_realm, target_warnings

_log = structlog.get_logger(__name__)


def _identifier_default_effect(
    *,
    op_id: str,
    connector_id: str,
    target: Any,
) -> dict[str, Any]:
    """Build the identifier-only ``proposed_effect`` default.

    Mirrors the default
    :func:`~meho_backplane.operations.approval_queue.create_pending_request`
    constructs when no preview is supplied, so a permission-preflight-only
    park — and a failed-preview park (#1628) — keeps the op identity on
    the row (``{op_id, connector_id, target_id}``) and merely appends the
    preflight banner / unavailability marker to it.
    """
    effect: dict[str, Any] = {"op_id": op_id, "connector_id": connector_id}
    raw_tid = getattr(target, "id", None) if target is not None else None
    if isinstance(raw_tid, uuid.UUID):
        effect["target_id"] = str(raw_tid)
    return effect


async def _build_proposed_effect(
    *,
    op_id: str,
    connector_id: str,
    descriptor: EndpointDescriptor,
    operator: Operator,
    target: Any,
    params: dict[str, Any],
) -> dict[str, Any] | None:
    """Resolve the connector + run the op's preview builder and permission preflight.

    G11.7 follow-up (#1437) + G0.20-T4 (#1504). Resolves the connector
    instance the same way the execute path does (so a ``k8s.apply``
    preview hits the same target the real apply would), assembles a
    :class:`PreviewContext`, and runs two independent, opt-in hooks:

    * :func:`build_proposed_effect` -- the side-effect-free *preview* of
      what the write would do. Suppressed for credential-class ops (the
      durable row must not echo secret material), so most Vault/k8s
      secret writes get ``None`` here.
    * :func:`build_permission_preflight` -- the park-time *permission
      check* (``vault.kv.put`` etc. probe ``sys/capabilities-self``).
      Returns only capability names -- no secret value -- so it runs even
      for credential-class ops and is merged under the
      ``"permission_preflight"`` key.

    Always returns a dict on the normal path with **one uniform envelope
    schema per connector** (#2681): the op-identity fields (``op_id`` /
    ``connector_id`` / ``target_id``) and ``op_class`` are stamped onto
    whatever base the preview hook produced — a computed
    ``{op_class, preview}``, the generic ``{op_class, params_echo}``, the
    ``preview_unavailable`` fail-soft marker, or the empty base when the op
    declined — so the field-set no longer swings with the per-op preview
    outcome (previously the identifier fields rode only the declines/raises
    paths, e.g. an ``app.delete`` parked against a nonexistent app carried
    them while one against a live app did not). The bespoke ``preview`` XOR
    generic ``params_echo`` content key legitimately still varies and is not
    unified. Onto that base it also stamps the catalog
    ``descriptor.safety_level`` (#1855) so *every* parked op carries its
    severity (``safe`` / ``caution`` / ``dangerous``) — a ``dangerous``
    op and a ``caution`` op are distinguishable on the reviewer-facing
    row even when neither registers a preview builder. The severity is
    read straight off the descriptor, never recomputed.

    When only the preflight fired, its result rides alongside the uniform
    identity fields so the reviewer still sees the denial banner. A
    *failed* preview (the hook's ``preview_unavailable`` marker, #1628)
    keeps the op identity and additionally surfaces that the blast radius
    could not be resolved, instead of a bare identifier default
    indistinguishable from a small action. The ``op_class`` / ``preview`` /
    fail-soft-marker envelope built by :func:`build_proposed_effect` itself
    is unchanged; the identity fields and ``safety_level`` are layered on
    here (``setdefault``, so a value the hook already supplied always wins).

    When connector resolution fails for a blast-radius op, or when hook
    execution raises an unexpected error, returns a fail-soft envelope with
    ``preview_unavailable=True`` and a sanitized ``preview_error`` reason so
    non-destructive parks still proceed while blast-radius refusals surface
    the real cause instead of a generic missing-block message.
    """
    try:
        connector_instance, resolution_error, resolution_msg = await _resolve_connector_instance(
            descriptor, target
        )
        if resolution_error is not None:
            connector_instance = None
        ctx = PreviewContext(
            descriptor=descriptor,
            connector_instance=connector_instance,
            operator=operator,
            target=target,
            params=params,
            connector_id=connector_id,
        )
        preview = await build_proposed_effect(ctx)
        preflight = await build_permission_preflight(ctx)
        # Whatever the preview hook produced becomes the starting base: a
        # computed ``{op_class, preview}``, the generic ``{op_class,
        # params_echo}`` default, a ``{op_class, preview_unavailable,
        # preview_error}`` fail-soft marker, or ``None`` when the op
        # declined / is a suppressed credential-class write. The uniform
        # op-identity + metadata fields are stamped on below.
        base = dict(preview) if preview is not None else {}
        if (
            resolution_error is not None
            and has_blast_radius_preview(op_id)
            and not base.get("preview_error")
            and BLAST_RADIUS_KEY not in base
            and not (isinstance(base.get("preview"), dict) and BLAST_RADIUS_KEY in base["preview"])
        ):
            detail = f"connector resolution failed ({resolution_error})"
            if resolution_msg:
                detail = f"{detail}: {resolution_msg}"
            base["preview_unavailable"] = True
            base["preview_error"] = detail
        if preflight is not None:
            base["permission_preflight"] = preflight
            # #2331: promote a will-be-denied preflight to a named,
            # top-level warning on the envelope so the approval surface can
            # render a "this write may not land" banner without reaching
            # into the ``permission_preflight`` sub-dict. Since #3542 the
            # park seams refuse such a park (``_preflight_denied_refusal``),
            # so the warning only shows on rows parked before that change.
            if preflight.get("will_be_denied") is True:
                base["write_capability_warning"] = "connector_identity_may_lack_write"
        # The realm a Keycloak target works on, so the reviewer sees it
        # in the first lines of the card.
        realm_of_target = target_managed_realm(target)
        if realm_of_target is not None:
            base["target_realm"] = realm_of_target
        # A setting of the target that is allowed but risky, for example a
        # Keycloak target that manages MEHO's own sign-in realm. A write that
        # creates or changes a target gives its own lines, from the target as
        # it will be after the write.
        risky_settings = [*target_warnings(target), *await build_card_warnings(ctx)]
        if risky_settings:
            base["target_warnings"] = risky_settings
        # Stamp the reviewer-facing preview provenance onto every parked
        # op's envelope (#2332). ``preview_populated`` lets a caller
        # programmatically refuse to auto-approve an op-identity-only
        # (blind) request; ``preview_reason`` names WHY a sparse preview is
        # sparse — a deliberately-redacted credential write vs a connector
        # that never populated one — so the approval surface can style the
        # blind case as elevated-risk. Read from the value
        # :func:`build_proposed_effect` produced (``preview``), BEFORE the
        # identifier fields are merged below, so an identifier-only
        # (declined) envelope is classified not-populated rather than
        # mislabelled by the merged ``op_id``.
        preview_populated, preview_reason = describe_preview_provenance(
            preview, op_id=op_id, stored_op_class=descriptor_op_class(descriptor)
        )
        base["preview_populated"] = preview_populated
        if preview_reason is not None:
            base["preview_reason"] = preview_reason
        # Uniform op-identity + metadata envelope (#2681). The identifier
        # fields (``op_id`` / ``connector_id`` / ``target_id``) and
        # ``op_class`` are stamped onto EVERY parked envelope — builder
        # success, generic params-echo, decline-to-identifier, or fail-soft
        # marker — so a consumer reads one schema per connector regardless of
        # the per-op preview outcome (runtime state, e.g. whether a delete's
        # target app exists, no longer swings the field-set). Before this,
        # the identifier fields leaked onto only the declines/raises paths.
        # ``setdefault`` never overrides a value the preview hook already
        # supplied (its own ``op_class``, or an identifier a builder chose to
        # echo). The bespoke/generic content key (``preview`` XOR
        # ``params_echo``) legitimately still varies and is NOT unified.
        for _key, _value in _identifier_default_effect(
            op_id=op_id, connector_id=connector_id, target=target
        ).items():
            base.setdefault(_key, _value)
        base.setdefault("op_class", descriptor_op_class(descriptor))
        # Promote the catalog severity onto every parked op's envelope
        # (#1855). ``safety_level`` is op-identity metadata read straight
        # off the descriptor -- not recomputed -- so a parked ``dangerous``
        # op (e.g. ``keycloak.realm.create``) and a ``caution`` op (e.g.
        # ``k8s.namespace.create``) produce severity-distinguishable
        # approval rows even when neither registers a preview builder.
        # Stamped here (rather than in the per-op preview hook) so it
        # rides the identifier-only default too, keeping the
        # ``op_class`` / ``preview`` / fail-soft-marker envelope built by
        # :func:`build_proposed_effect` itself unchanged.
        base["safety_level"] = descriptor.safety_level
        # #3980: a person's ``caution`` call that waits only because it came
        # with a token says so on the request. The same person may then
        # approve it with a click in the web interface. Not in the re-run of
        # an approved call: *operator* then runs the re-run, and the request
        # belongs to the caller who started the run.
        from meho_backplane.operations.approval_queue import resume_requester_var

        if resume_requester_var.get() is None and waits_only_for_token_call(operator, descriptor):
            base["waits_because"] = TOKEN_CALL_WAIT
        # The approval card says in one line why a credential call waits.
        if descriptor_credential_waits(descriptor):
            base["credential_wait"] = descriptor_credential_card_line(descriptor)
        # #3197: promote a destructive op's blast-radius block (object
        # identity, enumerated child objects, irreversibility class) from the
        # builder's ``preview`` sub-dict to the top level of the envelope, so
        # the mandatory-block gate in :func:`_handle_needs_approval` and the
        # console modal read it without reaching into ``preview``. Mirrors the
        # top-level stamping of ``safety_level`` / ``op_class`` above;
        # ``setdefault`` never overrides a block a builder chose to place at
        # the top level itself. A non-destructive op simply never populates it.
        preview_body = base.get("preview")
        if isinstance(preview_body, dict) and preview_body.get(BLAST_RADIUS_KEY) is not None:
            base.setdefault(BLAST_RADIUS_KEY, preview_body[BLAST_RADIUS_KEY])
        return base
    except Exception as exc:
        import structlog as _structlog

        reason = preview_failure_reason(exc)
        _structlog.get_logger(__name__).warning(
            "proposed_effect_resolution_failed",
            op_id=op_id,
            operator_sub=operator.sub,
            preview_error=reason,
            exc_info=True,
        )
        if not has_blast_radius_preview(op_id):
            return None
        failed = _preview_failed_effect(
            op_id=op_id,
            connector_id=connector_id,
            descriptor=descriptor,
            target=target,
        )
        failed["preview_unavailable"] = True
        failed["preview_error"] = reason
        return failed


def _preview_failed_effect(
    *,
    op_id: str,
    connector_id: str,
    descriptor: EndpointDescriptor,
    target: Any,
) -> dict[str, Any]:
    """The ``proposed_effect`` of a request whose preview build raised.

    Keeps the op identity and the risk level and class from the catalog,
    so the approval rules read the operation's real level. The
    ``preview_failed`` key lets the approval card say that MEHO could not
    build the preview.
    """
    effect = _identifier_default_effect(op_id=op_id, connector_id=connector_id, target=target)
    effect["op_class"] = descriptor_op_class(descriptor)
    effect["safety_level"] = descriptor.safety_level
    effect["preview_populated"] = False
    effect["preview_failed"] = True
    return effect


async def _build_park_effect(
    *,
    op_id: str,
    connector_id: str,
    descriptor: EndpointDescriptor,
    operator: Operator,
    target: Any,
    params: dict[str, Any],
) -> dict[str, Any]:
    """The ``proposed_effect`` a parked request stores; never ``None``.

    :func:`_build_proposed_effect`, or :func:`_preview_failed_effect` when
    that build raised.
    """
    effect = await _build_proposed_effect(
        op_id=op_id,
        connector_id=connector_id,
        descriptor=descriptor,
        operator=operator,
        target=target,
        params=params,
    )
    if effect is not None:
        _log_unmarked_blast_radius(op_id, effect)
        return effect
    return _preview_failed_effect(
        op_id=op_id, connector_id=connector_id, descriptor=descriptor, target=target
    )


#: The key of the approval card that holds the level of the operation's own row.
REGISTERED_LEVEL_KEY: Final[str] = "registered_level"


_LEVEL_ORDER: Final[tuple[str, ...]] = ("safe", "caution", "dangerous", "destructive")


def stamp_card_levels(effect: dict[str, Any], registered: str, level_in_force: str | None) -> None:
    """Put the two levels on the approval card *effect*.

    ``safety_level`` is the level in force of the call (*level_in_force*,
    from the policy gate): the approve rules read it. It is never below
    *registered*. ``registered_level`` is *registered*, the level of the
    operation's own row with the stored raises of an edit: the preview
    binding checks at park time and at approve time read it, and so does
    the check that an approved call did not get a higher level since.
    """
    effect[REGISTERED_LEVEL_KEY] = registered
    levels = [level for level in (registered, level_in_force) if level in _LEVEL_ORDER]
    effect["safety_level"] = max(levels, key=_LEVEL_ORDER.index) if levels else registered


def _no_preview_text(op_id: str) -> str:
    return (
        f"the operation {op_id!r} has no preview that shows what else is affected, so it "
        "cannot run at the level 'destructive' on this target"
    )


def _log_unmarked_blast_radius(op_id: str, effect: dict[str, Any]) -> None:
    """Log a fault of the registration: the preview gave the block, but its builder has no mark.

    The level code reads the mark (``register_preview_builder(...,
    blast_radius=True)``), never the preview of one call. This line changes
    no answer.
    """
    if effect.get(BLAST_RADIUS_KEY) is not None and not has_blast_radius_preview(op_id):
        _log.warning("preview_blast_radius_without_mark", op_id=op_id)


def needs_preview_first(descriptor: EndpointDescriptor) -> bool:
    """True when a call of *descriptor* needs a preview before it can wait or run."""
    return descriptor.safety_level == "destructive"


async def _destructive_binding_refusal(
    *,
    op_id: str,
    connector_id: str,
    operator: Operator,
    target: Any,
    params: dict[str, Any],
    preview_hash: str | None,
    proposed_effect: dict[str, Any] | None,
    duration_ms: float,
) -> OperationResult | None:
    """Fail-closed gate for a ``destructive``-tier park (#3197, decision reqs 2 + 3).

    Enforced only when the parking op is ``safety_level='destructive'``.
    Returns a ``denied`` :class:`OperationResult` when the park must be
    refused, or ``None`` when it may proceed:

    * **Requirement 2 — preview-result-hash binding.** The caller must
      present a ``preview_hash`` (from a prior ``preview_operation`` of the
      identical ``(connector_id, op_id, target, params)``). The dispatcher
      recomputes the authoritative hash by resolving the same preview
      server-side and comparing: a missing hash, an op with no resolvable
      preview, or a mismatch (params swapped between preview and call) all
      refuse. This makes the binding tamper-evident rather than a
      best-effort echo.
    * **Requirement 3 — mandatory blast-radius statement.** The
      ``proposed_effect`` must carry a well-formed blast-radius block
      (:func:`~meho_backplane.operations._preview.blast_radius_missing_reason`);
      a destructive op cannot park with only the identifier-only default.

    Fail-closed throughout: the op is neither executed nor parked when any
    check fails.
    """
    # Requirement 2: the preview-result-hash binding.
    if not preview_hash:
        if not has_blast_radius_preview(op_id):
            return result_preview_binding_required(op_id, _no_preview_text(op_id), duration_ms)
        return result_preview_binding_required(
            op_id,
            "safety_level=destructive requires a preview_hash from a prior "
            "preview_operation of the identical (connector_id, op_id, target, "
            "params) — none was presented",
            duration_ms,
        )
    authoritative = await preview_dispatch(
        operator=operator,
        connector_id=connector_id,
        op_id=op_id,
        target=target,
        params=params,
    )
    if authoritative.get("status") != "ok":
        return result_preview_binding_required(
            op_id,
            "safety_level=destructive requires a resolvable preview to bind, "
            f"but preview_operation returned status={authoritative.get('status')!r} "
            "for this (connector_id, op_id, target, params)",
            duration_ms,
        )
    if authoritative.get("preview_hash") != preview_hash:
        return result_preview_hash_mismatch(op_id, duration_ms)

    # Requirement 3: the mandatory blast-radius statement.
    reason = blast_radius_missing_reason(proposed_effect)
    if reason is not None:
        if not has_blast_radius_preview(op_id):
            reason = _no_preview_text(op_id)
        return result_blast_radius_required(op_id, reason, duration_ms)
    return None


def _preflight_denied_refusal(
    *, op_id: str, proposed_effect: dict[str, Any] | None, duration_ms: float
) -> OperationResult | None:
    """Refuse a park whose permission preflight says the write will be denied (#3542).

    Returns a ``denied`` / ``write_capability_denied`` result when
    ``proposed_effect["permission_preflight"]["will_be_denied"]`` is
    ``True``, else ``None``. A person must not spend an approval on a write
    the identity cannot perform; the caller fixes the grant and retries.
    A missing preflight (none registered, or a fail-soft probe fault) never
    refuses.
    """
    preflight = (proposed_effect or {}).get("permission_preflight")
    if not isinstance(preflight, dict) or preflight.get("will_be_denied") is not True:
        return None
    return result_write_capability_denied(op_id, preflight, duration_ms)
