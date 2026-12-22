# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Preserve full redacted upstream 4xx/5xx error bodies behind a JSONFlux handle (#3830).

When an upstream API rejects a call with a multi-message validation body (for
example vCenter Supervisor ``INVALID_ARGUMENT`` carrying a ``messages[]`` array)
or an error payload larger than :data:`_UPSTREAM_MESSAGE_CAP` (2 KB), the
inline ``upstream_message`` summary truncates trailing messages.

This helper parses and redacts the full upstream error payload, spills it as a
tenant- and operator-scoped JSONFlux document handle, and attaches the handle
to both the returned :class:`OperationResult` and the fault audit row
(``audit_log.payload["handle_id"]`` and
``audit_log.payload["error"]["upstream_error_handle_id"]``) so operators and
agents can read every vendor message via ``result_query`` without repeating a
park-approve-execute cycle.

Security invariants:
* Operations that send a secret (:func:`sends_secret`) NEVER spill vendor error
  text — ``withhold_vendor_text`` hides the vendor body everywhere.
* 3xx redirect bodies (:func:`redirect_text_withheld`) are NEVER spilled.
* Every document passes through :func:`redact_error_payload` (secret-named
  field scrubbing + pinned Tier-1 redaction) *before* spilling; if redaction
  raises, spilling is skipped fail-closed.
* Raw body decoding is bounded to :data:`MAX_UPSTREAM_ERROR_BYTES` (128 KiB) so
  the stored document always fits within ``RESULT_QUERY_MAX_OUTPUT_BYTES`` (256 KiB).
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from typing import Any, Final

import httpx
import structlog

from meho_backplane.auth.operator import Operator
from meho_backplane.connectors._shared.log_host import redirect_text_withheld
from meho_backplane.connectors.schemas import OperationResult, ResultHandle
from meho_backplane.db.models import EndpointDescriptor
from meho_backplane.operations._audit import descriptor_op_class
from meho_backplane.operations._errors.common import _UPSTREAM_MESSAGE_CAP
from meho_backplane.operations._errors.upstream_http import _replace_in_json, _replace_literal
from meho_backplane.operations._vendor_text import redact_error_payload, sends_secret
from meho_backplane.operations.reducer import Reducer

__all__ = [
    "MAX_UPSTREAM_ERROR_BYTES",
    "attach_upstream_error_handle",
    "extract_upstream_messages",
]

_log = structlog.get_logger(__name__)

#: Hard ceiling on raw upstream error bytes read for handle storage (128 KiB),
#: chosen so a single ``result_query(path="/upstream_error")`` fits inside
#: ``RESULT_QUERY_MAX_OUTPUT_BYTES`` (256 KiB).
MAX_UPSTREAM_ERROR_BYTES: Final[int] = 128 * 1024

#: Maximum extracted messages included in the convenience ``messages`` list.
_MAX_EXTRACTED_MESSAGES: Final[int] = 100


def _message_from_item(item: Any) -> str | None:
    if isinstance(item, str) and item.strip():
        return item.strip()
    if isinstance(item, dict):
        for key in ("default_message", "message", "detail", "reason", "description"):
            val = item.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return None


def extract_upstream_messages(body: Any) -> list[str]:
    """Extract ordered, deduplicated human-readable messages from a vendor error body."""
    if not isinstance(body, dict):
        return []
    extracted: list[str] = []
    seen: set[str] = set()

    def _add(text: str | None) -> None:
        if text is None or text in seen or len(extracted) >= _MAX_EXTRACTED_MESSAGES:
            return
        seen.add(text)
        extracted.append(text)

    for array_key in ("messages", "errors", "details"):
        items = body.get(array_key)
        if isinstance(items, list):
            for item in items:
                _add(_message_from_item(item))

    # Nested vAPI / RFC wrapper shapes (e.g. {"value": {"messages": [...]}} or {"error": {...}}).
    for container_key in ("value", "error"):
        nested = body.get(container_key)
        if isinstance(nested, dict):
            for array_key in ("messages", "errors", "details"):
                items = nested.get(array_key)
                if isinstance(items, list):
                    for item in items:
                        _add(_message_from_item(item))

    return extracted


def _read_bounded_body(response: httpx.Response) -> tuple[Any | None, int]:
    """Parse *response* body safely within :data:`MAX_UPSTREAM_ERROR_BYTES`."""
    try:
        raw_bytes = response.content
    except httpx.StreamError:
        return None, 0
    if not raw_bytes:
        return None, 0
    truncated_raw = len(raw_bytes) > MAX_UPSTREAM_ERROR_BYTES
    bounded = raw_bytes[:MAX_UPSTREAM_ERROR_BYTES]
    text = bounded.decode("utf-8", errors="replace").strip()
    if not text:
        return None, 0
    if not truncated_raw:
        try:
            parsed = json.loads(text)
        except ValueError:
            parsed = None
        if isinstance(parsed, (dict, list)):
            return parsed, len(raw_bytes)
    return {"raw_body": text, "raw_truncated": truncated_raw}, len(raw_bytes)


def _needs_error_handle(
    *,
    result: OperationResult,
    redacted_body: Any,
    messages: list[str],
    raw_len: int,
) -> bool:
    """Return True when the inline ``upstream_message`` lost detail from the full body."""
    upstream_msg = result.extras.get("upstream_message")
    if isinstance(upstream_msg, str) and upstream_msg.endswith("...<truncated>"):
        return True
    if raw_len > _UPSTREAM_MESSAGE_CAP:
        return True
    if len(messages) > 1:
        inline = upstream_msg if isinstance(upstream_msg, str) else ""
        if any(msg not in inline for msg in messages):
            return True
    if isinstance(redacted_body, (dict, list)):
        encoded_len = len(json.dumps(redacted_body, ensure_ascii=False, default=str))
        if encoded_len > _UPSTREAM_MESSAGE_CAP:
            return True
    return False


async def attach_upstream_error_handle(
    result: OperationResult,
    response: httpx.Response,
    *,
    op_id: str,
    descriptor: EndpointDescriptor,
    operator: Operator,
    target: Any,
    audit_id: uuid.UUID,
    reducer: Reducer,
    build_reducer_context: Callable[..., dict[str, Any]],
    hide_secret_ref: bool = False,
) -> tuple[OperationResult, ResultHandle | None]:
    """Spill oversized or multi-message upstream HTTP error bodies to a JSONFlux handle.

    Returns ``(result, handle)``. Never raises; degrades cleanly to ``(result, None)``
    on secret-sending ops, 3xx redirects, small single-message errors, redaction
    failures, or store unavailability.
    """
    secret_ref = getattr(target, "secret_ref", None) if hide_secret_ref else None
    if isinstance(secret_ref, str) and secret_ref:
        scrubbed_error = (
            _replace_literal(result.error, secret_ref) if isinstance(result.error, str) else None
        )
        scrubbed_extras = _replace_in_json(dict(result.extras), secret_ref)
        result = result.model_copy(
            update={
                "error": scrubbed_error if scrubbed_error is not None else result.error,
                "extras": scrubbed_extras if isinstance(scrubbed_extras, dict) else result.extras,
            }
        )

    if result.handle is not None:
        return result, result.handle
    if response.status_code < 400 or redirect_text_withheld(response.status_code):
        return result, None
    if sends_secret(descriptor.op_id, descriptor.tags, descriptor_op_class(descriptor)):
        return result, None

    parsed, raw_len = _read_bounded_body(response)
    if parsed is None:
        return result, None

    try:
        redacted_body = redact_error_payload(parsed)
        if isinstance(secret_ref, str) and secret_ref:
            redacted_body = _replace_in_json(redacted_body, secret_ref)
    except Exception as exc:  # fail-closed: never spill unredacted vendor error text
        _log.warning(
            "upstream_error_handle_redaction_failed",
            op_id=op_id,
            audit_id=str(audit_id),
            exception_class=type(exc).__name__,
        )
        return result, None

    messages = extract_upstream_messages(redacted_body)
    if not _needs_error_handle(
        result=result,
        redacted_body=redacted_body,
        messages=messages,
        raw_len=raw_len,
    ):
        return result, None

    # Keep every top-level value scalar or dict (never a top-level list) so
    # JsonFluxReducer deterministically stores a document record for both small
    # multi-message errors and >4 KB errors (RFC 6901 paths always resolve).
    document: dict[str, Any] = {
        "http_status": response.status_code,
        "error_code": result.extras.get("error_code"),
        "upstream_error": (
            {"items": redacted_body} if isinstance(redacted_body, list) else redacted_body
        ),
        "extracted": {
            "messages": messages,
            "count": len(messages),
        },
    }

    reducer_context = build_reducer_context(
        op_id=op_id,
        descriptor=descriptor,
        operator=operator,
        target=target,
        audit_id=audit_id,
    )
    reducer_context["result_handle"] = {"always": True}
    try:
        _summary, handle = await reducer.reduce(document, None, reducer_context)
    except Exception as exc:
        _log.warning(
            "upstream_error_handle_spill_failed",
            op_id=op_id,
            audit_id=str(audit_id),
            exception_class=type(exc).__name__,
        )
        return result, None

    if handle is None:
        return result, None
    drill_in = handle.fetch_more.drill_in if handle.fetch_more is not None else None
    if drill_in is None or not drill_in.available:
        return result, None

    updated_extras = dict(result.extras)
    updated_extras["upstream_error_handle_id"] = str(handle.handle_id)
    if messages:
        updated_extras["upstream_messages_count"] = len(messages)
    updated = result.model_copy(update={"handle": handle, "extras": updated_extras})
    return updated, handle
