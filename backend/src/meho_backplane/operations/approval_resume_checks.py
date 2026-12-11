# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Checks an approved request passes before it runs.

A person approves one call: one target with its connection settings and,
when the request has a preview hash, one exact preview of the request.
Every way an approved request runs (the approve surfaces, the agent's own
resume and the re-run after a failure) compares that with the state now
and refuses to run when it differs:

* :func:`compute_target_hash` hashes the target's connection settings.
  A rename, a new alias, notes or a new detected version do not count;
  only the fields that decide where and how MEHO connects do.

THE ONE RULE OF A TARGET RECORD. Every request records the target of its
own call when it is stored: the target's id (``target_id``), the per-call
host the call NAMED for it, or ``None`` when the call named none
(:data:`CALL_TARGET_KEY`), and the hash of its connection settings with
that host (``target_hash``, :func:`park_time_target_hash`). A step's
request also records the target of its parent the same way
(:func:`target_record`, inside the parent's check value). Every run after
the approval (the agent's wait, the console resume, the re-run, and a
step) loads each target by its recorded id, gives it the recorded host
only when the call named one (:func:`apply_recorded_host`), and runs only
when the hash of that target is the recorded hash
(:func:`target_changed_since_request`, :func:`target_changed_since_record`,
and the compare of the call itself in
:func:`~meho_backplane.operations.approved_run_rights.may_go_ahead`). A
step uses its own record, and its parent its own. When the call named no
host, the stored host at the run is compared, so a changed stored host is
refused. A record that is missing or not of this shape
(:func:`call_target_record_ok`, :func:`parent_target_record_ok`) does
not run.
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
from typing import TYPE_CHECKING, Any, Final, TypeGuard

from sqlalchemy import select

from meho_backplane.db.models import ApprovalRequest, Target

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from meho_backplane.auth.operator import Operator

__all__ = [
    "CALL_TARGET_KEY",
    "TARGET_HASH_FIELDS",
    "apply_recorded_host",
    "call_target_record_ok",
    "compute_target_hash",
    "named_host",
    "parent_target_record_ok",
    "park_time_target_hash",
    "preview_changed_since_request",
    "target_changed_since_record",
    "target_changed_since_request",
    "target_hash_of",
    "target_record",
]

#: The key of the approval card that records the call's target:
#: ``{"fqdn": <the per-call host the call named, or None>}``. A request with
#: no such record does not run.
CALL_TARGET_KEY: Final[str] = "call_target"

#: The attribute of a target object, in memory only, that holds the per-call
#: host a call named for it (:func:`named_host`).
_NAMED_HOST: Final[str] = "_meho_named_host"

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


def target_hash_of(target: Any) -> str:
    """The hash of *target*'s connection settings as they are in memory."""
    return compute_target_hash(_target_values(target))


def _host_or_none(value: Any) -> bool:
    return value is None or (isinstance(value, str) and bool(value))


def named_host(target: Any) -> str | None:
    """The per-call host a call named for *target* (:func:`apply_recorded_host`), or ``None``."""
    host = getattr(target, _NAMED_HOST, None)
    return host if isinstance(host, str) and host else None


def call_target_record_ok(record: Any) -> TypeGuard[Mapping[str, Any]]:
    """True for a record of the call's target of this shape: exactly ``{"fqdn": host or None}``."""
    return isinstance(record, Mapping) and set(record) == {"fqdn"} and _host_or_none(record["fqdn"])


def parent_target_record_ok(record: Any) -> TypeGuard[Mapping[str, Any] | None]:
    """True for ``None`` (a parent with no target) or exactly ``{"id", "fqdn", "hash"}``.

    The id is the text of a UUID and the hash is not empty.
    """
    if record is None:
        return True
    return (
        isinstance(record, Mapping)
        and set(record) == {"id", "fqdn", "hash"}
        and _is_uuid(record["id"])
        and isinstance(record["hash"], str)
        and bool(record["hash"])
        and _host_or_none(record["fqdn"])
    )


def _is_uuid(value: Any) -> bool:
    """True for the text of a UUID."""
    if not isinstance(value, str):
        return False
    try:
        uuid.UUID(value)
    except ValueError:
        return False
    return True


async def park_time_target_hash(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    target: Any,
) -> tuple[str | None, str | None]:
    """Hash the connection settings of the call's *target*, and the host the call named.

    Reads the stored columns from the database. When the call named a host
    for *target* (:func:`named_host`), also one that is the stored host,
    that host takes the place of the stored ``fqdn`` in the hash and is
    returned as the second value; else the second value is ``None``.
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
    host = named_host(target)
    if host is None:
        return compute_target_hash(values), None
    return compute_target_hash({**values, "fqdn": host}), host


def apply_recorded_host(target: Any, host: Any) -> None:
    """Give *target* the per-call *host* a call named, in memory only, and mark it as named."""
    if target is not None and isinstance(host, str) and host:
        target.fqdn = host
        setattr(target, _NAMED_HOST, host)


def target_record(target: Any) -> dict[str, Any] | None:
    """The target of the parent of a step: its id, the host its call named, its hash; ``None``."""
    if getattr(target, "id", None) is None:
        return None
    return {"id": str(target.id), "fqdn": named_host(target), "hash": target_hash_of(target)}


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
