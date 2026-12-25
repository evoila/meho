# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""One Resource Graph query over a checked set of subscriptions.

:func:`read_over_set` is the shared engine of every Resource Graph read that
can cover more than the calling target's subscription. It:

1. checks the subscription set
   (:func:`~meho_backplane.connectors.azure._subscription_set.resolve_subscription_set`);
2. sends ``POST /providers/Microsoft.ResourceGraph/resources`` with
   ``subscriptions`` filled in by MEHO, at most :data:`GRAPH_BATCH_SIZE`
   subscriptions per query (Microsoft advises fewer than 300), and never with
   ``managementGroups``;
3. follows ``$skipToken`` page by page with
   :func:`~meho_backplane.connectors.azure._paging.read_graph_pages`, inside one
   limit of pages, rows and seconds for the whole read (the defaults of
   :class:`~meho_backplane.connectors.azure._paging.PageLimits`);
4. drops a row that names a subscription outside its batch. Azure should never
   send one; the check keeps the boundary even then;
5. returns the rows under ``value``, the ``subscriptions`` block, and every gap
   as a named omission in ``omissions: {count, items}``.

The omission kinds are ``subscriptions_denied``, ``page_failed``,
``subscription_limit`` (Azure's ``x-ms-tenant-subscription-limit-hit``: it
searched only the first 10,000 subscriptions), ``result_truncated`` (Resource
Graph cut the result and gave no ``$skipToken``), ``row_limit`` (the most rows
one stored result holds), ``page_limit``, ``time_limit`` and ``outside_set``.

Both blocks are objects, so the dispatcher's result reduction keeps them next
to the link to the stored result when the rows go behind it; an operation that
uses this engine names them in its ``result_objects`` hint.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from typing import TYPE_CHECKING, Any, Final

from meho_backplane.auth.operator import Operator
from meho_backplane.connectors.azure._paging import PageLimits, Pager, read_graph_pages
from meho_backplane.connectors.azure._subscription_set import (
    SetMember,
    SubscriptionSet,
    resolve_subscription_set,
)
from meho_backplane.connectors.azure.session import AzureTargetLike

if TYPE_CHECKING:
    from meho_backplane.connectors.azure.connector import AzureConnector

__all__ = ["GRAPH_BATCH_SIZE", "read_over_set"]

#: Most subscriptions in one Resource Graph query. Microsoft advises fewer than 300.
GRAPH_BATCH_SIZE: Final[int] = 250


async def read_over_set(
    connector: AzureConnector,
    operator: Operator,
    target: AzureTargetLike,
    names: Sequence[str],
    *,
    op_id: str,
    query: str,
    page_size: int | None = None,
    limits: PageLimits | None = None,
) -> dict[str, Any]:
    """Check the set named by *names*, run *query* over it, and return the result.

    A batch that Azure answers with an error is listed under ``failed``, and
    the read goes on with the next batch. When nothing could be read at all,
    the first such error is raised, so the caller gets Azure's reason (for
    example a query Resource Graph cannot parse) instead of an empty list.
    """
    subscription_set = await resolve_subscription_set(
        connector, operator, target, op_id=op_id, names=names
    )
    options: dict[str, Any] = {"resultFormat": "objectArray"}
    if page_size is not None:
        options["$top"] = page_size
    pager = Pager(limits)
    outside_rows = 0
    for ids, members in _batches(subscription_set.members):
        allowed = set(ids)

        def keep(row: object, allowed: set[str] = allowed) -> bool:
            nonlocal outside_rows
            outside = _outside(row, allowed)
            outside_rows += outside
            return not outside

        reason = await read_graph_pages(
            connector,
            target,
            {"query": query, "subscriptions": ids, "options": options},
            pager,
            operator=operator,
            keep=keep,
        )
        if reason is None:
            subscription_set.mark_completed(members)
        else:
            subscription_set.mark_failed(members, reason)
    subscription_set.bind_audit()
    if pager.first_error is not None and not pager.result.rows and not subscription_set.completed:
        raise pager.first_error
    return _result(pager, subscription_set, outside_rows)


def _batches(members: list[SetMember]) -> Iterator[tuple[list[str], list[SetMember]]]:
    """The members grouped by subscription ID, :data:`GRAPH_BATCH_SIZE` IDs per batch."""
    by_id: dict[str, list[SetMember]] = {}
    for member in members:
        by_id.setdefault(member.subscription_id, []).append(member)
    ids = list(by_id)
    for start in range(0, len(ids), GRAPH_BATCH_SIZE):
        batch = ids[start : start + GRAPH_BATCH_SIZE]
        yield batch, [member for sub_id in batch for member in by_id[sub_id]]


def _outside(row: object, allowed: set[str]) -> bool:
    """True when *row* names a subscription that is not in *allowed*."""
    value = row.get("subscriptionId") if isinstance(row, dict) else None
    return isinstance(value, str) and bool(value) and value.lower() not in allowed


def _result(pager: Pager, subscription_set: SubscriptionSet, outside_rows: int) -> dict[str, Any]:
    """The result of the read: rows, the ``subscriptions`` block and the omissions."""
    omissions = list(pager.result.omissions)
    if subscription_set.denied:
        count = len(subscription_set.denied)
        omissions.insert(
            0,
            {
                "kind": "subscriptions_denied",
                "count": count,
                "message": (
                    f"MEHO did not read {count} of the requested subscriptions; "
                    "subscriptions.denied names each one and the reason."
                ),
            },
        )
    if outside_rows:
        omissions.append(
            {
                "kind": "outside_set",
                "count": outside_rows,
                "message": (
                    "Azure sent rows of subscriptions that were not asked for. MEHO "
                    "dropped them, so they are not in the result."
                ),
            }
        )
    return {
        "value": pager.result.rows,
        "complete": not omissions,
        "pages_read": pager.result.pages,
        "subscriptions": subscription_set.as_block(),
        "omissions": {"count": len(omissions), "items": omissions},
    }
