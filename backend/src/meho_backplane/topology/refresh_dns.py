# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Keep the known records of a DNS zone that a refresh could not read.

A DNS server's snapshot (bind9, Windows DNS) lists the zones it could not
read on its target node (``zones_skipped``). Without this step the refresh
would treat the names of such a zone as gone. :func:`keep_skipped_zone_records`
runs before the node pass:

* A name the snapshot holds gets back its stored records of the skipped
  zones, and the edges and links those records give.
* A name the snapshot does not hold, with a stored record of a skipped
  zone, is kept: it is not marked as removed, and its "last seen" time,
  its edges and its links stay as they are. Its stored records of a zone
  that was read are dropped, because that read showed they are gone. A
  name a person promoted (``source='curated'``) keeps its properties.

Only live ``dns-record`` rows of this target count, so a record of
another DNS server, or one an earlier refresh removed, never comes back.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.connectors._shared.dns_topology import (
    DNS_RECORD_KIND,
    DnsRecord,
    dns_records_of,
    records_of_zones,
    skipped_zones,
    with_kept_records,
)
from meho_backplane.connectors.schemas import TopologyHints
from meho_backplane.db.models import GraphHistoryChangeKind, GraphNode
from meho_backplane.topology.history import node_snapshot, record_node_change

__all__ = ["KeptDnsNames", "keep_skipped_zone_records"]


@dataclass(frozen=True)
class KeptDnsNames:
    """The snapshot to apply and the DNS names the refresh leaves as they are."""

    hints: TopologyHints
    #: ``(kind, name)`` to node id of each kept name.
    kept: dict[tuple[str, str], uuid.UUID] = field(default_factory=dict)
    #: How many kept names lost a record of a zone that was read.
    updated: int = 0


async def keep_skipped_zone_records(
    session: AsyncSession,
    hints: TopologyHints,
    *,
    tenant_id: uuid.UUID,
    target_id: uuid.UUID,
    scoped: bool,
    now: datetime,
    audit_id: uuid.UUID,
) -> KeptDnsNames:
    """Add back the stored records of skipped zones; name the DNS names to keep."""
    zones = skipped_zones(hints.nodes)
    if not zones:
        return KeptDnsNames(hints=hints)
    owned = (
        GraphNode.source_scope == f"target:{target_id}"
        if scoped
        else GraphNode.target_id == target_id
    )
    rows = (
        (
            await session.execute(
                select(GraphNode).where(
                    GraphNode.tenant_id == tenant_id,
                    GraphNode.kind == DNS_RECORD_KIND,
                    GraphNode.last_seen.is_not(None),
                    owned,
                )
            )
        )
        .scalars()
        .all()
    )
    read_names = {n.name for n in hints.nodes if n.kind == DNS_RECORD_KIND}
    extra: list[DnsRecord] = []
    kept: dict[tuple[str, str], uuid.UUID] = {}
    updated = 0
    for row in rows:
        records = records_of_zones(row.properties, zones)
        if not records:
            continue
        if row.name in read_names:
            extra.extend(dns_records_of(row.name, records))
            continue
        kept[(row.kind, row.name)] = row.id
        if row.source != "curated" and records != (row.properties or {}).get("records"):
            before = node_snapshot(row)
            row.properties = {**row.properties, "records": records}
            record_node_change(
                session,
                node_id=row.id,
                tenant_id=tenant_id,
                change_kind=GraphHistoryChangeKind.UPDATED,
                before=before,
                after=node_snapshot(row),
                audit_id=audit_id,
                valid_from=now,
            )
            updated += 1
    return KeptDnsNames(hints=with_kept_records(hints, extra), kept=kept, updated=updated)
