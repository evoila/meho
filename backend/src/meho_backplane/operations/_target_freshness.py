# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Verify that a call's target still matches the decision before the handler acts.

Between the dispatcher's decision (Step 4: role, policy, hosted-agent connector
list, MCP profile, approval) and the handler running (Step 6), an Admin can
edit or delete the target row. Without a fresh check, a typed op, an ingested
op, or ``targets.probe`` could act on a target that changed product, connector,
connection settings, or high-risk status—or moved outside the caller's view.

Only real database-loaded :class:`~meho_backplane.db.models.Target` rows
(``sqlalchemy.inspect(target).has_identity``) are checked; synthetic in-memory
test doubles without DB identity pass unchanged.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Final

from sqlalchemy import inspect as sa_inspect
from sqlalchemy.exc import NoInspectionAvailable

from meho_backplane.auth.operator import Operator
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import Target
from meho_backplane.operations.approval_resume_checks import (
    TARGET_HASH_FIELDS,
    compute_target_hash,
    named_host,
)
from meho_backplane.operations.secondary_target_policy import seen_by_caller
from meho_backplane.targets.high_risk import is_high_risk
from meho_backplane.targets.resolver import resolve_target_by_id

__all__ = [
    "TARGET_CHANGED_CODE",
    "TARGET_CHANGED_MESSAGE",
    "TargetChangedDuringCallError",
    "check_target_unchanged_before_handler",
    "decision_target_snapshot",
    "is_persisted_target",
]

TARGET_CHANGED_CODE: Final[str] = "target_changed"
TARGET_CHANGED_MESSAGE: Final[str] = "The target changed while the call started. Run it again."


class TargetChangedDuringCallError(Exception):
    """Raised when a handler's own reload sees the target changed since dispatch decided."""


def _utc_naive(moment: datetime | None) -> datetime | None:
    if moment is None:
        return None
    utc = moment.astimezone(UTC) if moment.tzinfo else moment
    return utc.replace(tzinfo=None)


def is_persisted_target(target: Any) -> bool:
    """Whether *target* is a real :class:`Target` ORM row loaded from the database."""
    if not isinstance(target, Target):
        return False
    try:
        return bool(sa_inspect(target).has_identity)
    except NoInspectionAvailable:
        return False


class _HostOverrideProxy:
    """Non-mutating view of a target with an overridden ``fqdn`` for risk evaluation."""

    __slots__ = ("_target", "fqdn")

    def __init__(self, target: Any, fqdn: str) -> None:
        self._target = target
        self.fqdn = fqdn

    def __getattr__(self, name: str) -> Any:
        return getattr(self._target, name)


def decision_target_snapshot(
    target: Any,
    *,
    ignore_fqdn: bool = False,
    effective_fqdn: str | None = None,
) -> tuple[Any, ...]:
    """Snapshot every target field that policy, caller view, and connector selection read.

    When *ignore_fqdn* is ``True`` (the call applied an in-memory per-call host
    override via :func:`~meho_backplane.operations.approval_resume_checks.apply_recorded_host`),
    ``fqdn`` is normalized to ``None`` in the settings hash on both sides while
    *effective_fqdn* keeps ``is_high_risk`` evaluated against the same effective
    host without mutating the database row; any DB edit to ``fqdn`` still moves
    ``connection_changed_at`` and is caught.
    """
    values = {field: getattr(target, field, None) for field in TARGET_HASH_FIELDS}
    if ignore_fqdn:
        values["fqdn"] = None
    settings_hash = compute_target_hash(values)
    fp = getattr(target, "fingerprint", None)
    detected_product = fp.get("product") if isinstance(fp, dict) else None
    detected_version = fp.get("version") if isinstance(fp, dict) else None
    risk_target = (
        _HostOverrideProxy(target, effective_fqdn) if effective_fqdn is not None else target
    )
    return (
        getattr(target, "tenant_id", None),
        settings_hash,
        getattr(target, "preferred_impl_id", None),
        getattr(target, "version", None),
        detected_product,
        detected_version,
        is_high_risk(risk_target),
        _utc_naive(getattr(target, "connection_changed_at", None)),
    )


async def check_target_unchanged_before_handler(
    operator: Operator,
    target: Any,
) -> str | None:
    """Reload *target* from the database and return a refusal status if it changed.

    Returns:
        ``None`` when *target* is unchanged and still in *operator*'s view (or
        is not a persisted ORM row).
        ``"gone"`` when the row was deleted or moved outside *operator*'s view.
        ``"changed"`` when the row is still in view but any decision field changed.
    """
    if target is None or not is_persisted_target(target):
        return None
    target_id = getattr(target, "id", None)
    if target_id is None:
        return None
    async with get_sessionmaker()() as session:
        live = await resolve_target_by_id(session, operator.tenant_id, target_id)
    if live is None:
        return "gone"
    if await seen_by_caller(operator, live) is None:
        return "gone"
    recorded_host = named_host(target)
    ignore_fqdn = recorded_host is not None
    if decision_target_snapshot(
        live, ignore_fqdn=ignore_fqdn, effective_fqdn=recorded_host
    ) != decision_target_snapshot(target, ignore_fqdn=ignore_fqdn, effective_fqdn=recorded_host):
        return "changed"
    return None
