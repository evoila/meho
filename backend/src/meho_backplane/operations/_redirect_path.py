# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Path matching, candidate lookup, and safe child dispatch helpers for redirect resolution."""

from __future__ import annotations

import re
import uuid
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Final
from urllib.parse import parse_qsl, unquote

import httpx
from sqlalchemy import or_, select

from meho_backplane.connectors import OperationResult
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import EndpointDescriptor

if TYPE_CHECKING:
    from meho_backplane.auth.operator import Operator

__all__ = [
    "connector_id_for_descriptor",
    "connector_mount_prefix",
    "find_safe_get_candidates",
    "match_path_template",
    "merge_query_params",
    "preview_allows_auto_execute",
    "run_child_read",
    "same_origin",
    "strip_mount_prefix",
    "template_param_names",
]

_TEMPLATE_PARAM_RE: Final[re.Pattern[str]] = re.compile(r"^\{([A-Za-z0-9_.-]+)\}$")


def _normalized_segments(path: str) -> list[str]:
    stripped = path.strip("/")
    if not stripped:
        return []
    return stripped.split("/")


def match_path_template(template: str, concrete_path: str) -> dict[str, str] | None:
    """Match *concrete_path* against *template* (e.g. ``/jobs/{id}`` -> ``{"id": "42"}``).

    Returns ``None`` if segment counts or static segments differ, or if any
    extracted path value is empty or contains ``..`` / ``/`` / NUL.
    """
    tmpl_segs = _normalized_segments(template)
    path_segs = _normalized_segments(concrete_path)
    if len(tmpl_segs) != len(path_segs):
        return None
    extracted: dict[str, str] = {}
    for tmpl_seg, raw_seg in zip(tmpl_segs, path_segs, strict=True):
        m = _TEMPLATE_PARAM_RE.fullmatch(tmpl_seg)
        if m is not None:
            value = unquote(raw_seg)
            if not value or value in (".", "..") or "/" in value or "\x00" in value:
                return None
            name = m.group(1)
            if name in extracted and extracted[name] != value:
                return None
            extracted[name] = value
        elif tmpl_seg != raw_seg:
            return None
    return extracted


def template_param_names(template: str) -> list[str]:
    """Return ordered unique path template parameter names from *template*."""
    names: list[str] = []
    for seg in _normalized_segments(template):
        m = _TEMPLATE_PARAM_RE.fullmatch(seg)
        if m is not None and m.group(1) not in names:
            names.append(m.group(1))
    return names


def _effective_port(url: httpx.URL) -> int | None:
    if url.port is not None:
        return url.port
    if url.scheme == "https":
        return 443
    if url.scheme == "http":
        return 80
    return None


def same_origin(a: httpx.URL, b: httpx.URL) -> bool:
    """Return ``True`` when *a* and *b* share scheme, host, and effective port."""
    return (
        a.scheme.lower() == b.scheme.lower()
        and (a.host or "").lower() == (b.host or "").lower()
        and _effective_port(a) == _effective_port(b)
    )


async def connector_mount_prefix(connector_instance: Any, target: Any, operator: Operator) -> str:
    """Return the connector's combined URL + ``mount_op_path`` prefix (e.g. ``/api``), or ``""``."""
    base_prefix = ""
    base_url_fn = getattr(connector_instance, "_base_url", None)
    if callable(base_url_fn) and target is not None:
        try:
            parsed = httpx.URL(str(base_url_fn(target)))
            p = parsed.path.rstrip("/")
            base_prefix = "" if p == "/" else p
        except Exception:
            base_prefix = ""
    mount_prefix = ""
    mount_fn = getattr(connector_instance, "mount_op_path", None)
    if callable(mount_fn) and target is not None:
        try:
            mounted = await mount_fn(target, "/__probe__", operator)
            if isinstance(mounted, str) and mounted.endswith("/__probe__"):
                m = mounted[: -len("/__probe__")].rstrip("/")
                mount_prefix = "" if m == "/" else m
        except Exception:
            mount_prefix = ""
    return f"{base_prefix}{mount_prefix}".rstrip("/")


def strip_mount_prefix(path: str, prefix: str) -> str | None:
    """Remove *prefix* from *path*; return ``None`` if *path* is outside *prefix*."""
    if not prefix:
        return path or "/"
    if path == prefix:
        return "/"
    if path.startswith(prefix + "/"):
        return path[len(prefix) :]
    return None


def connector_id_for_descriptor(descriptor: EndpointDescriptor) -> str:
    """Build the canonical connector id string for *descriptor*."""
    base = descriptor.impl_id or descriptor.product
    if descriptor.version:
        return f"{base}-{descriptor.version}"
    return base


async def find_safe_get_candidates(
    descriptor: EndpointDescriptor,
    *,
    tenant_id: uuid.UUID,
    exact_path: str | None = None,
) -> list[EndpointDescriptor]:
    """Query enabled ``safe`` ``GET`` operations of the same connector.

    Deduplicates tenant vs install-wide rows by ``op_id`` **before** checking
    ``is_enabled`` and ``safety_level``, so a tenant row that disabled or
    raised an operation never falls back to an install-wide safe row.
    """
    stmt = select(EndpointDescriptor).where(
        EndpointDescriptor.product == descriptor.product,
        EndpointDescriptor.version == descriptor.version,
        EndpointDescriptor.impl_id == descriptor.impl_id,
        or_(
            EndpointDescriptor.tenant_id == tenant_id,
            EndpointDescriptor.tenant_id.is_(None),
        ),
    )
    async with get_sessionmaker()() as session:
        rows = list((await session.scalars(stmt)).all())
    by_op: dict[str, EndpointDescriptor] = {}
    for row in rows:
        existing = by_op.get(row.op_id)
        if existing is None or (existing.tenant_id is None and row.tenant_id is not None):
            by_op[row.op_id] = row
    return [
        row
        for row in by_op.values()
        if row.method == "GET"
        and row.is_enabled is True
        and row.safety_level == "safe"
        and (exact_path is None or row.path == exact_path)
    ]


def _coerce_scalar(raw: str, prop_type: Any) -> Any:
    if prop_type == "integer":
        try:
            return int(raw)
        except ValueError:
            return raw
    if prop_type == "number":
        try:
            return float(raw)
        except ValueError:
            return raw
    if prop_type == "boolean":
        low = raw.lower()
        if low == "true":
            return True
        if low == "false":
            return False
    return raw


def merge_query_params(
    path_params: dict[str, str],
    query_str: str,
    schema: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    """Combine *path_params* with parsed query pairs from a 303 ``Location``."""
    merged: dict[str, Any] = dict(path_params)
    if not query_str:
        return merged
    props = schema.get("properties") if isinstance(schema, Mapping) else None
    props_map = props if isinstance(props, Mapping) else {}
    grouped: dict[str, list[str]] = {}
    for key, val in parse_qsl(query_str, keep_blank_values=True):
        if key in path_params:
            return None
        grouped.setdefault(key, []).append(val)
    for key, values in grouped.items():
        prop = props_map.get(key)
        prop_type = prop.get("type") if isinstance(prop, Mapping) else None
        if prop_type == "array":
            merged[key] = values
        elif len(values) == 1:
            merged[key] = _coerce_scalar(values[0], prop_type)
        else:
            merged[key] = values
    return merged


async def preview_allows_auto_execute(
    *,
    operator: Operator,
    connector_id: str,
    op_id: str,
    target: Any,
    params: dict[str, Any],
) -> bool:
    """Return ``True`` iff :func:`preview_dispatch` says the read runs at once.

    Inside an approved run, the rights check uses the requester who asked for
    the change (:func:`run_step_caller`), never the reviewer who approved it.
    """
    from meho_backplane.db.models import PermissionVerdict
    from meho_backplane.operations._request_preview import preview_dispatch
    from meho_backplane.operations.secondary_target_policy import act_binding, run_step_caller

    caller = run_step_caller(operator)
    if isinstance(caller, str):
        return False
    judged, judged_act = caller

    try:
        with act_binding(judged_act):
            envelope = await preview_dispatch(
                operator=judged,
                connector_id=connector_id,
                op_id=op_id,
                target=target,
                params=params,
            )
    except Exception:
        return False
    if not isinstance(envelope, Mapping):
        return False
    if envelope.get("status") != "ok":
        return False
    verdict = envelope.get("policy_verdict")
    return verdict == PermissionVerdict.AUTO_EXECUTE or verdict == "auto-execute"


async def run_child_read(
    *,
    operator: Operator,
    connector_id: str,
    op_id: str,
    target: Any,
    params: dict[str, Any],
    parent_audit_id: uuid.UUID,
    parent_op_id: str,
) -> OperationResult:
    """Invoke one child GET operation linked to *parent_audit_id*."""
    from meho_backplane.operations.composite import get_dispatch_child
    from meho_backplane.operations.dispatcher import dispatch

    dispatch_child = get_dispatch_child(
        dispatch=dispatch,
        parent_operator=operator,
        parent_target=target,
        parent_audit_id=parent_audit_id,
        parent_op_id=parent_op_id,
    )
    return await dispatch_child(
        connector_id=connector_id,
        op_id=op_id,
        params=params,
        target=target,
    )
