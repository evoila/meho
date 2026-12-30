# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``search_operations`` with a ``group`` and no ``query``: list the group.

Small models often call ``search_operations`` with ``connector_id`` and
``group`` only: they picked a group and want to see what is in it. The
answer is the operations of that group in ``op_id`` order, with the same
fields as a search hit.

Nothing is ranked, so the outcome is ``listed`` and never ``matched``: the
first entry is not a suggestion to call it. An answer holds at most
``limit`` operations. When the group has more, ``operations_more`` says how
many were left out, so a cut list never reads as the whole group.

The rows follow the same rules as a search: the caller's tenant scope, only
operations that are on for the tenant and whose connector package is
installed, and only typed and multi-step operations when *typed_only* is
set (:mod:`._search_typed_first`).
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING, NamedTuple

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.db.models import EndpointDescriptor
from meho_backplane.operations._lookup import (
    enabled_for_tenant_clause,
    installed_owner_clause,
    visible_scope_clause,
)
from meho_backplane.operations._search import _FusedEntry, _hydrate_hits
from meho_backplane.operations._search_typed_first import TYPED_KINDS

if TYPE_CHECKING:
    from meho_backplane.operations.meta_tools import OperationSearchHit

__all__ = ["GroupListing", "group_listing_guidance", "list_group"]


class GroupListing(NamedTuple):
    """The operations of one group, and how many are not in the list."""

    hits: list[OperationSearchHit]
    #: Operations of the same kind that did not fit under ``limit``.
    left_out: int
    #: Raw operations that a typed-first listing does not show.
    hidden_raw: int


async def list_group(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    product: str,
    version: str,
    impl_id: str,
    group_id: uuid.UUID,
    limit: int,
    typed_only: bool,
) -> GroupListing:
    """Return the first *limit* operations of the group, ordered by ``op_id``."""
    in_group = (
        visible_scope_clause(
            EndpointDescriptor,
            tenant_id=tenant_id,
            product=product,
            version=version,
            impl_id=impl_id,
        ),
        EndpointDescriptor.product == product,
        EndpointDescriptor.version == version,
        EndpointDescriptor.impl_id == impl_id,
        EndpointDescriptor.group_id == group_id,
        enabled_for_tenant_clause(tenant_id=tenant_id),
        installed_owner_clause(),
    )
    is_typed = EndpointDescriptor.source_kind.in_(TYPED_KINDS)
    shown = (*in_group, is_typed) if typed_only else in_group

    count = select(func.count(EndpointDescriptor.id))
    everything = int((await session.execute(count.where(*in_group))).scalar_one())
    total = (
        int((await session.execute(count.where(*shown))).scalar_one()) if typed_only else everything
    )
    ids = (
        (
            await session.execute(
                select(EndpointDescriptor.id)
                .where(*shown)
                .order_by(EndpointDescriptor.op_id, EndpointDescriptor.id)
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    hits: list[OperationSearchHit] = []
    if ids:
        # An entry starts with no score, and a listing never shows the score fields.
        hits = await _hydrate_hits(
            session, [_FusedEntry(row_id) for row_id in ids], tenant_id=tenant_id
        )
    # The counts are separate reads: a change in between must not give a number below 0.
    return GroupListing(
        hits=hits,
        left_out=max(total - len(hits), 0),
        hidden_raw=max(everything - total, 0),
    )


def group_listing_guidance(
    *, shown: int, left_out: int, limit: int, limit_max: int
) -> tuple[str, list[str]]:
    """Return ``(advisory, narrowing)`` for a listing; *shown* ``0`` means an empty group."""
    if shown == 0:
        return (
            "This group has no operation to show. Do not call an operation that "
            "this answer did not return.",
            ["Search with a `query` and without `group`."],
        )
    advisory = (
        "No `query` was given, so these are the operations of the group in `op_id` "
        "order, not ranked. Choose one by its `summary`, then call "
        "`search_operations` with its `op_id` to read its contract."
    )
    if left_out == 0:
        return advisory, []
    narrowing = ["Add a `query` to find an operation that is not shown."]
    if limit < limit_max:
        narrowing.append(f"Raise `limit` (at most {limit_max}) to show more.")
    return f"{advisory} The list is not complete: {left_out} more are not shown.", narrowing
