# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Build the error for a descriptor lookup miss in dispatch and preview (#4031).

``dispatch`` and ``preview_dispatch`` both look up the descriptor for
*(connector_id, op_id)* first. When nothing matches, they call
:func:`op_miss_result`, which tells the two failure cases apart:

* ``unknown_connector`` -- the connector id matches no connector the
  caller can see (no operation rows, no registered class). Same test the
  ``list_operation_groups`` / ``search_operations`` meta-tools use. The
  error names up to 5 close ids (``extras.did_you_mean``, #4136).
* ``operation_left_out`` -- registration left the op out at this start,
  because a mark in its code is not allowed (a mark that does not fit its
  risk level, or a delete with no ``cannot_be_undone`` answer), and the
  caller can see no row of other code under the same key
  (:mod:`meho_backplane.operations._left_out`). Also when no row is stored.
* ``connector_package_not_installed`` -- the enabled op exists, but the
  connector package that wrote it is not installed (#5037).
* ``connector_code_not_installed`` -- the code of the connector is not in
  this MEHO: its rows have no package name, no handler imports and no
  class resolves (#5585).
* ``license_read_off`` -- the op is an ingested read of licence keys
  (``GET:/v1/license-keys``) and the caller can see its row, but the row
  is off. MEHO keeps such a read off
  (:mod:`meho_backplane.operations.license_reads`), so the answer is the
  same one a call of the row turned on gets, and it names the hand-written
  licence read to use. A row the caller cannot see stays unknown.
* ``unknown_op`` -- the connector exists but has no such enabled op. The
  error names the other caller-visible connectors that have the op
  (``extras.connectors_with_op``), or points at ``search_operations``
  when there are none. When the call has a target, a connector whose
  catalog check refuses that target is not named (#5069), so the error
  never sends the caller to a connector that would refuse the call.

For a hosted agent with a connector list, both lists of names keep only
connectors in its list
(:data:`~meho_backplane.operations._target_connector_limit.allowed_connectors_var`).

The extra lookups run only on this error path; a successful dispatch
never pays for them.
"""

from __future__ import annotations

import time
from typing import Any
from uuid import UUID

from meho_backplane.connectors import OperationResult
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import EndpointDescriptor
from meho_backplane.operations._catalog_guard import catalog_refuses_target
from meho_backplane.operations._code_presence import (
    connector_code_missing,
    result_connector_code_not_installed,
)
from meho_backplane.operations._errors import (
    result_connector_package_not_installed,
    result_license_read_off,
    result_operation_left_out,
    result_unknown_connector,
    result_unknown_op,
)
from meho_backplane.operations._left_out import left_out_op
from meho_backplane.operations._lookup import (
    close_connector_ids,
    connector_class_registered,
    connector_exists,
    count_known_ops,
    descriptor_exists_any_state,
    find_connectors_with_op,
    find_uninstalled_package_owner,
)
from meho_backplane.operations._target_connector_limit import allowed_connectors_var
from meho_backplane.operations.license_reads import is_license_read_op_id

__all__ = ["op_miss_result"]


async def op_miss_result(
    *,
    tenant_id: UUID,
    connector_id: str,
    op_id: str,
    triple: tuple[str, str, str],
    started: float,
    target: Any = None,
) -> OperationResult:
    """Return the error result for a descriptor lookup miss.

    *triple* is the parsed *(product, version, impl_id)* of
    *connector_id*. *started* is the caller's ``time.monotonic()`` start
    mark, used for ``duration_ms``. *target* is the call's target, or
    ``None``; with a target, connectors that refuse it are not named.
    """
    product, version, impl_id = triple
    left_out = left_out_op(product=product, version=version, impl_id=impl_id, op_id=op_id)
    if left_out is not None and not await descriptor_exists_any_state(
        tenant_id=tenant_id, product=product, version=version, impl_id=impl_id, op_id=op_id
    ):
        return result_operation_left_out(
            op_id, connector_id, left_out.owner_package, _elapsed_ms(started)
        )
    package = await find_uninstalled_package_owner(
        tenant_id=tenant_id, product=product, version=version, impl_id=impl_id, op_id=op_id
    )
    if package is not None:
        return result_connector_package_not_installed(
            op_id, connector_id, package, _elapsed_ms(started)
        )
    async with get_sessionmaker()() as session:
        code_missing = await connector_code_missing(
            session, tenant_id=tenant_id, product=product, version=version, impl_id=impl_id
        )
    if code_missing:
        return result_connector_code_not_installed(op_id, connector_id, _elapsed_ms(started))
    # An ingested read of licence keys is off after the ingest, and
    # ``enable-reads`` leaves it off. Its op id has the ``METHOD:/path``
    # shape of an ingested row. When the caller can see the row (same
    # tenant scope as the lookup), the answer is ``license_read_off``, the
    # same one the row turned on gets in ``dispatch``.
    if is_license_read_op_id(op_id) and await descriptor_exists_any_state(
        tenant_id=tenant_id, product=product, version=version, impl_id=impl_id, op_id=op_id
    ):
        return result_license_read_off(op_id, _elapsed_ms(started))
    known_op_count = await count_known_ops(
        tenant_id=tenant_id, product=product, version=version, impl_id=impl_id
    )
    if (
        known_op_count == 0
        and not await connector_exists(
            tenant_id=tenant_id, product=product, version=version, impl_id=impl_id
        )
        and not connector_class_registered(product=product, version=version, impl_id=impl_id)
    ):
        did_you_mean = await close_connector_ids(tenant_id=tenant_id, connector_id=connector_id)
        return result_unknown_connector(
            connector_id, op_id, _elapsed_ms(started), did_you_mean=_within_limit(did_you_mean)
        )

    def refuses_target(row: EndpointDescriptor) -> bool:
        return catalog_refuses_target(
            product=row.product,
            version=row.version,
            impl_id=row.impl_id,
            source_kind=row.source_kind,
            target=target,
        )

    others = await find_connectors_with_op(
        tenant_id=tenant_id,
        op_id=op_id,
        exclude=triple,
        skip=refuses_target if target is not None else None,
    )
    return result_unknown_op(
        op_id,
        known_op_count,
        _elapsed_ms(started),
        connector_id=connector_id,
        connectors_with_op=_within_limit(others),
    )


def _within_limit(connector_ids: list[str]) -> list[str]:
    """*connector_ids* without the ones outside a bound connector list."""
    allowed = allowed_connectors_var.get()
    if allowed is None:
        return connector_ids
    return [cid for cid in connector_ids if cid in allowed]


def _elapsed_ms(started: float) -> float:
    return (time.monotonic() - started) * 1000
