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
* only targets of the operation's product, without those whose connector or
  version cannot run the operation.

The answer stays a refusal. MEHO never picks a target for the caller, and the
names do not go into the audit row. When MEHO cannot read the targets, or
does not find the operation, the answer keeps its old text and has no
``available_targets``, so a failed read never looks like "there is no
target".
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, Final

import structlog
from sqlalchemy import select

from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import EndpointDescriptor
from meho_backplane.db.models import Target as TargetORM
from meho_backplane.operations._lookup import lookup_descriptor, parse_connector_id
from meho_backplane.operations._target_connector_match import target_connector_mismatch
from meho_backplane.operations._target_version_range import version_outside_range
from meho_backplane.operations.card_reads import one_request
from meho_backplane.operations.service_read_scopes import split_by_read_scope
from meho_backplane.targets.caller_view import rows_in_view

if TYPE_CHECKING:
    from meho_backplane.auth.operator import Operator
    from meho_backplane.connectors import OperationResult

__all__ = [
    "AVAILABLE_TARGETS_MAX",
    "with_available_targets",
    "with_available_targets_of_call",
]

_log = structlog.get_logger(__name__)

#: The most names one answer holds. ``list_targets`` shows the rest.
AVAILABLE_TARGETS_MAX: Final = 10
#: How many target rows one read takes.
_READ_ROWS: Final = 200
#: The most reads one answer makes. A refused call must stay cheap, also when
#: the caller may use almost none of many targets.
_MAX_READS: Final = 5


async def with_available_targets_of_call(
    result: OperationResult, *, operator: Operator, connector_id: str, op_id: str
) -> OperationResult:
    """:func:`with_available_targets` for a call whose operation is not looked up yet.

    An empty ``target`` (``""``, ``{}``, no ``name``) is refused before the
    dispatcher looks the operation up. The names are left out when MEHO does
    not find the operation, and when the operation runs without a target:
    then the answer says that ``target`` can be left out.
    """
    if result.extras.get("error_code") != "target_required":
        return result
    # Imported here: the dispatcher step imports this module.
    from meho_backplane.operations._dispatch.find_operation import descriptor_requires_target

    product, version, impl_id = parse_connector_id(connector_id)
    try:
        descriptor = await lookup_descriptor(
            tenant_id=operator.tenant_id,
            product=product,
            version=version,
            impl_id=impl_id,
            op_id=op_id,
        )
    except Exception as exc:
        _log.warning("available_targets_operation_read_failed", error_type=type(exc).__name__)
        return result
    if descriptor is None:
        return result
    if not descriptor_requires_target(descriptor):
        return result.model_copy(
            update={
                "error": (
                    "target_required: the `target` you sent has no name, and this operation "
                    "does not need a target; call again without `target`, or with a target name"
                )
            }
        )
    return await with_available_targets(result, operator=operator, descriptor=descriptor)


async def with_available_targets(
    result: OperationResult,
    *,
    operator: Operator,
    descriptor: EndpointDescriptor,
) -> OperationResult:
    """*result* with the target names for *descriptor*, when it is ``target_required``.

    Any other *result* comes back as it is. ``extras`` gets
    ``available_targets`` (names, in order) and
    ``available_targets_incomplete`` (``True`` when there can be more). With at
    least one name, ``error`` lists the names too.
    """
    if result.extras.get("error_code") != "target_required":
        return result
    try:
        with one_request():  # the read scope of a service login is read once
            names, incomplete = await _usable_names(operator, descriptor)
    except Exception as exc:
        # The refusal stands without the names: a failed read must neither
        # replace it nor look like an empty list. Only the kind of the error
        # is logged: its text can hold connection details.
        _log.warning("available_targets_read_failed", error_type=type(exc).__name__)
        return result
    update: dict[str, Any] = {
        "extras": {
            **result.extras,
            "available_targets": names,
            "available_targets_incomplete": incomplete,
        }
    }
    if names:
        listed = ", ".join(json.dumps(name, ensure_ascii=False) for name in names)
        more = " There can be more: call list_targets to see all." if incomplete else ""
        update["error"] = (
            "target_required: this operation needs a target; call again with "
            f"`target` set to one of these names: {listed}.{more}"
        )
    return result.model_copy(update=update)


async def _usable_names(
    operator: Operator, descriptor: EndpointDescriptor
) -> tuple[list[str], bool]:
    """The names of the usable targets, in order, and whether there can be more.

    Reads on past the rows the caller may not use until it has enough names,
    the targets end, or it made :data:`_MAX_READS` reads. A read that stops
    early says that there can be more, also when it found no name.
    """
    names: list[str] = []
    last: str | None = None
    for _ in range(_MAX_READS):
        stmt = select(TargetORM).where(
            TargetORM.tenant_id == operator.tenant_id,
            TargetORM.product == descriptor.product,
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
            if target_connector_mismatch(descriptor, row) is None
            and version_outside_range(row) is None
        )
        if len(names) > AVAILABLE_TARGETS_MAX:
            return names[:AVAILABLE_TARGETS_MAX], True
        if len(rows) < _READ_ROWS:
            return names, False
        last = rows[-1].name
    return names, True
