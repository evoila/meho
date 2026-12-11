# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Checks an approved request passes before it runs.

A person approves one call: one target with its connection settings and,
when the request has a preview hash, one exact preview of the request.
Every way an approved request runs (the approve surfaces, the agent's own
resume and the re-run after a failure) compares that with the state now
and refuses to run when it differs:

* :func:`compute_target_hash` hashes the target's connection settings.
  :func:`park_time_target_hash` stores it when the request is made, and
  :func:`target_changed_since_request` compares it with the target as it
  is now. A rename, a new alias, notes or a new detected version do not
  count; only the fields that decide where and how MEHO connects do. A
  per-call host (``fqdn``) of the call is part of the hash. Every request
  records it on its card (:data:`CALL_TARGET_KEY`, with ``None`` for no
  per-call host); every run applies it to the target it loads
  (:func:`apply_recorded_host`) before the compare.
* :func:`target_record` records the target of the parent of a step (its
  id, its host and its hash), so the parent runs again on its own target.
* :func:`preview_changed_since_request` builds the preview again and
  compares its hash with the one the request stored.
* :func:`~meho_backplane.operations.approval_object_check.object_changed_since_request`
  builds the approval card again and compares the object it names with
  the card the person approved (its own module).

The refusal results are
:func:`~meho_backplane.operations._errors.result_target_changed_since_approval`
and
:func:`~meho_backplane.operations._errors.result_preview_changed_since_approval`.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Final

from sqlalchemy import select

from meho_backplane.db.models import ApprovalRequest, Target

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from meho_backplane.auth.operator import Operator

__all__ = [
    "CALL_TARGET_KEY",
    "TARGET_HASH_FIELDS",
    "apply_recorded_host",
    "compute_target_hash",
    "park_time_target_hash",
    "preview_changed_since_request",
    "target_changed_since_record",
    "target_changed_since_request",
    "target_record",
]

#: The key of the approval card that records the call's target:
#: ``{"fqdn": <the per-call host, or None>}``. A request with no such record
#: does not run.
CALL_TARGET_KEY: Final[str] = "call_target"

#: The target fields that decide where and how MEHO connects. A change to
#: any of them after a request was made means the approval no longer
#: covers the run.
TARGET_HASH_FIELDS: Final[tuple[str, ...]] = (
    "product",
    "host",
    "port",
    "fqdn",
    "secret_ref",
    "secret_field_map",
    "auth_model",
    "vpn_required",
    "verify_tls",
    "tls_ca_pin",
    "tls_server_name",
    "extras",
)


def compute_target_hash(values: Mapping[str, Any]) -> str:
    """Return a SHA-256 hex over the :data:`TARGET_HASH_FIELDS` of *values*.

    Same canonical JSON as the params and preview hashes
    (``sort_keys=True``, ``default=str``, compact separators).
    """
    source = {field: values.get(field) for field in TARGET_HASH_FIELDS}
    canonical = json.dumps(source, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _target_values(target: Any) -> dict[str, Any]:
    return {field: getattr(target, field, None) for field in TARGET_HASH_FIELDS}


async def park_time_target_hash(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    target: Any,
) -> tuple[str | None, str | None]:
    """Hash the connection settings of the call's *target*, and its per-call host.

    Reads the stored columns from the database. When the call's target has
    an ``fqdn`` in memory that is not the stored one (the per-call host of
    the call), that host takes the place of the stored ``fqdn`` in the hash
    and is returned as the second value; else the second value is ``None``.
    Selects plain columns, so a target object already in *session* is not
    touched. ``(None, None)`` when there is no target or no live row for it.
    """
    target_id = getattr(target, "id", None)
    if target_id is None:
        return None, None
    columns = [getattr(Target, field) for field in TARGET_HASH_FIELDS]
    result = await session.execute(
        select(*columns).where(
            Target.id == target_id,
            Target.tenant_id == tenant_id,
            Target.deleted_at.is_(None),
        )
    )
    row = result.first()
    if row is None:
        return None, None
    values = dict(row._mapping)
    host = getattr(target, "fqdn", None)
    if not isinstance(host, str) or not host or host == values.get("fqdn"):
        return compute_target_hash(values), None
    return compute_target_hash({**values, "fqdn": host}), host


def apply_recorded_host(target: Any, host: Any) -> None:
    """Give the loaded *target* the recorded per-call *host*, in memory only."""
    if target is not None and isinstance(host, str) and host:
        target.fqdn = host


def target_record(target: Any) -> dict[str, Any] | None:
    """The target of the parent of a step: its id, its ``fqdn`` and its hash; ``None``."""
    if getattr(target, "id", None) is None:
        return None
    return {
        "id": str(target.id),
        "fqdn": getattr(target, "fqdn", None),
        "hash": compute_target_hash(_target_values(target)),
    }


def target_changed_since_record(target: Any, record: Mapping[str, Any]) -> bool:
    """True when *target*, with its recorded host, no longer has the hash of *record*."""
    return compute_target_hash(_target_values(target)) != record.get("hash")


def target_changed_since_request(request: ApprovalRequest, target: Any) -> bool:
    """True when *target* no longer has the connection settings of the request.

    ``False`` when the request stored no hash (no target, or a row saved
    before the hash existed).
    """
    if request.target_hash is None or target is None:
        return False
    return compute_target_hash(_target_values(target)) != request.target_hash


async def preview_changed_since_request(
    operator: Operator,
    request: ApprovalRequest,
    target: Any,
    params: dict[str, Any],
) -> bool:
    """True when the request's preview hash differs from a preview built now.

    Only a request that stored a preview hash is checked (a ``destructive``
    request always has one). A preview that does not build counts as
    changed.
    """
    if request.preview_hash is None:
        return False
    from meho_backplane.operations._request_preview import preview_dispatch

    envelope = await preview_dispatch(
        operator=operator,
        connector_id=request.connector_id,
        op_id=request.op_id,
        target=target,
        params=params,
    )
    if envelope.get("status") != "ok":
        return True
    return envelope.get("preview_hash") != request.preview_hash
