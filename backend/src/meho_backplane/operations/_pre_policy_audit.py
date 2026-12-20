# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Record calls refused before the policy gate in ``audit_log``.

Every call refused before the policy step (bad parameters, unknown operation
or connector, missing or unknown target, an audit row that cannot be stored,
a login blocked by an admin, or a fault while storing an approval request)
writes ONE synchronous ``policy_decision`` audit row with
``result_status="denied"`` before the refusal returns.

Safety rules enforced here:
- Parameter values are NEVER written to the row (only the refusal code and
  bounded caller-supplied identifier text when no descriptor or target matched).
- Untrusted caller text (unknown ``op_id``, ``connector_id``, or target name)
  is stripped of control characters, bounded to :data:`MAX_REFUSAL_TEXT_LENGTH`
  characters, and stored as text values — never as dictionary keys.
- When the row commits, :func:`~meho_backplane.audit_cutover.note_request_record`
  marks the request scope so REST/MCP wrapper writers do not emit a duplicate
  ``legacy_request`` row while ``AUDIT_WRAPPER_ROWS_RETIRED`` is off.
- Flood protection: for top-level unapproved calls, when a per-principal
  dispatch rate limit is configured (``DISPATCH_RATE_LIMIT_PER_MINUTE`` or
  per-tenant override), each refusal counts against that per-minute bucket;
  once over the limit, extra flood rows are skipped while the refusal itself
  still fails closed.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Mapping
from typing import Any, Final

import structlog

from meho_backplane.auth.operator import Operator
from meho_backplane.connectors import OperationResult
from meho_backplane.db.models import AuditEventClass, EndpointDescriptor, PermissionVerdict
from meho_backplane.operations._audit import (
    policy_decision_var,
    policy_rule_var,
    with_audit_receipt,
    write_audit_row,
)
from meho_backplane.operations._lookup import parse_connector_id
from meho_backplane.operations.audit_row_precheck import audit_row_problem
from meho_backplane.operations.composite import (
    COMPOSITE_DEPTH_TOP_LEVEL,
    composite_depth_var,
)
from meho_backplane.operations.dispatch_limits import (
    check_dispatch_rate_limit,
    resolve_dispatch_rate_limit,
)
from meho_backplane.policy.stamp import RuleStamp
from meho_backplane.settings import get_settings

__all__ = [
    "MAX_REFUSAL_TEXT_LENGTH",
    "audit_pre_policy_refusal",
]

_log = structlog.get_logger(__name__)

#: Maximum length of caller-supplied text stored on a pre-policy refusal row.
MAX_REFUSAL_TEXT_LENGTH: Final[int] = 160
#: Maximum length of the refusal code stored under ``payload["error"]["error_code"]``.
_MAX_CODE_LENGTH: Final[int] = 80
#: Control characters stripped from untrusted caller text before storing.
_CONTROL_RE: Final[re.Pattern[str]] = re.compile(r"[\x00-\x1f\x7f]")


def _bound_text(value: Any, limit: int = MAX_REFUSAL_TEXT_LENGTH) -> str:
    """Convert caller text to a bounded, control-char-free string."""
    if not isinstance(value, str):
        return ""
    cleaned = _CONTROL_RE.sub("", value).strip()
    return cleaned[:limit]


def _extract_requested_target_name(target_raw: Any) -> str:
    """Return a bounded target name sent by the caller, never host/FQDN or arbitrary params."""
    if isinstance(target_raw, str):
        return _bound_text(target_raw)
    if isinstance(target_raw, dict):
        name = target_raw.get("name")
        if isinstance(name, str):
            return _bound_text(name)
    return ""


def _safe_params_hash(params_hash: str) -> str:
    """Return *params_hash* only when it is a safe bounded string."""
    if not isinstance(params_hash, str):
        return ""
    if len(params_hash) > 128 or _CONTROL_RE.search(params_hash):
        return ""
    return params_hash


def _stand_in_descriptor(*, connector_id: Any, op_id: Any) -> EndpointDescriptor:
    """Build an in-memory descriptor for a refusal that has no usable DB descriptor.

    Never added to a SQLAlchemy session. Carries bounded text only so even an
    oversize or invalid caller-supplied ``op_id`` / ``connector_id`` produces a
    storable audit row.
    """
    bounded_conn = _bound_text(connector_id)
    bounded_op = _bound_text(op_id) or "unknown"
    product, version, impl_id = parse_connector_id(bounded_conn)
    return EndpointDescriptor(
        product=_bound_text(product, 64) or "unknown",
        version=_bound_text(version, 32),
        impl_id=_bound_text(impl_id, 64),
        op_id=bounded_op,
        source_kind="typed",
        parameter_schema={},
    )


def _build_refusal_extras(
    result: OperationResult,
    *,
    connector_id: Any,
    op_id: Any,
    descriptor: EndpointDescriptor | None,
    target: Any,
    target_raw: Any,
    refusal_code: str | None = None,
) -> dict[str, Any]:
    """Build parameter-free refusal extras safe to commit to ``audit_log.payload``."""
    raw_code = refusal_code or (
        result.extras.get("error_code")
        or result.extras.get("code")
        or result.extras.get("reason_code")
        if isinstance(result.extras, Mapping)
        else None
    )
    code = _bound_text(raw_code, _MAX_CODE_LENGTH) or _bound_text(result.status, _MAX_CODE_LENGTH)
    extras: dict[str, Any] = {
        "error_code": code or "refused",
        "pre_policy_refusal": True,
    }
    if descriptor is None:
        bounded_op = _bound_text(op_id)
        if bounded_op:
            extras["requested_op_id"] = bounded_op
        bounded_conn = _bound_text(connector_id)
        if bounded_conn:
            extras["requested_connector_id"] = bounded_conn
    if target is None:
        requested_target = _extract_requested_target_name(target_raw)
        if requested_target:
            extras["requested_target_name"] = requested_target
    return extras


async def _rate_limited_flood(operator: Operator, *, approved: bool) -> bool:
    """Return True when a top-level caller exceeded the per-minute dispatch limit."""
    if approved or composite_depth_var.get() != COMPOSITE_DEPTH_TOP_LEVEL:
        return False
    try:
        settings = get_settings()
        limit = resolve_dispatch_rate_limit(settings, operator.tenant_id)
        if limit <= 0:
            return False
        retry_after = await check_dispatch_rate_limit(operator.tenant_id, operator.sub, limit)
    except Exception:
        _log.warning(
            "pre_policy_refusal_rate_limit_check_failed",
            operator_sub=operator.sub,
            tenant_id=str(operator.tenant_id),
        )
        # Fail closed on flood control: never allow unrestricted audit writes
        # while the dispatch rate limiter is unavailable.
        return True
    return retry_after is not None


async def audit_pre_policy_refusal(
    result: OperationResult,
    *,
    operator: Operator,
    connector_id: Any,
    op_id: Any,
    target: Any = None,
    target_raw: Any = None,
    descriptor: EndpointDescriptor | None = None,
    params_hash: str = "",
    approved: bool = False,
    refusal_code: str | None = None,
) -> OperationResult:
    """Commit one synchronous ``policy_decision`` audit row for a pre-policy refusal.

    Returns *result* with ``audit_id`` set when the row committed. Never stores
    parameter values and never emits a duplicate REST/MCP wrapper row when
    ``AUDIT_WRAPPER_ROWS_RETIRED`` is off.
    """
    if await _rate_limited_flood(operator, approved=approved):
        from meho_backplane.audit_cutover import suppress_wrapper_write

        suppress_wrapper_write()
        _log.info(
            "pre_policy_refusal_audit_rate_limited",
            operator_sub=operator.sub,
            tenant_id=str(operator.tenant_id),
            error_code=(
                result.extras.get("error_code") if isinstance(result.extras, Mapping) else None
            ),
        )
        return result

    safe_hash = _safe_params_hash(params_hash)
    audit_descriptor = descriptor
    if (
        audit_descriptor is None
        or audit_row_problem(operator=operator, descriptor=audit_descriptor, params_hash=safe_hash)
        is not None
    ):
        audit_descriptor = _stand_in_descriptor(connector_id=connector_id, op_id=op_id)

    error_extras = _build_refusal_extras(
        result,
        connector_id=connector_id,
        op_id=op_id,
        descriptor=descriptor,
        target=target,
        target_raw=target_raw,
        refusal_code=refusal_code,
    )
    audit_id = uuid.uuid4()
    code = str(error_extras["error_code"])
    stamp = RuleStamp(
        source="pre_policy",
        rule_id=code,
        text=f"call refused before policy gate ({code})",
        decided=True,
    )
    decision_token = policy_decision_var.set(PermissionVerdict.DENY.value)
    rule_token = policy_rule_var.set(stamp)
    try:
        await write_audit_row(
            audit_id=audit_id,
            event_class=AuditEventClass.POLICY_DECISION,
            operator=operator,
            descriptor=audit_descriptor,
            target=target,
            params_hash=safe_hash,
            result_status="denied",
            duration_ms=result.duration_ms,
            error_extras=error_extras,
        )
    except Exception:
        _log.exception(
            "pre_policy_refusal_audit_failed",
            op_id=audit_descriptor.op_id,
            operator_sub=operator.sub,
            error_code=code,
        )
        return result
    finally:
        policy_decision_var.reset(decision_token)
        policy_rule_var.reset(rule_token)
    from meho_backplane.audit_cutover import note_request_record

    note_request_record(audit_id, refusal=True)
    return with_audit_receipt(result, audit_id)
