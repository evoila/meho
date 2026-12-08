# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""``GET /api/v1/connectors/imported-groups``.

One read lists every operation group that holds an imported operation, with
its confirmation and its counts. An operator sees at once which groups still
wait: a group with no confirmation, or with an operation whose stored facts
are empty (``undeclared_op_count``). Per connector, the read also counts the
imported operations that are in no group, and the ones of them whose stored
facts are empty.

The role is the one of the connector review read (Operator). The caller sees
the install's connectors and the connectors of its own tenant. See
``docs/codebase/spec-ingestion.md``, "Confirm the attributes of a group".
"""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, ConfigDict, Field

from meho_backplane.auth.operator import Operator, TenantRole
from meho_backplane.auth.rbac import require_role
from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.operations.ingest._llm_grouping_internals import build_connector_id
from meho_backplane.operations.ingest.api_schemas import ConnectorScope
from meho_backplane.operations.ingest.imported_groups import imported_counts

__all__ = [
    "ImportedConnectorRow",
    "ImportedGroupRow",
    "ImportedGroupsResponse",
    "list_imported_groups_endpoint",
    "router",
]

router = APIRouter(prefix="/api/v1/connectors", tags=["connectors"])

_require_operator = Depends(require_role(TenantRole.OPERATOR))


#: The text of the ``product`` field of a row.
_PRODUCT_TEXT = (
    "The product the rows are stored under. A tenant's old copy of a connector "
    "under a former product name has the same connector_id and scope as the "
    "current copy; this field tells the two apart."
)


class ImportedGroupRow(BaseModel):
    """One group that holds an imported operation."""

    model_config = ConfigDict(frozen=True)

    connector_id: str
    product: str = Field(description=_PRODUCT_TEXT)
    scope: ConnectorScope
    group_key: str
    name: str
    review_status: str
    attributes_confirmed_by: str | None
    attributes_confirmed_at: datetime | None
    imported_op_count: int
    enabled_op_count: int
    undeclared_op_count: int


class ImportedConnectorRow(BaseModel):
    """One connector with an imported operation: how many are in no group."""

    model_config = ConfigDict(frozen=True)

    connector_id: str
    product: str = Field(description=_PRODUCT_TEXT)
    scope: ConnectorScope
    ungrouped_imported_op_count: int
    ungrouped_undeclared_op_count: int = Field(
        description=(
            "The imported operations in no group with an empty stored fact. Every "
            "call of such an operation waits for a person until an Admin confirms "
            "the line 'Operations in no group' in the console review drawer."
        )
    )


class ImportedGroupsResponse(BaseModel):
    """The groups (``items``) and, per connector, the imported operations in no group."""

    model_config = ConfigDict(frozen=True)

    items: list[ImportedGroupRow]
    connectors: list[ImportedConnectorRow]


def _scope(tenant_id: UUID | None) -> ConnectorScope:
    return "builtin" if tenant_id is None else "tenant"


@router.get("/imported-groups", response_model=ImportedGroupsResponse)
async def list_imported_groups_endpoint(
    connector_id: str | None = Query(
        default=None,
        description=(
            "Only the groups of this connector: the id must equal, character "
            "for character, the connector_id this read lists."
        ),
    ),
    unconfirmed: bool = Query(
        default=False,
        description=(
            "Only the groups that still wait: no confirmation, or at least one "
            "imported operation whose stored facts are empty."
        ),
    ),
    operator: Operator = _require_operator,
) -> ImportedGroupsResponse:
    """List every group with an imported operation, its confirmation and its counts.

    ``enabled_op_count`` counts the imported operations of the group whose
    ``is_enabled`` is true, the value the connector review read shows as
    ``is_enabled``; a tenant's own setting for a built-in operation is not
    part of it. ``undeclared_op_count`` counts the imported operations of the
    group with an empty stored fact; every call of such an operation waits
    for a person. ``attributes_confirmed_at`` is a UTC time with its offset.
    ``connectors`` holds, per connector, the imported operations in no group
    and, in ``ungrouped_undeclared_op_count``, the ones of them with an empty
    stored fact.
    The answer is not paged.
    """
    async with get_sessionmaker()() as session:
        counts = await imported_counts(
            session, tenant_id=operator.tenant_id, connector_id=connector_id
        )
    groups = counts.groups
    if unconfirmed:
        groups = [
            g for g in groups if g.attributes_confirmed_by is None or g.undeclared_op_count > 0
        ]
    return ImportedGroupsResponse(
        items=[
            ImportedGroupRow(
                connector_id=build_connector_id(g.product, g.version, g.impl_id),
                product=g.product,
                scope=_scope(g.tenant_id),
                group_key=g.group_key,
                name=g.name,
                review_status=g.review_status,
                attributes_confirmed_by=g.attributes_confirmed_by,
                attributes_confirmed_at=g.attributes_confirmed_at,
                imported_op_count=g.imported_op_count,
                enabled_op_count=g.enabled_op_count,
                undeclared_op_count=g.undeclared_op_count,
            )
            for g in groups
        ],
        connectors=[
            ImportedConnectorRow(
                connector_id=build_connector_id(c.product, c.version, c.impl_id),
                product=c.product,
                scope=_scope(c.tenant_id),
                ungrouped_imported_op_count=c.ungrouped_imported_op_count,
                ungrouped_undeclared_op_count=c.ungrouped_undeclared_op_count,
            )
            for c in counts.connectors
        ],
    )
