# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Post-redirect outcome resolution after a change (303 safe read, 301/302 read-back).

When a target answers a mutating HTTP request with a redirect that MEHO does
not follow, MEHO tries to find out what is true without ever sending the
change again, and with at most **one** extra read:

* **303 See Other** -- match the scrubbed ``Location`` path (same origin,
  different from the path that was just sent, after removing the connector's
  mount prefix) against enabled ``safe`` ``GET`` operations of the same
  connector. When **exactly one** operation matches and :func:`preview_dispatch`
  says the read runs at once (no approval, no deny, valid params), run that
  read once as a child dispatch (:func:`get_dispatch_child`). The result
  returns ``status="ok"`` with ``http_status=303`` and a hint naming the path
  and operation id, without setting ``execution_outcome``.
* **301 / 302** -- check registered typed read-back hooks first
  (:func:`register_redirect_read_back`). Otherwise, for a generic ingested
  ``DELETE`` operation, look up the unique enabled ``safe`` ``GET`` operation
  of the same connector on the exact same path template, check
  :func:`preview_dispatch`, and run it once as a child dispatch: 404/410
  confirms ``execution_outcome="changed"``; 2xx stays ``uncertain`` (a delete
  can finish later); any other answer stays ``uncertain``. Generic ``PUT``,
  ``PATCH``, and ``POST`` and typed operations without a registered hook make
  no extra read and stay ``uncertain``.
* **307 / 308** -- unchanged (not followed; caller must preview/approve the
  new address).
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, Literal

import httpx
import structlog

from meho_backplane.connectors import OperationResult
from meho_backplane.db.models import EndpointDescriptor
from meho_backplane.operations._errors import (
    MESSAGE_SOURCE_KEY,
    MESSAGE_SOURCE_MEHO,
    result_connector_redirect_on_change,
)
from meho_backplane.operations._redirect_path import (
    connector_id_for_descriptor,
    connector_mount_prefix,
    find_safe_get_candidates,
    match_path_template,
    merge_query_params,
    preview_allows_auto_execute,
    run_child_read,
    same_origin,
    strip_mount_prefix,
    template_param_names,
)
from meho_backplane.operations.uncertain_outcome import (
    CHANGED_OUTCOME,
    NOT_CHANGED_OUTCOME,
    UNCERTAIN_OUTCOME,
    with_uncertain_outcome,
)

if TYPE_CHECKING:
    from meho_backplane.auth.operator import Operator
    from meho_backplane.connectors.base import Connector

__all__ = [
    "ReadBackHook",
    "ReadBackVerdict",
    "RedirectResolution",
    "get_redirect_read_back",
    "in_redirect_resolution",
    "match_path_template",
    "register_redirect_read_back",
    "resolve_redirect_on_change",
]

_log = structlog.get_logger(__name__)

ReadBackVerdict = Literal["verified", "not_verified", "unknown"]

ReadBackCallable = Callable[
    [Any, "Operator", Any, dict[str, Any]],
    Awaitable[ReadBackVerdict],
]


@dataclass(frozen=True)
class ReadBackHook:
    """Registered read-back check for a typed mutating operation after 301/302."""

    check: ReadBackCallable
    #: Only ``True`` when a ``not_verified`` read-back is a sure proof that the
    #: change did not take effect (otherwise it stays ``uncertain``).
    not_verified_is_sure: bool


@dataclass(frozen=True)
class RedirectResolution:
    """Resolved outcome produced by :func:`resolve_redirect_on_change`."""

    result: OperationResult
    audit_extras: dict[str, Any]
    raw_payload: Any | None = None


_READ_BACK_HOOKS: dict[str, ReadBackHook] = {}

#: Guards against nested/recursive redirect reads (at most one extra read).
_in_redirect_resolution_var: ContextVar[bool] = ContextVar("in_redirect_resolution", default=False)

_NOT_CHANGED_REMEDIATION: Final[str] = (
    "MEHO read the target back after the redirect and confirmed the change did "
    "not take effect. Check why the target redirected before making a new request."
)

_DELETE_STILL_PRESENT_MESSAGE: Final[str] = (
    "The object was still there when MEHO read it. A delete can finish later. Check the target."
)


def in_redirect_resolution() -> bool:
    """Return ``True`` while inside a redirect-triggered read or read-back."""
    return _in_redirect_resolution_var.get()


def register_redirect_read_back(
    op_id: str,
    check: ReadBackCallable,
    *,
    not_verified_is_sure: bool,
) -> None:
    """Register a typed read-back hook for *op_id* after a 301/302 redirect."""
    _READ_BACK_HOOKS[op_id] = ReadBackHook(check=check, not_verified_is_sure=not_verified_is_sure)


def get_redirect_read_back(op_id: str) -> ReadBackHook | None:
    """Return the registered typed read-back hook for *op_id*, or ``None``."""
    return _READ_BACK_HOOKS.get(op_id)


async def _resolve_303_read(
    *,
    http_exc: httpx.HTTPStatusError,
    op_id: str,
    descriptor: EndpointDescriptor,
    connector_instance: Connector | None,
    operator: Operator,
    target: Any,
    audit_id: uuid.UUID,
    duration_ms: float,
    op_sends_secret: bool,
) -> RedirectResolution | None:
    location = http_exc.response.headers.get("Location")
    if not location:
        return None
    try:
        target_url = http_exc.request.url.join(location)
    except (httpx.InvalidURL, UnicodeError):
        return None
    req_url = http_exc.request.url
    if not same_origin(req_url, target_url):
        return None
    if target_url.path == req_url.path:
        return None

    mount_prefix = await connector_mount_prefix(connector_instance, target, operator)
    stripped_path = strip_mount_prefix(target_url.path, mount_prefix)
    if stripped_path is None:
        return None

    candidates = await find_safe_get_candidates(descriptor, tenant_id=operator.tenant_id)
    matches: list[tuple[EndpointDescriptor, dict[str, str]]] = []
    for cand in candidates:
        if not cand.path:
            continue
        extracted = match_path_template(cand.path, stripped_path)
        if extracted is not None:
            matches.append((cand, extracted))
    if len(matches) != 1:
        return None

    matched_desc, path_params = matches[0]
    query_str = (
        target_url.query.decode("utf-8", errors="replace")
        if isinstance(target_url.query, bytes)
        else str(target_url.query or "")
    )
    child_params = merge_query_params(path_params, query_str, matched_desc.parameter_schema)
    if child_params is None:
        return None

    connector_id = connector_id_for_descriptor(matched_desc)
    if not await preview_allows_auto_execute(
        operator=operator,
        connector_id=connector_id,
        op_id=matched_desc.op_id,
        target=target,
        params=child_params,
    ):
        return None

    child_result = await run_child_read(
        operator=operator,
        connector_id=connector_id,
        op_id=matched_desc.op_id,
        target=target,
        params=child_params,
        parent_audit_id=audit_id,
        parent_op_id=op_id,
    )
    if child_result.status != "ok":
        return None

    if op_sends_secret:
        shown_path = "(path withheld)"
    else:
        from meho_backplane.operations._vendor_text import redact_error_payload

        redacted = redact_error_payload(stripped_path)
        shown_path = redacted if isinstance(redacted, str) else "(path withheld)"
    extras = {key: val for key, val in child_result.extras.items() if key != "execution_outcome"}
    extras["http_status"] = 303
    extras["hint"] = (
        f"The target answered the change with 303. "
        f"MEHO read the result from {shown_path} as {matched_desc.op_id}."
    )
    result = OperationResult(
        status="ok",
        op_id=op_id,
        result=child_result.result,
        duration_ms=duration_ms,
        delivery=child_result.delivery,
        handle=child_result.handle,
        extras=extras,
    )
    audit_extras = {
        "audit_redirect_http_status": 303,
        "audit_redirect_read_path": shown_path,
        "audit_redirect_read_op_id": matched_desc.op_id,
    }
    return RedirectResolution(result=result, audit_extras=audit_extras, raw_payload=None)


async def _resolve_typed_read_back(
    *,
    hook: ReadBackHook,
    status_code: int,
    op_id: str,
    connector_instance: Connector | None,
    operator: Operator,
    target: Any,
    params: dict[str, Any],
    duration_ms: float,
) -> RedirectResolution | None:
    if connector_instance is None:
        return None
    from meho_backplane.operations.secondary_target_policy import act_binding, run_step_caller

    caller = run_step_caller(operator)
    if isinstance(caller, str):
        return None
    judged, judged_act = caller
    try:
        with act_binding(judged_act):
            verdict = await hook.check(connector_instance, judged, target, params)
    except Exception as exc:
        _log.warning(
            "redirect_read_back_failed",
            op_id=op_id,
            status_code=status_code,
            error_type=type(exc).__name__,
        )
        return None
    if verdict == "verified":
        return RedirectResolution(
            result=OperationResult(
                status="ok",
                op_id=op_id,
                result={"verified": True},
                duration_ms=duration_ms,
                extras={
                    "execution_outcome": CHANGED_OUTCOME,
                    "http_status": status_code,
                    "hint": (
                        f"The target answered with {status_code}. "
                        "MEHO read the target back and confirmed the change took effect."
                    ),
                },
            ),
            audit_extras={
                "audit_redirect_http_status": status_code,
                "audit_redirect_read_back": "verified",
                "audit_execution_outcome": CHANGED_OUTCOME,
            },
            raw_payload={"verified": True},
        )
    if verdict == "not_verified" and hook.not_verified_is_sure:
        return RedirectResolution(
            result=OperationResult(
                status="error",
                op_id=op_id,
                error=f"connector_error: HTTPStatusError. {_NOT_CHANGED_REMEDIATION}",
                duration_ms=duration_ms,
                extras={
                    "error_code": "connector_error",
                    "execution_outcome": NOT_CHANGED_OUTCOME,
                    "http_status": status_code,
                    "retry": False,
                    "remediation": _NOT_CHANGED_REMEDIATION,
                    MESSAGE_SOURCE_KEY: MESSAGE_SOURCE_MEHO,
                },
            ),
            audit_extras={
                "audit_redirect_http_status": status_code,
                "audit_redirect_read_back": "not_verified",
                "audit_execution_outcome": NOT_CHANGED_OUTCOME,
            },
        )
    return None


async def _resolve_generic_delete_read_back(
    *,
    http_exc: httpx.HTTPStatusError,
    op_id: str,
    descriptor: EndpointDescriptor,
    operator: Operator,
    target: Any,
    params: dict[str, Any],
    audit_id: uuid.UUID,
    duration_ms: float,
    op_sends_secret: bool,
) -> RedirectResolution | None:
    if (
        descriptor.source_kind != "ingested"
        or (descriptor.method or "").upper() != "DELETE"
        or not descriptor.path
    ):
        return None
    candidates = await find_safe_get_candidates(
        descriptor, tenant_id=operator.tenant_id, exact_path=descriptor.path
    )
    if len(candidates) != 1:
        return None
    get_desc = candidates[0]
    param_names = template_param_names(descriptor.path)
    child_params: dict[str, Any] = {}
    for name in param_names:
        if name not in params:
            return None
        child_params[name] = params[name]
    connector_id = connector_id_for_descriptor(get_desc)
    if not await preview_allows_auto_execute(
        operator=operator,
        connector_id=connector_id,
        op_id=get_desc.op_id,
        target=target,
        params=child_params,
    ):
        return None

    child_result = await run_child_read(
        operator=operator,
        connector_id=connector_id,
        op_id=get_desc.op_id,
        target=target,
        params=child_params,
        parent_audit_id=audit_id,
        parent_op_id=op_id,
    )
    status_code = http_exc.response.status_code
    child_http = child_result.extras.get("http_status")
    if child_http in (404, 410):
        gone_code = child_http
        return RedirectResolution(
            result=OperationResult(
                status="ok",
                op_id=op_id,
                result={"deleted": True, "read_back_status": gone_code},
                duration_ms=duration_ms,
                extras={
                    "execution_outcome": CHANGED_OUTCOME,
                    "http_status": status_code,
                    "hint": f"The object is gone ({gone_code}) when MEHO read it back.",
                },
            ),
            audit_extras={
                "audit_redirect_http_status": status_code,
                "audit_redirect_read_back_op_id": get_desc.op_id,
                "audit_redirect_read_back_status": gone_code,
                "audit_execution_outcome": CHANGED_OUTCOME,
            },
            raw_payload={"deleted": True, "read_back_status": gone_code},
        )
    if child_result.status == "ok":
        base = with_uncertain_outcome(
            result_connector_redirect_on_change(
                op_id, http_exc, duration_ms, withhold_address=op_sends_secret
            )
        )
        extras = {
            **base.extras,
            "execution_outcome": UNCERTAIN_OUTCOME,
            "retry": False,
            "hint": _DELETE_STILL_PRESENT_MESSAGE,
            "remediation": _DELETE_STILL_PRESENT_MESSAGE,
        }
        return RedirectResolution(
            result=base.model_copy(
                update={
                    "error": f"connector_error: HTTPStatusError. {_DELETE_STILL_PRESENT_MESSAGE}",
                    "extras": extras,
                }
            ),
            audit_extras={
                "audit_redirect_http_status": status_code,
                "audit_redirect_read_back_op_id": get_desc.op_id,
                "audit_redirect_read_back_status": child_http
                if isinstance(child_http, int)
                else 200,
                "audit_execution_outcome": UNCERTAIN_OUTCOME,
            },
        )
    return None


async def resolve_redirect_on_change(
    *,
    http_exc: httpx.HTTPStatusError,
    op_id: str,
    descriptor: EndpointDescriptor,
    connector_instance: Connector | None,
    operator: Operator,
    target: Any,
    params: dict[str, Any],
    audit_id: uuid.UUID,
    duration_ms: float,
    op_sends_secret: bool,
) -> RedirectResolution | None:
    """Resolve a 303 / 301 / 302 redirect on a change without re-sending it.

    Returns ``None`` when no safe read or sure read-back applies (caller falls
    back to the standard redirect-on-change ``uncertain`` error).
    """
    if _in_redirect_resolution_var.get():
        return None
    status_code = http_exc.response.status_code
    if status_code not in (301, 302, 303):
        return None
    token = _in_redirect_resolution_var.set(True)
    try:
        if status_code == 303:
            return await _resolve_303_read(
                http_exc=http_exc,
                op_id=op_id,
                descriptor=descriptor,
                connector_instance=connector_instance,
                operator=operator,
                target=target,
                audit_id=audit_id,
                duration_ms=duration_ms,
                op_sends_secret=op_sends_secret,
            )
        hook = get_redirect_read_back(op_id)
        if hook is not None:
            return await _resolve_typed_read_back(
                hook=hook,
                status_code=status_code,
                op_id=op_id,
                connector_instance=connector_instance,
                operator=operator,
                target=target,
                params=params,
                duration_ms=duration_ms,
            )
        return await _resolve_generic_delete_read_back(
            http_exc=http_exc,
            op_id=op_id,
            descriptor=descriptor,
            operator=operator,
            target=target,
            params=params,
            audit_id=audit_id,
            duration_ms=duration_ms,
            op_sends_secret=op_sends_secret,
        )
    finally:
        _in_redirect_resolution_var.reset(token)
