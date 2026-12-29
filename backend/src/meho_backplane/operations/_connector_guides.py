# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Pick the connector guides that fit a caller and put them into an answer.

A guide is a how-to page that ships in a connector folder
(:mod:`meho_backplane.connectors.guides`). An agent gets it in two places:

* ``list_operation_groups`` has ``agent_guide`` on its first page
  (:func:`agent_guide_block`), under :data:`GUIDE_BLOCK_MAX_BYTES`;
* the MCP resource ``meho://connectors/{connector_id}/guide`` has the same
  guides with every text whole (:mod:`meho_backplane.mcp.resources.connector_guide`).

Which guides fit (:func:`guides_for_connector`):

* the guide names the product of the connector;
* the version fits. The versions are the ones of the caller's own targets
  that this connector serves. When none of them has a known version, it is
  the version in the connector id, so ``vmware-rest-9.0`` counts as 9.0 and
  ``k8s-1.x`` as unknown. An unknown version fits only ``"*"``;
* every other connector the guide names is installed, in the caller's scope,
  and its version fits by the same rule.

Only what the caller may see counts. Another tenant's targets and connectors
never change the answer, and neither do the ones outside the connector list
of the session's tool profile or of a hosted agent
(:mod:`meho_backplane.targets.caller_view`), or the targets outside the read
scope of a service login (:mod:`meho_backplane.operations.service_read_scopes`).

A guide file that cannot be read is an error, never "no guide". The listing
still answers and says so in ``agent_guide.error``; the resource read fails.
"""

from __future__ import annotations

import functools
from collections.abc import Callable
from typing import Any, Final
from urllib.parse import quote

import structlog
from packaging.version import InvalidVersion, Version
from sqlalchemy import or_, select

from meho_backplane.auth.operator import Operator
from meho_backplane.connectors.guides import (
    Guide,
    GuideError,
    discover_connector_guides,
    filter_guides_for_estate,
)
from meho_backplane.connectors.resolver import (
    _parse_version,
    connector_serves_target,
    resolve_target_version,
)
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import EndpointDescriptor, Target
from meho_backplane.mcp.profiles import profile_admits_connector
from meho_backplane.operations._code_presence import connector_code_missing
from meho_backplane.operations._group_listing_operations import compact_size
from meho_backplane.operations._lookup import (
    connector_key,
    installed_owner_clause,
    visible_scope_clause,
)
from meho_backplane.operations._target_connector_limit import (
    allowed_connectors_var,
    restore_saved_ingest_profiles_for,
)
from meho_backplane.operations.service_read_scopes import targets_in_read_scope
from meho_backplane.targets.caller_view import caller_view, rows_in_view

__all__ = [
    "AGENT_GUIDE_LINE",
    "GUIDE_BLOCK_MAX_BYTES",
    "GUIDE_ERROR_TEXT",
    "agent_guide_block",
    "fit_guides",
    "guide_uri",
    "guides_for_connector",
    "shipped_guides",
]

_log = structlog.get_logger(__name__)

#: ``agent_guide`` in the group listing, as compact JSON, stays under this
#: many bytes. The listing has 12 KB, so groups always have room next to it.
GUIDE_BLOCK_MAX_BYTES: Final[int] = 4 * 1024

#: The line about ``agent_guide`` in the tool description.
AGENT_GUIDE_LINE: Final[str] = " If `agent_guide` is set, read it first."

#: What ``agent_guide.error`` and a failed resource read say. The file name and
#: the reason go to the log.
GUIDE_ERROR_TEXT: Final[str] = (
    "MEHO could not read the connector guides. The operations still work. "
    "Tell your MEHO admin: the server log names the file."
)

_Triple = tuple[str, str, str]


@functools.cache
def shipped_guides() -> tuple[Guide, ...]:
    """Every guide in the connector folders, by ID; read once per process.

    Raises :class:`GuideError` for a bad file. An error is not kept, so the
    next call tries again.
    """
    return tuple(sorted(discover_connector_guides(), key=lambda guide: guide.id))


def guide_uri(connector_id: str) -> str:
    """The MCP resource that has the guides of *connector_id* whole."""
    return f"meho://connectors/{quote(connector_id, safe='')}/guide"


async def guides_for_connector(
    operator: Operator, *, product: str, version: str, impl_id: str
) -> list[Guide]:
    """Return the guides that fit this connector for *operator*.

    The caller has already checked that the operator can see the connector
    and that its code is installed. No database read runs for a connector
    that no guide names. Raises :class:`GuideError` for a bad guide file.
    """
    named = [
        guide
        for guide in shipped_guides()
        if any(entry.connector == product for entry in guide.applies_to)
    ]
    if not named:
        return []
    others = {entry.connector for guide in named for entry in guide.applies_to} - {product}
    asked = (product, version, impl_id)
    connectors = {asked, *await _visible_connectors(operator, others)}
    targets = await _targets(operator, {product, *others})
    versions: dict[str, set[str | None]] = {}
    for triple in connectors:
        versions.setdefault(triple[0], set()).update(_versions(triple, targets))
    return filter_guides_for_estate(named, versions.keys(), versions)


async def _visible_connectors(operator: Operator, products: set[str]) -> list[_Triple]:
    """The installed connectors of *products* that this session may use."""
    if not products:
        return []
    row = EndpointDescriptor
    allowed = allowed_connectors_var.get()
    found: list[_Triple] = []
    async with get_sessionmaker()() as session:
        stmt = (
            select(row.product, row.version, row.impl_id)
            .where(
                row.product.in_(products),
                or_(row.tenant_id.is_(None), row.tenant_id == operator.tenant_id),
            )
            .distinct()
        )
        for product, version, impl_id in (await session.execute(stmt)).all():
            triple = {"product": product, "version": version, "impl_id": impl_id}
            key = connector_key(**triple)
            if not profile_admits_connector(operator.mcp_tool_profile, key):
                continue
            if allowed is not None and key not in allowed:
                continue
            installed = (
                select(row.id)
                .where(
                    row.product == product,
                    row.version == version,
                    row.impl_id == impl_id,
                    visible_scope_clause(row, tenant_id=operator.tenant_id, **triple),
                    installed_owner_clause(),
                )
                .limit(1)
            )
            if (await session.execute(installed)).first() is None:
                continue
            if await connector_code_missing(session, tenant_id=operator.tenant_id, **triple):
                continue
            found.append((product, version, impl_id))
    return found


async def _targets(operator: Operator, products: set[str]) -> list[Target]:
    """The live targets of *products* that the operator may see and read."""
    async with get_sessionmaker()() as session:
        stmt = select(Target).where(
            Target.tenant_id == operator.tenant_id,
            Target.product.in_(products),
            Target.deleted_at.is_(None),
        )
        targets = list((await session.execute(stmt)).scalars().all())
    with caller_view(operator):
        visible = await rows_in_view(targets)
    visible, _, _ = await targets_in_read_scope(operator, visible)
    await restore_saved_ingest_profiles_for(visible)
    return visible


def _versions(triple: _Triple, targets: list[Target]) -> set[str | None]:
    """The versions that count for one connector (see the module docstring)."""
    known: set[str | None] = {
        str(parsed)
        for target in targets
        if connector_serves_target(*triple, target)
        and (parsed := _parse_version(resolve_target_version(target))) is not None
    }
    return known or {_exact_version(triple[1])}


def _exact_version(version: str) -> str | None:
    """*version* of a connector id, or ``None`` for a line such as ``1.x``."""
    try:
        return str(Version(version))
    except InvalidVersion:
        return None


def _entry(guide: Guide, *, body: bool) -> dict[str, Any]:
    return {
        "id": guide.id,
        "title": guide.title,
        "when_to_use": guide.when_to_use,
        "applies_to": [
            {"connector": entry.connector, "versions": entry.versions} for entry in guide.applies_to
        ],
        "body": guide.body if body else None,
    }


def fit_guides(
    answer: dict[str, Any],
    guides: list[Guide],
    max_bytes: int,
    *,
    size: Callable[[dict[str, Any]], int] = compact_size,
) -> dict[str, Any]:
    """Return *answer* with as much of *guides* as fits under *max_bytes*.

    *size* counts the bytes of an answer the way its reader gets it.

    A text is whole or ``null``, never cut: half a recipe can be harmful.
    First every guide is named, then the texts go in by ID while they fit.
    ``guides_more`` counts the guides that are not even named.
    """
    fitted = {**answer, "guides": [], "guides_more": len(guides)}
    for guide in guides:
        fitted["guides"].append(_entry(guide, body=False))
        if size(fitted) >= max_bytes:
            fitted["guides"].pop()
            break
    fitted["guides_more"] = len(guides) - len(fitted["guides"])
    if not fitted["guides_more"]:
        del fitted["guides_more"]
    for index in range(len(fitted["guides"])):
        fitted["guides"][index] = _entry(guides[index], body=True)
        if size(fitted) >= max_bytes:
            fitted["guides"][index] = _entry(guides[index], body=False)
    return fitted


async def agent_guide_block(
    operator: Operator, connector_id: str, *, product: str, version: str, impl_id: str
) -> dict[str, Any] | None:
    """The ``agent_guide`` of the group listing, or ``None`` when no guide fits."""
    answer = {"uri": guide_uri(connector_id)}
    try:
        guides = await guides_for_connector(
            operator, product=product, version=version, impl_id=impl_id
        )
    except GuideError as exc:
        _log.error("connector_guides_unreadable", source=exc.source, reason=exc.reason)
        return {**answer, "error": GUIDE_ERROR_TEXT}
    return fit_guides(answer, guides, GUIDE_BLOCK_MAX_BYTES) if guides else None
