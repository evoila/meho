# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Write the setup file of an imported connector.

The setup file holds what people added to an imported connector after the
import: the groups and their texts, and per imported operation its group, its
texts for agents, its category and labels, a stricter risk level or approval,
its on/off state and its nine attributes. It also holds the SHA-256 checksum
of each API file. It never holds the API file, its address, a tenant id, a
login id, a target, a credential or a secret path. Before it answers, it
checks each free text it writes, and the key of each group and the path of
each operation, for the values of the install it knows: the addresses of the
API files, the tenant id, the login ids of the tenant's people and of the
install rows of the connector, and the names, ids and secret paths of the
tenant's targets. Each text also passes MEHO's check for a credential
(:func:`~meho_backplane.kb.secret_check.find_secret`, the check of an
exported knowledge page), and each field as a whole passes MEHO's rule for
secret-named fields. A text with one of them stops the export
(:class:`InstallValueInTextError`); MEHO never changes the text itself.

The agent instructions of an operation go into the file only for a reader
who may read them in the operation detail read (a tenant Admin). For any
other reader the file leaves them out and says so in ``left_out``.

All rows are read in one database snapshot (PostgreSQL ``REPEATABLE READ``),
so a confirmation that commits during the export is in the file whole or
not at all.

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

from sqlalchemy import and_, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.db.models import (
    AuditLog,
    EndpointDescriptor,
    IngestedAuthProfile,
    OperationGroup,
    OperationPolicyOverride,
    SpecProvenance,
    Target,
    TenantPolicy,
)
from meho_backplane.kb.secret_check import find_secret
from meho_backplane.operations.ingest._internals import ConnectorScope
from meho_backplane.operations.ingest.group_attributes import stored_answers
from meho_backplane.operations.ingest.spec_provenance import load_spec_provenance
from meho_backplane.policy.classification import (
    RISK_LEVELS,
    ClassificationEntry,
    OpCoordinates,
    Scope,
    entries_from_document,
    has_wildcard,
)
from meho_backplane.redaction.secret_fields import scrub_secret_fields

__all__ = [
    "KIND_CREDENTIAL",
    "LEFT_OUT_AGENT_INSTRUCTIONS",
    "SETUP_FILE_FORMAT",
    "SETUP_FILE_VERSION",
    "InstallValueInTextError",
    "NoImportedOperationsError",
    "begin_one_snapshot",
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


#: What the check calls a text that MEHO's credential check refuses.
KIND_CREDENTIAL: Final[str] = "what looks like a credential"

#: What the check calls the name or other name of a target.
_KIND_TARGET_NAME: Final[str] = "the name of a target"

#: The tables that hold the login id of a person, with the column of the login id.
_LOGIN_ID_COLUMNS: Final[tuple[tuple[Any, Any], ...]] = (
    (AuditLog, AuditLog.operator_sub),
    (SpecProvenance, SpecProvenance.operator_sub),
    (IngestedAuthProfile, IngestedAuthProfile.operator_sub),
    (OperationGroup, OperationGroup.attributes_confirmed_by),
    (OperationPolicyOverride, OperationPolicyOverride.set_by_sub),
    (TenantPolicy, TenantPolicy.set_by_sub),
)
#: Of those, the tables whose rows belong to one connector (product, version, impl id).
_CONNECTOR_TABLES: Final[tuple[Any, ...]] = (
    SpecProvenance,
    IngestedAuthProfile,
    OperationGroup,
    OperationPolicyOverride,
)
#: The start of the confirming id of a connector package; it is no person.
_PACKAGE_ID_PREFIX: Final[str] = "pack:"

#: The ``left_out`` text when the reader may not read the agent instructions.
LEFT_OUT_AGENT_INSTRUCTIONS: Final[str] = "llm_instructions: needs the Admin role"

# One read-only snapshot for the whole export (``REPEATABLE READ``, PG 16
# manual §13.2.2), the form of the topology walk. ``SET TRANSACTION`` must
# be the first statement of the transaction.
_ONE_SNAPSHOT_SQL = text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")

# A value counts only as a whole word: no letter, digit, ``_`` or ``-`` next to it.
_BEFORE: Final[str] = r"(?<![A-Za-z0-9_-])"
_AFTER: Final[str] = r"(?![A-Za-z0-9_-])"


class NoImportedOperationsError(LookupError):
    """The connector has no imported operation, so it has no setup file."""

    def __init__(self, connector_id: str) -> None:
        super().__init__(
            f"connector {connector_id!r} has no imported operations, so it has no setup file."
        )
        self.connector_id = connector_id


class InstallValueInTextError(ValueError):
    """A text the export would write holds a value of this install or a credential.

    *where* names the operation (``operation GET /items``) or the group
    (``group reads``), or its place in the file (``operation 3 of the
    file``) when its path or key holds the value. *field* is the top-level
    field (``llm_instructions``), *kind* what was found (``an API file
    address``). Neither the value nor a key inside the field is in the
    message, because a key can hold the value too.
    """

    def __init__(self, *, where: str, field: str, kind: str) -> None:
        super().__init__(
            f"The text {field} of {where} holds {kind}, which a setup file must not carry. "
            "Correct the text and export again."
        )
        self.where = where
        self.field = field
        self.kind = kind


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


async def begin_one_snapshot(session: AsyncSession) -> None:
    """Make the rest of *session*'s transaction read one snapshot.

    Call it before any other statement of the transaction. On PostgreSQL it
    sets ``REPEATABLE READ READ ONLY``; SQLite (the unit tests) has one
    writer and reads one state anyway.
    """
    conn = await session.connection()
    if conn.dialect.name == "postgresql":
        await session.execute(_ONE_SNAPSHOT_SQL)


def _confirmed(group: OperationGroup) -> dict[str, str] | None:
    """When and by which kind the attributes were confirmed; never the login id."""
    if group.attributes_confirmed_by is None or group.attributes_confirmed_at is None:
        return None
    kind = (
        "connector_package"
        if group.attributes_confirmed_by.startswith(_PACKAGE_ID_PREFIX)
        else "person"
    )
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


async def _entries(
    session: AsyncSession, tenant_id: UUID | None, connector_id: str
) -> list[ClassificationEntry]:
    """The classification entries that name exactly this connector and one group or operation.

    The install's document and, with a tenant, the tenant's. An entry with
    a wildcard is a rule of the install, not a setting of this connector,
    so it is left out.
    """
    rows = (
        (
            await session.execute(
                select(TenantPolicy).where(_visible(TenantPolicy.tenant_id, tenant_id))
            )
        )
        .scalars()
        .all()
    )
    found: list[ClassificationEntry] = []
    for row in rows:
        if not isinstance(row.document, Mapping):
            continue
        scope: Scope = "install" if row.tenant_id is None else "tenant"
        for entry in entries_from_document(row.document, scope=scope):
            patterns = [p for p in (entry.connector, entry.group, entry.op) if p is not None]
            if entry.connector != connector_id or any(has_wildcard(p) for p in patterns):
                continue
            if entry.group is not None or entry.op is not None:
                found.append(entry)
    return found


def _matching(
    entries: Sequence[ClassificationEntry], coords: OpCoordinates, *, level: str
) -> list[tuple[str | None, Mapping[str, object] | None]]:
    """Category and labels of the *level* entries that match *coords*, least specific first.

    The match is the policy matcher's (:meth:`ClassificationEntry.matches`,
    every field the entry gives, the group too), and the order is its rank,
    so in :func:`_merge` the most specific entry wins.
    """
    matched = [e for e in entries if e.level == level and e.matches(coords)]
    return [(e.category, e.labels) for e in sorted(matched, key=lambda e: e.rank)]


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
    group_key: str | None,
    overrides: Sequence[OperationPolicyOverride],
    doc_entries: Sequence[tuple[str | None, Mapping[str, object] | None]],
    *,
    with_agent_instructions: bool,
) -> dict[str, Any]:
    install = [o for o in overrides if o.tenant_id is None]
    tenant = [o for o in overrides if o.tenant_id is not None]
    classified = _merge([*doc_entries, *((o.category, o.labels) for o in [*install, *tenant])])
    approval_on = not row.requires_approval and any(o.requires_approval is True for o in overrides)
    instructions = {"llm_instructions": row.llm_instructions} if with_agent_instructions else {}
    return {
        "method": row.method,
        "path": row.path,
        "parameter_schema_sha256": _schema_sha256(row.parameter_schema),
        "group": group_key,
        "is_enabled": row.is_enabled,
        "custom_description": row.custom_description,
        **instructions,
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


async def _login_ids(session: AsyncSession, tenants: set[UUID], scope: ConnectorScope) -> set[str]:
    """The login ids MEHO holds for the people of *tenants* and on the install rows of *scope*.

    An install row (no tenant) of the connector of *scope*, for example the
    import record of a built-in import, holds the login id of the person
    who made it.
    """
    found: set[str] = set()
    for model, column in _LOGIN_ID_COLUMNS:
        rows = model.tenant_id.in_(tenants)
        if model in _CONNECTOR_TABLES:
            install_rows = and_(
                model.product == scope.product,
                model.version == scope.version,
                model.impl_id == scope.impl_id,
                model.tenant_id.is_(None),
            )
            rows = or_(rows, install_rows)
        stmt = select(column).where(rows, column.is_not(None)).distinct()
        found.update((await session.execute(stmt)).scalars())
    return {value for value in found if not value.startswith(_PACKAGE_ID_PREFIX)}


async def _install_values(
    session: AsyncSession,
    *,
    api_file_addresses: Iterable[str],
    tenant_ids: Iterable[UUID | None],
    reading_sub: str | None,
    scope: ConnectorScope,
) -> list[tuple[str, str]]:
    """``(value, kind)`` of each value of the install the file must not carry."""
    values = [(uri, "an API file address") for uri in api_file_addresses]
    tenants = {t for t in tenant_ids if t is not None}
    values += [(str(t), "the tenant id") for t in tenants]
    logins = {reading_sub} if reading_sub else set()
    logins |= await _login_ids(session, tenants, scope)
    if tenants:
        stmt = select(Target.id, Target.name, Target.aliases, Target.secret_ref).where(
            Target.tenant_id.in_(tenants)
        )
        for target_id, name, aliases, secret_ref in (await session.execute(stmt)).all():
            values.append((str(target_id), "the id of a target"))
            values += [(n, _KIND_TARGET_NAME) for n in [name, *(aliases or [])]]
            values.append((secret_ref, "the secret path of a target"))
    values += [(login, "the login id of a person") for login in sorted(logins)]
    return [(value, kind) for value, kind in values if isinstance(value, str) and value.strip()]


def _texts(value: object) -> Iterable[str]:
    """Each text inside *value*, keys of maps too."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for key, inner in value.items():
            yield str(key)
            yield from _texts(inner)
    elif isinstance(value, list | tuple):
        for inner in value:
            yield from _texts(inner)


_GROUP_TEXT_FIELDS: Final[tuple[str, ...]] = ("name", "when_to_use", "category", "labels")
_OPERATION_TEXT_FIELDS: Final[tuple[str, ...]] = (
    "custom_description",
    "llm_instructions",
    "category",
    "labels",
)


def _found_kind(text: str, patterns: Sequence[tuple[re.Pattern[str], str]]) -> str | None:
    """What *text* holds that a setup file must not carry, or ``None``."""
    for pattern, kind in patterns:
        if pattern.search(text):
            return kind
    return KIND_CREDENTIAL if find_secret(text) is not None else None


def _field_kind(value: object, patterns: Sequence[tuple[re.Pattern[str], str]]) -> str | None:
    """What the field *value* holds that a setup file must not carry, or ``None``.

    Each text inside it is checked, and the whole value passes MEHO's rule
    for secret-named fields (:func:`~meho_backplane.redaction.secret_fields.scrub_secret_fields`),
    so ``{"password": "..."}`` counts as a credential although neither its
    key nor its value does alone.
    """
    for found in _texts(value):
        kind = _found_kind(found, patterns)
        if kind is not None:
            return kind
    if scrub_secret_fields(value, hide_numbers=True) != value:
        return KIND_CREDENTIAL
    return None


def _check_no_install_values(content: Mapping[str, Any], values: Sequence[tuple[str, str]]) -> None:
    """Raise :class:`InstallValueInTextError` for the first text that holds one of *values*.

    A text MEHO's credential check refuses stops the export too. The key of
    a group and the path of an operation are checked first, for every value
    but the names of targets: a path segment or a key such as ``vcenter``
    comes from the API file and is often also the name of a target. The
    refusal names a group or an operation by its key or path when that is
    clean, and else by its place in the file (``operation 3 of the file``),
    so it never repeats the value.
    """
    patterns = [
        (re.compile(_BEFORE + re.escape(value) + _AFTER, re.IGNORECASE), kind)
        for value, kind in values
    ]
    name_patterns = [(pattern, kind) for pattern, kind in patterns if kind != _KIND_TARGET_NAME]
    places: list[tuple[str, str, Mapping[str, Any], tuple[str, ...]]] = [
        (f"group {number} of the file", "key", g, _GROUP_TEXT_FIELDS)
        for number, g in enumerate(content["groups"], start=1)
    ]
    places += [
        (f"operation {number} of the file", "path", o, _OPERATION_TEXT_FIELDS)
        for number, o in enumerate(content["operations"], start=1)
    ]
    for place, name_field, item, fields in places:
        kind = _field_kind(item.get(name_field), name_patterns)
        if kind is not None:
            raise InstallValueInTextError(where=place, field=name_field, kind=kind)
        where = (
            f"group {item['key']}"
            if name_field == "key"
            else f"operation {item['method']} {item['path']}"
        )
        for name in fields:
            kind = _field_kind(item.get(name), patterns)
            if kind is not None:
                raise InstallValueInTextError(where=where, field=name, kind=kind)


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
    reading_sub: str | None,
    with_agent_instructions: bool,
) -> dict[str, Any]:
    """The setup file of the imported operations of *scope*, as a sorted document.

    Only imported operations (``source_kind == "ingested"``) are in it, and
    only the groups of *scope* that hold one. The overrides and the policy
    entries are the install's and those of *reading_tenant_id*. An override
    counts only when it raises the level or turns approval on; one that
    turns approval off is a note without its reason. With
    *with_agent_instructions* ``False`` the agent instructions are left out
    and ``left_out`` says so. *reading_sub* is the login id of the reader,
    checked like the other login ids. Call :func:`begin_one_snapshot` on *session*
    first, so every read sees one state.

    Raises :class:`NoImportedOperationsError` when the scope has no
    imported operation, and :class:`InstallValueInTextError` when a free
    text holds a value of the install.
    """
    rows = await _imported_rows(session, scope)
    if not rows:
        raise NoImportedOperationsError(connector_id)
    group_ids = {row.group_id for row in rows if row.group_id is not None}
    groups = (
        (
            await session.execute(
                select(OperationGroup).where(
                    OperationGroup.id.in_(group_ids), *_scope_clauses(OperationGroup, scope)
                )
            )
        )
        .scalars()
        .all()
        if group_ids
        else []
    )
    group_keys = {g.id: g.group_key for g in groups}
    entries = await _entries(session, reading_tenant_id, connector_id)
    overrides = await _overrides(session, scope, reading_tenant_id)
    operations = []
    for row in rows:
        key = group_keys.get(row.group_id) if row.group_id is not None else None
        coords = OpCoordinates(connector_id=connector_id, group_key=key, op_id=row.op_id)
        operations.append(
            _operation(
                row,
                key,
                overrides.get(row.op_id, []),
                _matching(entries, coords, level="op"),
                with_agent_instructions=with_agent_instructions,
            )
        )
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
    content = {
        "format": SETUP_FILE_FORMAT,
        "format_version": SETUP_FILE_VERSION,
        "connector": {
            "connector_id": connector_id,
            "product": scope.product,
            "version": scope.version,
            "auth_scheme": await _auth_scheme(session, scope),
        },
        "api_files": [{"sha256": sha} for sha in sorted({p.sha256 for p in provenance})],
        "groups": _groups(groups, connector_id, entries),
        "operations": sorted(operations, key=lambda o: (o["path"] or "", o["method"] or "")),
        "notes": sorted(notes, key=lambda n: (n["path"] or "", n["method"] or "")),
        "left_out": [] if with_agent_instructions else [LEFT_OUT_AGENT_INSTRUCTIONS],
    }
    values = await _install_values(
        session,
        api_file_addresses=[p.uri for p in provenance],
        tenant_ids=[scope.tenant_id, reading_tenant_id],
        reading_sub=reading_sub,
        scope=scope,
    )
    _check_no_install_values(content, values)
    return content


def _groups(
    groups: Sequence[OperationGroup],
    connector_id: str,
    entries: Sequence[ClassificationEntry],
) -> list[dict[str, Any]]:
    """The groups of the file, sorted by key."""
    rendered = [
        {
            "key": g.group_key,
            "name": g.name,
            "when_to_use": g.when_to_use,
            **_classified_fields(
                _merge(
                    _matching(
                        entries,
                        OpCoordinates(connector_id=connector_id, group_key=g.group_key, op_id=""),
                        level="group",
                    )
                )
            ),
            "confirmed": _confirmed(g),
        }
        for g in groups
    ]
    return sorted(rendered, key=lambda g: str(g["key"]))


def _classified_fields(classified: _Classified) -> dict[str, Any]:
    return {"category": classified.category, "labels": classified.labels}
