# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Write the setup file of an imported connector.

The setup file holds what people added to an imported connector after the
import: the groups and their texts, and per imported operation its group, its
texts for agents, its category and labels, a stricter risk level or approval,
its on/off state and its nine attributes. It also holds the SHA-256 checksum
of each API file. It never holds the API file, its address, a tenant id, a
login id, a target, a credential or a secret path.

The same stored state gives the same bytes: keys are sorted, every list is
sorted, and the file holds no time of the export. The format is in
``docs/codebase/connector-setup-file.md``.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.db.models import (
    EndpointDescriptor,
    IngestedAuthProfile,
    OperationGroup,
    OperationPolicyOverride,
    TenantPolicy,
)
from meho_backplane.operations.ingest._internals import ConnectorScope
from meho_backplane.operations.ingest.group_attributes import stored_answers
from meho_backplane.operations.ingest.spec_provenance import load_spec_provenance
from meho_backplane.policy.classification import RISK_LEVELS, has_wildcard

__all__ = [
    "SETUP_FILE_FORMAT",
    "SETUP_FILE_VERSION",
    "NoImportedOperationsError",
    "build_setup_file",
    "render_setup_file",
    "setup_file_name",
]

#: The name of the format, the first key a reader checks.
SETUP_FILE_FORMAT: Final[str] = "meho-connector-setup"
#: The version of the format. A change that a reader of version 1 cannot read raises it.
SETUP_FILE_VERSION: Final[int] = 1

#: The note for an override that turned approval off. It has no reason text.
NOTE_APPROVAL_OFF: Final[str] = "approval_turned_off_at_source"


class NoImportedOperationsError(LookupError):
    """The connector has no imported operation, so it has no setup file."""

    def __init__(self, connector_id: str) -> None:
        super().__init__(
            f"connector {connector_id!r} has no imported operations, so it has no setup file."
        )
        self.connector_id = connector_id


@dataclass(frozen=True)
class _Classified:
    category: str | None
    labels: dict[str, str]


def setup_file_name(connector_id: str) -> str:
    """The download name: the connector id, each character outside ``[A-Za-z0-9._-]`` as ``_``."""
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", connector_id)
    return f"{safe}.meho-setup.json"


def render_setup_file(content: Mapping[str, Any]) -> bytes:
    """The bytes of the file: sorted keys, two-space indent, one newline at the end."""
    return (json.dumps(content, sort_keys=True, indent=2, ensure_ascii=False) + "\n").encode()


def _schema_sha256(schema: Mapping[str, object] | None) -> str:
    text = json.dumps(schema or {}, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode()).hexdigest()


def _utc_text(value: datetime) -> str:
    moment = value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    return moment.isoformat()


def _confirmed(group: OperationGroup) -> dict[str, str] | None:
    """When and by which kind the attributes were confirmed; never the login id."""
    if group.attributes_confirmed_by is None or group.attributes_confirmed_at is None:
        return None
    kind = "connector_package" if group.attributes_confirmed_by.startswith("pack:") else "person"
    return {"at": _utc_text(group.attributes_confirmed_at), "by": kind}


def _scope_clauses(model: Any, scope: ConnectorScope) -> list[Any]:
    """The rows of exactly *scope*: its product, version, impl id and tenant."""
    tenant = (
        model.tenant_id.is_(None) if scope.tenant_id is None else model.tenant_id == scope.tenant_id
    )
    return [
        model.product == scope.product,
        model.version == scope.version,
        model.impl_id == scope.impl_id,
        tenant,
    ]


def _visible(column: Any, tenant_id: UUID | None) -> Any:
    """The install's rows and, with a tenant, that tenant's rows."""
    if tenant_id is None:
        return column.is_(None)
    return or_(column.is_(None), column == tenant_id)


def _exact(value: object, wanted: str) -> bool:
    return isinstance(value, str) and value == wanted and not has_wildcard(value)


def _merge(found: Iterable[tuple[str | None, Mapping[str, object] | None]]) -> _Classified:
    """Later values win: the category is replaced, labels are added key by key."""
    category: str | None = None
    labels: dict[str, str] = {}
    for found_category, found_labels in found:
        if found_category is not None:
            category = found_category
        if isinstance(found_labels, Mapping):
            labels.update({str(k): str(v) for k, v in found_labels.items()})
    return _Classified(category=category, labels=labels)


async def _documents(session: AsyncSession, tenant_id: UUID | None) -> list[Mapping[str, Any]]:
    """The install's policy document first, then the tenant's."""
    rows = (
        (
            await session.execute(
                select(TenantPolicy).where(_visible(TenantPolicy.tenant_id, tenant_id))
            )
        )
        .scalars()
        .all()
    )
    ordered = sorted(rows, key=lambda r: r.tenant_id is not None)
    return [r.document for r in ordered if isinstance(r.document, Mapping)]


def _entries_for(
    documents: Sequence[Mapping[str, Any]], connector_id: str, level: str
) -> dict[str, list[tuple[str | None, Mapping[str, object] | None]]]:
    """Category and labels of the entries that name exactly one group or one operation.

    *level* is ``group`` (match ``{connector, group}``) or ``op`` (match
    ``{connector, op}``, with or without ``group``). An entry with a
    wildcard is a rule of the install, not a setting of this connector, so
    it is left out.
    """
    found: dict[str, list[tuple[str | None, Mapping[str, object] | None]]] = {}
    for document in documents:
        for entry in document.get("classifications") or []:
            match = entry.get("match") if isinstance(entry, Mapping) else None
            if not isinstance(match, Mapping) or not _exact(match.get("connector"), connector_id):
                continue
            if level == "group" and "op" in match:
                continue
            key = match.get(level)
            if not isinstance(key, str) or has_wildcard(key):
                continue
            if "group" in match and not isinstance(match["group"], str):
                continue
            if "group" in match and has_wildcard(match["group"]):
                continue
            found.setdefault(key, []).append((entry.get("category"), entry.get("labels")))
    return found


def _stricter_level(code_level: str, overrides: Sequence[OperationPolicyOverride]) -> str | None:
    """The highest override level above the code's level, or ``None``."""
    rank = RISK_LEVELS.index
    levels = [o.safety_level for o in overrides if o.safety_level in RISK_LEVELS]
    best = max(levels, key=rank, default=None)
    if best is None or code_level not in RISK_LEVELS or rank(best) <= rank(code_level):
        return None
    return best


def _operation(
    row: EndpointDescriptor,
    group_keys: Mapping[UUID, str],
    overrides: Sequence[OperationPolicyOverride],
    doc_entries: Sequence[tuple[str | None, Mapping[str, object] | None]],
) -> dict[str, Any]:
    install = [o for o in overrides if o.tenant_id is None]
    tenant = [o for o in overrides if o.tenant_id is not None]
    classified = _merge([*doc_entries, *((o.category, o.labels) for o in [*install, *tenant])])
    approval_on = not row.requires_approval and any(o.requires_approval is True for o in overrides)
    return {
        "method": row.method,
        "path": row.path,
        "parameter_schema_sha256": _schema_sha256(row.parameter_schema),
        "group": group_keys.get(row.group_id) if row.group_id is not None else None,
        "is_enabled": row.is_enabled,
        "custom_description": row.custom_description,
        "llm_instructions": row.llm_instructions,
        "category": classified.category,
        "labels": classified.labels,
        "risk_level": _stricter_level(row.safety_level, overrides),
        "always_needs_approval": approval_on,
        "deletes_at_import": row.deletes_at_import,
        "attributes": stored_answers(row),
    }


async def _imported_rows(session: AsyncSession, scope: ConnectorScope) -> list[EndpointDescriptor]:
    stmt = select(EndpointDescriptor).where(
        *_scope_clauses(EndpointDescriptor, scope),
        EndpointDescriptor.source_kind == "ingested",
    )
    return list((await session.execute(stmt)).scalars().all())


async def _overrides(
    session: AsyncSession, scope: ConnectorScope, tenant_id: UUID | None
) -> dict[str, list[OperationPolicyOverride]]:
    stmt = select(OperationPolicyOverride).where(
        OperationPolicyOverride.product == scope.product,
        OperationPolicyOverride.version == scope.version,
        OperationPolicyOverride.impl_id == scope.impl_id,
        _visible(OperationPolicyOverride.tenant_id, tenant_id),
    )
    found: dict[str, list[OperationPolicyOverride]] = {}
    for row in (await session.execute(stmt)).scalars():
        found.setdefault(row.op_id, []).append(row)
    return found


async def _auth_scheme(session: AsyncSession, scope: ConnectorScope) -> str | None:
    stmt = select(IngestedAuthProfile.auth_scheme).where(
        *_scope_clauses(IngestedAuthProfile, scope)
    )
    return (await session.execute(stmt)).scalars().first()


async def build_setup_file(
    session: AsyncSession,
    *,
    connector_id: str,
    scope: ConnectorScope,
    reading_tenant_id: UUID | None,
) -> dict[str, Any]:
    """The setup file of the imported operations of *scope*, as a sorted document.

    Only imported operations (``source_kind == "ingested"``) are in it, and
    only the groups that hold one. The overrides and the policy entries are
    the install's and those of *reading_tenant_id*. An override counts only
    when it raises the level or turns approval on; one that turns approval
    off is a note without its reason. Raises
    :class:`NoImportedOperationsError` when the scope has no imported operation.
    """
    rows = await _imported_rows(session, scope)
    if not rows:
        raise NoImportedOperationsError(connector_id)
    group_ids = {row.group_id for row in rows if row.group_id is not None}
    groups = (
        (await session.execute(select(OperationGroup).where(OperationGroup.id.in_(group_ids))))
        .scalars()
        .all()
        if group_ids
        else []
    )
    group_keys = {g.id: g.group_key for g in groups}
    documents = await _documents(session, reading_tenant_id)
    op_entries = _entries_for(documents, connector_id, "op")
    overrides = await _overrides(session, scope, reading_tenant_id)
    operations = [
        _operation(row, group_keys, overrides.get(row.op_id, []), op_entries.get(row.op_id, []))
        for row in rows
    ]
    notes = [
        {"method": row.method, "path": row.path, "note": NOTE_APPROVAL_OFF}
        for row in rows
        if any(o.requires_approval is False for o in overrides.get(row.op_id, []))
    ]
    provenance = await load_spec_provenance(
        session,
        tenant_id=scope.tenant_id,
        product=scope.product,
        version=scope.version,
        impl_id=scope.impl_id,
    )
    return {
        "format": SETUP_FILE_FORMAT,
        "format_version": SETUP_FILE_VERSION,
        "connector": {
            "connector_id": connector_id,
            "product": scope.product,
            "version": scope.version,
            "auth_scheme": await _auth_scheme(session, scope),
        },
        "api_files": [{"sha256": sha} for sha in sorted({p.sha256 for p in provenance})],
        "groups": _groups(groups, _entries_for(documents, connector_id, "group")),
        "operations": sorted(operations, key=lambda o: (o["path"] or "", o["method"] or "")),
        "notes": sorted(notes, key=lambda n: (n["path"] or "", n["method"] or "")),
    }


def _groups(
    groups: Sequence[OperationGroup],
    entries: Mapping[str, Sequence[tuple[str | None, Mapping[str, object] | None]]],
) -> list[dict[str, Any]]:
    """The groups of the file, sorted by key."""
    rendered = [
        {
            "key": g.group_key,
            "name": g.name,
            "when_to_use": g.when_to_use,
            **_classified_fields(_merge(entries.get(g.group_key, []))),
            "confirmed": _confirmed(g),
        }
        for g in groups
    ]
    return sorted(rendered, key=lambda g: str(g["key"]))


def _classified_fields(classified: _Classified) -> dict[str, Any]:
    return {"category": classified.category, "labels": classified.labels}
