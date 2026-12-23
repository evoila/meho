# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Import a setup file next to the API files of a new connector.

Both steps run in the import's own transaction, under the connector lock:

* :func:`refuse_wrong_setup_file` runs before the first row is written. The
  SHA-256 of the API files must be the ones the setup file names, and the
  connector must be new in the importing scope.
* :func:`apply_setup_file` runs after the operations are written. It creates
  the groups, stores one proposal per matching operation, and stores the
  stricter risk levels.

A proposal changes no operation: every operation stays off and no group is
confirmed. An approval that was turned off at the source is never applied.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from meho_backplane.auth.operator import Operator
from meho_backplane.db.models import (
    AuditEventClass,
    EndpointDescriptor,
    OperationGroup,
    OperationSetupProposal,
)
from meho_backplane.operations.ingest._internals import ConnectorScope, write_audit_row
from meho_backplane.operations.ingest._llm_grouping_internals import build_connector_id
from meho_backplane.operations.ingest.attribute_suggestion import floor_marks_of
from meho_backplane.operations.ingest.setup_file import (
    parameter_schema_sha256,
    scope_clauses,
)
from meho_backplane.operations.ingest.setup_file_format import (
    ParsedSetupFile,
    SetupFileOutcome,
    SetupFileRaisedOp,
    SetupFileRefusedError,
    SetupFileSkippedOp,
    SetupGroup,
    SetupOperation,
)
from meho_backplane.operations.op_policy import (
    SAFETY_RANK,
    OpKey,
    apply_policy_edit,
    load_overrides,
)

__all__ = ["OP_IMPORT_SETUP_FILE", "apply_setup_file", "refuse_wrong_setup_file"]

#: The audit op id of an import that used a setup file.
OP_IMPORT_SETUP_FILE = "meho_connector_import_setup_file"


async def refuse_wrong_setup_file(
    session: AsyncSession,
    scope: ConnectorScope,
    setup: ParsedSetupFile,
    *,
    api_file_sha256: Iterable[str],
) -> None:
    """Refuse the import when the files do not belong together or the connector exists.

    Raises :class:`~meho_backplane.operations.ingest.setup_file_format.SetupFileRefusedError`.
    A connector that already has operations or groups in *scope* is refused,
    so the import never touches an operation that is on, a group a person
    confirmed, or an operation written by hand.
    """
    if {file.sha256 for file in setup.content.api_files} != set(api_file_sha256):
        raise SetupFileRefusedError(
            "setup_file_other_api_file",
            "the setup file was made from another API file. Upload exactly the API files it was "
            "made from. Nothing was imported.",
        )
    for model in (EndpointDescriptor, OperationGroup):
        found = await session.scalar(select(model.id).where(*scope_clauses(model, scope)).limit(1))
        if found is not None:
            raise SetupFileRefusedError(
                "setup_file_connector_exists",
                "a setup file sets up a new connector, and this connector already has operations "
                "or groups here. Delete the connector first, or import without the setup file. "
                "Nothing was imported.",
            )


async def apply_setup_file(
    session: AsyncSession,
    scope: ConnectorScope,
    setup: ParsedSetupFile,
    *,
    operator: Operator,
) -> SetupFileOutcome:
    """Store the groups, proposals and stricter levels of *setup* for the new connector.

    The caller commits. Writes one audit row that names the checksum of the
    setup file.
    """
    content = setup.content
    now = datetime.now(UTC)
    groups = _create_groups(session, scope, content.groups)
    await session.flush()
    rows = (
        (
            await session.execute(
                select(EndpointDescriptor)
                .where(
                    *scope_clauses(EndpointDescriptor, scope),
                    EndpointDescriptor.source_kind == "ingested",
                )
                .order_by(EndpointDescriptor.op_id)
            )
        )
        .scalars()
        .all()
    )
    named = {(op.method, op.path): op for op in content.operations}
    group_of = {group.key: group for group in content.groups}
    matched: list[tuple[EndpointDescriptor, SetupOperation]] = []
    skipped: list[SetupFileSkippedOp] = []
    for row in rows:
        op = named.pop(((row.method or "").upper(), row.path or ""), None)
        reason = "the setup file does not name it" if op is None else _difference(row, op)
        if op is None or reason is not None:
            skipped.append(
                SetupFileSkippedOp(operation=f"{row.method} {row.path}", reason=reason or "")
            )
            continue
        matched.append((row, op))
        group = None if op.group is None else group_of[op.group]
        if group is not None:
            row.group_id = groups[group.key]
        session.add(
            OperationSetupProposal(
                descriptor_id=row.id,
                source=setup.source,
                enabled_at_source=op.is_enabled,
                answers=_answers(op, group),
                created_at=now,
            )
        )
    skipped.extend(
        SetupFileSkippedOp(operation=op.name, reason="this import has no such operation")
        for op in named.values()
    )
    await session.flush()
    raised = await _raise_levels(session, scope, matched, operator=operator)
    outcome = SetupFileOutcome(
        sha256=setup.sha256,
        auth_scheme_at_source=content.connector.auth_scheme,
        groups_created=len(groups),
        proposals_stored=len(matched),
        without_proposal=skipped,
        raised_ops=raised,
        approval_off_not_applied=[f"{note.method} {note.path}" for note in content.notes],
    )
    await write_audit_row(
        session,
        operator_sub=operator.sub,
        operator_tenant_id=operator.tenant_id,
        op_id=OP_IMPORT_SETUP_FILE,
        event_class=AuditEventClass.CONFIG_CHANGE,
        payload={
            "connector_id": build_connector_id(scope.product, scope.version, scope.impl_id),
            "target_tenant_id": None if scope.tenant_id is None else str(scope.tenant_id),
            "setup_file_sha256": setup.sha256,
            "groups_created": outcome.groups_created,
            "proposals_stored": outcome.proposals_stored,
            "without_proposal_count": len(skipped),
            "raised_ops": [op.model_dump() for op in raised],
            "approval_off_not_applied_count": len(content.notes),
        },
    )
    return outcome


def _create_groups(
    session: AsyncSession, scope: ConnectorScope, groups: Sequence[SetupGroup]
) -> dict[str, UUID]:
    """Add the groups, staged and not confirmed. Returns their ids by key."""
    created = {group.key: uuid.uuid4() for group in groups}
    session.add_all(
        OperationGroup(
            id=created[group.key],
            tenant_id=scope.tenant_id,
            product=scope.product,
            version=scope.version,
            impl_id=scope.impl_id,
            group_key=group.key,
            name=group.name,
            when_to_use=group.when_to_use,
            review_status="staged",
        )
        for group in groups
    )
    return created


def _difference(row: EndpointDescriptor, op: SetupOperation) -> str | None:
    """Why the answers of *op* may not fit the imported operation *row*; ``None`` when they do."""
    if parameter_schema_sha256(row.parameter_schema) != op.parameter_schema_sha256:
        return "its parameters are not the ones in the setup file"
    if row.deletes_at_import != op.deletes_at_import:
        return "this MEHO and the setup file do not agree whether it deletes"
    floors = floor_marks_of(row)
    if (floors.credential, floors.caller_address) != (
        op.attributes.credential,
        op.attributes.caller_address,
    ):
        return (
            "the credential class or the caller-address mark in the setup file is not the one "
            "the connector's code sets"
        )
    return None


def _answers(op: SetupOperation, group: SetupGroup | None) -> dict[str, object]:
    """The proposal's answers: the fields of ``ConnectorReviewProposal`` the file gives.

    The category and labels are those the operation had at the source: its
    own, else its group's.
    """
    confirmed = None if group is None else group.confirmed
    return {
        "attributes": op.attributes.model_dump(),
        "custom_description": op.custom_description,
        "llm_instructions": op.llm_instructions,
        "category": op.category if op.category is not None or group is None else group.category,
        "labels": {**({} if group is None else group.labels), **op.labels},
        "confirmed_at_source": None if confirmed is None else confirmed.at.isoformat(),
    }


async def _raise_levels(
    session: AsyncSession,
    scope: ConnectorScope,
    matched: Sequence[tuple[EndpointDescriptor, SetupOperation]],
    *,
    operator: Operator,
) -> list[SetupFileRaisedOp]:
    """Store each stricter risk level of the file as an override of the importing scope.

    "Always needs approval" is the level ``destructive``, as in every edit
    of an operation. An override this scope already has stays when it is as
    strict: overrides outlive a deleted connector.
    """
    wanted = {
        row.op_id: (row, level)
        for row, op in matched
        if (level := "destructive" if op.always_needs_approval else op.risk_level) is not None
        and SAFETY_RANK[level] > SAFETY_RANK[row.safety_level]
    }
    if not wanted:
        return []
    stored = await load_overrides(
        session, tenant_id=scope.tenant_id, keys=[OpKey.of(row) for row, _ in wanted.values()]
    )
    raised: list[SetupFileRaisedOp] = []
    for op_id, (row, level) in wanted.items():
        own = next(
            (o for o in stored.get(OpKey.of(row), []) if o.tenant_id == scope.tenant_id), None
        )
        if (
            own is not None
            and own.safety_level is not None
            and SAFETY_RANK[own.safety_level] >= SAFETY_RANK[level]
        ):
            continue
        await apply_policy_edit(
            session,
            row=row,
            scope_tenant_id=scope.tenant_id,
            operator=operator,
            safety_level=level,
            requires_approval=None,
            reason=None,
            tighten_only=False,
        )
        raised.append(SetupFileRaisedOp(op_id=op_id, safety_level=level))
    return raised
