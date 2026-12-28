# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Name the targets a caller can use in a ``target_required`` answer.

A model that left out ``target`` often sent the same call again, because the
answer did not say which names exist. :func:`with_available_targets` adds up
to :data:`AVAILABLE_TARGETS_MAX` names to the answer:

* only live targets of the caller's own tenant, inside the bound view of the
  caller (:func:`~meho_backplane.targets.caller_view.rows_in_view`: the MCP
  profile and a hosted agent's connector list) and inside the read scope of a
  service login;
* only targets of the operation's product, without those whose connector
  cannot run the operation when the operation is known.

The answer stays a refusal. MEHO never picks a target for the caller, and the
names do not go into the audit row. When MEHO cannot read the targets, the
answer keeps its old text and has no ``available_targets``, so a failed read
never looks like "there is no target".
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, Final

import structlog
from sqlalchemy import select

from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import EndpointDescriptor
from meho_backplane.db.models import Target as TargetORM
from meho_backplane.operations._target_connector_match import target_connector_mismatch
from meho_backplane.operations.service_read_scopes import split_by_read_scope
from meho_backplane.targets.caller_view import rows_in_view

if TYPE_CHECKING:
    from meho_backplane.auth.operator import Operator
    from meho_backplane.connectors import OperationResult

__all__ = ["AVAILABLE_TARGETS_MAX", "with_available_targets"]

_log = structlog.get_logger(__name__)

#: The most names one answer holds. ``list_targets`` shows the rest.
AVAILABLE_TARGETS_MAX: Final = 10
#: How many target rows one read takes.
_READ_ROWS: Final = 200


async def with_available_targets(
    result: OperationResult,
    *,
    operator: Operator,
    product: str,
    descriptor: EndpointDescriptor | None = None,
) -> OperationResult:
    """*result* with the target names the caller can use, when it is ``target_required``.

    Any other *result* comes back as it is. ``extras`` gets
    ``available_targets`` (names, in order) and
    ``available_targets_incomplete`` (``True`` when more exist). With at
    least one name, ``error`` lists the names too.
    """
    if result.extras.get("error_code") != "target_required":
        return result
    try:
        names = await _usable_names(operator, product, descriptor)
    except Exception:
        # The refusal stands without the names: a failed read must neither
        # replace it nor look like an empty list.
        _log.warning("available_targets_read_failed", exc_info=True)
        return result
    shown = names[:AVAILABLE_TARGETS_MAX]
    incomplete = len(names) > len(shown)
    update: dict[str, Any] = {
        "extras": {
            **result.extras,
            "available_targets": shown,
            "available_targets_incomplete": incomplete,
        }
    }
    if shown:
        listed = ", ".join(json.dumps(name, ensure_ascii=False) for name in shown)
        more = " More exist: call list_targets to see all." if incomplete else ""
        update["error"] = (
            "target_required: this operation needs a target; call again with "
            f"`target` set to one of these names: {listed}.{more}"
        )
    return result.model_copy(update=update)


async def _usable_names(
    operator: Operator, product: str, descriptor: EndpointDescriptor | None
) -> list[str]:
    """The names of the usable targets, by name; one more than an answer shows at most.

    Reads on past the rows the caller may not use until it has enough names
    or the targets end, so a hidden target never shortens the list.
    """
    names: list[str] = []
    last: str | None = None
    while True:
        stmt = select(TargetORM).where(
            TargetORM.tenant_id == operator.tenant_id,
            TargetORM.product == product,
            TargetORM.deleted_at.is_(None),
        )
        if last is not None:
            stmt = stmt.where(TargetORM.name > last)
        async with get_sessionmaker()() as session:
            rows = list(
                (await session.execute(stmt.order_by(TargetORM.name).limit(_READ_ROWS)))
                .scalars()
                .all()
            )
        usable = await rows_in_view(rows)
        scoped = await split_by_read_scope(operator, usable)
        if scoped is not None:
            usable = scoped[0]
        names.extend(
            row.name
            for row in usable
            if descriptor is None or target_connector_mismatch(descriptor, row) is None
        )
        if len(names) > AVAILABLE_TARGETS_MAX or len(rows) < _READ_ROWS:
            return names[: AVAILABLE_TARGETS_MAX + 1]
        last = rows[-1].name
