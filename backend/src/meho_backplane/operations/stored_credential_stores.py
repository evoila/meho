# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The stores that can keep an old answer of an operation that made a credential.

Each function cleans one store with :func:`~meho_backplane.operations._credential_rows.clear_rows`
and returns the number of batches it read. It adds the number of changed
rows per op id to *changed*. The value goes; the row and every other field
stay.

* ``operation_run.result`` and ``approval_request.resume_result``: the
  answer field gets the placeholder. Only rows of the connector each
  operation belongs to change.
* ``audit_log.raw_payload`` of a ``DISPATCH`` row of one of the operations
  of its connector, when it holds the answer field: set to SQL NULL. The append-only trigger
  on PostgreSQL lets this one change through.
* ``agent_session_event.data`` of a ``tool_result`` event of a hosted agent
  run: the answer field in ``content`` gets the placeholder. ``content`` is
  the answer object, or the answer as JSON text.
* ``runbook_run_step_states.verify_response`` and ``.attempts`` of a step
  whose check in the runbook template calls one of the operations: the
  field in ``actual`` gets the placeholder.
* ``gateway_command.result`` of one of the operations: the field gets the
  placeholder.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Sequence
from typing import Any

from sqlalchemy import ColumnElement, Text, and_, cast, null, or_, select

from meho_backplane.db.engine import get_sessionmaker
from meho_backplane.db.models import (
    ApprovalRequest,
    AuditLog,
    GatewayCommand,
    OperationRun,
    RunbookRun,
    RunbookRunStepState,
    RunbookTemplate,
)
from meho_backplane.operations._credential_rows import (
    CREDENTIAL_CONNECTOR_PARTS,
    CREDENTIAL_CONNECTORS,
    CREDENTIAL_FIELDS,
    Cleared,
    RowStore,
    clear_rows,
    field_without_credential,
)
from meho_backplane.session_store.models import AgentSessionEvent

__all__ = [
    "answer_without_credential",
    "clear_agent_run_events",
    "clear_approval_copies",
    "clear_audit_raw_copies",
    "clear_operation_runs",
    "clear_runbook_steps",
    "clear_runner_results",
    "event_without_credential",
    "step_without_credential",
]

_OPS = tuple(CREDENTIAL_FIELDS)


def answer_without_credential(answer: Any, op_id: str) -> dict[str, Any] | None:
    """*answer* with ``answer["result"][<field>]`` replaced, or ``None`` when nothing changes."""
    if not isinstance(answer, dict):
        return None
    inner = field_without_credential(answer.get("result"), op_id)
    if inner is None:
        return None
    return {**answer, "result": inner}


def _of_the_connector(model: type[OperationRun] | type[ApprovalRequest]) -> ColumnElement[bool]:
    return or_(
        *(
            and_(model.connector_id == connector_id, model.op_id == op_id)
            for op_id, connector_id in CREDENTIAL_CONNECTORS.items()
        )
    )


def _answer_clear(column: str) -> Any:
    def clear(values: Sequence[Any]) -> Cleared | None:
        stored, op_id = values
        cleared = answer_without_credential(stored, op_id)
        return None if cleared is None else (op_id, {column: cleared})

    return clear


async def clear_operation_runs(changed: dict[str, int], batch_size: int) -> int:
    """Clean ``operation_run.result``."""
    store = RowStore(
        keys=(OperationRun.id,),
        columns=(OperationRun.result,),
        where=_of_the_connector(OperationRun),
        clear=_answer_clear("result"),
        extra=(OperationRun.op_id,),
    )
    return await clear_rows(store, changed, batch_size)


async def clear_approval_copies(changed: dict[str, int], batch_size: int) -> int:
    """Clean ``approval_request.resume_result``."""
    store = RowStore(
        keys=(ApprovalRequest.id,),
        columns=(ApprovalRequest.resume_result,),
        where=_of_the_connector(ApprovalRequest),
        clear=_answer_clear("resume_result"),
        extra=(ApprovalRequest.op_id,),
    )
    return await clear_rows(store, changed, batch_size)


def _raw_copy_clear(values: Sequence[Any]) -> Cleared | None:
    stored, op_id = values
    if not isinstance(stored, dict) or stored.get(CREDENTIAL_FIELDS[op_id]) is None:
        return None
    return op_id, {"raw_payload": null()}


async def clear_audit_raw_copies(changed: dict[str, int], batch_size: int) -> int:
    """Set ``audit_log.raw_payload`` to NULL when it holds the credential field.

    Only ``DISPATCH`` rows of the operations whose payload names the
    connector each operation belongs to. The raw copy is the handler's
    answer, so the field is at its top level.
    """
    text = cast(AuditLog.raw_payload, Text)
    impl = AuditLog.payload["connector_impl_id"].as_string()
    version = AuditLog.payload["connector_version"].as_string()
    store = RowStore(
        keys=(AuditLog.id,),
        columns=(AuditLog.raw_payload,),
        where=and_(
            AuditLog.method == "DISPATCH",
            or_(
                *(
                    and_(
                        AuditLog.path == op_id,
                        impl == CREDENTIAL_CONNECTOR_PARTS[op_id][0],
                        version == CREDENTIAL_CONNECTOR_PARTS[op_id][1],
                        text.contains(f'"{name}"'),
                    )
                    for op_id, name in CREDENTIAL_FIELDS.items()
                )
            ),
        ),
        clear=_raw_copy_clear,
        extra=(AuditLog.path,),
    )
    return await clear_rows(store, changed, batch_size)


def _envelope_without_credential(envelope: Any) -> Cleared | None:
    if not isinstance(envelope, dict):
        return None
    op_id = envelope.get("op_id")
    if not isinstance(op_id, str):
        return None
    cleared = answer_without_credential(envelope, op_id)
    return None if cleared is None else (op_id, cleared)


def event_without_credential(data: Any) -> Cleared | None:
    """The data of a ``tool_result`` event with the field replaced, or ``None``.

    ``data["content"]`` is the answer object of ``call_operation``, or that
    answer as JSON text. JSON text stays JSON text.
    """
    if not isinstance(data, dict):
        return None
    content = data.get("content")
    if isinstance(content, str):
        try:
            parsed = json.loads(content)
        except ValueError:
            return None
        found = _envelope_without_credential(parsed)
        if found is None:
            return None
        return found[0], {**data, "content": json.dumps(found[1])}
    found = _envelope_without_credential(content)
    if found is None:
        return None
    return found[0], {**data, "content": found[1]}


def _event_clear(values: Sequence[Any]) -> Cleared | None:
    found = event_without_credential(values[0])
    return None if found is None else (found[0], {"data": found[1]})


async def clear_agent_run_events(changed: dict[str, int], batch_size: int) -> int:
    """Clean the ``tool_result`` events of hosted agent runs."""
    text = cast(AgentSessionEvent.data, Text)
    store = RowStore(
        keys=(AgentSessionEvent.record_id, AgentSessionEvent.seq),
        columns=(AgentSessionEvent.data,),
        where=and_(
            AgentSessionEvent.kind == "tool_result",
            or_(*(text.contains(op_id) for op_id in _OPS)),
        ),
        clear=_event_clear,
    )
    return await clear_rows(store, changed, batch_size)


def _response_without_credential(response: Any, op_id: str) -> dict[str, Any] | None:
    if not isinstance(response, dict):
        return None
    actual = field_without_credential(response.get("actual"), op_id)
    return None if actual is None else {**response, "actual": actual}


def step_without_credential(
    verify_response: Any, attempts: Any, op_id: str
) -> dict[str, Any] | None:
    """The new ``verify_response`` and ``attempts`` of a step, or ``None`` when both stay.

    Only the columns that change are in the answer.
    """
    new: dict[str, Any] = {}
    response = _response_without_credential(verify_response, op_id)
    if response is not None:
        new["verify_response"] = response
    if isinstance(attempts, list):
        changed = False
        kept: list[Any] = []
        for attempt in attempts:
            cleared = None
            if isinstance(attempt, dict):
                cleared = _response_without_credential(attempt.get("verify_response"), op_id)
            changed = changed or cleared is not None
            kept.append(attempt if cleared is None else {**attempt, "verify_response": cleared})
        if changed:
            new["attempts"] = kept
    return new or None


def _credential_steps(steps: Any) -> dict[str, str]:
    """``step id -> op id`` of the steps whose check calls one of the operations."""
    found: dict[str, str] = {}
    for step in steps if isinstance(steps, list) else []:
        verify = step.get("verify") if isinstance(step, dict) else None
        op_id = verify.get("op_id") if isinstance(verify, dict) else None
        step_id = step.get("id") if isinstance(step, dict) else None
        if isinstance(op_id, str) and op_id in CREDENTIAL_FIELDS and isinstance(step_id, str):
            found[step_id] = op_id
    return found


_TemplateKey = tuple[uuid.UUID, str, int]


async def _templates_with_credential_steps(batch_size: int) -> dict[_TemplateKey, dict[str, str]]:
    """Every template version with a step whose check calls one of the operations."""
    found: dict[_TemplateKey, dict[str, str]] = {}
    after: uuid.UUID | None = None
    while True:
        stmt = select(
            RunbookTemplate.id,
            RunbookTemplate.tenant_id,
            RunbookTemplate.slug,
            RunbookTemplate.version,
            RunbookTemplate.steps,
        )
        if after is not None:
            stmt = stmt.where(RunbookTemplate.id > after)
        stmt = stmt.order_by(RunbookTemplate.id).limit(batch_size)
        async with get_sessionmaker()() as session:
            rows = (await session.execute(stmt)).all()
        for row in rows:
            steps = _credential_steps(row.steps)
            if steps:
                found[(row.tenant_id, row.slug, row.version)] = steps
        if len(rows) < batch_size:
            return found
        after = rows[-1].id


def _step_clear(step_ops: dict[str, str]) -> Any:
    def clear(values: Sequence[Any]) -> Cleared | None:
        verify_response, attempts, step_id = values
        op_id = step_ops[step_id]
        new = step_without_credential(verify_response, attempts, op_id)
        return None if new is None else (op_id, new)

    return clear


async def clear_runbook_steps(changed: dict[str, int], batch_size: int) -> int:
    """Clean the check answers of the runbook steps that call one of the operations."""
    batches = 0
    templates = await _templates_with_credential_steps(batch_size)
    for (tenant_id, slug, version), step_ops in templates.items():
        runs = select(RunbookRun.run_id).where(
            RunbookRun.tenant_id == tenant_id,
            RunbookRun.template_slug == slug,
            RunbookRun.template_version == version,
        )
        store = RowStore(
            keys=(RunbookRunStepState.run_id, RunbookRunStepState.step_id),
            columns=(RunbookRunStepState.verify_response, RunbookRunStepState.attempts),
            where=and_(
                RunbookRunStepState.run_id.in_(runs),
                RunbookRunStepState.step_id.in_(list(step_ops)),
            ),
            clear=_step_clear(step_ops),
            extra=(RunbookRunStepState.step_id,),
        )
        batches += await clear_rows(store, changed, batch_size)
    return batches


def _runner_clear(values: Sequence[Any]) -> Cleared | None:
    stored, op_id = values
    cleared = field_without_credential(stored, op_id)
    return None if cleared is None else (op_id, {"result": cleared})


async def clear_runner_results(changed: dict[str, int], batch_size: int) -> int:
    """Clean ``gateway_command.result``: the answer a runner sent for a command."""
    store = RowStore(
        keys=(GatewayCommand.id,),
        columns=(GatewayCommand.result,),
        where=GatewayCommand.op_id.in_(_OPS),
        clear=_runner_clear,
        extra=(GatewayCommand.op_id,),
    )
    return await clear_rows(store, changed, batch_size)
