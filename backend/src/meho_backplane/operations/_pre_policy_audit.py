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

import hashlib
import re
import uuid
from collections.abc import Iterator, Mapping
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from typing import Any, Final

import structlog

from meho_backplane.auth.delegation import resolve_actor_sub
from meho_backplane.auth.operator import Operator
from meho_backplane.connectors import OperationResult
from meho_backplane.db.models import AuditEventClass, EndpointDescriptor, PermissionVerdict
from meho_backplane.operations._audit import (
    policy_decision_var,
    policy_rule_var,
    step_id_var,
    with_audit_receipt,
    work_ref_var,
    write_audit_row,
)
from meho_backplane.operations._lookup import parse_connector_id
from meho_backplane.operations.audit_row_precheck import (
    INDEX_TEXT_MAX_BYTES,
    audit_row_problem,
)
from meho_backplane.operations.composite import (
    COMPOSITE_DEPTH_TOP_LEVEL,
    composite_depth_var,
)
from meho_backplane.operations.dispatch_limits import (
    check_dispatch_rate_limit,
    resolve_dispatch_rate_limit,
)
from meho_backplane.operations.secondary_target_policy import act_binding
from meho_backplane.policy.stamp import RuleStamp
from meho_backplane.redaction.engine import redact
from meho_backplane.redaction.resolver import get_default_policy
from meho_backplane.settings import get_settings

__all__ = [
    "MAX_REFUSAL_TEXT_LENGTH",
    "audit_pre_policy_refusal",
    "bound_refusal_text",
    "is_db_safe_identifier",
    "suppress_pre_policy_refusal_audit",
]

_log = structlog.get_logger(__name__)

_suppress_pre_policy_refusal_var: ContextVar[bool] = ContextVar(
    "meho_suppress_pre_policy_refusal", default=False
)


@contextmanager
def suppress_pre_policy_refusal_audit() -> Iterator[None]:
    """Skip pre-policy refusal auditing for internal readiness probes.

    Used only by internal probes (such as the Vault federation probe inside
    ``GET /api/v1/health`` and ``meho_status``) so a missing connector does
    not emit a spurious ``denied`` audit row or suppress the outer request's
    own audit row.
    """
    token = _suppress_pre_policy_refusal_var.set(True)
    try:
        yield
    finally:
        _suppress_pre_policy_refusal_var.reset(token)


#: Maximum length of caller-supplied text stored on a pre-policy refusal row.
MAX_REFUSAL_TEXT_LENGTH: Final[int] = 160
#: Maximum length of the refusal code stored under ``payload["error"]["error_code"]``.
_MAX_CODE_LENGTH: Final[int] = 80
#: Control characters stripped from untrusted caller text before storing.
_CONTROL_RE: Final[re.Pattern[str]] = re.compile(r"[\x00-\x1f\x7f]")
#: Non-whitespace control characters (NUL, ESC, etc.): identifier text holding
#: any of these is omitted rather than stripped so split secrets cannot survive.
_NON_WS_CONTROL_RE: Final[re.Pattern[str]] = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
#: Whitespace control characters normalized to spaces between redaction passes.
_WS_CONTROL_RE: Final[re.Pattern[str]] = re.compile(r"[\t\n\r]")


def _invalid_identity_marker(value: str) -> str:
    """Return an explicitly marked, collision-resistant ASCII marker for an invalid identity."""
    digest = hashlib.sha256(value.encode("utf-8", errors="surrogatepass")).hexdigest()[:32]
    return f"invalid-id:sha256:{digest}"


def _is_valid_audit_identity(value: Any) -> bool:
    """Return True when *value* is a DB-safe, control-char-free, bounded audit identity."""
    if not is_db_safe_identifier(value):
        return False
    if _CONTROL_RE.search(value) is not None:
        return False
    return len(value.encode("utf-8")) <= INDEX_TEXT_MAX_BYTES


def is_db_safe_identifier(value: Any) -> bool:
    """Return True when *value* is a string safe to pass as a PostgreSQL text parameter."""
    if not isinstance(value, str) or "\x00" in value:
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _sanitize_db_text(value: str, *, max_bytes: int | None = None) -> str:
    """Make *value* storable in a PostgreSQL text (or btree-indexed) column."""
    safe = value.encode("utf-8", errors="replace").decode("utf-8")
    safe = _CONTROL_RE.sub("", safe)
    if max_bytes is None:
        return safe
    encoded = safe.encode("utf-8")
    if len(encoded) <= max_bytes:
        return safe
    return encoded[:max_bytes].decode("utf-8", errors="ignore")


def bound_refusal_text(value: Any, limit: int = MAX_REFUSAL_TEXT_LENGTH) -> str:
    """Convert caller text to a redacted, bounded, UTF-8-safe, control-char-free string.

    Omits text containing non-whitespace control characters (such as NUL or ESC)
    so control-character smuggling cannot bypass secret redaction, and redacts
    before and after whitespace-control normalization.
    """
    if not isinstance(value, str):
        return ""
    if _NON_WS_CONTROL_RE.search(value) is not None:
        return ""
    policy = get_default_policy()
    safe = value.encode("utf-8", errors="replace").decode("utf-8")
    first_pass = str(redact(safe, policy).redacted)
    ws_normalized = _WS_CONTROL_RE.sub(" ", first_pass)
    second_pass = str(redact(ws_normalized, policy).redacted)
    cleaned = _CONTROL_RE.sub("", second_pass).strip()
    if not cleaned:
        return ""
    third_pass = str(redact(cleaned, policy).redacted)
    return third_pass[:limit]


_bound_text = bound_refusal_text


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
    rate_limit_checked: bool = False,
) -> OperationResult:
    """Commit one synchronous ``policy_decision`` audit row for a pre-policy refusal.

    Returns *result* with ``audit_id`` set when the row committed. Never stores
    parameter values and never emits a duplicate REST/MCP wrapper row when
    ``AUDIT_WRAPPER_ROWS_RETIRED`` is off.
    """
    if _suppress_pre_policy_refusal_var.get():
        return result
    if not rate_limit_checked and await _rate_limited_flood(operator, approved=approved):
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
    operator_updates: dict[str, Any] = {}
    if not _is_valid_audit_identity(operator.sub):
        operator_updates["sub"] = _invalid_identity_marker(str(operator.sub))
    if isinstance(operator.name, str) and not _is_valid_audit_identity(operator.name):
        operator_updates["name"] = bound_refusal_text(operator.name) or None
    if isinstance(operator.client_id, str) and not _is_valid_audit_identity(operator.client_id):
        operator_updates["client_id"] = _invalid_identity_marker(operator.client_id)
    audit_operator = operator.model_copy(update=operator_updates) if operator_updates else operator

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
    work_ref_token = None
    step_id_token = None
    try:
        current_work_ref = work_ref_var.get()
        if current_work_ref is not None and (
            not is_db_safe_identifier(current_work_ref)
            or len(current_work_ref.encode("utf-8")) > INDEX_TEXT_MAX_BYTES
        ):
            work_ref_token = work_ref_var.set(
                _sanitize_db_text(current_work_ref, max_bytes=INDEX_TEXT_MAX_BYTES) or None
            )
        current_step_id = step_id_var.get()
        if current_step_id is not None and not is_db_safe_identifier(current_step_id):
            step_id_token = step_id_var.set(_sanitize_db_text(current_step_id) or None)

        with ExitStack() as stack:
            current_actor = resolve_actor_sub()
            if current_actor is not None and not _is_valid_audit_identity(current_actor):
                stack.enter_context(act_binding(_invalid_identity_marker(str(current_actor))))

            audit_descriptor = descriptor
            if (
                audit_descriptor is None
                or audit_row_problem(
                    operator=audit_operator,
                    descriptor=audit_descriptor,
                    params_hash=safe_hash,
                )
                is not None
            ):
                audit_descriptor = _stand_in_descriptor(connector_id=connector_id, op_id=op_id)

            await write_audit_row(
                audit_id=audit_id,
                event_class=AuditEventClass.POLICY_DECISION,
                operator=audit_operator,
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
            op_id=bound_refusal_text(op_id) or "unknown",
            operator_sub=audit_operator.sub,
            error_code=code,
        )
        return result
    finally:
        if work_ref_token is not None:
            work_ref_var.reset(work_ref_token)
        if step_id_token is not None:
            step_id_var.reset(step_id_token)
        policy_decision_var.reset(decision_token)
        policy_rule_var.reset(rule_token)
    if composite_depth_var.get() == COMPOSITE_DEPTH_TOP_LEVEL:
        from meho_backplane.audit_cutover import note_request_record

        note_request_record(audit_id, refusal=True)
    return with_audit_receipt(result, audit_id)
