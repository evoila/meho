# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Who may import an API file, under which name, and who switches imported operations on.

These rules hold on every path of an import (REST, MCP and the command
line, which uses REST). They have no switch.

* **Only a person imports.** An agent login, a service login and a
  hosted agent run are refused before anything is stored
  (:func:`import_requester_refusal`). The same holds for switching
  imported operations on (``enable``, ``enable-reads``, an edit with
  ``is_enabled=true``).
* **A tenant import never replaces a built-in connector.** A tenant
  import under the name of a connector that has built-in operations (a
  typed or multi-step row of the whole install,
  :func:`~meho_backplane.operations._lookup.builtin_operations_clause`) is
  refused before anything is stored, with
  :data:`BUILTIN_CONNECTOR_TENANT_IMPORT`
  (:func:`assert_tenant_import_allowed`). REST answers ``422``, MCP
  ``-32602``. An install-wide import by a platform admin works as before.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final
from uuid import UUID

from sqlalchemy import select

from meho_backplane.auth.delegation import resolve_actor_sub
from meho_backplane.auth.operator import is_human_principal
from meho_backplane.db.models import EndpointDescriptor
from meho_backplane.operations._lookup import builtin_operations_clause
from meho_backplane.operations.ingest._internals import READ_HTTP_METHODS

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from meho_backplane.auth.operator import Operator
    from meho_backplane.operations.ingest._internals import ConnectorScope

__all__ = [
    "BUILTIN_CONNECTOR_TENANT_IMPORT",
    "IMPORT_NEEDS_PERSON",
    "ImportNeedsPersonError",
    "TenantImportOfBuiltinConnectorError",
    "assert_tenant_import_allowed",
    "build_tenant_import_refused_detail",
    "import_requester_refusal",
    "imported_write_op_ids_off",
    "refuse_non_person",
    "refuse_non_person_for_imported_rows",
    "refuse_tenant_import_of_builtin_connector",
]

#: The ``kind`` / error code of a refused tenant import under a built-in connector's name.
BUILTIN_CONNECTOR_TENANT_IMPORT: Final = "builtin_connector_tenant_import"

IMPORT_NEEDS_PERSON: Final[str] = (
    "Only a person can import an API file or switch imported operations on. "
    "An agent login, a service login and a hosted agent run cannot. Use the "
    "command line, the REST API or the web console with your own login."
)


class ImportNeedsPersonError(PermissionError):
    """The caller is not a person, so it may not import or switch imported operations on."""


class TenantImportOfBuiltinConnectorError(ValueError):
    """A tenant import names a connector that has built-in operations.

    Raised before any spec fetch or write. Inherits from
    :class:`ValueError`, like the other caller-input ingest errors.
    """

    def __init__(self, *, product: str, version: str, impl_id: str) -> None:
        self.product = product
        self.version = version
        self.impl_id = impl_id
        super().__init__(
            f"{BUILTIN_CONNECTOR_TENANT_IMPORT}: connector {product}/{version}/{impl_id} "
            f"has built-in operations, so MEHO does not import an API file under its "
            f"name for one tenant. Use its built-in operations, or import the file "
            f"under a name of its own. A platform admin can import it for the whole "
            f"install (no tenant_id)."
        )


def import_requester_refusal(operator: Operator) -> str | None:
    """Why *operator* may not import or switch imported operations on, or ``None``.

    Only a person: no agent login, no service login, no hosted agent run.
    """
    if not is_human_principal(operator) or resolve_actor_sub() is not None:
        return IMPORT_NEEDS_PERSON
    return None


def refuse_non_person(operator: Operator) -> None:
    """Raise :class:`ImportNeedsPersonError` when *operator* is not a person."""
    refusal = import_requester_refusal(operator)
    if refusal is not None:
        raise ImportNeedsPersonError(refusal)


async def assert_tenant_import_allowed(
    session: AsyncSession,
    *,
    product: str,
    version: str,
    impl_id: str,
    tenant_id: UUID | None,
) -> None:
    """Refuse a tenant import under the name of a connector that has built-in operations.

    *tenant_id* ``None`` is an install-wide import: always allowed here.
    Reads only; writes nothing.
    """
    if tenant_id is None:
        return
    clause = builtin_operations_clause(product=product, version=version, impl_id=impl_id)
    if (await session.execute(select(clause))).scalar():
        raise TenantImportOfBuiltinConnectorError(product=product, version=version, impl_id=impl_id)


async def refuse_tenant_import_of_builtin_connector(
    *, product: str, version: str, impl_id: str, tenant_id: UUID | None
) -> None:
    """:func:`assert_tenant_import_allowed` in a session of its own.

    The REST route and the MCP tool run it before a background import
    stores its job row; ``ingest()`` runs the check again.
    """
    from meho_backplane.db.engine import get_sessionmaker

    async with get_sessionmaker()() as session:
        await assert_tenant_import_allowed(
            session, product=product, version=version, impl_id=impl_id, tenant_id=tenant_id
        )


def build_tenant_import_refused_detail(exc: TenantImportOfBuiltinConnectorError) -> dict[str, Any]:
    """Structured detail of the refusal, shared by the REST 422 and MCP ``-32602``."""
    return {
        "kind": BUILTIN_CONNECTOR_TENANT_IMPORT,
        "product": exc.product,
        "version": exc.version,
        "impl_id": exc.impl_id,
        "message": str(exc),
    }


def _imported_rows_in(scope: ConnectorScope) -> Any:
    """``SELECT`` of the imported rows of *scope* (its triple and exactly its tenant)."""
    stmt = select(EndpointDescriptor.op_id).where(
        EndpointDescriptor.product == scope.product,
        EndpointDescriptor.version == scope.version,
        EndpointDescriptor.impl_id == scope.impl_id,
        EndpointDescriptor.source_kind == "ingested",
    )
    if scope.tenant_id is None:
        return stmt.where(EndpointDescriptor.tenant_id.is_(None))
    return stmt.where(EndpointDescriptor.tenant_id == scope.tenant_id)


async def refuse_non_person_for_imported_rows(
    session: AsyncSession, operator: Operator, scope: ConnectorScope
) -> None:
    """Refuse a caller that is not a person when *scope* holds imported rows.

    The check of ``enable``, ``enable-reads`` and a group enable. A
    connector with only built-in rows (typed or multi-step) is not
    affected.
    """
    refusal = import_requester_refusal(operator)
    if refusal is None:
        return
    if (await session.execute(_imported_rows_in(scope).limit(1))).first() is not None:
        raise ImportNeedsPersonError(refusal)


async def imported_write_op_ids_off(
    session: AsyncSession, scope: ConnectorScope, *, op_id: str | None = None
) -> list[str]:
    """The ids of the imported write operations of *scope* that are switched off, sorted.

    A write operation is an imported row whose HTTP method is not a read
    (``GET`` / ``HEAD``). *op_id* narrows the list to that one operation.
    """
    stmt = _imported_rows_in(scope).where(
        EndpointDescriptor.is_enabled.is_(False),
        EndpointDescriptor.method.not_in(sorted(READ_HTTP_METHODS)),
    )
    if op_id is not None:
        stmt = stmt.where(EndpointDescriptor.op_id == op_id)
    rows = await session.execute(stmt.order_by(EndpointDescriptor.op_id))
    return list(rows.scalars())
