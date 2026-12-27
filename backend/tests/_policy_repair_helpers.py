# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Damaged stored policies, and where a stored value may never show up.

Used by ``test_api_v1_policy_repair.py`` and ``test_ui_policy_repair.py``.
Fixture values are made up.
"""

from __future__ import annotations

import uuid
from typing import Any, Final

from sqlalchemy import delete, select

from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import Base, TenantPolicy

SECRET: Final = "made-up-stored-value"

#: The file that repairs a policy, in both scopes.
REPAIR: Final = "policy: v1\ndescription: Repaired\nclassifications: []\n"
REPAIRED: Final[dict[str, Any]] = {"description": "Repaired", "classifications": []}

#: Stored values that are no policy at all.
SHAPES: Final[dict[str, Any]] = {
    "null": None,
    "false": False,
    "true": True,
    "zero": 0,
    "number": 7,
    "empty list": [],
    "list": [SECRET],
    "text": SECRET,
}

#: Mappings with a part that MEHO cannot read, and that place in words.
PARTS: Final[dict[str, tuple[dict[str, Any], str]]] = {
    "unknown part": ({SECRET: SECRET}, "a part with a name that MEHO does not know"),
    "description": ({"description": {SECRET: SECRET}}, "`description`"),
    "taxonomy text": ({"taxonomy": SECRET}, "`taxonomy`"),
    "taxonomy number": ({"taxonomy": {"categories": 7, "default": SECRET}}, "`taxonomy`"),
    "taxonomy map": ({"taxonomy": {"categories": {SECRET: 1}}}, "`taxonomy`"),
    "classifications number": ({"classifications": 7}, "`classifications`"),
    "classification text": ({"classifications": [SECRET]}, "`classifications[0]`"),
    "classification risk": (
        {"classifications": [{"match": {"op": "x"}, "risk": SECRET}]},
        "`classifications[0]`",
    ),
    "routing number": ({"routing": 7}, "`routing`"),
    "routing text": ({"routing": [SECRET]}, "`routing[0]`"),
    "bindings text": ({"bindings": SECRET}, "`bindings`"),
    "binding text": ({"bindings": [SECRET]}, "`bindings[0]`"),
    "limits text": ({"limits": SECRET}, "`limits`"),
    "limits level": ({"limits": {"personal_agent": SECRET}}, "`limits`"),
    "agents text": ({"agents": SECRET}, "`agents`"),
    "agents rule": ({"agents": [{"name": SECRET, "caller": SECRET}]}, "`agents`"),
    "approvals text": ({"approvals": SECRET}, "`approvals`"),
    "approvals role": ({"approvals": {"levels": {"dangerous": SECRET}}}, "`approvals`"),
}


async def store(tenant_id: uuid.UUID | None, document: Any) -> None:
    """Write the policy row of *tenant_id* (``None``: the install) by hand, as damage does."""
    async with get_sessionmaker()() as session, session.begin():
        await session.execute(
            delete(TenantPolicy).where(TenantPolicy.tenant_id.is_not_distinct_from(tenant_id))
        )
        session.add(TenantPolicy(tenant_id=tenant_id, document=document, set_by_sub="damage"))


async def stored(tenant_id: uuid.UUID | None) -> Any:
    """The stored value of the one policy row of *tenant_id*."""
    async with get_sessionmaker()() as session:
        found = await session.scalars(
            select(TenantPolicy).where(TenantPolicy.tenant_id.is_not_distinct_from(tenant_id))
        )
        return found.one().document


async def tables_with_the_secret() -> set[str]:
    """Each table that holds the secret: audit, approvals, history, traces and all others."""
    found: set[str] = set()
    async with get_sessionmaker()() as session:
        for table in Base.metadata.sorted_tables:
            rows = (await session.execute(select(table))).all()
            if SECRET in repr([tuple(row) for row in rows]):
                found.add(table.name)
    return found
